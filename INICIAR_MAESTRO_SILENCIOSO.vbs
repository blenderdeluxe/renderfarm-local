' Lanzador silencioso del Maestro (sin ventana negra ni avisos de SmartScreen)
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
py = dir & "\python\pythonw.exe"
If Not fso.FileExists(py) Then py = dir & "\python\python.exe"
If Not fso.FileExists(py) Then
  MsgBox "No se encontro python\python.exe en " & dir, 16, "RenderFarm Maestro"
  WScript.Quit 1
End If
sh.CurrentDirectory = dir
sh.Run Chr(34) & py & Chr(34) & " " & Chr(34) & dir & "\maestro.py" & Chr(34), 0, False
