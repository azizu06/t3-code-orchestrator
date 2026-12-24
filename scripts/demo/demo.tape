Output docs/assets/demo.gif

Set Shell "bash"
Set FontSize 20
Set Width 1000
Set Height 620
Set Padding 24
Set Theme "Catppuccin Mocha"
Set TypingSpeed 35ms
Set Framerate 20

Hide
Type "PS1='$ '; clear"
Enter
Show

Type "# pick a plan for the next review job"
Enter
Type "agent-route --pick --kind review --difficulty medium | head -5 | sed 's/ via .*//'"
Enter
Sleep 4s

Type "clear"
Enter
Type "# claude is at 6 percent, preview the failover"
Enter
Type "plan-failover --dry-run"
Enter
Sleep 5s

Type "clear"
Enter
Type "# check the whole team"
Enter
Type `mate-status | jq -r '.roles | to_entries[] | "\(.key)\t\(.value.provider)\t\(.value.model)\t\(.value.latest)"' | column -t`
Enter
Sleep 5s
