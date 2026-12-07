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
rem  DataCentor 启动脚本
rem  端口默认 8009，可用环境变量 DC_PORT / DC_HOST 覆盖
rem ============================================================

rem ---------- 1. 加密密钥：首次运行自动生成 ----------
if not exist ".env" (
  echo [初始化] 生成 DC_SECRET_KEY 并写入 .env
  %PY% -c "import secrets;open('.env','w',encoding='utf-8').write('DC_SECRET_KEY='+secrets.token_urlsafe(32)+chr(10))"
  if errorlevel 1 (
    echo [错误] 生成密钥失败，请确认已安装 Python
    pause
    exit /b 1
  )
)
for /f "usebackq eol=# tokens=1,* delims==" %%a in (".env") do set "%%a=%%b"

if "%DC_SECRET_KEY%"=="" (
  echo [错误] .env 中缺少 DC_SECRET_KEY
  pause
  exit /b 1
)

rem ---------- 2. 已在运行则不重复启动 ----------
if exist "datacentor.pid" (
  %PY% run.py --status >nul 2>&1
  if not errorlevel 1 (
    echo [提示] DataCentor 已在运行
    %PY% run.py --status
    echo.
    echo 如需重启，请运行 restart.bat
    pause
    exit /b 0
  )
)

rem ---------- 3. 后台启动并等待就绪 ----------
if "%DC_PORT%"=="" set "DC_PORT=8009"
if "%DC_HOST%"=="" set "DC_HOST=0.0.0.0"

echo [启动] DataCentor  http://127.0.0.1:%DC_PORT%
%PY% run.py --daemon --host %DC_HOST% --port %DC_PORT%

if errorlevel 1 (
  echo.
  echo [失败] 服务未能启动，最近错误日志：
  if "%DC_LOG_DIR%"=="" set "DC_LOG_DIR=data\logs"
  if exist "%DC_LOG_DIR%\datacentor.out.log" powershell -NoProfile -Command "Get-Content '%DC_LOG_DIR%\datacentor.out.log' -Tail 20"
  echo.
  pause
  exit /b 1
)

echo.
%PY% run.py --status
echo   管理台   http://127.0.0.1:%DC_PORT%%DC_BASE_PATH%/admin
echo   接口文档 http://127.0.0.1:%DC_PORT%%DC_BASE_PATH%/docs
echo.
echo 提示：关闭本窗口不影响服务运行，停止请运行 stop.bat
pause
endlocal
