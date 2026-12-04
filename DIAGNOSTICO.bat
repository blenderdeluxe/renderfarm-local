@echo off
setlocal EnableExtensions
chcp 65001 >nul 2>&1
title RenderFarm - Diagnostico
cd /d "%~dp0"
set "OUT=%~dp0diagnostico.txt"

> "%OUT%" echo === DIAGNOSTICO RENDERFARM ===
call :w Carpeta: %~dp0
call :w Arquitectura: %PROCESSOR_ARCHITECTURE%
call :w Fecha: %DATE% %TIME%
call :w

call :w --- aviso de carpeta ---
echo %~dp0 | findstr /i /c:"\Temp\" >nul
if not errorlevel 1 call :w OJO: parece que estas ejecutando desde el ZIP sin descomprimir.
echo %~dp0 | findstr /i /c:"Temp1_" >nul
if not errorlevel 1 call :w OJO: ruta temporal de Windows (zip abierto sin descomprimir).
call :w

call :w --- python\python.exe ---
if not exist "python\python.exe" goto :sin_python
call :w EXISTE
"python\python.exe" -c "import sys;print('Version:',sys.version)" >>"%OUT%" 2>&1
"python\python.exe" -c "import sys;print('Bits:',64 if sys.maxsize>2**32 else 32)" >>"%OUT%" 2>&1
"python\python.exe" -c "import sys;print('Prefijo:',sys.prefix)" >>"%OUT%" 2>&1
goto :con_python

:sin_python
call :w NO EXISTE python\python.exe
call :w Buscando python.exe en subcarpetas:
dir /s /b "python\python.exe" >>"%OUT%" 2>&1

:con_python
call :w
call :w --- contenido de python\ ---
dir /b python >>"%OUT%" 2>&1
call :w
call :w --- prueba de imports del maestro ---
if not exist "python\python.exe" goto :sin_import
"python\python.exe" -c "import sys;sys.argv=['maestro.py'];import maestro;print('IMPORT OK')" >>"%OUT%" 2>&1
call :w Codigo del import: %ERRORLEVEL%
goto :puerto

:sin_import
call :w No se puede probar sin python.exe

:puerto
call :w
call :w --- puerto 8000 en uso ---
netstat -ano | findstr ":8000" >>"%OUT%" 2>&1
call :w
call :w --- archivos de la carpeta ---
dir /b >>"%OUT%" 2>&1
call :w
call :w --- red (IPv4) ---
ipconfig | findstr /i "IPv4" >>"%OUT%" 2>&1
call :w --- puerto 8000 (maestro) ---
netstat -an | findstr ":8000" >>"%OUT%" 2>&1
call :w --- puerto 8912 (descubrimiento) ---
netstat -an | findstr ":8912" >>"%OUT%" 2>&1
call :w === FIN ===

echo.
echo  Diagnostico escrito en: "%OUT%"
echo  Envia ese archivo tal cual.
pause
exit /b 0

:w
>>"%OUT%" echo(%*
exit /b 0
