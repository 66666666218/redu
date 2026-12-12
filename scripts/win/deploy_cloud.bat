@echo off
rem One-command deploy: build image -> push ACR -> remote pull+up -> in-container verify.
rem WHY: GitHub Actions build-push-acr has never succeeded (539+ failures, dead ACR login),
rem so the ONLY working delivery path is manual build+push+pull. Before this script that
rem meant three manual steps and people kept assuming "push = deployed" (2026-12-11: the
rem user redeployed but got a stale latest; the migration commit was not in any image).
rem KEEP THIS FILE ASCII-ONLY (same rule as scripts/win/*.bat).
rem
rem Usage:  scripts\win\deploy_cloud.bat
rem Verify output: ROLE_XHS / ROLE_DY must match role_scope.py values; healthz must be ok.

setlocal
cd /d D:\code\redian

set ACR=crpi-me8okzjl211xpvun.cn-hangzhou.personal.cr.aliyuncs.com/tcdhouhuayuan/redu
set SSH="C:\Program Files\Git\usr\bin\ssh.exe" -i data\remote_sync_key -o StrictHostKeyChecking=no -o ConnectTimeout=20 root@103.117.136.167
set REMOTE_DIR=/www/server/panel/data/compose/redu

for /f %%h in ('git rev-parse --short HEAD') do set SHA=%%h
echo [1/4] building %ACR%:latest + :%SHA%
docker build -t %ACR%:latest -t %ACR%:%SHA% . || goto :fail
echo [2/4] pushing
docker push %ACR%:latest || goto :fail
docker push %ACR%:%SHA% || goto :fail
echo [3/4] remote pull+up
%SSH% "cd %REMOTE_DIR% && docker compose -f docker-compose.yaml pull redu-api && docker compose -f docker-compose.yaml up -d redu-api" || goto :fail
echo waiting for container start...
timeout /t 25 /nobreak >NUL
echo [4/4] in-container verify
%SSH% "docker exec redu-api python -c \"import sys,os,urllib.request,json; sys.stdout.reconfigure(encoding='utf-8',errors='replace'); from app.services.role_scope import SECTION_ROLE,KIND_SECTION; from app.services.scheduler import build_jobs; from apscheduler.schedulers.background import BackgroundScheduler; s=BackgroundScheduler(timezone='Asia/Shanghai'); build_jobs(s); ids=sorted(j.id for j in s.get_jobs()); print('ROLE_XHS=',SECTION_ROLE.get('xiaohongshu')); print('ROLE_DY=',KIND_SECTION.get('douyin_leads')); print('N_JOBS=',len(ids)); print('HAS_DY=', 'douyin_leads' in ids, 'HAS_PRESENCE=', 'resource_presence' in ids); print('HEALTH=', urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=8).status)\"" || goto :fail
echo.
echo DEPLOY OK (image :%SHA%). Check ROLE_XHS/ROLE_DY/HAS_DY above.
exit /b 0

:fail
echo.
echo DEPLOY FAILED - see output above.
exit /b 1
