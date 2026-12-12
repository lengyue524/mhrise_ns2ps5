@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
echo === MHRise NS -^> PS5 存档转换 ===
set "NSDIR=%~1"
if "%NSDIR%"=="" (
  set /p NSDIR=请输入NS存档导出目录路径后回车 (直接回车默认 J:\PS5存档\MHRise\CoolMoon):
)
if "%NSDIR%"=="" set "NSDIR=J:\PS5存档\MHRise\CoolMoon"
set "TPLARG="
echo %* | findstr /I /C:"--template" >nul
if errorlevel 1 (
  set /p TPL=请输入你自己导出的 PS5 解密存档模板目录路径 (PPSA08035 解密树):
  if not "!TPL!"=="" set "TPLARG=--template "!TPL!""
)
echo 转换目录: %NSDIR%
python "%~dp0ns2ps5.py" --ns-dir "%NSDIR%" %TPLARG% %*
echo.
pause
endlocal
