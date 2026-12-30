@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "UV_LINK_MODE=copy"
if not exist ".venv\Scripts\python.exe" (
  where uv >nul 2>nul || goto :missing
  uv sync --frozen --python 3.12 --no-dev || goto :error
)
if not exist "frontend\dist\index.html" (
  where npm >nul 2>nul || goto :missing
  pushd frontend
  call npm ci --no-audit --no-fund || goto :error
  call npm run build || goto :error
  popd
)
".venv\Scripts\python.exe" -m scripts.serve
if errorlevel 1 goto :error
exit /b
:missing
echo Please install uv and Node.js 22.12+ first. See README.md.
:error
echo Startup failed. See the messages above.
pause
exit /b 1
