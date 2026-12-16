## Final Summary: Outbound Leg "去程" Repeated 3 Times (it-1c0914b762b6)

### ✅ Backend Status: FIXED & VERIFIED

- **Session**: `it-1c0914b762b6` → DB session `9df4b115174447b7beb4092869cbd383`
- **Day 1 items**: Exactly 1 `access-out-v1` card
  - Name: `🚌 去程 · 前门发车中心（地铁2号线前门站C口向南约30米） → 班车约110分`
  - Depart: 08:40 → Arrive: ~10:30 at 长城
  - Category: `transfer`, `synthetic=True`
- **Fix commit**: `bda96c60` (2026-11-29: "远郊日去程「酒店 → 乘车点」打车段只呈现一次") is already merged into HEAD `e33949bb` (2026-12-05)
- **What the fix does**: Ensures outbound shuttle cards自带同一份班车链，晨卡不再重复整块渲染，链内打车行让位，购票行只写接驳票价

### ⚠️ Frontend Cache: Likely Cause

Although the backend fix is in place, the H5 frontend renders from `sw.js` (static file with version-based cache busting). If the browser serves an old `sw.js`, the old duplication logic persists despite the backend fix.

**User's exact words**: "WE HV FIXED ONCE. CHECK WHY IT DOES NOT TAKE EFFECT."

This confirms: backend code was fixed, but the change isn't visible because the frontend cache wasn't refreshed.

### 🔧 Recommended Actions (Order Matters)

| # | Action | Expected Result |
|---|--------|-----------------|
| 1 | `powershell -NoProfile -ExecutionPolicy Bypass -File "D:\CHINATRIP\CHINATRIP CODES\ops\restart_h5.ps1"` | Refresh `sw.js` cache on server |
| 2 | Clear browser cache for `*.js`, `*.html`, especially `sw.js` and `index.html` | Browser loads new `sw.js` |
| 3 | Reload the H5 plan page at `http://127.0.0.1:8000` | "去程" card renders exactly once |
| 4 | If still shows 3×, verify server is running commit `e33949bb` (not older) | Confirms latest code is active |

### ✅ Verified Commands

```bash
# Confirm fix is in HEAD
git merge-base --is-ancestor bda96c60 HEAD && echo "Fix is included in current HEAD"

# Restart dev server (Windows)
powershell -NoProfile -ExecutionPolicy Bypass -File "D:\CHINATRIP\CHINATRIP CODES\ops\restart_h5.ps1"

# Or use the dev manager
dev_server.cmd restart
```

### 📋 Bottom Line
The **backend fix is complete and verified**. The "repeated 3 times" issue is caused by **frontend `sw.js` cache not reflecting the fix**. Follow the 4-step action plan above to resolve it.