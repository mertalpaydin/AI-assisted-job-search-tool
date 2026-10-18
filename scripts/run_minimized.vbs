' Launcher script to run commands minimized to the taskbar without stealing focus.
' WindowStyle 7: Displays the window as a minimized window. The active window remains active.
' bWaitOnReturn False: Returns immediately so the launcher exits.

If WScript.Arguments.Count = 0 Then
    WScript.Quit 1
End If

Dim cmd, i
cmd = "cmd.exe /c " & Chr(34) & Chr(34) & WScript.Arguments(0) & Chr(34)
For i = 1 To WScript.Arguments.Count - 1
    cmd = cmd & " " & Chr(34) & WScript.Arguments(i) & Chr(34)
Next
cmd = cmd & Chr(34)

Set WshShell = CreateObject("WScript.Shell")
WshShell.Run cmd, 7, False
