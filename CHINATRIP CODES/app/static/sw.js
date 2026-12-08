/* ChinaTrip H5 service worker。
   策略对齐 surmai (github.com/rohitkumbhar/surmai) 的 workbox 配置：
   app-shell 缓存优先+后台刷新，autoUpdate（skipWaiting+claim）；
   API NetworkFirst + 3s 超时回落缓存，离线可看最近一次成功的数据。 */
// v124 2026-11-23: 表单「开始日期」随请求发送——planStartCore 之前只认行前卡，表单日期被丢掉，后端拿不到 start_date 明明信息给足仍弹行前卡（用户实报）；同批后端日期读取并入 preferences 分栏文本。旧缓存壳仍会丢日期，必须 bump 拉新。
// v123 2026-11-22: 起始城市游玩天数启用（2026-11-22 拍板「起始城市也要能够选游玩日期数」）——天数框去掉 disabled（0=出发日只排交通；≥1=出发城先玩 k 天再转场，k 计入合计随 origin_days 出参回显）；同批：确认卡选保留侧（用表单/保留行前卡班次）不再二次弹卡。旧缓存壳天数框恒为 0，必须 bump 拉新。
// v84 2026-11-13: 重新规划不再回到上次行程——自由输入框里的一整句新行程（换城市/换天数）优先于表单回填值；后端换局时返回新 session_id，前端跟随并同步表单，旧行程不被改动。
// v87 2026-11-14: 文字/视频简报与图片读点先确认再落心愿单——起步页长描述读出的地点不再自动钉必去，改走「必去/可选」确认轮；聊天框相机按钮上传图片（笔记截图/行程照片）读地点，同一轮待确认（默认全选，点掉不要的）。
// v118 2026-11-16: 末站回城段——当天最后一站是远郊班次点时（Day1 只有慕田峪），没有下一站可配对也出「回城」块（步行回乘车点→返程班→到市区落点），腿行前缀「回城」。
// v117 2026-11-16: 回城段挂回景区卡（用户实报「NO BACK ARRANGEMENT FROM MUTIANYU」）——景区散场后紧跟同址占位餐卡时，回城链按餐卡散场起算、明细挂景区卡（占位卡不重复显示），导航/打车链接跳过同址占位卡。
// v114 2026-11-16: 回城腿也显示接驳三段（用户拍板「回城也是一样的接驳三段」）——远郊班次点散场后：步行回乘车点 → 返程班次（约 {t} 到 市区落点）→ 市区落点打车到下一站；排期隔隙同口径吃返向链，不再出现几十公里的打车直线。
// v88 2026-11-14: 行前信息确认卡——每次开新规划先核对出发日期、行程日期是否覆盖到达日/离开日，覆盖就要去返程航班/车次或当地到达·离开时刻（可跳过，跳过=按常规时刻排）；打字开局只读文字，表单默认值（上海→上海 1 天）不再被当成用户意图。
// v89 2026-11-14: 行前卡二拍——删日期快捷 chip；去程/返程改「到达/离开」，每行=班次号+日期+当地时刻；不填班次与时刻的那天按全天游玩规划（引擎撤腿重排），填了但当天无城际腿（单城行程）也补合成腿吸收。
// v91 2026-11-14: 行前卡三拍——到达/离开改「开始/结束」；删顶部独立出发日期（开始行日期=出发日期）；开始/结束各=班次号（可选）+日期+时刻（默认 8:30 / 21:30）；保持默认时刻=没填，那侧按全天游玩规划；「跳过」按钮移除（保持默认提交即同义）。
// v92 2026-11-14: 时刻语义写明——开始行时刻=当天到达时刻、结束行时刻=离开（起飞/发车）时刻（用户口径「改过的时刻默认为运输腿的到达时间或者离开时间」）；班次号查不到而时刻给过 → 回退按用户时刻落位。
// v93 2026-11-14: 行前卡开始/结束两行字段顺序改为 日期 → 时间 → 航班/火车号（可选）。
// v95 2026-11-14: 备选 chip 可拖——按住 chip 前 ⠿ 把手拖到任意两天之间即在该处插入新卡（主点保留；点 chip 仍是原位换点）；后端 POST /items/{id}/insert-alt 按落点插位、当天排不下按档号/距离让位，撤下谁写进回复与假设标注。
// v94 2026-11-14: 文字 vs 表单路线冲突确认——两者不一致时把两边路线/天数摆出来让用户选（用文字/用表单），不再静默以文字为准。
// v96 2026-11-14: 行前卡开始/结束行改固定两栏——日期+时间永远在左，航班/火车号列固定贴右（窄屏换行也右对齐）。
// v97 2026-11-14: 确认卡 v2——文字/表单/行前卡不一致的每一处都逐条摆出（路线、天数、班次号、行前卡 vs 表单天数），用户逐条选边后一次提交；后端 days_override/班次覆写落地。
// v98 2026-11-15: 站点简介气泡加「🚌 怎么去」——/api/pois/detail 出参并出 access_note/_en（w12_0037 摘要列，城心口径公共交通最优方案，含景区直达车首末班与下车接驳），远郊件不再只有地址。
// v99 2026-11-15: 行前卡开始/结束日期都必填——缺任一或结束早于开始都报错拦下。
// v100 2026-11-15: 文字只读文字二拍——重新规划/自动载入的表单预填不算用户输入，文字开局只有亲手改过的表单参数才随请求带去（否则城市/天数全从文字解析，不注入出发城）。
// v101 2026-11-15: 重新规划不再预填上次参数（用户拍板「BEIJING IS AUTO FILLED WHICH SHOULD NOT HAPPEN」，覆写 2026-10-28「带上次输入」）——表单回初始默认值。
// v102 2026-11-15: 起始城市默认「未选」——不再默认上海；空城被 planRouteForm 滤掉，cities 交给文字解析或后端追问。
// v103 2026-11-15: 重新规划/重置后起始城一律显式回「未选」（不依赖快照旧值）。
// v104 2026-11-15: 结束城市默认「未选」（不再默认上海）；结束城留空不计 endDays，合计显示「（未选结束城市）」。
// v105 2026-11-15: 行前卡只对文字输入弹出——选表单字段点 🚀 不弹卡，直接按表单参数生成（intake 标志仅文字开局携带）。
// v106 2026-11-15: 行前卡只在「文字输入且信息不足」时弹出——文字里读得出出发日期（11月20日/明天/下周X…，北京口径）直接生成；读不出才弹卡收集。
// v108 2026-11-16: 腿的时间/成本按后端（含景区专线接驳链）展示——接驳链路显示「接驳约 X 分钟（含候车/专线）· 约 ¥Y」，普通段显示城市出租车价目估算；旧会话回落原公式。
// v112 2026-11-16: 酒店夜卡住宿时长——「住 N 晚（入住 MM-DD → 退房 MM-DD）」替换 60 分钟占位（连续夜卡聚段：未验证按同城、已验证按同名；日期与天头 planDateIso 同源；card.hotel.stay/stayRange en）。
// v113 2026-11-16: 接驳三行显式 background:transparent/border:0——行程卡底是灰的（.card=--bg），灰卡里不能糊一块白。
// v114 2026-11-16: 酒店晨卡去掉 30 分钟占位时长——只留出发时间（夜卡住 N 晚不变）。
// v115 2026-11-16: 接驳多方式并排块——同站有接驳车/火车等多种方式时分 BLOCK 并排展示，默认★推荐=换乘少+时间短（后端 options 已排序）；乘车点按方式各显清晰站名（八达岭 877/前门专线两块，不再三站挤一行）。
// v116 2026-11-16: 早高峰+班次硬铆钉——晨卡出发打车段 +15′ 早高峰（腿面「含早高峰 15′」，多方式块/单腿都标）；到上车点后按官方时刻表取「可达且到景区最早」的一班当硬铆钉，回算离店时刻（候车归零，卡显示回算后的出发时刻，不再在乘车点干等）。
// v118 2026-11-16: 接驳班次点选+晨卡点时刻——去程/返程班次全列成 chips（当前班高亮，点其它班→POST /plan/{sid}/departure 按该班回算离店/离场并重排当天，选择落卡不被默认覆盖）；晨卡出站只留出发时间（end=start、时长 0）；默认班次=推荐块「08:30 起第一班」（慕田峪 08:30 → 离店 07:59）。
// v109 2026-11-16: 远郊接驳腿显示拆分——酒店→专线上车点（距离+车程）→候车→专线车程→落客步行，并给班次/返程时刻、票价、购票与官网链接；接驳分钟按「到站后最快到景区」挑班次（MOST TIME SAVING METHOD）。
// v110 2026-11-16: 接驳腿改成结构化卡片（固定三行：打车段/专线段/购票与官网，图标+段名+量化值），不再把三段挤成一行灰字；线名/运营方/班次/返程/票价原文进 title。
// v111 2026-11-16: 接驳三行不再自带底色/左边框/强调色，与卡内其它行同色同字号（只保留图标+段名两列对齐）。
// v107 2026-11-15: 行前卡信息不足=缺出发日期或天数/结束日（卡预填文字日期）；卡提交后由日期跨度推导天数，不再追问玩几天。
// v132 2026-11-23: 时间编辑失败码转人话（用户实报「there is error msg」）——行程已更新请刷新/当天无班次表/结构锁定三类给明确文案；餐卡双家族 id（meal-lunch-N ↔ food-lunch-ph-dN）后端按别名解析不再 404（后端随下次重启生效）；编辑态改双控件=直输框（9:30/0930，Enter 提交）+右侧时钟选择器加回（选完即存，用户令保留）。必须 bump 拉新缓存壳。
// v131 2026-11-23: 时间编辑铺到全部卡型（用户令「酒店、打车、晚餐等所有卡的时间也要能改」）——酒店晨/夜卡与打车卡出时间编辑钮：打车卡/班次日晨卡按意图时刻落班次链（链起点最近一班整链重锚），酒店夜卡/城内日晨卡普通改时；餐卡本就可改。必须 bump 拉新缓存壳。
// v130 2026-11-23: 卡片时间编辑改直输文本框（用户实报两条：「改完时间按 Enter 不生效」「只能点时钟选不能直接敲」）——点时间戳原地输入 9:30 / 09:30 / 930 / 2130，Enter 提交、Esc 取消、失焦还原，非法值留编辑态提示；桥卡「乘车去下一站」与观光卡同一控件。必须 bump 拉新缓存壳。
// v129 2026-11-23: 乘车/步行腿卡（「前往下一站」桥卡）的时刻也能编辑了（用户令「乘车去下一站的时间应该也可以编辑」）——点桥卡时间戳原地改出发时刻（POST /departure direction=out；桥卡出发=上一站结束：普通站时长伸缩、午餐/酒店等骨架卡平移，后续卡只顺延真被压住的）；整卡导航点击与时间编辑互不抢（卡内按钮/输入优先）。必须 bump 拉新缓存壳。
// v128 2026-11-23: 乘车/步行腿卡（「前往下一站」）整卡可点——乘车卡直唤高德打车（起点=当前位置，终点=下一景点），步行/自由安排卡直唤高德步行导航（callnative=1 打开即拉起 App）；交通腿卡不再显示点赞/点评行（用户令「乘车或者步行腿不需要点赞、打卡、好评功能等」）。必须 bump 拉新缓存壳。
// v136 2026-11-23: 行前卡值写回开规划快照（用户实报「行前卡填完日期 → 文字/窗口差异确认 → 选完边规划不继续、行前卡又弹」）——确认卡重发只读 planLastStart，快照仍停在开局 {skipped:true}，用户在卡上填的起止日期/班次全丢 → 后端按「出发日期必填」再弹一张空卡；现在卡值（用户提交 / confirm_route 服务端回显）一律并入快照，选完边直接生成。必须 bump 拉新缓存壳。
// v135 2026-11-23: API GET 不再被 3 秒超时掐死（networkFirst 只在缓存有兜底时提前让路，无缓存就继续等网络）——慢实例上 >3s 的行程/规划大 GET 此前直接 Failed to fetch 且无恢复路径。必须 bump 拉新缓存壳。
// v133 2026-11-23: 时间编辑失败码转人话+时钟选择器加回（用户实报「there is error msg」「时钟选、点击保存要保留」）——已知失败码转明确文案（行程已更新请刷新/当天无班次表/结构锁定）；编辑态双控件=直输框（9:30/0930，Enter 提交）+右侧时钟选择器（选完即存）；餐卡双家族 id（meal-lunch-N ↔ food-lunch-ph-dN）后端按别名解析不再 404（后端随下次重启生效）。必须 bump 拉新缓存壳。
// v132 2026-11-23: 确认卡必须逐行选完才能点 ✅（用户实报「选了一行点 ✅ 又弹卡」）——带文字开局差异卡有多行（days/numbers/card_days），只答部分行点 ✅ → 未答行不在 resolved_diffs → 后端重新检出再弹卡；✅ 未选完置灰+剩余行数提示，选完即亮。必须 bump 拉新缓存壳。
// v137 2026-11-25: 首版生成提示时长文案纠正——实测 CP-SAT 端到端约 6–8s（最坏约 12s），
// 原「约 30–60 秒/30–60 s」严重高估，改「约 5–15 秒/5–15 s」（index.html 两处 tf 回退原文 +
// i18n.js en 词典 plan.gen.running）。必须 bump 拉新缓存壳。
// v142 2026-11-25: 确认卡悬停简介支持中英文与别名正名——chip/句子里的地点名带
// site_kinds 调 /api/pois/detail（kind=sight 排除酒店餐馆），后端按 name_aliases
// 命中「故宫→故宫博物院」「鸟巢→鸟巢(国家体育场)」；英文读 intro_en，标题回正名。
// 必须 bump 拉新缓存壳。
// v141 2026-11-25: 确认卡回复文字里的地点名也接入悬停简介（此前只有 chip 可悬停，
// 用户悬停句子里的地名无反应）；必须 bump 拉新缓存壳。
// v139 2026-11-25: 确认卡悬停标题城市兜底——site_cities 未下发（旧会话/后端未重启）时
// 用 /api/pois/detail 返回的 city 回填，不再依赖服务重启；必须 bump 拉新缓存壳。
// v138 2026-11-25: 地点确认卡的 chip 接入正式行程卡同款悬停简介浮层（site_pop），
// 后端在 site_confirm 响应下发 site_cities 供详情查询；必须 bump 拉新缓存壳。
// v139 2026-11-25: 回城尾段腿一级化——回城卡带「落点→下一站」尾段打车腿与导航/打车链接，
// hint 补「打车约N分 → 下一站」；车次卡贯通出发/到达站（北京南 → 上海虹桥，不只城市级）。
// v144 2026-11-25: 交通腿统一成一种——站点页脚/桥卡/回程打车行三种呈现并成一行「出发时刻 距下一站 X km ·
// 车程约 N 分钟 · 约 ¥Y」，行右固定 TAXI + ALL TRANSPORTATION（去导航页看全部交通方式）；
// 酒店晨卡出到第一个景点的交通腿。必须 bump 拉新缓存壳。
// v145 2026-11-25: 交通腿统一行——同址占位桥卡（午饭就在刚逛完的景点里）显示「同址 · 就在附近」
// 且不出打车/导航按钮；打车文案去掉重复的间隔点。必须 bump 拉新缓存壳。
// v146 2026-11-25: 页脚去重跨过嵌套占位卡（卡内午饭夹在景点与同刻桥卡之间时，同一段不再出两行）。
// v147 2026-11-25: 同址桥卡改为一段步行腿（0.0 km · 约 1 分钟，无按钮）；餐卡让位链遇夜卡即停。
// v148 2026-11-25: 交通腿时间对齐站点时间列（隐藏把手占位）；TAXI / ALL TRANSPORTATION 紧跟文字并排。
// v149 2026-11-25: 无把手卡（合成/钉住）统一补占位，时间列全一致（只读视图不补）。
// v150 2026-11-25: 任意两站之间都有交通腿——同址的午饭/晚饭也出一行（0.0 km · 步行约 1 分钟，
// 出发时刻取卡内嵌件起点，如颐和园 12:00 午饭）；远郊班次点的回城专线链优先于 0 km 步行。
// v151 2026-11-25: 赞/👎/点评图标并入预约信息行右端（同一行右侧，不再独占一行）；
// transfer 腿不出；无预约信息行的卡（餐饮/酒店）保持原独立行。必须 bump 拉新缓存壳。
// v152 2026-11-25: 必去确认卡迟到确认不再出死横幅——勾选地点自动转成消息走对话续排（没勾就静默收卡）；
// 开新确认卡前先失效旧卡（旧 ✅ 跨轮可点曾打出 409 死横幅）。必须 bump 拉新缓存壳。
// v153 2026-11-26: 餐卡「美团订」→「🍚 MORE」，点击直唤美团 App（Android intent:// 包名
// com.sankuai.meituan / iOS imeituan://；未装 App/桌面回落美团美食频道网页）；跟踪器与出行人挂单不变。
// v154 2026-11-25: TAXI / ALL TRANSPORTATION 按钮下线——站点名点击直达高德路线页
// （起点=当前位置，终点=所点站点；无坐标卡仍入简介气泡）；交通腿行只留时刻与文字，
// 远郊交通腿信息（专线/购票/尾段打车行）原样保留。必须 bump 拉新缓存壳。
// v155 2026-11-25: 酒店卡预订按钮改 Trip / Booking / Agoda 三枚外链（按当天宿城直跳三家官网
// 搜酒店，替代「🏨 订酒店」渠道卡）；酒店卡不再出「📌 钉住」；酒店卡底加一行
// 「PLEASE FORWARD CONFIRMATION EMAIL TO <USER ID>@CHINA FOR PLAN UPDATE.」。
// v156 2026-11-25: 酒店卡右侧下架 ✏️ 换酒店与 🗑 删除按钮——只留 Trip / Booking / Agoda 三枚外链
// （R44 去钉住的续刀；set-hotel 的卡上入口随之撤除）。必须 bump 拉新缓存壳。
// v157 2026-11-25: 餐卡右侧下架 ✏️ 修改 / 📌 钉住 / 🗑 删除（系统餐位与命名餐厅一体，🍚 MORE 保留）
// ——接 v156 酒店卡同款收口。必须 bump 拉新缓存壳。
// v158 2026-11-25: 酒店→乘车点的 🚕 打车卡紧跟晨卡时，晨卡不再重复出一行同段车程
// （用户实报「transportation from hotel to mutianyu is duplicate」）。
// v159 2026-11-25: 酒店三外链按钮（Trip/Booking/Agoda）从规划页挪到「🎫 预订」页 🏨 酒店
// 分区（按上方住宿城市直开三家官网，切到酒店分区自动预填行程首城）；规划页酒店卡底
// 文字改「Please book in RESERVATION page, and transfer confirmation email to <USER ID>@CHINA for plan update.」。
// v160 2026-11-26: 赞/👎/点评图标从预约信息行改挂景点地址行右端（地址+旗时+开放时间
// 同一 flex 行右推；无地址/时刻行的卡回落独立图标行）。必须 bump 拉新缓存壳。
// v161 2026-11-26: 赞/👎/点评图标紧跟地址/时刻字符串右边（去掉 margin-left:auto，
// 不再推到行右缘）。必须 bump 拉新缓存壳。
// v162 2026-11-26: 无预约信息的卡不再出「🎫 预约信息无」占位行（card.resv.none 死键 zh/en/ja/ko 一并下架）。必须 bump 拉新缓存壳。
// v163 2026-11-26: 午餐后「步行 18 分钟到景山」双显修复——桥卡起点是出发时刻
//（13:21，前面是自由活动），不再要求等于上一卡收尾（13:00）；后面跟桥卡时页脚让位。
// v164 2026-11-26: 酒店卡/餐卡只有显示了具体地址（和名字）才出赞/踩/点评图标
// （无地址占位餐卡/未验证酒店不再出；其它卡不变）。必须 bump 拉新缓存壳。
// v165 2026-11-26: 酒店卡/餐卡的赞/踩/点评再收紧——地址之外还须绑定真实实体
//（poi_id，即显示具体名字）：只有地址但仍是「午餐/晚饭」占位名的不出。
// 必须 bump 拉新缓存壳。
// v166 2026-11-26: 纯打车回城腿不再渲染「🎟 购票 / 打车约 ¥X + 接驳约 ¥0」退化块——
// 购票行只在真有可购接驳段（专线名/运营方/班次/票价/接驳费任一非空）时出；打车费用仍在卡底腿行。
// 后端纯打车回城明细的接驳空槽改发 null（R49）。必须 bump 拉新缓存壳。
// v167 2026-11-26: 同址 0 公里/1 分钟的步行腿不再显示（页脚与桥卡同一判定）；
// 数据层照旧成对，只是不渲染这一行噪声。
// v168 2026-11-26: 预订页火车/机票分区加「＋ Trip」直达键（Trip.com 路线页/机票页预填
// 城市+日期，码表在 i18n.js）——改了 index.html + i18n.js，必须 bump 拉新缓存壳。
// v169 2026-11-26: 规划页酒店卡点酒店名/卡底指路行 → 预订页 🏨 分区，顶部钉住所选酒店
//（酒店名 + 城市/地址 + Trip/Booking/Agoda 三家按钮，按「酒店名 城市」搜）——R52，
// 改了 index.html + i18n.js，必须 bump 拉新缓存壳。
// v170 2026-11-26: 修复渲染中断「Cannot access 'trivialLeg' before initialization」——
// trivialLeg 的 const 定义被写在 brRow 首次引用之后，暂时性死区在渲染期抛
// ReferenceError（数据已返回但整页卡死）；定义前移到所有引用之前。必须 bump 拉新缓存壳。
// v171 2026-11-29: 规划页酒店卡撤除「进预订页下单（Trip / Booking / Agoda）；订完把确认
// 邮件转给我们，行程会自动更新。」卡底指路行（用户令），指路文案挪到预订页 🏨 分区常驻
// 提示（bk.hotel.note）；酒店名链接仍是入口。改了 index.html + i18n.js + 守门，必须 bump 拉新缓存壳。
// v172 2026-11-29: 车程/接驳腿行点击默认高德打车——复用桥卡 callTaxiTo（起点=当前位置、终点=下一站；amapuri 深链+桌面扫码桥），href 兜底驾车路线去掉 from=（起点=当前位置）并 callnative=1，终点名/悬停标题 EN 走 I18N（name_en 可用时出英文）。
// v173 2026-11-29: 餐卡🍚 MORE 未唤起 App 时的网页回落改开美团本地生活消费者页（meishi 搜店页，同 App 内路径、不带联盟参数）——不再开后端联盟归因/官方合作页（用户令），按钮与后端 authorization_url 解耦；toast mt.opened 文案同步。改了 index.html + i18n.js（缓存壳已由同文件并行轮 v174/v175 拉新）。
// v174 2026-11-29: 🎫 预约/🎭 票务行与回退图标行上移——渲染在地址/时刻 meta 行之后、页脚交通腿行/接驳块之前（用户令「信息应该放在 M50 下，而不是 TRANSPORTATION LEG 下」，R56）。必须 bump 拉新缓存壳。
// v175 2026-11-29: 交通腿统一成一种形式（R57，用户令「①距下一站X公里·车程约N分·约¥Y→点高德；②乘车前往下一站→点高德打车；两者统一成第一种；步行→步行路线、打车→打车、其它→公共交通」）——taxi-board 打车卡带统一腿字段（mode/distance/minutes（含叫车）/cost/taxi_to 终点=乘车点），卡名位改用 legRowParts 渲染「↓ 距乘车点 X km · 车程约 N 分（含叫车） · 约 ¥Y」；接驳/专线腿行与桥卡整卡点击改高德公交路线（mode=bus），桥卡分流按 next_leg_mode 不再嗅探卡名（🚌 接驳不再误进打车）；≤1.5km 近距乘车点沿用步行口径；桥卡分支补 preventDefault 免腿链接 href 双开。改了 index.html + i18n.js + legs.py，必须 bump 拉新缓存壳。
// v176 2026-11-29: 站点名点击 → 高德导航的起点=浏览器定位「当前位置」（R58，用户令「DEFAULT START POINT SHOULD BE CURRENT ADDRESS」）——点击手势内同步开窗（异步回调开窗会被拦截器拦），URI 先不带 from= 立即落高德路线页；定位回包（≤3.5s，60s 缓存复用）经 wgs2gcj（WGS-84→GCJ-02）纠偏拼 from=lon,lat,我的位置/My location 改址；定位不可用/被拒/超时=保留原窗（移动端高德 from 空=自动定位兜底）。改了 index.html + i18n.js + 守门，必须 bump 拉新缓存壳。
// v177 2026-11-29: 餐卡🍚 MORE 直唤美团 App 本地生活首页（裸 imeituan://，Android intent 包装保留 S.browser_fallback_url=美团网页版兜底；不再用 web 容器加载 meishi 网页）——无 App/桌面回落改开美团本地生活网页版 www.meituan.com（用户令「应该转到美团本地生活页面」）；按钮提示与订流注释同步，移除 kw/guess 死代码。改了 index.html + i18n.js，必须 bump 拉新缓存壳。
// v178 2026-11-29: 城际交通腿卡（R57，用户令「交通腿应该和hotel一样。点击到RESERVATION页面，放TRIP button TO LINK TO TRIP ENGLISH VERSION／放在下午晚上到达／跟其它景点一样可挪日期顺序」）——planCard 城际 transfer 卡渲染「✈️/🚄 A → B · 班次号」+「请在「🎫 预订」页预订车票/机票」提示行，卡名点击切预订页火车/机票分区并预填起讫城与日期（＋Trip 深链 Trip 英文版）；页脚腿行遇城际卡让位（类级 from_city&&to_city 判据）；城际行可拖拽换天/换序（Sortable transfer-row + onEnd 全量块序）。改了 index.html + i18n.js + ops/check_h5_static.js 守门，必须 bump 拉新缓存壳。
// v179 2026-11-29: 远郊日去程「酒店 → 乘车点」打车段只呈现一次（R62，用户令「交通腿统一成一种形式」收尾）——打车段已拆成独立打车卡（统一腿行「↓ 距乘车点 X km」）时：同日去程班车卡已自带班车链，酒店晨卡不再重复渲染整块接驳链；链内「打车 X km · 约 N 分钟 → 乘车点」行让位（多方式块退成「乘车点」行）；购票行只写「接驳约 ¥b」（新增词条 card.hop.costShuttle）。判据=当日是否存在指向同一站点的打车卡/去程卡，不嗅探文案；无去程卡的 legacy 盘面照旧。改了 index.html + i18n.js，必须 bump 拉新缓存壳。
// v180 2026-11-29: 餐卡🍚 MORE 唤美团 App 的 URI 对齐社区实证首页路由 imeituan://www.meituan.com/home（Android intent://www.meituan.com/home#Intent;… + iOS 同路径；R61mt 裸 imeituan:// 无文档背书，web_search 恢复后取证补齐）——S.browser_fallback_url/桌面回落 www.meituan.com 不变。改了 index.html，必须 bump 拉新缓存壳。
// v181 2026-11-29: 个人主页「出行 App 注册流水线」（R62，用户令「保存出行人后到美团/高德/Trip.com/Booking/Agoda/12306/飞猪注册登录、邮箱必收验证码、注册成功要显示在个人页面」）——出行人邮箱必填（前后端同校验）；出行人名片显示已注册 App 徽章；面板按后端目录（app_catalog.py）逐 App「去注册」（就绪校验→点击手势内同步开官方注册页→记 opened→邮箱进剪贴板）+「已注册/已登录可用/重置」状态回写；不代填第三方页、不碰验证码。改了 index.html + i18n.js，必须 bump 拉新缓存壳（v179、v180 被并行轮先用，顺延）。
// v182 2026-11-30: 规划前景点清单确认轮（用户令「应该在下面的 CONVERSATION 里互动得到 CONFIRMATION」）——首版行程出图前，对话区先出按城市分组的景点清单确认卡：蓝色＝已排入（点一下取消），每城「未纳入」备选可点选加入，主按钮「✅ 确认，按此规划」；确认后直接出行程，有改动按选择调整。开局请求带 confirm_sites 开关（旧调用方零变化）。新增词条 plan.sites.notIncluded／confirmPlan／echoPlan／echoDropped／echoAdded／applyingPlan。改了 index.html + i18n.js + 后端（api/plan.py、trip_orchestrator/rounds.py 与 session.py、agent/plan.py），必须 bump 拉新缓存壳（v180、v181 被并行轮先用，顺延）。
// v183 2026-12-03: 计划页重排解卡（用户令「城际交通腿挪不到前一天，要允许重排——景点插入、删除等也一样」）——①落点锚只认真可拖块：桥卡/打车卡/回城卡（leg-bridge-/taxi-board-/access-return-）只是响应副本渲染件，此前被当 after_item_id 上报，后端认不出即 422 打断整手拖拽；现 planCard 给这类卡打 data-synth=1，onEnd 与备选 chip 落点都跳过它往前找真锚。②后端 /move 与 /insert-alt 取消 after_not_found：认不出的锚降级（景点/插入=日首，城际腿=按时刻找位），腿行之间也可互为锚。③拖城际腿搬家不再静默删当天景点（同城前日挪不动就留原地清时刻+回复点名）。④拖到当天末尾＝那天玩完再走：腿按落点重排出发时刻、夜卡顺到落地后、次日城序随腿重算，桥卡不再横跨城际腿。改了 index.html + 后端（agent/plan.py、api/plan.py、assembly/bridges.py），必须 bump 拉新缓存壳。
// v184 2026-12-03: 景点清单确认卡四改 + 取值优先级（用户四条令 + 纠正令）——①清单卡读心愿单：本行程城市里没排上的心愿行以「❤️ 心愿单」行上卡、默认预选（此前只认已排+每城4个备选，心愿排不上就彻底看不见）。②候选补齐：备选池 4→12 条、候选池 12→40。③每城一枚补充输入框「＋ 加入本城」（顿号/逗号/分号/换行分隔，回车即加），随 mandatory 按城回传。④超选正面回应：卡上给「已选 n / 本城本次可排 m 个（天数×4）」，超出按优先级扣减、回复点名谁被挤掉。⑤优先级重排（纠正令）：手填/对话点名 > 心愿单 > 已排 > 未纳入——已排景点位子不够也让位（只撤卡不记排除，可点回）。同批：✏️ 换景点面板恢复「按城市列全部候选」（长名站点靠名字搜不出东西，功能看着消失的根因）。改了 index.html + i18n.js + 后端（api/plan.py、api/pois.py、rounds.py、session.py、agent/plan.py），必须 bump 拉新缓存壳。
// v185 2026-12-04: 输入法组字期间的回车不再触发规划（用户实测：打「上海 2 天，北京」时按回车确认「北京」候选，最后一座城天数还没输完就开局）——规划输入框与翻译输入框统一走 bindImeAwareEnter，拦 isComposing/keyCode 229/紧随 compositionend 的尾随回车；正常回车仍发送。改了 index.html，必须 bump 拉新缓存壳。
// v185 2026-12-04: 输入法组字期间的回车不再触发规划（用户实测：打「上海 2 天，北京」时按回车确认「北京」候选，最后一座城天数还没输完就开局）——规划输入框与翻译输入框统一走 bindImeAwareEnter，拦 isComposing/keyCode 229/紧随 compositionend 的尾随回车；正常回车仍发送。改了 index.html，必须 bump 拉新缓存壳。
// v186 2026-12-04: 酒店信息缺失的交通腿改「最多约 1 小时」上限口径（用户令「first transportation leg from hotel ... show as maximum 1 hour estimation due to missing hotel information, click into 高德 in the same way as others」「last transportation leg back to hotel is the same」）——晨卡出发腿与末站回酒店腿在酒店卡没验证（无真坐标）时统一显示「最多约 1 小时（酒店信息缺失，按上限估算）」，点击照常进高德（起点=当前位置；终点=下一站，回酒店腿酒店未知=高德路线页自填终点，uri.amap.com 不带 to）；后端挂 next_leg_hotel_missing 标 + R58 实测链与快照回灌跳过上限腿；腿行渲染闸放行公里数未知的上限腿。改了 index.html + i18n.js + legs.py + models.py + agent/plan.py + api/plan.py，必须 bump 拉新缓存壳。
// v187 2026-12-04: 交通腿/站点点击高德改为同页打开，点浏览器「后退」可回到策划页（原为 window.open("_blank") 新标签页，后退无法返回策划页）。改了 index.html，必须 bump 拉新缓存壳。
// v190 2026-12-05: 回城腿重复（用户实报「repeated transportation leg」/「慕田峪回城腿重复了三遍」）——景区卡回城 hint 与独立 access-return-* 回城卡同屏不重复；有独立回城卡时只在回城卡一条（卡面+腿行）出回城。改了 index.html，必须 bump 拉新缓存壳。
// v191 2026-12-05: 天气数据过期显式提示（旧库抢占 5432 时 has_data=true 但 fetched_at 停在 10-29，前端按日期匹配不到静默留白）——wxSync 对 has_data && !fresh 的城市补一条「数据已过期」toast。改了 index.html，必须 bump 拉新缓存壳。
// v192 2026-12-05: 交通卡时长重复（用户实报「🚌 去程 · 前门大街北口 → 班车约98分（北京）98 分钟」）——planCard 的「（城市）+ N 分钟」后缀抽成 cardMeta，category=transfer（去程/回城卡）不再追加（卡名自带「班车约N分」、城市在卡名与地址行），普通景点/餐饮/酒店卡照旧。改了 index.html，必须 bump 拉新缓存壳。
// v193 2026-12-07: 规划表单重排（开始日期置顶）+ 三段城际班次号输入框（起始→中间1 / 中间1→中间2 / 中间2→结束）。后端按距离选默认时刻表查开始/DURATION/结束、查不到查另一张表；离开时刻>12:00 日期落离开城最后一天、<12:00 落到达城第一天。改了 index.html + i18n.js，必须 bump 拉新缓存壳。
// v194 2026-12-07: 班次查表预算化 + 用户班次优先——用户段间班次与自动回填共用墙钟预算，格式明确的班次号只查对应时刻表，GET/start/message 三处先落用户班次再跑自动回填；改了 index.html + i18n.js，必须 bump 拉新缓存壳。
const VERSION = 'v194';
const CACHE = 'chinatrip-h5-' + VERSION;
const SHELL = [
  './', './index.html', './i18n.js', './qrcode.min.js', './sortable.min.js', './manifest.webmanifest', './agent.html',
  './icons/icon-192.png', './icons/icon-512.png',
];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

