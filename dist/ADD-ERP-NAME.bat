@echo off
rem Teaches this computer the ERP name. Needs to run as administrator (it asks for it by itself).
net session >nul 2>&1
if %errorlevel% neq 0 (
  powershell -NoProfile -Command "Start-Process -FilePath \"%~f0\" -Verb RunAs"
  exit /b
)
set HOSTS=%SystemRoot%\System32\drivers\etc\hosts
findstr /C:"erpmrenterprises" "%HOSTS%" >nul 2>&1
if %errorlevel% neq 0 (
  echo.>>"%HOSTS%"
  echo 192.168.18.184   erpmrenterprises>>"%HOSTS%"
  echo The ERP name was added to this computer.
) else (
  echo The ERP name is already on this computer.
)
ipconfig /flushdns >nul
start "" https://erpmrenterprises:442
echo.
echo If the browser shows a security warning, click Advanced and then Continue.
pause
