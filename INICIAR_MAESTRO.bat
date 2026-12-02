@echo off
title RenderFarm - MAESTRO
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
if not exist "python\python.exe" (
  echo.
  echo  ERROR: no encuentro python\python.exe
  echo  Descomprime el paquete Python Embeddable dentro de la carpeta "python".
  echo.
  pause
  exit /b 1
)
echo Iniciando maestro de render...
echo.
"python\python.exe" maestro.py
echo.
echo El maestro se detuvo.
pause
