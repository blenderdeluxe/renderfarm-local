@echo off
setlocal EnableExtensions
title RenderFarm - Python Embeddable 64 bits
cd /d "%~dp0"
chcp 65001 >nul 2>&1

rem ------------------------------------------------------------------
rem  Descarga el Python Embeddable de 64 bits y lo deja en .\python
rem  Uso normal:    doble clic
rem  Otra version:  DESCARGAR_PYTHON.bat 3.12.10
rem  URL directa:   DESCARGAR_PYTHON.bat https://.../python-3.15.2-embed-amd64.zip
rem  Sin pausa:     DESCARGAR_PYTHON.bat /auto
rem  Diagnostico:   DESCARGAR_PYTHON.bat /diag
rem ------------------------------------------------------------------

set "LOG=%~dp0descargar_python.log"
> "%LOG%" echo === RenderFarm: Python Embeddable ===
call :log Fecha: %DATE% %TIME%
call :log Carpeta: %~dp0

set "PYVER=%~1"
set "MODO=%~2"
set "URL="
set "DIAG=0"
set "FALLBACK=3.12.10"

if /i "%PYVER%"=="/auto" (
  set "PYVER="
  set "MODO=/auto"
)
if /i "%PYVER%"=="/diag" (
  set "PYVER="
  set "DIAG=1"
)
if /i "%MODO%"=="/diag" set "DIAG=1"
if "%PYVER%"=="" set "PYVER=3.15.2"

if /i "%PYVER:~0,4%"=="http" (
  set "URL=%PYVER%"
  set "PYVER=url"
)
if defined URL goto :url_lista

set PYVER|findstr /r /c:"^PYVER=[0-9][0-9.]*$" >nul
if errorlevel 1 (
  call :log ERROR: version invalida
  echo ERROR: version invalida. Ejemplos:
  echo    DESCARGAR_PYTHON.bat 3.15.2
  echo    DESCARGAR_PYTHON.bat https://www.python.org/ftp/python/3.15.2/python-3.15.2-embed-amd64.zip
  goto :error
)
set "URL=https://www.python.org/ftp/python/%PYVER%/python-%PYVER%-embed-amd64.zip"

:url_lista
set "DEST=%~dp0python"
if "%DEST:~-1%"=="\" set "DEST=%DEST:~0,-1%"
set "TMPROOT=%TEMP%"
set "SEP=\"
if "%TMPROOT%"=="" set "TMPROOT=%~dp0"
if "%TMPROOT:~-1%"=="\" set "SEP="
set "ZIP=%TMPROOT%%SEP%renderfarm-python-embed-amd64.zip"
set "TMPX=%TMPROOT%%SEP%rf_python_%RANDOM%%RANDOM%"

echo.
echo  RenderFarm - Python Embeddable 64 bits
echo  Origen : "%URL%"
echo  Destino: "%DEST%"
echo.
call :log "Origen: %URL%"
call :log "Destino: %DEST%"

if "%DIAG%"=="1" call :diagnostico

rem --- 1. Arquitectura ---------------------------------------------
if /i "%PROCESSOR_ARCHITECTURE%"=="AMD64" goto :arch_ok
if /i "%PROCESSOR_ARCHITEW6432%"=="AMD64" goto :arch_ok
call :log ERROR: Windows no es 64 bits (%PROCESSOR_ARCHITECTURE%)
echo ERROR: este Windows no es de 64 bits ^(%PROCESSOR_ARCHITECTURE%^).
echo El paquete amd64 no va a funcionar aqui.
goto :error
:arch_ok
call :log Arquitectura: %PROCESSOR_ARCHITECTURE%

rem --- 2. Ya instalado? --------------------------------------------
if not exist "%DEST%\python.exe" goto :instalar
"%DEST%\python.exe" -c "import sys" >nul 2>&1
if errorlevel 1 goto :reinstalar
call :log python.exe ya existe y funciona
echo Ya existe python\python.exe y funciona. No se descarga nada.
"%DEST%\python.exe" -c "import sys;print('  Version:',sys.version.split()[0])" 2>nul
goto :ok
:reinstalar
call :log python.exe existe pero no arranca: se reinstala
echo python\python.exe existe pero no arranca. Se reinstala.

rem --- 3. Descarga con varios metodos -----------------------------
:instalar
echo [1/4] Descargando el paquete...
call :descargar "%URL%" "%ZIP%"
if not errorlevel 1 goto :tengo_zip
call :log Fallo la descarga de: %URL%
if /i "%PYVER%"=="url" goto :error_descarga
echo       Fallo la version %PYVER%. Probando con %FALLBACK%...
call :log Reintento con la version estable %FALLBACK%
set "PYVER=%FALLBACK%"
set "URL=https://www.python.org/ftp/python/%FALLBACK%/python-%FALLBACK%-embed-amd64.zip"
call :descargar "%URL%" "%ZIP%"
if not errorlevel 1 goto :tengo_zip
goto :error_descarga

:tengo_zip
for %%A in ("%ZIP%") do call :log Descargado: %%~zA bytes
echo       Descargado.

rem --- 4. Descompresion --------------------------------------------
echo [2/4] Descomprimiendo...
mkdir "%TMPX%" >nul 2>&1
where tar.exe >nul 2>&1
if errorlevel 1 goto :descomprimir_ps
call :log Descompresion con tar.exe
tar.exe -xf "%ZIP%" -C "%TMPX%" >>"%LOG%" 2>&1
if exist "%TMPX%\python.exe" goto :descomprimido
call :log tar.exe no dejo python.exe

