Option Explicit

' Task Scheduler can briefly create a console before PowerShell applies
' -WindowStyle Hidden. Run it through the GUI script host so the watchdog
' never owns a visible console window.
If WScript.Arguments.Count = 0 Then
    WScript.Quit 87
End If

Function QuoteArgument(ByVal value)
    QuoteArgument = Chr(34) & Replace(CStr(value), Chr(34), Chr(92) & Chr(34)) & Chr(34)
End Function

Dim command, index, shell
command = ""
For index = 0 To WScript.Arguments.Count - 1
    If index > 0 Then
        command = command & " "
    End If
    command = command & QuoteArgument(WScript.Arguments.Item(index))
Next

Set shell = CreateObject("WScript.Shell")
WScript.Quit shell.Run(command, 0, True)
