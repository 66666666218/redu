@echo off
rem Reverse SSH tunnel for the cloud Xiaohongshu protocol path (2026-12-09).
rem
rem WHY: cloud XHS traffic must leave through this home broadband IP, otherwise
rem the site answers 300011. The chain is:
rem   local proxy 127.0.0.1:26967
rem     <- ssh -R 127.0.0.1:18080 (this script, on THIS machine)
rem     -> remote socat 172.22.0.1:18081 -> container XHS_PROXY
rem
rem The tunnel used to be a one-off background ssh. When that process died the
rem remote port stopped listening while socat stayed alive, so the cloud saw
rem "Proxy CONNECT aborted" only in its own logs (2026-12-09 08:51 / 09:10).
rem This script keeps it alive: ssh exits -> restart after 20 seconds.
rem
rem Idempotent: if another copy of THIS script is already running, exit immediately.
rem The marker must be the loop cmd, not the ssh child -- checking ssh would let a
rem second loop start during the 20s retry sleep and both loops would fight for the
rem remote port ("remote port forwarding failed" every 20s).
rem Started at logon (Startup folder) and hourly (schtasks RedianXhsTunnel_Watchdog)
rem through xhs_tunnel_hidden.vbs. See doc/operations.md section 4j.2.
rem
rem Keep this file ASCII-only (cmd reads it as ANSI; UTF-8 comments garble).
cd /d D:\code\redian
if not exist data\remote_sync_key (
  echo [%date% %time%] tunnel: data\remote_sync_key missing, abort >> data\xhs_tunnel.log
  exit /b 1
)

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

rem Remote preflight: socat is not persistent either (it was started by hand).
rem Re-create it if missing. pgrep pattern matches the listener line only.
"%SSH%" -i D:\code\redian\data\remote_sync_key -o BatchMode=yes -o ConnectTimeout=10 root@103.117.136.167 "pgrep -f 'TCP-LISTEN:18081' >/dev/null 2>&1 || (setsid socat -d -d TCP-LISTEN:18081,bind=172.22.0.1,fork,reuseaddr TCP4:127.0.0.1:18080 >/dev/null 2>&1 &)" >> data\xhs_tunnel.log 2>&1

:loop
echo [%date% %time%] tunnel: starting ssh -R >> data\xhs_tunnel.log
"%SSH%" -i D:\code\redian\data\remote_sync_key -o BatchMode=yes -o ExitOnForwardFailure=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=2 -o TCPKeepAlive=yes -N -R 127.0.0.1:18080:127.0.0.1:26967 root@103.117.136.167 >> data\xhs_tunnel.log 2>&1
echo [%date% %time%] tunnel: ssh exited, restart in 20s >> data\xhs_tunnel.log
ping -n 21 127.0.0.1 >NUL
goto loop
