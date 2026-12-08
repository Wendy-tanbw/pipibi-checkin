@echo off
chcp 65001 >nul
title pipibi培训系统 - 后端服务
cd /d "%~dp0"
echo.
echo   ============================================
echo    pipibi培训系统 后端服务
echo   ============================================
echo.
echo   本机访问:   http://127.0.0.1:8000/
echo   局域网访问: http://本机IP:8000/
echo.
echo   登录方式: 账号 + 密码（服务端校验）
echo   管理员初始密码见部署说明；账号密码存于 data.db，均为哈希
echo.
echo   ============================================
echo   请保持此窗口开启，关闭即停止服务
echo   停止服务: 在此窗口按 Ctrl+C
echo   ============================================
echo.
"C:\Users\tanbi\AppData\Local\Programs\Python\Python315\python.exe" server.py
pause
