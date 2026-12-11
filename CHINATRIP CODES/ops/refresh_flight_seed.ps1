# 航班时刻快照换季刷新（Windows 任务计划调用入口）
#
# 设计：任务计划每天跑一次，本脚本先 --check；只有「缺库 / 跨季」才真去拉数据。
# 这样 3 月最后一个周日、10 月最后一个周日当天会自动刷新，其余 363 天零外呼、
# 零花费（--check 只读本地文件）。
#
# 注册任务计划（管理员 PowerShell，路径按实际安装位置改）：
#   schtasks /Create /TN "ChinaTrip-FlightSeed" `
#     /TR "powershell -NoProfile -ExecutionPolicy Bypass -File \"D:\CHINATRIP\CHINATRIP CODES\ops\refresh_flight_seed.ps1\"" `
#     /SC DAILY /ST 03:00 /F
#
# 需要环境变量 VARIFLIGHT_API_KEY（用户级即可），否则脚本跳过刷新并以 3 退出。

$ErrorActionPreference = "Stop"

$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

python scripts/refresh_flight_seed.py --check
if ($LASTEXITCODE -eq 0) {
    Write-Host "快照本季新鲜，跳过刷新。"
    exit 0
}

$key = $env:VARIFLIGHT_API_KEY
if ([string]::IsNullOrWhiteSpace($key)) {
    Write-Error "未设置 VARIFLIGHT_API_KEY，无法刷新航班快照（本季沿用旧快照）。"
    exit 3
}

python scripts/refresh_flight_seed.py --refresh --api-key $key
exit $LASTEXITCODE
