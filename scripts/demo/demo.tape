Output docs/assets/demo.gif

Set Shell "bash"
Set FontSize 22
Set Width 720
Set Height 380
Set Padding 24
Set WindowBar Colorful
Set WindowBarSize 44
Set BorderRadius 12
Set Theme "Catppuccin Mocha"
Set TypingSpeed 35ms
Set Framerate 20

Hide
Type ". scripts/demo/shell.sh; PS1='$ '; clear"
Enter
Type `agent-route --pick \`
Enter
Type "  --kind review --difficulty medium"
Enter
Sleep 2s
Show
Sleep 4s

Type "clear"
Enter
Type "plan-failover --dry-run"
Enter
Sleep 5s

Type "clear"
Enter
Type "mate-status"
Enter
Sleep 5s
