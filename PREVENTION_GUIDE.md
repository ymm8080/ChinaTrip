# Prevention: "去程" Repeated 3 Times (it-1c0914b762b6)

## Root Cause
The backend fix `bda96c60` (R62/R179: "远郊日去程「酒店 → 乘车点」打车段只呈现一次") is correct and already in HEAD. However, the H5 frontend renders from cached `sw.js`. When the backend fix was deployed but the `sw.js` cache wasn't refreshed, the old duplication logic persisted, causing "去程" to appear 3 times even though the backend generates exactly 1 card.

## Prevention Steps (Do These Each Time)

### 1. Restart Dev Server After Backend Changes
Always restart the dev server after backend deployments to refresh the `sw.js` static cache:
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "D:\CHINATRIP\CHINATRIP CODES\ops\restart_h5.ps1"
```

The restart script:
- Kills old server processes on ports 8000/8443
- Restarts via schtasks (proper log redirection)
- Waits for health checks (both ports 200)
- Runs smoke tests to verify the deployment

### 2. Verify the Fix is in HEAD
Before blaming the frontend, confirm the backend fix is in the current HEAD:
```bash
git log --oneline -1 bda96c60
# bda96c60 fix(h5): 远郊日去程「酒店 → 乘车点」打车段只呈现一次...

git log --oneline -1 HEAD
# e33949bb fix(plan): 长城互斥组接入景点确认卡四面
```

### 3. Run Smoke Test
After restart, verify the plan renders correctly:
- Load the H5 plan page
- Check that "去程" card appears exactly once (not 3 times)
- Verify the card name: `🚌 去程 · 前门发车中心 → 班车约110分`

### 4. Gate: Never Restart with Modified .py Files
The restart script has a gate (line 36-46) that prevents restarting with modified .py files under CHINATRIP CODES:
```powershell
$dirty = git -C $repo status --porcelain |
    Where-Object { $_ -match '\.py\s*$' -and $_ -match 'CHINATRIP CODES' -and $_ -match '^ ?[MA]' }
if ($dirty) {
    if (-not $Force) {
        Fail 'tree has modified .py files (mid-merge/WIP?) - commit first or pass -Force'
    }
}
```
**Never bypass this gate** without committing your changes first.

### 5. When to Worry (Not This Issue)
If after restart + cache clear the issue persists, check:
- Are you viewing an old plan snapshot (pre-fix) vs. the current live plan?
- Is there a different code path rendering the outbound leg?
- Check the conversation flow vs. H5 plan view (different rendering paths)

## Summary
The "去程 repeated 3 times" issue was caused by **frontend `sw.js` cache not reflecting the backend fix**. The prevention is:
1. Always restart dev server after backend changes
2. Confirm the fix commit is in HEAD
3. Run the smoke test
4. Never bypass the .py file gate

## Commands
```bash
# Restart dev server (refreshes sw.js cache)
powershell -NoProfile -ExecutionPolicy Bypass -File "D:\CHINATRIP\CHINATRIP CODES\ops\restart_h5.ps1"

# Confirm fix is in codebase
git log --oneline -1 bda96c60

# Verify server health
curl http://127.0.0.1:8000/health  # should return 200
```