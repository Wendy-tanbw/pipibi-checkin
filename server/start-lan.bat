@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Starting LAN server on port 8000 ...
start "checkin-lan" /min "C:\Users\tanbi\AppData\Local\Programs\Python\Python315\python.exe" server.py
echo.
echo Local:   http://127.0.0.1:8000/
echo Network addresses on this PC:
ipconfig | findstr /c:"192.168." /c:"10.0."
echo.
echo On your phone, connect to the SAME WiFi and open the Network address above.
echo For the public link / QR code, use the shared site instead.
echo.
pause
