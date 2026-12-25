Output docs/assets/demo.gif

Set Shell "bash"
Set FontSize 24
Set Width 720
Set Height 400
Set Padding 24
Set WindowBar Rings
Set WindowBarSize 44
Set BorderRadius 12
Set Theme { "name": "plain", "background": "#141413", "foreground": "#ededea", "cursor": "#ff6a1f", "black": "#141413", "red": "#ff6a1f", "green": "#ededea", "yellow": "#ededea", "blue": "#ededea", "magenta": "#ededea", "cyan": "#ededea", "white": "#ededea", "brightBlack": "#97978f", "brightRed": "#ff6a1f", "brightGreen": "#ededea", "brightYellow": "#ededea", "brightBlue": "#ededea", "brightMagenta": "#ededea", "brightCyan": "#ededea", "brightWhite": "#ffffff" }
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
