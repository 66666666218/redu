@echo off
rem Reverse SSH tunnel for the cloud hotspot egress path (2026-12-09, reworked 2026-12-22).
rem
rem WHY: cloud hotspot traffic for douyin / xiaohongshu / weibo must leave through this
rem home broadband IP (datacenter IPs get flagged: douyin verify_check, xhs 300011).
rem The chain is:
rem   local proxy 127.0.0.1:26967  <- scripts\win\local_connect_proxy.py (ours)
rem     <- ssh -R 127.0.0.1:18080 (this script, on THIS machine)
rem     -> remote socat 172.22.0.1:18081 -> container XHS_PROXY / DOUYIN_SEARCH_PROXY_URL
rem
rem 2026-12-22 incident: 26967 used to be the Claude desktop app's own port. The app
rem updates / restarts, the port disappears, and every cloud request through the tunnel
rem died with RemoteDisconnected (douyin_leads failed 19x/day since 12-14, demand_watch_xhs
rem since 12-14). We now own that port: local_connect_proxy.py binds 127.0.0.1:26967 and
rem only implements HTTP CONNECT, so the tunnel no longer depends on any third-party app.
rem
rem The tunnel used to be a one-off background ssh. When that process died the
rem remote port stopped listening while socat stayed alive, so the cloud saw
rem "Proxy CONNECT aborted" only in its own logs (2026-12-09 08:51 / 09:10).
rem This script keeps it alive: ssh exits -> restart after 5 seconds.
rem
rem Idempotent: if another copy of THIS script is already running, exit immediately.
rem The marker must be the loop cmd, not the ssh child -- checking ssh would let a
rem second loop start during the retry sleep and both loops would fight for the
rem remote port ("remote port forwarding failed").
rem Started at logon (Startup folder) and hourly (schtasks RedianXhsTunnel_Watchdog)
rem through xhs_tunnel_hidden.vbs. See doc/operations.md section 4j.2.
rem
rem Keep this file ASCII-only (cmd reads it as ANSI; UTF-8 comments garble).
cd /d D:\code\redian
if not exist data\remote_sync_key (
  echo [%date% %time%] tunnel: data\remote_sync_key missing, abort >> data\xhs_tunnel.log
  exit /b 1
)

rem LOCAL PROXY: our own CONNECT proxy on 26967 (see the header). Started BEFORE the
rem idempotency check on purpose: when the watchdog fires hourly and a loop is already
rem alive, this is the ONLY code that can heal a dead proxy. ssh survives a proxy crash
rem (it reconnects lazily), so "loop alive" does NOT imply "port 26967 alive".
rem It is idempotent -- a second copy exits on "address in use".
rem Keep it ASCII: no non-ASCII in the powershell payload below.
powershell -NoProfile -NonInteractive -Command "$c = Test-NetConnection -ComputerName 127.0.0.1 -Port 26967 -InformationLevel Quiet -WarningAction SilentlyContinue; if (-not $c) { Start-Process -WindowStyle Hidden -FilePath 'C:\Python314\pythonw.exe' -ArgumentList 'D:\code\redian\scripts\win\local_connect_proxy.py','--port','26967' -WorkingDirectory 'D:\code\redian' }" >> data\xhs_tunnel.log 2>&1

rem $me = the cmd.exe that is running THIS bat (parent of this powershell).
rem Without the -ne $me exclusion the check matches ITSELF and every run exits
rem before starting ssh (measured: no log line, no process, remote port dead).
powershell -NoProfile -NonInteractive -Command "$me = (Get-CimInstance Win32_Process -Filter \"ProcessId=$PID\").ParentProcessId; $p = @(Get-CimInstance Win32_Process -Filter \"Name='cmd.exe'\" | Where-Object { $_.ProcessId -ne $me -and $_.CommandLine -like '*xhs_tunnel_loop.bat*' }); if ($p.Count -gt 0) { exit 0 } else { exit 1 }"
if not errorlevel 1 (
  rem Another loop is already alive; it owns the retry logic.
  exit /b 0
)

rem SSH BINARY: Git's ssh, NOT C:\Windows\System32\OpenSSH\ssh.exe.
rem Windows OpenSSH enforces ACL checks on the private key and refuses
rem data\remote_sync_key (LITIANYI\CodexSandboxUsers has permissions on it).
rem Git's ssh does not care and connects (measured 2026-12-09).
set "SSH=C:\Program Files\Git\usr\bin\ssh.exe"

rem known_hosts: pin it. Under the scheduled task (wscript -> cmd) HOME can be unset, and
rem ssh then falls back to a path that has no entry for the VPS -> "Host key verification
rem failed" on every retry (measured: 18050 consecutive failures from 2026-12-14 14:36,
rem which is exactly when the cloud tunnel went dark). The file lives in scripts\win\
rem so it travels with the repo and never depends on the user profile.
set "KH=D:\code\redian\scripts\win\known_hosts"
if not exist "%KH%" (
  echo [%date% %time%] tunnel: %KH% missing, abort >> data\xhs_tunnel.log
  exit /b 1
)

rem Remote preflight: socat is not persistent either (it was started by hand).
rem Re-create it if missing. pgrep pattern matches the listener line only.
"%SSH%" -i D:\code\redian\data\remote_sync_key -o BatchMode=yes -o ConnectTimeout=10 -o UserKnownHostsFile=%KH% -o StrictHostKeyChecking=yes root@103.117.136.167 "pgrep -f 'TCP-LISTEN:18081' >/dev/null 2>&1 || (setsid socat -d -d TCP-LISTEN:18081,bind=172.22.0.1,fork,reuseaddr TCP4:127.0.0.1:18080 >/dev/null 2>&1 &)" >> data\xhs_tunnel.log 2>&1

:loop
echo [%date% %time%] tunnel: starting ssh -R >> data\xhs_tunnel.log
"%SSH%" -i D:\code\redian\data\remote_sync_key -o BatchMode=yes -o ExitOnForwardFailure=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=2 -o TCPKeepAlive=yes -o UserKnownHostsFile=%KH% -o StrictHostKeyChecking=yes -N -R 127.0.0.1:18080:127.0.0.1:26967 root@103.117.136.167 >> data\xhs_tunnel.log 2>&1
echo [%date% %time%] tunnel: ssh exited, restart in 5s >> data\xhs_tunnel.log
ping -n 6 127.0.0.1 >NUL
rem Re-check the local proxy on every retry: if it died (python crash), the tunnel would
rem otherwise reconnect to a dead port and the cloud would keep seeing RemoteDisconnected.
powershell -NoProfile -NonInteractive -Command "$c = Test-NetConnection -ComputerName 127.0.0.1 -Port 26967 -InformationLevel Quiet -WarningAction SilentlyContinue; if (-not $c) { Start-Process -WindowStyle Hidden -FilePath 'C:\Python314\pythonw.exe' -ArgumentList 'D:\code\redian\scripts\win\local_connect_proxy.py','--port','26967' -WorkingDirectory 'D:\code\redian' }" >> data\xhs_tunnel.log 2>&1
goto loop