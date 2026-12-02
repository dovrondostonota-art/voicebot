Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "D:\voicebot"
WshShell.Run "pythonw bot.py", 0, False
