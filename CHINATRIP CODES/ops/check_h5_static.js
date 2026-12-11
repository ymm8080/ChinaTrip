/* H5 静态资源守门（node ops/check_h5_static.js，无依赖；被 require 时不执行，见文件尾）。
 * 2026-10-25 语言开关白屏事故的两类静默故障，改前改后都查不出——必须机器把关：
 *   1) index.html 内联 <script> 一处引号错误 → 整个主脚本不执行，页面半死（i18n 来自独立文件仍在跑，更具迷惑性）；
 *   2) data-i18n 用到的词条缺词典 → 界面直接显示 "call.slogan" 之类的原始 key。
 * 2026-10-25 EN 全量迁移期新增 C 门：JS 动态文案逐条迁 I18N.tf(key,"中文原文")，
 * 迁漏一条英文模式就漏出中文——人工肉眼不可穷尽，同样必须机器把关。
 * 检查项：
 *   A. 语法门：index.html / agent.html 全部内联脚本块 + i18n.js + sw.js 逐块 new Function() 解析；
 *   B. 词条门（按 key 类别分档）：
 *      - data-i18n：en 必查（zh 由 data-i18n-orig 原文暂存兜底，zh 词典可选）；
 *      - I18N.t("…") 字面量：en 与 zh-CN 都必查（t() 无兜底参，缺词裸显 key）；
 *      - 动态文案 I18N.tf("key"…)/tf("key"…)/callT("key"…（单双引号、允许空白）：
 *        只要求 en 词典收录（zh 由调用点内联原文兜底，词典可选——tf 的设计）。
 *   C. 残留门（EN 模式中文残留扫描，仅 index.html 的内联 <script> 块；
 *      agent.html 是内部中文运营台，无多语言诉求，豁免）：
 *      状态机分词（字符串/模板串/注释/正则/转义全支持）后，任何含 CJK 的字符串字面量
 *      ——含模板串文本段——除非 (a) 恰为 tf/callT 第二参（zh 兜底原文）或 (b) 在
 *      数据比对字面量白名单（香港/澳门），否则 FAIL 并列出全部位置。
 *      预剥离纯数据声明 CITYS/PLAN_CITIES/ORI（城市表/计划城市表/方位表：仅作数据比对
 *      或经 I18N.city() 渲染，与文案无关）；三者任一在文件里找不到即 FAIL（剥离规则失效告警）。
 *   D. 腿坐标门（2026-11-13 空餐卡渲染中断案）：取真实函数体在 stub 里跑——
 *      空餐卡（自由安排的午饭/晚饭，location=null 只有 anchor_location）的
 *      打车/步行链接必须吃锚点坐标；起终点都没坐标时必须返回空串（调用点降级
 *      纯文字），绝不许读 from.location.lat 抛 TypeError 把整卡打成「渲染中断」。
 * 任一项失败 exit 1。 */
"use strict";
const fs = require("fs");
const path = require("path");

const STATIC_DIR = path.join(__dirname, "..", "app", "static");
let failed = 0;
function fail(msg) { console.error("FAIL " + msg); failed++; }
function ok(msg) { console.log("ok   " + msg); }

/* ---------- A. 语法门 ---------- */
function gateA() {
  const files = ["index.html", "agent.html", "i18n.js", "sw.js"];
  for (const f of files) {
    const p = path.join(STATIC_DIR, f);
    if (!fs.existsSync(p)) { fail(f + " 不存在"); continue; }
    const src = fs.readFileSync(p, "utf8");
    if (f.endsWith(".html")) {
      const blocks = [...src.matchAll(/<script>([\s\S]*?)<\/script>/g)];
      if (!blocks.length) fail(f + " 没有找到内联 <script> 块（提取规则失效？）");
      blocks.forEach((m, i) => {
        try { new Function(m[1]); ok(f + " 内联脚本块#" + i); }
        catch (e) { fail(f + " 内联脚本块#" + i + " 语法错误: " + e.message); }
      });
    } else {
      try { new Function(src); ok(f); }
      catch (e) { fail(f + " 语法错误: " + e.message); }
    }
  }
}

/* ---------- B. 词条门 ---------- */
// 在 stub 环境里跑真 i18n.js（而非解析文本），用 t() 的「缺词回退为 key」特性判定词条存在
function loadI18n(locale) {
  const store = { ct_locale: locale };
  const sandbox = {
    window: {},
    localStorage: {
      getItem: k => (k in store ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
    },
    document: {
      documentElement: {},
      addEventListener() {},
      querySelectorAll() { return []; },
      getElementById() { return null; },
    },
  };
  sandbox.globalThis = sandbox;
  const vm = require("vm");
  const ctx = vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(STATIC_DIR, "i18n.js"), "utf8"), ctx);
  return sandbox.window.I18N;
}

