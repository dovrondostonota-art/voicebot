Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "D:\voicebot"
WshShell.Run "pythonw admin_server.py", 0, False
