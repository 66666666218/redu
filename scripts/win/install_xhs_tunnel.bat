@echo off
rem Register the reverse SSH tunnel persistence, NO admin required (2026-12-09).
rem   Watchdog  - hourly scheduled task; the bat is idempotent (a live loop exits
rem               at once, a dead one is restarted here)
rem   Autostart - logon autostart via the user's Startup folder, same pattern as
rem               install_tasks.bat (schtasks /sc onlogon needs admin).
rem Logoff terminates user processes, so a logon can only collide with the hourly
rem task firing in the same minute -- then both loops race and the loser just
rem retries; harmless. Keep this file ASCII-only. See doc/operations.md section 4j.2.
schtasks /create /tn RedianXhsTunnel_Watchdog /tr "wscript.exe D:\code\redian\scripts\win\xhs_tunnel_hidden.vbs" /sc hourly /mo 1 /f
copy /y "D:\code\redian\scripts\win\xhs_tunnel_hidden.vbs" "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\RedianXhsTunnel_AutoStart.vbs"
echo --- verify ---
schtasks /query /tn RedianXhsTunnel_Watchdog
dir "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\RedianXhsTunnel_AutoStart.vbs"
