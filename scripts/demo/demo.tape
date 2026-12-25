Output docs/assets/demo.gif

Set Shell "bash"
Set FontSize 26
Set Width 1660
Set Height 740
Set Padding 44
Set WindowBar Rings
Set WindowBarSize 76
Set BorderRadius 20
Set Theme { "name": "plain", "background": "#141413", "foreground": "#ededea", "cursor": "#ff6a1f", "black": "#141413", "red": "#ff6a1f", "green": "#ededea", "yellow": "#ededea", "blue": "#ededea", "magenta": "#ededea", "cyan": "#ededea", "white": "#ededea", "brightBlack": "#97978f", "brightRed": "#ff6a1f", "brightGreen": "#ededea", "brightYellow": "#ededea", "brightBlue": "#ededea", "brightMagenta": "#ededea", "brightCyan": "#ededea", "brightWhite": "#ffffff" }
Set TypingSpeed 35ms
Set Framerate 25

Hide
Type ". scripts/demo/shell.sh; PS1='$ '; clear"
Enter
Type "first-mate demo"
Enter
Sleep 2s
Show
Sleep 4s

Type "clear"
Enter
Type `agent-route --pick --kind review --difficulty medium`
Enter
Sleep 4.5s

Type "clear"
Enter
Type "first-mate status --offline"
Enter
Sleep 5s
