@echo off
chcp 65001 >nul
title RenderFarm - AGENTE %COMPUTERNAME%
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
if exist "python\python.exe" goto :python_listo
echo.
echo  Primera vez en este PC: preparando Python 3.15.2...
echo  Viene incluido en esta carpeta, no necesita Internet.
echo.
call "%~dp0DESCARGAR_PYTHON.bat" /auto
if not exist "python\python.exe" goto :sin_python
:python_listo
echo Iniciando agente de render en %COMPUTERNAME%...
echo.
"python\python.exe" agente.py
set "RC=%ERRORLEVEL%"
echo.
echo El agente se detuvo. Codigo: %RC%
if not "%RC%"=="0" echo Hubo un error: mira el mensaje de arriba o ejecuta DIAGNOSTICO.bat
pause
exit /b 0

:sin_python
echo.
echo  ERROR: no se pudo preparar Python.
echo  Ejecuta DESCARGAR_PYTHON.bat y mira el mensaje que muestra.
echo.
pause
exit /b 1