:descomprimir_ps
call :log Descompresion con Expand-Archive
rmdir /s /q "%TMPX%" >nul 2>&1
mkdir "%TMPX%" >nul 2>&1
powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -LiteralPath '%ZIP%' -DestinationPath '%TMPX%' -Force" >>"%LOG%" 2>&1
if not exist "%TMPX%\python.exe" goto :error_zip

:descomprimido
call :log python.exe presente en el temporal

rem --- 5. Copia a .\python -----------------------------------------
echo [3/4] Copiando a la carpeta python...
if not exist "%DEST%" mkdir "%DEST%"
xcopy "%TMPX%\*" "%DEST%\" /E /I /Y /Q >nul
if not exist "%DEST%\python.exe" goto :error_copia
call :log Copiado a %DEST%

rem La carpeta padre en sys.path: los scripts pueden importar modulos del proyecto
for %%P in ("%DEST%\python*._pth") do (
  if exist "%%~fP" (
    findstr /r /c:"^\.\.$" "%%~fP" >nul 2>&1
    if errorlevel 1 (echo.& echo ..)>>"%%~fP"
  )
)

rem --- 6. Verificacion ---------------------------------------------
echo [4/4] Verificando...
"%DEST%\python.exe" -c "import sys,http.server,json,socket,threading,urllib.request,tarfile,zipfile;print('  OK Python',sys.version.split()[0],'64-bit' if sys.maxsize>2**32 else '32-bit')"
if errorlevel 1 goto :error_arranque

rmdir /s /q "%TMPX%" >nul 2>&1
del /f /q "%ZIP%" >nul 2>&1
call :log Instalacion terminada OK
echo.
echo Listo. Ya puedes usar INICIAR_MAESTRO.bat o INICIAR_AGENTE.bat.
echo Detalle en: "%LOG%"
goto :ok

rem ==================================================================
rem  Subrutinas
rem ==================================================================
:descargar
rem %1 = URL, %2 = archivo destino. errorlevel 0 si quedo un zip > 1 MB
del /f /q "%~2" >nul 2>&1
where curl.exe >nul 2>&1
if errorlevel 1 goto :descargar_ps
call :log Intento 1: curl.exe
curl.exe -L --fail --retry 2 --connect-timeout 20 -o "%~2" "%~1" >>"%LOG%" 2>&1
call :tam_ok "%~2"
if not errorlevel 1 exit /b 0
call :log Intento 2: curl.exe --ssl-no-revoke
del /f /q "%~2" >nul 2>&1
curl.exe -L --fail --ssl-no-revoke --retry 1 --connect-timeout 20 -o "%~2" "%~1" >>"%LOG%" 2>&1
call :tam_ok "%~2"
if not errorlevel 1 exit /b 0

:descargar_ps
call :log Intento 3: PowerShell Invoke-WebRequest
del /f /q "%~2" >nul 2>&1
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue';try{[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12}catch{};Invoke-WebRequest -Uri '%~1' -OutFile '%~2' -UseBasicParsing" >>"%LOG%" 2>&1
call :tam_ok "%~2"
if not errorlevel 1 exit /b 0
call :log Intento 4: Start-BitsTransfer
del /f /q "%~2" >nul 2>&1
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-BitsTransfer -Source '%~1' -Destination '%~2'" >>"%LOG%" 2>&1
call :tam_ok "%~2"
if not errorlevel 1 exit /b 0
exit /b 1

:tam_ok
rem errorlevel 0 si el archivo existe y pesa mas de 1 MB
if not exist "%~1" exit /b 1
for %%A in ("%~1") do if %%~zA GTR 1000000 exit /b 0
exit /b 1

:diagnostico
call :log ---- diagnostico ----
call :log PROCESSOR_ARCHITECTURE=%PROCESSOR_ARCHITECTURE%
where curl.exe >>"%LOG%" 2>&1
curl.exe --version >>"%LOG%" 2>&1
where tar.exe >>"%LOG%" 2>&1
powershell -NoProfile -Command "$PSVersionTable.PSVersion.ToString()" >>"%LOG%" 2>&1
netsh winhttp show proxy >>"%LOG%" 2>&1
call :log Prueba HTTPS a python.org:
curl.exe -sI -m 15 -o nul -w "HTTP %%{http_code}" "https://www.python.org/" >>"%LOG%" 2>&1
echo. >>"%LOG%"
call :log ---- fin diagnostico ----
echo  Diagnostico escrito en descargar_python.log
exit /b 0

:log
>>"%LOG%" echo %* 2>nul
exit /b 0

rem ==================================================================
rem  Salidas
rem ==================================================================
:error_descarga
call :log ERROR: no se pudo descargar el paquete
echo ERROR: no se pudo descargar el paquete con ningun metodo.
echo Revisa Internet, proxy o firewall del colegio.
goto :error

:error_zip
call :log ERROR: el zip no contiene python.exe
echo ERROR: el zip no contiene python.exe. Descarga corrupta o version inexistente.
goto :error

:error_copia
call :log ERROR: no se pudo copiar a %DEST%
echo ERROR: no se pudo copiar python.exe a "%DEST%".
echo Cierra antivirus o revisa permisos de escritura.
goto :error

:error_arranque
call :log ERROR: python.exe no arranca
echo ERROR: python.exe no arranca. Falta el runtime de Visual C++ o el zip quedo incompleto.
goto :error

:ok
set "RC=0"
goto :fin

:error
set "RC=1"
echo.
echo No se pudo preparar Python.
echo Detalle completo en: %LOG%
call :log FIN con error

:fin
rmdir /s /q "%TMPX%" >nul 2>&1
if /i not "%MODO%"=="/auto" pause
endlocal & exit /b %RC%
