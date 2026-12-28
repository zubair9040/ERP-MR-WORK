@echo off
rem Teaches this computer where the ERP is. Works on the main router and on the second router: run it again after changing the router.
rem Needs to run as administrator (it asks for it by itself).
set "ERPSELF=%~f0"
fltmc >nul 2>&1
if errorlevel 1 (
  powershell -NoProfile -Command "Start-Process -FilePath $env:ERPSELF -Verb RunAs" 2>nul
  exit /b
)
if not defined HOSTS set "HOSTS=%SystemRoot%\System32\drivers\etc\hosts"
set "IP="
echo Looking for the ERP, please wait...
call :try 192.168.100.15
call :try 192.168.18.184
if not defined IP goto notfound

copy /y "%HOSTS%" "%HOSTS%.erp-backup" >nul
if errorlevel 1 goto failed
findstr /v /i /c:"erpmrenterprises" "%HOSTS%.erp-backup" > "%TEMP%\erp_hosts.txt"
echo.>>"%TEMP%\erp_hosts.txt"
echo %IP%   erpmrenterprises>>"%TEMP%\erp_hosts.txt"
copy /y "%TEMP%\erp_hosts.txt" "%HOSTS%" >nul
if errorlevel 1 goto failed
ipconfig /flushdns >nul
echo.
echo Done. The ERP is at %IP% and its name works on this computer.
echo If the browser shows a security warning, click Advanced and then Continue.
start "" https://erpmrenterprises:442
pause
exit /b 0

:try
if defined IP exit /b 0
powershell -NoProfile -Command "foreach($p in 442,8000){$c=New-Object Net.Sockets.TcpClient; try{if($c.ConnectAsync('%1',$p).Wait(2500)){exit 0}}catch{}}; exit 1"
if not errorlevel 1 set "IP=%1"
exit /b 0

:notfound
echo.
echo The ERP did not answer at 192.168.100.15 or 192.168.18.184. Nothing was changed on this computer.
echo Check that this computer is on the same router as the server, and that the server's firewall allows this network.
pause
exit /b 1

:failed
echo.
echo Windows did not allow the change. Nothing was changed. An antivirus may be protecting the hosts file.
pause
exit /b 1