function gateB() {
  /* 三类 key，词典要求不同：
   * - data-i18n：en 必查。zh 走 data-i18n-orig 原文暂存兜底（apply() 用 tf），zh 词典可选；
   * - I18N.t("…") 字面量：en/zh 都必查——t() 无兜底参，zh 缺词会裸显 key；
   * - tf/callT 动态文案：只查 en（zh 由调用点内联原文兜底，zh 词典可选）。 */
  const keysDataI18n = new Set();
  const keysT = new Set();
  const usedKeysEn = new Set();
  for (const f of ["index.html", "agent.html"]) {
    const p = path.join(STATIC_DIR, f);
    if (!fs.existsSync(p)) continue;
    const src = fs.readFileSync(p, "utf8");
    for (const m of src.matchAll(/data-i18n="([^"]+)"/g)) keysDataI18n.add(m[1]);
    for (const m of src.matchAll(/I18N\.t\("([^"]+)"\)/g)) keysT.add(m[1]);
    // \btf\( 同时命中 I18N.tf( 与裸 tf(（"." 是词边界）；单双引号、键后空白均可。
    // 键后必须是 , 或 ) —— 排除 tf("前缀." + 变量) 这类拼接键（永远无法命中词典，纯误报）。
    for (const m of src.matchAll(/\btf\(\s*(["'])([^"'\n]+)\1\s*[),]/g)) usedKeysEn.add(m[2]);
    for (const m of src.matchAll(/\bcallT\(\s*(["'])([^"'\n]+)\1\s*[),]/g)) usedKeysEn.add(m[2]);
  }
  if (!keysDataI18n.size && !keysT.size && !usedKeysEn.size) fail("没有从 HTML/JS 提取到任何 i18n key（提取规则失效？）");

  let zhI18n = null, enI18n = null;
  try { zhI18n = loadI18n("zh-CN"); }
  catch (e) { fail("i18n.js 在 zh-CN 下无法加载: " + e.message); }
  try { enI18n = loadI18n("en"); }
  catch (e) { fail("i18n.js 在 en 下无法加载: " + e.message); }

  if (zhI18n && keysT.size) {
    const missing = [...keysT].filter(k => zhI18n.t(k) === k);
    if (missing.length) fail("词典[zh-CN] 缺 " + missing.length + " 个 I18N.t 词条（t() 无兜底）: " + missing.join(", "));
    else ok("词典[zh-CN] 覆盖全部 " + keysT.size + " 个 I18N.t key");
  }
  if (enI18n) {
    const allEn = new Set([...keysDataI18n, ...keysT, ...usedKeysEn]);
    const missing = [...allEn].filter(k => enI18n.t(k) === k);
    if (missing.length) fail("词典[en] 缺 " + missing.length + " 个词条（data-i18n/I18N.t/tf/callT 合并）: " + missing.join(", "));
    else ok("词典[en] 覆盖全部 " + allEn.size + " 个在用 key（data-i18n/I18N.t/tf/callT；zh 词典除 I18N.t 外可选）");
  }
}

/* ---------- C. 残留门公共件 ---------- */
const CJK_RE = /[　-〿㐀-䶿一-鿿豈-﫿＀-￯]/;
const ZH_ALLOW = new Set([
  "香港", "澳门", "全国统一价",          // 与外部数据比对的字面量（POI 库城市名/后端返回的 tag 值）
  "上海", "杭州", "北京",               // 下拉/NAV.city 的中文规范市名（API 契约值，渲染处经 I18N.city()）
  "我的位置", "故宫",                   // 位置数据值（渲染处 posName() 动态转标签）
  "都可以",                             // 城市下拉「不限」哨兵值（提交数据值）
  "偏好", "观光",                       // 后端 clarify 问题关键词嗅探（双语文档输入 P3 前保持中文比对）
  "偏好：", "无特别要求", "要安排：", "；不安排：", "无", "；", "、", // 组合给规划引擎的中文输入串/分隔符（反向数据非 UI；EN 输入链路 P3）
]);

/* JS 状态机分词器：normal/单引号/双引号/模板串/行注释/块注释/正则。
 * 产出 token: {type:"string"|"ident"|"punct"|"regex", text, line}；注释与正则内容丢弃。
 * - 正则 vs 除法：normal 态遇 "/"，仅当前一个有效字符（非空白/注释）属于
 *   ( , = : [ ! & | ? { } ; + - * % ~ ^ < > 或流起始 才按正则起 token，否则按除法。
 * - 模板串 "${" 进入嵌套代码态（互递归 + 花括号配深），闭合 "}" 后回到模板文本态（栈式支持嵌套）。
 * - 转义（\x \uXXXX \' \" \` \\ \<换行>）按两字符吞掉，内嵌引号不会提前终结 token。 */
function tokenizeJs(src) {
  const tokens = [];
  const REGEX_PREV = new Set(["(", ",", "=", ":", "[", "!", "&", "|", "?", "{", "}", ";", "+", "-", "*", "%", "~", "^", "<", ">"]);
  const isWord = c => /[A-Za-z0-9_$]/.test(c) || c.charCodeAt(0) > 0x7f;
  let i = 0, line = 1, prevSig = ""; // 前一个有效字符（决定 "/" 的归属）

  function lexRegex() { // i 指向起始 "/"
    const startLine = line;
    let j = i + 1, inCls = false;
    while (j < src.length) {
      const ch = src[j];
      if (ch === "\\") { j += 2; continue; }
      if (ch === "\n") { line++; j++; continue; }
      if (ch === "[") inCls = true;
      else if (ch === "]") inCls = false;
      else if (ch === "/" && !inCls) { j++; break; }
      j++;
    }
    while (j < src.length && /[a-z]/i.test(src[j])) j++; // flags
    tokens.push({ type: "regex", text: "", line: startLine });
    i = j; prevSig = "/";
  }

  function lexString(q) { // i 指向起始引号
    const startLine = line;
    let j = i + 1, inner = "";
    while (j < src.length) {
      const ch = src[j];
      if (ch === "\\") { if (src[j + 1] === "\n") line++; inner += src.slice(j, j + 2); j += 2; continue; }
      if (ch === q) { j++; break; }
      if (ch === "\n") line++;
      inner += ch; j++;
    }
    tokens.push({ type: "string", text: inner, line: startLine });
    i = j; prevSig = q;
  }

  function lexTemplate() { // i 指向起始反引号；文本段逐段产 string token
    let j = i + 1, seg = "", segLine = line;
    for (;;) {
      if (j >= src.length) break;
      const ch = src[j];
      if (ch === "\\") { if (src[j + 1] === "\n") line++; seg += src.slice(j, j + 2); j += 2; continue; }
      if (ch === "`") { j++; break; }
      if (ch === "$" && src[j + 1] === "{") {
        if (seg) { tokens.push({ type: "string", text: seg, line: segLine }); seg = ""; }
        i = j + 2;
        lexCode(true); // 内嵌代码，直到配对的 "}"（prevSig/line 继续沿用）
        j = i;
        segLine = line;
        continue;
      }
      if (ch === "\n") line++;
      seg += ch; j++;
    }
    if (seg) tokens.push({ type: "string", text: seg, line: segLine });
    i = j; prevSig = "`";
  }

  function lexCode(inBrace) { // inBrace=true：花括号深度归零处的 "}" 消费并返回（供 ${…} 收口）
    let depth = 0;
    while (i < src.length) {
      const c = src[i];
      if (c === "\n") { line++; i++; continue; }
      if (c === " " || c === "\t" || c === "\r") { i++; continue; }
      if (c === "/" && src[i + 1] === "/") { while (i < src.length && src[i] !== "\n") i++; continue; }
      if (c === "/" && src[i + 1] === "*") {
        i += 2;
        while (i < src.length && !(src[i] === "*" && src[i + 1] === "/")) { if (src[i] === "\n") line++; i++; }
        i += 2;
        continue;
      }
      if (c === "/" && (prevSig === "" || REGEX_PREV.has(prevSig))) { lexRegex(); continue; }
      if (c === "'" || c === '"') { lexString(c); continue; }
      if (c === "`") { lexTemplate(); continue; }
      if (isWord(c)) {
        const startLine = line;
        let s = c; i++;
        while (i < src.length && isWord(src[i])) s += src[i++];
        tokens.push({ type: "ident", text: s, line: startLine });
        prevSig = s[s.length - 1];
        continue;
      }
      tokens.push({ type: "punct", text: c, line });
      i++; prevSig = c;
      if (c === "{") depth++;
      else if (c === "}") { if (inBrace && depth === 0) return; depth--; }
    }
  }

  lexCode(false);
  return tokens;
}

/* 在 token 流上判定违规：含 CJK 的 string token 记违规，除非——
 * (a) 它恰是 tf/callT 的第二参：序列 ident(tf|callT) "(" string "," → 置豁免旗，
 *     紧随其后的下一个 token 若为 string 即豁免（流式判定天然跨行）；
 *     若不是 string 则旗立即失效（严格限定「紧随其后」）。
 * (b) 整串恰为白名单（香港/澳门）。 */
function findZhViolations(tokens) {
  const v = [];
  let exemptNext = false;
  const isP = (t, s) => t && t.type === "punct" && t.text === s;
  for (let k = 0; k < tokens.length; k++) {
    const tok = tokens[k];
    if (tok.type === "string") {
      const wasExempt = exemptNext;
      exemptNext = false;
      if (wasExempt) continue;
      if (CJK_RE.test(tok.text) && !ZH_ALLOW.has(tok.text)) v.push(tok);
    } else if (tok.type === "ident" && (tok.text === "tf" || tok.text === "callT")
        && isP(tokens[k + 1], "(") && tokens[k + 2] && tokens[k + 2].type === "string"
        && isP(tokens[k + 3], ",")) {
      exemptNext = true;
      k += 3; // 跳到 "，"；循环自增后正好落在 zh 兜底参上
    } else if (exemptNext) {
      exemptNext = false;
    }
  }
  return v;
}

/* 预剥离中文纯数据声明（值非 UI：仅作数据比对，或作为调用点 I18N.tf() 的 zh 兜底
 * 被动态包裹——定义处包裹会把语言冻结在首载 locale，见 modeLabel 范式）。
 * 名单（新增表请附理由追加）：
 *   CITYS/PLAN_CITIES  城市坐标/规划城市表：经 I18N.city() 渲染；
 *   ORI                方位表：与高德数据比对，仅 emoji 上屏；
 *   AMAP_DETAIL_ZH/AUTH_ERR_CN  高德 detail 码/后端账号错误码 → 中文，调用点 tf("前缀."+code, 表[code])；
 *   TRANSFER_DETAIL_ZH  路途行程改乘/班次号 422 detail 码 → 中文，调用点 tf("infra."+code, 表[code])（2026-11-04）；
 *   MODE_CN/BRIEF_TAGS/PREFS/REVIEW_TAGS/t9nName  交通方式/简报标签/偏好/点评标签/译向名，同上调用点动态包裹。
 * 锚点正则只负责"找到"声明头；数组/对象本体含嵌套括号，故从起始括号起做
 * 字符串感知的配平扫描到配对闭括号，再吞可选 ";"。整段替换为等长空白（保留 \n）
 * → 行号零漂移。返回 {code, found}：found 为本次命中的声明名集合。 */
const ZH_DATA_NAMES = ["CITYS", "PLAN_CITIES", "ORI", "AMAP_DETAIL_ZH", "AUTH_ERR_CN",
  "MODE_CN", "BRIEF_TAGS", "PREFS", "REVIEW_TAGS", "t9nName",
  "TC_SRC", "BK_CHANNEL", "BK_KIND_ZH", "PAY_STATUS_ZH", "TV_DOC_ZH", "TRANSFER_DETAIL_ZH", "PLAN_EDIT_DETAIL_ZH", "WELCOME"]; // TV_DOC_ZH 证件类型 code→中文兜底，tvDocLabel 调用点 tf(key, 表[code]) 动态包裹 // 各「code→中文兜底」表：调用点 tf("前缀."+code, 表[code]) 动态包裹（WELCOME 为 [flowId, key, zh 兜底] 行，i18n:change 时重写欢迎气泡）
const ZH_DATA_DECL_RE = new RegExp("(?:var|const|let)\\s+(" + ZH_DATA_NAMES.join("|") + ")\\s*=\\s*([\\[{])", "g");
function stripZhDataArrays(code) {
  const found = new Set();
  let out = code;
  for (;;) {
    ZH_DATA_DECL_RE.lastIndex = 0;
    const m = ZH_DATA_DECL_RE.exec(out);
    if (!m) break;
    found.add(m[1]);
    const open = m[2], close = open === "[" ? "]" : "}";
    let j = m.index + m[0].length; // 指向起始括号之后
    let depth = 1, q = null;
    while (j < out.length && depth > 0) {
      const ch = out[j];
      if (q) { if (ch === "\\") { j++; } else if (ch === q) q = null; }
      else if (ch === "'" || ch === '"') q = ch;
      else if (ch === "[") depth++;      // 对象内嵌数组照常配平
      else if (ch === "{") depth++;
      else if (ch === "]" || ch === "}") depth--;
      j++;
    }
    if (out[j] === ";") j++;
    let blank = "";
    for (let k = m.index; k < j; k++) blank += out[k] === "\n" ? "\n" : " ";
    out = out.slice(0, m.index) + blank + out.slice(j);
  }
  return { code: out, found };
}

/* ---------- C. 残留门（EN 模式中文残留扫描，仅 index.html） ---------- */
function gateC() {
  const p = path.join(STATIC_DIR, "index.html");
  if (!fs.existsSync(p)) { fail("残留门: index.html 不存在"); return; }
  const src = fs.readFileSync(p, "utf8");
  const blocks = [...src.matchAll(/<script>([\s\S]*?)<\/script>/g)];
  if (!blocks.length) { fail("残留门: index.html 没有内联 <script> 块"); return; }

  const declFound = new Set();
  const violations = [];
  blocks.forEach((m, bi) => {
    const stripped = stripZhDataArrays(m[1]);
    stripped.found.forEach(n => declFound.add(n));
    for (const tok of findZhViolations(tokenizeJs(stripped.code)))
      violations.push({ block: bi, line: tok.line, text: tok.text });
  });
  for (const name of ["CITYS", "PLAN_CITIES", "ORI"])
    if (!declFound.has(name)) fail("残留门: 未找到 " + name + " 声明（预剥离规则失效？）");

  const CAP = 40;
  violations.slice(0, CAP).forEach(v =>
    fail('残留门 index.html 脚本块#' + v.block + ":" + v.line + ' 含中文未包 tf(): "' + v.text.slice(0, 30) + '…"'));
  if (violations.length > CAP) console.error("…and " + (violations.length - CAP) + " more");
  if (!violations.length && declFound.size === 3)
    ok("残留门 index.html " + blocks.length + " 个脚本块无未包裹中文（已预剥离 CITYS/PLAN_CITIES/ORI）");
}


/* ---------- D. 腿坐标门（2026-11-13 空餐卡渲染中断） ---------- */
function gateD() {
  const p = path.join(STATIC_DIR, "index.html");
  if (!fs.existsSync(p)) { fail("腿坐标门: index.html 不存在"); return; }
  const src = fs.readFileSync(p, "utf8");
  const pick = (name) => {
    const start = src.indexOf("function " + name + "(");
    if (start < 0) return null;
    let i = src.indexOf("{", start), depth = 0;
    for (; i < src.length; i++) {
      if (src[i] === "{") depth++;
      else if (src[i] === "}") { depth--; if (depth === 0) return src.slice(start, i + 1); }
    }
    return null;
  };
  const code = ["legPoint", "amapWalkUrl", "navDriveUrl"].map(pick).join("\n");
  if (code.indexOf("function legPoint") < 0 || code.indexOf("function navDriveUrl") < 0) {
    fail("腿坐标门: 找不到 legPoint/amapWalkUrl/navDriveUrl（函数改名？同步更新本门）");
    return;
  }
  const vm = require("vm");
  const sandbox = { isFinite, encodeURIComponent, MAP_VENDOR: "baidu" };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  try { vm.runInContext(code, sandbox); }
  catch (e) { fail("腿坐标门: 函数体无法执行: " + e.message); return; }
  const meal = { name: "午饭（自由安排）", location: null, anchor_location: { lon: 108.9, lat: 34.2 } };
  const next = { name: "下一站", location: { lon: 109.3, lat: 34.4 }, city: "西安" };
  let drive, walk, none;
  try {
    drive = sandbox.navDriveUrl(meal, next);
    walk = sandbox.amapWalkUrl(meal);
    none = sandbox.navDriveUrl({ name: "无坐标" }, { name: "无坐标二" });
  } catch (e) {
    fail("腿坐标门: 空餐卡腿抛错（即渲染中断的 TypeError）: " + e.message);
    return;
  }
  if (!/^https:\/\/api\.map\.baidu\.com\/direction\?origin=34\.2,108\.9/.test(drive))
    fail("腿坐标门: 空餐卡打车腿没吃锚点坐标: " + drive);
  if (walk.indexOf("location=") < 0)
    fail("腿坐标门: 空餐卡步行链接缺目标坐标: " + walk);
  if (none !== "")
    fail("腿坐标门: 起终点都没坐标应返回空串（降级纯文字），实得: " + none);
  ok("腿坐标门 空餐卡腿吃锚点坐标、无坐标降级纯文字");
}

/* ---------- E. 备选拖入门（2026-11-14 备选 chip 可拖） ---------- */
/* planAltDrop 是 chip 落进时间轴的唯一入口：落点→after_item_id、日首 null、
   跨天拖整卡不误触。抽函数跑真身（不是复述逻辑），改名必须同步本门。 */
function gateE() {
  const p = path.join(STATIC_DIR, "index.html");
  if (!fs.existsSync(p)) { fail("备选拖入门: index.html 不存在"); return; }
  const src = fs.readFileSync(p, "utf8");
  const m = src.match(/function planAltDrop\(evt, box, plan\) \{[\s\S]*?\r?\n\}\r?\n/);
  if (!m) { fail("备选拖入门: 找不到 planAltDrop（改名？同步更新本门）"); return; }
  const mk = (cls, attrs, children) => {
    const node = {
      _cls: new Set(String(cls || "").split(/\s+/).filter(Boolean)),
      _attrs: attrs || {},
      children: children || [],
      _removed: false,
      classList: { contains: (c) => node._cls.has(c) },
      getAttribute: (k) => (k in node._attrs ? node._attrs[k] : null),
      remove: () => { node._removed = true; },
    };
    return node;
  };
  let calls = [];
  const api = (path2, body, method) => {
    calls.push({ path: path2, body, method });
    return Promise.resolve({ plan: { days: [] } });
  };
  const I18N = { tf: (k, zh) => zh };
  const box = { replaced: 0, replaceWith: () => { box.replaced++; } };
  const factory = new Function(
    "api", "I18N", "planSession", "toast", "sitePopHideNow", "failToast", "planCard",
    m[0] + "\nreturn planAltDrop;"
  );
  const drop = factory(api, I18N, { session_id: "sid1" }, () => {}, () => {}, () => {}, () => ({}));

  /* ① 落在两件之间：after_item_id = 前一张 visit-block */
  const chip = mk("alt-swap-box", { "data-alt-name": "灵隐寺", "data-alt-host": "v1" });
  const day = mk("day-items", { "data-day": "2" }, [mk("visit-block", { "data-id": "v1" }), chip, mk("visit-block", { "data-id": "v2" })]);
  drop({ item: chip, to: day }, box, { days: [] });
  if (calls.length !== 1) { fail("备选拖入门: 两件之间落点应发 1 次插入请求，实得 " + calls.length); return; }
  const c0 = calls[0];
  if (c0.path !== "/api/v1/plan/sid1/items/v1/insert-alt") fail("备选拖入门: 请求路径不对: " + c0.path);
  if (!c0.body || c0.body.name !== "灵隐寺" || c0.body.day !== 2 || c0.body.after_item_id !== "v1")
    fail("备选拖入门: 载荷不对: " + JSON.stringify(c0.body));
  if (!chip._removed) fail("备选拖入门: 克隆 chip 没从时间轴撤走");

  /* ② 落在日首：after_item_id 为 null */
  calls = [];
  const chip2 = mk("alt-swap-box", { "data-alt-name": "豫园", "data-alt-host": "v9" });
  drop({ item: chip2, to: mk("day-items", { "data-day": "1" }, [chip2, mk("visit-block", { "data-id": "v1" })]) }, box, { days: [] });
  if (calls.length !== 1 || !calls[0].body || calls[0].body.after_item_id !== null)
    fail("备选拖入门: 日首落点应 after_item_id=null，实得 " + JSON.stringify(calls[0] && calls[0].body));

  /* ③ 跨天拖整卡（.visit-block 跨列表）不触发插入 */
  calls = [];
  drop({ item: mk("visit-block", { "data-id": "v3" }), to: mk("day-items", { "data-day": "3" }, []) }, box, { days: [] });
  if (calls.length) fail("备选拖入门: 跨天拖整卡不应发插入请求");

  /* ④ 落点前一格是响应副本渲染件（data-synth=1 桥卡/打车卡/回城卡）：
     盘面上没有这个实体，锚必须跳过它回落到真条目（2026-12-03 用户实报
     「城际腿挪不到前一天」根因——锚=桥卡 id，后端 422 打断整手拖拽）。 */
  calls = [];
  const chip3 = mk("alt-swap-box", { "data-alt-name": "灵隐寺", "data-alt-host": "v1" });
  const day3 = mk("day-items", { "data-day": "2" }, [
    mk("visit-block", { "data-id": "v1" }),
    mk("visit-block", { "data-id": "leg-bridge-v1-v2", "data-synth": "1" }),
    chip3,
  ]);
  drop({ item: chip3, to: day3 }, box, { days: [] });
  if (calls.length !== 1 || !calls[0].body || calls[0].body.after_item_id !== "v1")
    fail("备选拖入门: 落点前一格是渲染件时应回落到真锚 v1，实得 " +
      JSON.stringify(calls[0] && calls[0].body));

  ok("备选拖入门 chip 落点→after_item_id、日首 null、整卡拖不误触、渲染件不当锚");
}


/* ---------- F. 接驳班次卡门（2026-11-16 两行案 → 2026-12-04 单行改判） ----------
 * 2026-11-16：hopPickRow 一次返回「去程行 + 返程行」，调用处必须 frag() 挂载——
 *   el() 只回 firstChild（见 el 实现），会整段吞掉返程行，用户实报
 *   「still no backward transportation information」。
 * 2026-12-04 用户改判（index.html hopPickRow 注释同句）：返程班次只在自己的
 *   返程卡上列，不在去程卡下方重复 → 每次调用只产一行（dir==="return" 出
 *   返程行，否则出去程行）。因此本门随之改判：
 *   ① 返程行必须仍在（dir==="return" 分支拼 legD.returns，空则回落 departures）；
 *   ② 调用处仍须 frag() 挂载且不得出现 el(picksRow)（单行也不许回退成 el，
 *      否则以后再加第二行又会被吞，回归不可见）；
 *   ③ 去程卡只出去程：hopPickRow 函数体内 mkRow 只能有 1 个未缩进的调用点。
 */
function gateF() {
  const p = path.join(STATIC_DIR, "index.html");
  if (!fs.existsSync(p)) { fail("接驳班次卡门: index.html 不存在"); return; }
  const src = fs.readFileSync(p, "utf8");
  const fn = src.match(/function hopPickRow\(it, legD, dir\) \{[\s\S]*?\n\}/);
  if (!/function hopPickRow\(/.test(src) || !fn) {
    fail("接驳班次卡门: 找不到 hopPickRow（改名？同步更新本门）");
    return;
  }
  const body = fn[0];
  if (!/if \(dir === "return"\) \{/.test(body)) {
    fail("接驳班次卡门: hopPickRow 丢了 dir===\"return\" 分支（返程行是 2026-11-16 拍板）");
    return;
  }
  if (!/Array\.isArray\(legD\.returns\)/.test(body)) {
    fail("接驳班次卡门: hopPickRow 返程分支不再读 legD.returns（返程班次会退回只显示去程）");
    return;
  }
  const mkCalls = (body.match(/return mkRow\(/g) || []).length;
  if (mkCalls !== 2) {
    fail("接驳班次卡门: hopPickRow 应恰好 2 个 mkRow 出口（返程/去程各一），实得 " + mkCalls);
    return;
  }
  const bad = src.match(/appendChild\(el\(picksRow\)\)/g) || [];
  if (bad.length) {
    fail("接驳班次卡门: " + bad.length + " 处仍用 el(picksRow) —— el() 只取首节点会吞掉第二行，改 frag()");
    return;
  }
  const good = src.match(/appendChild\(frag\(picksRow\)\)/g) || [];
  if (good.length < 2) {
    fail("接驳班次卡门: 只找到 " + good.length + " 处 frag(picksRow)（应 2 处：多方式块 + 单方式块）");
    return;
  }
  ok("接驳班次卡门 去程/返程分流单行 + 2 处 frag() 挂载（" + good.length + " 处）");
}

/* ---------- G. 预订页「＋ Trip」直达键门（2026-11-26 用户令） ----------
 * 火车/机票的 ＋ Trip 是纯前端拼链：城市名译错一位就跳空页或首页。抽真身 bkTripUrl
 * 在 stub 里跑（document 只回三个 input 的值，I18N 用真 i18n.js 真表），钉四件事：
 *   ① 火车落中国火车「城市对」路线页，日期走 ?departdate=（实测可预填搜索框）；
 *   ② 机票落 showfarefirst，dcity/acity 必须是 IATA 码（传英文城市名会被打回首页）；
 *   ③ 城市缺失 → 返回 null + 提示，不跳转；
 *   ④ 未收录城市 → 回落官网首页（绝不出死链）。
 */
function gateG() {
  const p = path.join(STATIC_DIR, "index.html");
  if (!fs.existsSync(p)) { fail("Trip 门: index.html 不存在"); return; }
  const src = fs.readFileSync(p, "utf8");
  const m = src.match(/function bkTripUrl\(kind\) \{[\s\S]*?\r?\n\}\r?\n/);
  if (!m) { fail("Trip 门: 找不到 bkTripUrl（改名？同步更新本门）"); return; }
  let I18N = null;
  try { I18N = loadI18n("zh"); }
  catch (e) { fail("Trip 门: i18n.js 加载失败: " + e.message); return; }
  const vals = {};
  const toasts = [];
  const sandbox = {
    document: { getElementById: (id) => ({ value: vals[id] == null ? "" : vals[id] }) },
    I18N: I18N,
    toast: (t) => { toasts.push(t); },
  };
  sandbox.globalThis = sandbox;
  const vm = require("vm");
  vm.createContext(sandbox);
  try { vm.runInContext(m[0] + "\nthis.bkTripUrl = bkTripUrl;", sandbox); }
  catch (e) { fail("Trip 门: bkTripUrl 无法执行: " + e.message); return; }

  const before = failed;

  vals.bkTrainFrom = "北京"; vals.bkTrainTo = "上海"; vals.bkTrainDate = "2026-12-05";
  const train = sandbox.bkTripUrl("train");
  if (train !== "https://www.trip.com/trains/china/route/beijing-to-shanghai/?departdate=2026-12-05")
    fail("Trip 门: 火车深链不对: " + train);

  vals.bkFlightFrom = "北京"; vals.bkFlightTo = "上海"; vals.bkFlightDate = "2026-12-05";
  const flight = sandbox.bkTripUrl("flight");
  if (flight !== "https://www.trip.com/flights/showfarefirst?dcity=BJS&acity=SHA&ddate=2026-12-05&triptype=ow&class=y&quantity=1")
    fail("Trip 门: 机票深链不对（中文城市名没换成 IATA？）: " + flight);

  vals.bkTrainDate = ""; // 日期留空 → 不带日期参数，Trip.com 用默认日
  if (sandbox.bkTripUrl("train") !== "https://www.trip.com/trains/china/route/beijing-to-shanghai/")
    fail("Trip 门: 火车空日期不该带 departdate: " + sandbox.bkTripUrl("train"));

  toasts.length = 0; vals.bkFlightTo = ""; // 缺城市 → 拦截
  if (sandbox.bkTripUrl("flight") !== null || !toasts.length)
    fail("Trip 门: 缺到达城市应拦截并提示，实得 " + sandbox.bkTripUrl("flight"));

  vals.bkFlightFrom = "某某镇"; vals.bkFlightTo = "上海"; // 无 IATA → 首页兜底
  if (sandbox.bkTripUrl("flight") !== "https://www.trip.com/flights/")
    fail("Trip 门: 无 IATA 城市应回落机票首页，实得 " + sandbox.bkTripUrl("flight"));

  if (failed === before) ok("Trip 门 火车路线页/机票 IATA 深链正确，缺城市拦截、未收录城市回落首页");
}

/* ---------- H. 城际交通卡门（R57，2026-11-29 用户令） ----------
 * 城际 TransferItem 出站形状无 kind/category 包裹（t89/t90 实测）——类级判据就认
 * from_city+to_city。钉四件事：
 * ① planCard 行分支有类级判据 isIntercity，卡名=图标+「A → B」+班次号的 intercity-link
 *    锚点（data-from/to/mode/day/no 全挂）；
 * ② 点击委托顺序 hotel-link < intercity-link < site-link 通用分支（R55 腿行分支字节不动）；
 *    bridgeFollows 对「下一项 from_city+to_city」让位（抽 IIFE 真身跑）；
 * ③ 抽真身 intercityGotoBook 在 stub 里跑：switchTab('book')+bkShow(按 mode 分流)、
 *    中文城市名预填对应 pane 的 From/To、日期=开始日期+(day−1)（UTC 运算，无开始日期不动日期框）；
 * ④ en 词典收录 card.intercity.hint（zh 走调用点 tf 第二参，与 gateB 只查 en 同口径）。 */
function gateH() {
  const p = path.join(STATIC_DIR, "index.html");
  if (!fs.existsSync(p)) { fail("城际卡门: index.html 不存在"); return; }
  const src = fs.readFileSync(p, "utf8");
  const before = failed;
  const vm = require("vm");

  /* ① 类级判据与 intercity-link 锚点 */
  if (!src.includes("const isIntercity = !!(it.from_city && it.to_city)"))
    fail("城际卡门: planCard 缺类级判据 isIntercity = !!(it.from_city && it.to_city)");
  if (!src.includes('class="site-link intercity-link" data-action="intercitybook" data-from="'))
    fail("城际卡门: 缺 intercity-link 锚点（class/action/data-from）");
  if (!src.includes('data-no="' + "' + esc(legNo) + '" + '" href="javascript:void(0)"'))
    fail("城际卡门: intercity-link 缺 data-no/ href");

  /* ② 委托顺序 + bridgeFollows 真身 */
  const iHotel = src.indexOf("closest('a.hotel-link')");
  const iIcity = src.indexOf("closest('a.intercity-link')");
  const iLeg = src.indexOf("closest('a.leg-link[data-taxi]')");
  const iSite = src.indexOf("closest('a.site-link')");
  if (iHotel < 0 || iIcity < 0 || iSite < 0 || !(iHotel < iIcity && iIcity < iSite))
    fail("城际卡门: 委托顺序应 hotel-link < intercity-link < site-link 通用分支");
  if (iLeg >= 0 && iIcity > iLeg)
    fail("城际卡门: intercity-link 分支不得移到 R55 腿行分支之后");
  const bfHead = "const bridgeFollows = (() => {";
  const b0 = src.indexOf(bfHead);
  if (b0 < 0) fail("城际卡门: 找不到 bridgeFollows（改名？同步更新本门）");
  else {
    let depth = 0, j = b0 + bfHead.length - 1;
    for (; j < src.length; j++) {
      if (src[j] === "{") depth++;
      else if (src[j] === "}") { depth--; if (depth === 0) break; }
    }
    const bfBody = src.slice(b0 + bfHead.length, j); // 首个大括号之后、配对闭括号之前
    const mkBf = new Function("it", "isBridgeCard", "idx", "d",
      "const bridgeFollows = (() => {" + bfBody + "})();\nreturn bridgeFollows;");
    const bf1 = mkBf({ end_time: "06:30:00" }, false, 0, { items: [
      { item_id: "h1", start_time: "06:00:00", end_time: "06:30:00" },
      { item_id: "t89", start_time: "09:00:00", from_city: "成都", to_city: "北京" },
    ] });
    const bf2 = mkBf({ end_time: "15:30:00" }, false, 0, { items: [
      { item_id: "v1", start_time: "14:30:00", end_time: "15:30:00" },
      { item_id: "v2", start_time: "16:00:00" },
    ] });
    if (bf1 !== true) fail("城际卡门: bridgeFollows 下一项 from_city+to_city 应让位，实得 " + bf1);
    if (bf2 !== false) fail("城际卡门: bridgeFollows 普通 POI 后继不应让位，实得 " + bf2);
  }

  /* ③ intercityGotoBook 真身：预填 + switchTab + bkShow + 日期 */
  const gHead = "function intercityGotoBook(from, to, mode, day) {";
  const g0 = src.indexOf(gHead);
  if (g0 < 0) fail("城际卡门: 找不到 intercityGotoBook（改名？同步更新本门）");
  else {
    let depth = 0, j2 = g0 + gHead.length - 1;
    for (; j2 < src.length; j2++) {
      if (src[j2] === "{") depth++;
      else if (src[j2] === "}") { depth--; if (depth === 0) break; }
    }
    const igSrc = src.slice(g0, j2 + 1);
    const rec = {}; const calls = { switchTab: [], bkShow: [] };
    const sand = {
      document: { getElementById: (id) => ({
        set value(v) { rec[id] = v; },
        get value() { return rec[id] === undefined ? "" : rec[id]; },
      }) },
      switchTab: (n) => { calls.switchTab.push(n); },
      bkShow: (k) => { calls.bkShow.push(k); },
      BOOK: {},
      bkStartDate: () => "2026-11-30",
      PLAN: { startDate: "" },
    };
    sand.globalThis = sand;
    const ctx = vm.createContext(sand);
    try { vm.runInContext(igSrc + "\nthis.intercityGotoBook = intercityGotoBook;", ctx); }
    catch (e) { fail("城际卡门: intercityGotoBook 无法执行: " + e.message); }
    const ig = sand.intercityGotoBook;
    if (ig) {
      ig("上海", "成都", "flight", "4");
      if (calls.switchTab[calls.switchTab.length - 1] !== "book") fail("城际卡门: 应 switchTab('book')，实得 " + calls.switchTab);
      if (calls.bkShow[calls.bkShow.length - 1] !== "flight") fail("城际卡门: mode=flight 应 bkShow('flight')");
      if (rec.bkFlightFrom !== "上海" || rec.bkFlightTo !== "成都")
        fail("城际卡门: 机票 pane 城市预填不对: " + JSON.stringify([rec.bkFlightFrom, rec.bkFlightTo]));
      if (rec.bkFlightDate !== "2026-12-03")
        fail("城际卡门: day=4 应=开始日期+3=2026-12-03，实得 " + rec.bkFlightDate);
      ig("上海", "成都", "train", "7");
      if (calls.bkShow[calls.bkShow.length - 1] !== "train") fail("城际卡门: mode=train 应 bkShow('train')");
      if (rec.bkTrainFrom !== "上海" || rec.bkTrainTo !== "成都")
        fail("城际卡门: 火车 pane 城市预填不对: " + JSON.stringify([rec.bkTrainFrom, rec.bkTrainTo]));
      if (rec.bkTrainDate !== "2026-12-06")
        fail("城际卡门: day=7 应=2026-12-06，实得 " + rec.bkTrainDate);
      sand.bkStartDate = () => "";
      ig("上海", "成都", "flight", "2");
      if (rec.bkFlightDate !== "2026-12-03")
        fail("城际卡门: 无开始日期不得动日期框，实得 " + rec.bkFlightDate);
      if (!sand.BOOK.intercityPick || sand.BOOK.intercityPick.mode !== "flight")
        fail("城际卡门: BOOK.intercityPick 未记录");
    }
  }

  /* ④ en 词条 */
  let enI = null;
  try { enI = loadI18n("en"); } catch (e) { fail("城际卡门: i18n.js 加载失败: " + e.message); }
  if (enI && enI.t("card.intercity.hint") === "card.intercity.hint")
    fail("城际卡门: en 词典缺 card.intercity.hint");

  /* ⑤ R57 后续（2026-11-29 用户令「城际腿跟其它景点一样可挪日期/顺序」）：transfer 行可拖。
   * 行模板挂 transfer-row class + data-id，行首 drag-handle（会话内，仿 VisitItem 卡；
   * filter:"button, a" 保证链接/按钮上不起拖）。抽 initPlanDrag 真身跑：draggable 选择器
   * 同时命中两类块且不命中附属行；拖 transfer 行 after 按含 transfer 的全量块序算
   * （同日重排载荷对、同位回落不误发、跨天带 day）；拖普通卡仍走 visit-block 块序
   * （腿行/附属行不参与，既有口径不回归）。 */
  if (!src.includes("const legHandle = inSess")
    || !src.includes('row transfer-row" data-id="')
    || !src.includes("legHandle + '<span class=\"t\">'")
    || !src.includes("'<span class=\"drag-handle\" title=\"' + I18N.tf(\"card.drag.title\", \"拖 ⠿ 排序 / 跨天\") + '\">⠿</span>'"))
    fail("城际卡门: transfer 行缺 transfer-row/data-id 或行首 drag-handle（仿 VisitItem 卡）");
  const ipdHead = "function initPlanDrag(box, plan) {";
  const pIpd = src.indexOf(ipdHead);
  if (pIpd < 0) fail("城际卡门: 找不到 initPlanDrag（改名？同步更新本门）");
  else {
    let depthI = 0, jI = pIpd + ipdHead.length - 1;
    for (; jI < src.length; jI++) {
      if (src[jI] === "{") depthI++;
      else if (src[jI] === "}") { depthI--; if (depthI === 0) break; }
    }
    const ipdSrc = src.slice(pIpd, jI + 1);
    const cfgs = [];
    const mkNode = (cls, id, synth) => {
      const n = { _cls: new Set(String(cls || "").split(/\s+/).filter(Boolean)) };
      n.classList = { contains: (c) => n._cls.has(c) };
      n.getAttribute = (k) => (k === "data-id" ? id : (k === "data-synth" ? (synth || null) : null));
      return n;
    };
    const mkCont = (day, kids) => ({
      getAttribute: (k) => (k === "data-day" ? String(day) : null),
      children: kids,
      querySelectorAll: (sel) => (String(sel).indexOf(".visit-block") >= 0
        ? kids.filter(k => k.classList.contains("visit-block")) : []),
    });
    let calls = [];
    const dragRun = (planObj, day, kids, evtItem) => {
      calls = [];
      const cont = mkCont(day, kids);
      const sinkSortable = function (el2, cfg) { return cfgs.push(cfg); }; // function 非 arrow：真身走 new Sortable(...) 需要 constructable
      const sand = {
        Sortable: sinkSortable, // 真身是裸全局 new Sortable(...)（浏览器 script-global）
        window: { Sortable: sinkSortable },
        planSession: { session_id: "gate-sid" },
        planAltDrop: () => {},
        api: (path2, body, method) => { calls.push({ path: path2, body: body, method: method }); return Promise.resolve({ plan: { days: [] } }); },
        planCard: () => ({}),
        failToast: () => {},
      };
      sand.globalThis = sand;
      vm.createContext(sand);
      try { vm.runInContext(ipdSrc + "\nthis.initPlanDrag = initPlanDrag;", sand); }
      catch (e) { fail("城际卡门: initPlanDrag 无法执行: " + e.message); return cfgs[cfgs.length - 1]; }
      try { sand.initPlanDrag({ querySelectorAll: (sel) => (String(sel).indexOf(".day-items") >= 0 ? [cont] : []), replaceWith: () => {} }, planObj); } // replaceWith：move 成败两条 Promise 链都要能整卡重绘
      catch (e) { fail("城际卡门: initPlanDrag 执行异常: " + e.message); }
      const cfgOut = cfgs[cfgs.length - 1];
      if (cfgOut && evtItem) cfgOut.onEnd({ item: evtItem, to: cont }); // 喂拖拽落点事件（kids=落点后块序）
      return cfgOut;
    };
    const planT = { days: [{ day: 2, items: [
      { item_id: "v1", name: "a" },
      { item_id: "t9", from_city: "上海", to_city: "北京" },
      { item_id: "v2", name: "b" },
    ] }] };
    const nV1 = mkNode("visit-block", "v1"), nT9 = mkNode("transfer-row", "t9");
    const nMut = mkNode("muted", null), nV2 = mkNode("visit-block", "v2");
    const cfgT = dragRun(planT, 2, [nV1, nMut, nV2, nT9], nT9);
    if (!cfgT) fail("城际卡门: initPlanDrag 未构造 Sortable（真身跑不起来）");
    else {
      const selHit = (sel, classes) => String(sel || "").split(",").map(s => s.trim()).filter(Boolean)
        .some(s => /^\.[A-Za-z][A-Za-z0-9_-]*$/.test(s) && classes.indexOf(s.slice(1)) >= 0);
      if (cfgT.handle !== ".drag-handle" || cfgT.filter !== "button, a")
        fail("城际卡门: Sortable 把手/filter 配置变了: " + cfgT.handle + " / " + cfgT.filter);
      if (!selHit(cfgT.draggable, ["visit-block", "x"]))
        fail("城际卡门: draggable 选择器未命中 .visit-block: " + cfgT.draggable);
      if (!selHit(cfgT.draggable, ["row", "transfer-row"]))
        fail("城际卡门: draggable 选择器未命中 .transfer-row: " + cfgT.draggable);
      if (selHit(cfgT.draggable, ["muted"]))
        fail("城际卡门: draggable 选择器不得命中腿行附属行（.muted）: " + cfgT.draggable);
      /* 拖 transfer 行同日重排（kids=落点后的块序）：t9 拖到 v2 之后 → after=v2，发 move */
      if (calls.length !== 1 || calls[0].path !== "/api/v1/plan/gate-sid/items/t9/move"
        || calls[0].body.day !== 2 || calls[0].body.after_item_id !== "v2")
        fail("城际卡门: transfer 同日重排应发 1 次 move(day=2, after=v2)，实得 " + JSON.stringify(calls));
      /* 同位回落（把手按下没挪）不误发 */
      dragRun(planT, 2, [nV1, nT9, nMut, nV2], nT9);
      if (calls.length !== 0) fail("城际卡门: transfer 同位回落不应发 move，实得 " + JSON.stringify(calls));
      /* 拖普通卡仍走 visit-block 块序（腿行/附属行不参与）：v2 拖到日首 → after=null 发出 */
      dragRun(planT, 2, [nV2, nV1, nT9, nMut], nV2);
      if (calls.length !== 1 || calls[0].body.after_item_id !== null)
        fail("城际卡门: 普通卡拖到日首应发 1 次 move(after=null)，实得 " + JSON.stringify(calls));
      /* 普通卡同位不误发 */
      dragRun(planT, 2, [nV1, nT9, nMut, nV2], nV2);
      if (calls.length !== 0) fail("城际卡门: 普通卡同位回落不应发 move，实得 " + JSON.stringify(calls));
      /* 跨天拖 transfer：day=3 + 目标天块序锚 */
      dragRun(planT, 3, [mkNode("visit-block", "v5"), nT9], nT9);
      if (calls.length !== 1 || calls[0].body.day !== 3 || calls[0].body.after_item_id !== "v5")
        fail("城际卡门: transfer 跨天应发 move(day=3, after=v5)，实得 " + JSON.stringify(calls));
      /* 落点前一格是响应副本渲染件（data-synth=1 桥卡/打车卡/回城卡）：锚必须
         回落到真条目 v5——2026-12-03 用户实报「城际腿挪不到前一天」根因就是
         拿渲染件 id 当 after_item_id，后端认不出 → 422 打断整手拖拽 */
      dragRun(planT, 3, [mkNode("visit-block", "v5"), mkNode("visit-block", "leg-bridge-v5-t9", "1"), nT9], nT9);
      if (calls.length !== 1 || calls[0].body.after_item_id !== "v5")
        fail("城际卡门: 渲染件不得当锚，应回落 v5，实得 " + JSON.stringify(calls));
    }
  }
  if (failed === before) ok("城际卡门 isIntercity 判据、委托先于 site-link、bridgeFollows 让位、gotoBook 预填/日期、en 词条、transfer 行可拖+onEnd 全量块序");
}

/* ---------- I. 隐藏字段门（2026-12-07「填完点规划没反应」事故）----------
 * planTransport 从 <select> 改成 hidden <input> 后，回显仍在读 .options/.selectedIndex，
 * 抛 TypeError 中断 planStartCore，按钮看起来「点了没反应」。语法门查不出运行时错误，
 * 这里机器把关：hidden input 的 id 不得再被当 select 读 options/selectedIndex。 */
function gateHiddenInputSelect() {
  const p = path.join(STATIC_DIR, "index.html");
  if (!fs.existsSync(p)) return;
  const src = fs.readFileSync(p, "utf8");
  const ids = new Set();
  for (const m of src.matchAll(/<input\b[^>]*\btype=["']hidden["'][^>]*\bid=["']([^"']+)["']/gi)) ids.add(m[1]);
  for (const m of src.matchAll(/<input\b[^>]*\bid=["']([^"']+)["'][^>]*\btype=["']hidden["']/gi)) ids.add(m[1]);
  let checked = 0;
  for (const id of ids) {
    const escaped = id.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const assignRe = new RegExp("(?:var|let|const)\\s+([A-Za-z_$][\\w$]*)\\s*=\\s*document\\.getElementById\\(\\s*['\"]" + escaped + "['\"]\\s*\\)", "g");
    const vars = new Set();
    for (const m of src.matchAll(assignRe)) vars.add(m[1]);
    for (const v of vars) {
      checked++;
      if (new RegExp("\\b" + v.replace(/\$/g, "\\$") + "\\.(?:options|selectedIndex)\\b").test(src))
        fail("隐藏字段门: #" + id + " 是 hidden input，变量 " + v + " 仍在读 .options/.selectedIndex（会把开始规划打断）");
    }
    if (new RegExp("document\\.getElementById\\(\\s*['\"]" + escaped + "['\"]\\s*\\)\\.(?:options|selectedIndex)\\b").test(src))
      fail("隐藏字段门: #" + id + " 是 hidden input，仍被链式读 .options/.selectedIndex");
  }
  if (!failed) ok("隐藏字段门: " + ids.size + " 个 hidden input 均未再当 select 读（" + checked + " 个引用变量）");
}

/* ---------- J. 开始规划门（2026-12-07 实报「填完点规划没反应」）----------
 * 真身跑 planStartCore 到第一次 await（/plan/start 发出点）：planTransport 若是
 * hidden input 而没有 .options，旧回显会在发请求前抛 TypeError —— 按钮静默失效。
 * 语法门查不出这类运行时错误，这里在 stub 里执行真函数，要求请求确实发出。 */
function gateStartPlanRuntime() {
  const p = path.join(STATIC_DIR, "index.html");
  if (!fs.existsSync(p)) return;
  const src = fs.readFileSync(p, "utf8");
  const start = src.indexOf("async function planStartCore(");
  const tail = start < 0 ? "" : src.slice(start);
  const endMatch = /\r?\n\}\r?\n/.exec(tail); // 文件 CRLF/LF 混用，两种都认
  if (start < 0 || !endMatch) { fail("开始规划门: 找不到 planStartCore 函数体（提取规则失效？）"); return; }
  const fnSrc = tail.slice(0, endMatch.index + endMatch[0].indexOf("}") + 1);
  const calls = [];
  const holder = { textContent: "", parentElement: { scrollIntoView() {} } };
  const el = id => ({ value: id === "planTransport" ? "auto" : "", textContent: "", scrollTop: 0 });
  const sandbox = {
    console,
    document: { getElementById: el },
    I18N: { tf: (key, fallback) => fallback === undefined ? key : fallback, locale: () => "zh-CN", city: c => c },
    PLAN: { formPrefilled: false, formPristine: null, startDate: "" },
    addMsg: () => holder,
    planFormDirty: () => false,
    planRouteForm: () => ({ cities: [], cityDays: {}, total: 0, startDays: 0 }),
    planResolveStartDate: () => "",
    planTransportMode: () => el("planTransport").value,
    planLegNumbers: () => ["G1"],
    api: async (path, body) => { calls.push({ path, body }); return { state: "ok", session_id: "s", plan: {} }; },
    planFormSyncFromPlan() {}, planSetSession() {}, planRenderSafe() {},
    detailText: e => String(e), failToast() {},
  };
  sandbox.globalThis = sandbox;
  try {
    const vm = require("vm");
    const ctx = vm.createContext(sandbox);
    vm.runInContext(fnSrc + "\nthis.__start = planStartCore;", ctx);
    // async 函数在第一个 await 前是同步执行的；请求发出即说明回显/表单读取没抛错。
    const pending = sandbox.__start("");
    if (pending && typeof pending.catch === "function") pending.catch(() => {});
  } catch (e) {
    fail("开始规划门: planStartCore 执行异常: " + e.message);
    return;
  }
  if (calls.length !== 1 || calls[0].path !== "/api/v1/plan/start")
    fail("开始规划门: 发请求前被打断（点了「开始规划」没反应的典型症状），实际调用 " + JSON.stringify(calls.map(c => c.path)));
  else if (!Array.isArray(calls[0].body.leg_numbers))
    fail("开始规划门: /plan/start 请求体缺 leg_numbers");
  else ok("开始规划门: 真身 planStartCore 在 hidden 交通字段下仍能发出 /plan/start（含 leg_numbers）");
}

/* ---------- 入口：直接运行才执行；被 require 时只导出分词器供 harness 复用 ---------- */
function main() {
  gateA();
  gateB();
  gateC();
  gateD();
  gateE();
  gateF();
  gateG();
  gateH();
  gateHiddenInputSelect();
  gateStartPlanRuntime();
  if (failed) { console.error("\n" + failed + " 项未过——见上方 FAIL"); process.exit(1); }
  console.log("\nH5 静态守门全部通过");
}
if (require.main === module) main();
module.exports = { tokenizeJs, stripZhDataArrays, findZhViolations, CJK_RE, ZH_ALLOW };
