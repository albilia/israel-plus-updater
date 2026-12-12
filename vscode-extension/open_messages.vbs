' Desktop shortcut "הודעות לצופים": open the project in VS Code, then the preview panel.
Set sh = CreateObject("WScript.Shell")
Set fs = CreateObject("Scripting.FileSystemObject")
project = fs.GetParentFolderName(fs.GetParentFolderName(WScript.ScriptFullName))
sh.Run "cmd /c code """ & project & """", 0, True
WScript.Sleep 4000
sh.Run "cmd /c start """" ""vscode://albilia.israel-plus-preview/open""", 0, False
