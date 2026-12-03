@echo off
chcp 65001 >nul
title RenderFarm - Crear Accesos Directos
cd /d "%~dp0"
echo.
echo  Creando accesos directos en el Escritorio...
echo  1 = Acceso directo MAESTRO (PC Docente)
echo  2 = Acceso directo AGENTE  (PC Alumno)
echo  3 = Ambos
echo.
set /p op=Elige una opcion (1/2/3): 

if "%op%"=="1" goto maestro
if "%op%"=="2" goto agente
if "%op%"=="3" goto ambos
goto fin

:maestro
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -COM WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\RenderFarm Maestro.lnk');$s.TargetPath='wscript.exe';$s.Arguments='"%~dp0INICIAR_MAESTRO_SILENCIOSO.vbs"';$s.WorkingDirectory='%~dp0';$s.IconLocation='imageres.dll,109';$s.Description='Panel Maestro RenderFarm';$s.Save()"
echo  [OK] Acceso directo "RenderFarm Maestro" creado en el Escritorio.
goto fin

:agente
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -COM WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\RenderFarm Agente.lnk');$s.TargetPath='%~dp0INICIAR_AGENTE.bat';$s.WorkingDirectory='%~dp0';$s.IconLocation='imageres.dll,108';$s.Description='Agente de RenderFarm';$s.Save()"
echo  [OK] Acceso directo "RenderFarm Agente" creado en el Escritorio.
goto fin

:ambos
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -COM WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\RenderFarm Maestro.lnk');$s.TargetPath='wscript.exe';$s.Arguments='"%~dp0INICIAR_MAESTRO_SILENCIOSO.vbs"';$s.WorkingDirectory='%~dp0';$s.IconLocation='imageres.dll,109';$s.Description='Panel Maestro RenderFarm';$s.Save()"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -COM WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\RenderFarm Agente.lnk');$s.TargetPath='%~dp0INICIAR_AGENTE.bat';$s.WorkingDirectory='%~dp0';$s.IconLocation='imageres.dll,108';$s.Description='Agente de RenderFarm';$s.Save()"
echo  [OK] Ambos accesos directos creados en el Escritorio.

:fin
echo.
pause
