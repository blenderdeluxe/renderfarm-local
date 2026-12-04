@echo off
setlocal EnableExtensions
title RenderFarm - Python Embeddable 64 bits
cd /d "%~dp0"
chcp 65001 >nul 2>&1

rem ------------------------------------------------------------------
rem  Descarga el Python Embeddable de 64 bits y lo deja en .\python
rem  Uso normal:  doble clic
rem  Otra version: DESCARGAR_PYTHON.bat 3.13.1
rem  Sin pausa:    DESCARGAR_PYTHON.bat /auto
rem ------------------------------------------------------------------

set "PYVER=%~1"
set "MODO=%~2"
if /i "%PYVER%"=="/auto" (
  set "PYVER=3.12.10"
  set "MODO=/auto"
)
if "%PYVER%"=="" set "PYVER=3.12.10"

rem Validacion sin pasar el valor por el parser de cmd (evita & | > en la version)
set PYVER|findstr /r /c:"^PYVER=[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*$" >nul
if errorlevel 1 (
  echo ERROR: version invalida. Ejemplo: DESCARGAR_PYTHON.bat 3.12.10
  goto :error
)

set "DEST=%~dp0python"
if "%DEST:~-1%"=="\" set "DEST=%DEST:~0,-1%"
set "URL=https://www.python.org/ftp/python/%PYVER%/python-%PYVER%-embed-amd64.zip"
set "ZIP=%TEMP%\python-%PYVER%-embed-amd64.zip"
set "TMPX=%TEMP%\rf_python_%RANDOM%%RANDOM%"

rem Si el zip viene incluido en esta carpeta, se usa y no se descarga nada
set "ZIP_LOCAL="
for %%Z in ("%~dp0python-*-embed-amd64.zip") do set "ZIP_LOCAL=%%~fZ"
if not defined ZIP_LOCAL goto :sin_zip_local
for %%Z in ("%ZIP_LOCAL%") do for /f "tokens=2 delims=-" %%V in ("%%~nxZ") do set "PYVER=%%V"
set "ZIP=%ZIP_LOCAL%"
set "URL=zip incluido en la carpeta"
:sin_zip_local

echo.
echo  RenderFarm - Python Embeddable %PYVER% (64 bits)
echo  Origen : %URL%
echo  Destino: %DEST%
echo.

rem --- 1. Arquitectura ---------------------------------------------
if /i "%PROCESSOR_ARCHITECTURE%"=="AMD64" goto :arch_ok
if /i "%PROCESSOR_ARCHITEW6432%"=="AMD64" goto :arch_ok
echo ERROR: este Windows no es de 64 bits (PROCESSOR_ARCHITECTURE=%PROCESSOR_ARCHITECTURE%).
echo El paquete amd64 no va a funcionar aqui.
goto :error
:arch_ok

rem --- 2. Ya instalado? --------------------------------------------
if exist "%DEST%\python.exe" (
  "%DEST%\python.exe" -c "import sys" >nul 2>&1
  if not errorlevel 1 (
    echo Ya existe python\python.exe y funciona. No se descarga nada.
    "%DEST%\python.exe" -c "import sys;print('  Version:',sys.version.split()[0])" 2>nul
    goto :ok
  )
  echo python\python.exe existe pero no arranca. Se reinstala.
)

rem --- 3. Descarga -------------------------------------------------
if defined ZIP_LOCAL goto :zip_listo
if exist "%ZIP%" del /f /q "%ZIP%" >nul 2>&1
echo [1/4] Descargando el paquete...
where curl.exe >nul 2>&1
if not errorlevel 1 (
  curl.exe -L --fail --retry 2 --connect-timeout 20 -o "%ZIP%" "%URL%"
  if errorlevel 1 del /f /q "%ZIP%" >nul 2>&1
)
if not exist "%ZIP%" (
  echo       curl no disponible o fallo. Probando PowerShell...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue';[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12;Invoke-WebRequest -Uri '%URL%' -OutFile '%ZIP%' -UseBasicParsing"
)
if not exist "%ZIP%" (
  echo ERROR: no se pudo descargar el paquete. Revisa Internet, proxy o firewall.
  goto :error
)
for %%A in ("%ZIP%") do if %%~zA LSS 1000000 (
  echo ERROR: el archivo descargado es demasiado pequeno ^(%%~zA bytes^). Se abrio una pagina de error en vez del zip.
  del /f /q "%ZIP%" >nul 2>&1
  goto :error
)
:zip_listo
for %%A in ("%ZIP%") do echo       Paquete: %%~zA bytes

rem --- 4. Descompresion en carpeta temporal ------------------------
echo [2/4] Descomprimiendo...
mkdir "%TMPX%" >nul 2>&1
where tar.exe >nul 2>&1
if not errorlevel 1 (
  tar.exe -xf "%ZIP%" -C "%TMPX%"
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -LiteralPath '%ZIP%' -DestinationPath '%TMPX%' -Force"
)
if not exist "%TMPX%\python.exe" (
  echo ERROR: el zip no contiene python.exe. Descarga corrupta o version inexistente.
  goto :error
)

rem --- 5. Copia a .\python -----------------------------------------
echo [3/4] Copiando a la carpeta python...
if not exist "%DEST%" mkdir "%DEST%"
xcopy "%TMPX%\*" "%DEST%\" /E /I /Y /Q >nul
if not exist "%DEST%\python.exe" (
  echo ERROR: no se pudo copiar python.exe a "%DEST%".
  echo Cierra antivirus o permisos de escritura y reintenta.
  goto :error
)

rem La carpeta padre en sys.path: los scripts pueden importar modulos del proyecto
for %%P in ("%DEST%\python*._pth") do (
  if exist "%%~fP" (
    findstr /r /c:"^\.\.$" "%%~fP" >nul 2>&1
    if errorlevel 1 (echo.& echo ..)>>"%%~fP"
  )
)

rem --- 6. Verificacion ---------------------------------------------
echo [4/4] Verificando...
"%DEST%\python.exe" -c "import sys,http.server,json,socket,threading,urllib.request;print('  OK Python',sys.version.split()[0],'64-bit' if sys.maxsize>2**32 else '32-bit')"
if errorlevel 1 (
  echo ERROR: python.exe no arranca. Falta alguna DLL de Visual C++ o el zip quedo incompleto.
  goto :error
)

rmdir /s /q "%TMPX%" >nul 2>&1
if not defined ZIP_LOCAL del /f /q "%ZIP%" >nul 2>&1

echo.
if /i not "%MODO%"=="/auto" echo Listo. Ya puedes usar INICIAR_MAESTRO.bat o INICIAR_AGENTE.bat.
goto :ok

:ok
set "RC=0"
goto :fin

:error
set "RC=1"
echo.
echo No se pudo preparar Python.

:fin
rmdir /s /q "%TMPX%" >nul 2>&1
if /i not "%MODO%"=="/auto" pause
endlocal & exit /b %RC%
