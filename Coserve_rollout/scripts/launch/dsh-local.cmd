@echo off
chcp 65001 >nul
rem 使用当前仓库构建的 DSH CLI 转发启动参数。
if defined COSERVE_DSH_JS (
    node "%COSERVE_DSH_JS%" %*
    exit /b
)
node "%~dp0..\..\..\apps\cli\lib\bin.js" %*
