# 热点监控平台(多租户 · 前后端分离)
# 阶段1:构建 Vue3 前端;阶段2:Python 运行时(不安装浏览器)

FROM node:24-bookworm-slim AS frontend
WORKDIR /build
COPY frontend/package*.json ./
RUN npm ci --include=dev --no-audit --no-fund
COPY frontend/ ./
RUN npm run build -- --outDir dist

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

COPY requirements-runtime.txt constraints-py311.txt ./
RUN pip install --no-cache-dir -r requirements-runtime.txt -c constraints-py311.txt && pip check

COPY config ./config
COPY app ./app
# 前端构建产物 → 后端托管目录
COPY --from=frontend /build/dist ./app/static/spa

RUN mkdir -p /app/data

# 默认:多租户平台 API(鉴权 + 采集 + 看板)
CMD ["python", "-m", "uvicorn", "app.platform:app", "--host", "0.0.0.0", "--port", "8080"]
