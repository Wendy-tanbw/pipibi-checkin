@echo off
chcp 65001 >nul
title pipibi培训系统 - 公网访问
cd /d "%~dp0"

echo.
echo  ============================================================
echo   pipibi培训系统  ——  一键启动公网访问
echo  ============================================================
echo.
echo   [第1步] 启动后端服务...
echo.

start "pipibi后端服务" /MIN cmd /c "启动服务.bat"

timeout /t 3 /nobreak >nul

echo   [第2步] 建立 Cloudflare 公网通道...
echo.
echo   ------------------------------------------------------------
echo   请稍等几秒，下面会出现一个 https://xxxx.trycloudflare.com 的地址
echo   把这个地址发给家长，他们用手机/电脑打开即可使用
echo   打开后需要输入统一访问密码（见下方 config.json）
echo.
echo   注意：
echo     - 这个窗口不要关闭，关了家长就访问不了
echo     - 临时地址每次重启会变；固定地址请看《配置说明》
echo   ------------------------------------------------------------
echo.

set "CF=%~dp0cloudflared.exe"
if not exist "%CF%" set "CF=cloudflared"

"%CF%" tunnel --url http://127.0.0.1:8000

echo.
echo  通道已断开。按任意键退出。
pause >nul