function networkFirst(req) {
  // R28 (2026-11-23): the 3s timer only hands the response over to the
  // cached copy when one exists; with no cached fallback we must NOT
  // abort the in-flight request. The old shape (abort -> caches.match ->
  // undefined) turned every >3s API GET (big plan payloads on a loaded
  // instance) into a hard 'Failed to fetch' with no recovery.
  return new Promise((resolve) => {
    let settled = false;
    const timer = setTimeout(() => {
      caches.match(req).then((hit) => {
        if (hit && !settled) {
          settled = true;
          resolve(hit);
        }
      });
    }, 3000);
    fetch(req)
      .then((res) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (res && res.status === 200 && (res.type === 'basic' || res.type === 'cors')) {
          const copy = res.clone();
          caches.open(CACHE).then((c) => c.put(req, copy));
        }
        resolve(res);
      })
      .catch(() => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        caches.match(req)
          .then((hit) => resolve(hit || Response.error()))
          .catch(() => resolve(Response.error()));
      });
  });
}

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);

  // 2026-11-14（用户拍板「行程中心显示数据库信息，不吃缓存」）：心愿单
  // 看板永远直连网络——networkFirst 的 3s 超时回缓存会让删掉/去重后的
  // 旧看板闪回；本路径不写缓存、不回缓存。
  if (url.pathname.includes('/api/v1/trip-items')) {
    e.respondWith(fetch(req));
    return;
  }

  // API（含跨域 apiBase）：网络优先，断网/超时回落最近缓存
  if (url.pathname.includes('/api/')) {
    e.respondWith(networkFirst(req));
    return;
  }

  // 页面导航：网络优先（2026-11-23 修「改了 index.html 刷新还是旧页」）——
  // 旧策略是缓存优先+后台刷新：磁盘/服务端已经更新，用户按一次刷新仍拿旧
  // HTML，要按第二次才换新（实测：改文件后第 1 次 reload 旧、第 2 次才新）。
  // 后果是前端每次修完让用户刷新都白刷，窄窗布局塌缩（地址 0 宽）看着像
  // 「修了也没用」。导航改网络优先后一次刷新即最新；断网回落缓存。
  if (req.mode === 'navigate') {
    e.respondWith(
      fetch(req)
        .then((res) => {
          if (res && res.status === 200) {
            const copy = res.clone();
            caches.open(CACHE).then((c) => c.put(req, copy));
          }
          return res;
        })
        .catch(() => caches.match(req, { ignoreSearch: true }))
    );
    return;
  }

  // 同源静态资源（js/css/图标）：缓存优先，后台刷新（首屏快，版本靠 VERSION 拉新）
  if (url.origin === self.location.origin) {
    e.respondWith(
      caches.match(req).then((hit) => {
        const refresh = fetch(req)
          .then((res) => {
            if (res && res.status === 200) {
              const copy = res.clone();
              caches.open(CACHE).then((c) => c.put(req, copy));
            }
            return res;
          })
          .catch(() => hit);
        return hit || refresh;
      })
    );
  }
});
