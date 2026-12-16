@echo off
rem Train schedule cache refresh every 2 hours until 1560 city pairs complete
rem (chinatrip PR#9 train_cache). Stops automatically when all city pairs are filled.

rem -- Check if all city pairs are filled (target: 1560 distinct city→city pairs from 12306) --
set "TARGET_PAIRS=1560"
for /f %%N in ('python -c "import sqlite3; c=sqlite3.connect(r'D:\chinatrip\CHINATRIP CODES\data\train_cache.db'); cu=c.execute(\"select count(distinct from_city||'->'||to_city) from train_schedule_cache where source='12306'\").fetchone()[0]; print(cu)"').do (
    if %%N ge %TARGET_PAIRS% (
        echo All %TARGET_PAIRS% city pairs are already filled. Exiting.
        exit /b 0
    )
    echo City pairs filled: %%N / %TARGET_PAIRS%
)

rem -- Run the refresh job --
cd /d "D:\chinatrip\CHINATRIP CODES"
C:\Users\91454\AppData\Local\Programs\Python\Python312\python.exe -m app.jobs.refresh_trains >> D:\chinatrip\trains_refresh.log 2>&1