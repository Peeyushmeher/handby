' Run a command with no console window at all.
'   wscript.exe "<dir>\hidden.vbs" "<program>" [args...]
'
' Task Scheduler runs .cmd/.exe in the interactive session, which means a console box
' pops up on whatever screen has focus. This starts it hidden instead.
'
' ponytail: wscript + Run(...,0) over `powershell -WindowStyle Hidden`, which still
' creates the console before hiding it and flashes once.
' ponytail: args are re-quoted when they hold a space (paths like C:\Users\Jose Perez).
' wscript claims any argument starting with "/" as a named switch, so never pass one.
Set sh = CreateObject("WScript.Shell")
Set a = WScript.Arguments.Unnamed
If a.Count < 1 Then WScript.Quit 1
line = ""
For i = 0 To a.Count - 1
  s = a(i)
  If InStr(s, " ") > 0 Then s = """" & s & """"
  line = line & " " & s
Next
' 0 = hidden, True = wait, so the task's runtime and exit code stay honest.
WScript.Quit sh.Run(Mid(line, 2), 0, True)
