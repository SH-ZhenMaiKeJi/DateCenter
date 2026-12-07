@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
rem ---------- 解释器：优先用项目虚拟环境 ----------
rem  依赖（fastapi / uvicorn …）装在 .venv 里，系统 python 没有这些包，
rem  直接用 python 会报 ModuleNotFoundError: No module named 'uvicorn'
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

rem ============================================================
rem  DataCentor 停止脚本
rem  依据 datacentor.pid 精确停止，不会误杀其他 Python 进程
rem ============================================================

echo [停止] DataCentor
%PY% run.py --stop
set "RC=%ERRORLEVEL%"

if "%RC%"=="0" (
  echo [完成]
) else (
  echo [警告] 停止过程出现问题，请检查上方输出
)

pause
endlocal
exit /b %RC%
