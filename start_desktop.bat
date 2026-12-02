@echo off
chcp 65001 >nul
setlocal
title WeChat AI Exporter - 微信聊天与文件专属导出台
cd /d "%~dp0"

echo ============================================================
echo   WeChat AI Exporter - 微信聊天与文件专属导出台
echo   本地运行，数据不出机
echo   配置与状态库写在本目录内；导出产物写到你指定的导出目录
echo ============================================================
echo.

where py >nul 2>nul
if errorlevel 1 goto :no_py

rem Local dependency check only (offline by default, never auto pip install)
py -3 -c "import fastapi, uvicorn, webview, cryptography, openpyxl" >nul 2>nul
if errorlevel 1 goto :no_deps

echo [启动] 正在启动本地服务与桌面窗口...
py -3 -X utf8 -m app.main %*
set EXITCODE=%errorlevel%
if not "%EXITCODE%"=="0" goto :launch_failed
endlocal
exit /b 0

:no_py
echo [错误] 没有找到 Python 启动器 py，请先安装 Python 3.11 以上版本。
echo        安装时记得勾选 Add Python to PATH。
pause
endlocal
exit /b 1

:no_deps
echo [缺少依赖] 本脚本不会自动联网安装任何依赖。
echo.
echo   请手动执行以下命令安装依赖：
echo       py -3 -m pip install -r requirements.txt
echo.
echo   如需国内镜像源，可使用：
echo       py -3 -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
echo.
pause
endlocal
exit /b 3

:launch_failed
echo.
echo [提示] 桌面窗口启动失败（退出码 %EXITCODE%），可改用浏览器模式：
echo        py -3 -X utf8 -m app.main --web-only
pause
endlocal
exit /b %EXITCODE%
