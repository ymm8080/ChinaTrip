@echo off
cd /d "D:\\chinatrip\\CHINATRIP CODES"
rem P3 flag flip 2026-11-18: CP-SAT engine live (M8 rollback = set legacy + restart)
set TRIP_SOLVER=cpsat
rem ---- log guard (2026-12-04): the 849MB log was held by the previous process, so the
rem redirect below failed twice with "another program is using this file" and exit 1 -
rem looked like "the script just won't start and says nothing". Rotate over MAXMB and
rem fail loudly if the log is still locked.
set LOG=D:\chinatrip\uvicorn_h5_1018e.log
set MAXMB=200
set LOGSZ=
for %%A in ("%LOG%") do set LOGSZ=%%~zA
if not defined LOGSZ goto logok
set /a LOGMB=%LOGSZ%/1048576
if %LOGMB% LSS %MAXMB% goto logok
if exist "%LOG%.1" del /q "%LOG%.1"
move /y "%LOG%" "%LOG%.1" >nul 2>&1
:logok
set LOGSZ=
for %%A in ("%LOG%") do set LOGSZ=%%~zA
>>"%LOG%" echo [%date% %time%] --- start run_h5_server --- 2>nul
set LOGSZ2=
for %%A in ("%LOG%") do set LOGSZ2=%%~zA
if "%LOGSZ%"=="%LOGSZ2%" goto loglocked
goto logready
:loglocked
echo [%date% %time%] ERROR cannot append to %LOG% - old server still running, stop it first.
exit /b 1
:logready
rem auto DB migrate before uvicorn (alembic upgrade head; never blocks boot) - deploy with zero memory, 2026-11-01
"D:\CHINATRIP\CHINATRIP CODES\.venv\Scripts\python.exe" "D:\CHINATRIP\CHINATRIP CODES\ops\auto_migrate.py" >> "%LOG%" 2>&1
"C:\Users\91454\AppData\Local\Programs\Python\Python312\python.exe" -m uvicorn app.main:app --host 0.0.0.0 --port 8000 >> "%LOG%" 2>&1
