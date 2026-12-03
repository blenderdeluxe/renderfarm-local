@echo off
chcp 65001 >nul
title RenderFarm - AGENTE %COMPUTERNAME%
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
if not exist "python\python.exe" (
  echo.
  echo  ERROR: no encuentro python\python.exe
  echo  Ejecuta primero DESCARGAR_PYTHON.bat
  echo  (baja Python Embeddable 64 bits y lo deja en la carpeta python)
  echo.
  pause
  exit /b 1
)
echo Iniciando agente de render en %COMPUTERNAME%...
echo.
"python\python.exe" agente.py
set "RC=%ERRORLEVEL%"
echo.
echo El agente se detuvo. Codigo: %RC%
if not "%RC%"=="0" echo Hubo un error: mira el mensaje de arriba o ejecuta DIAGNOSTICO.bat
pause
