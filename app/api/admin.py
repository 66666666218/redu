"""管理后台路由:/api/admin/*(require_admin + 按钮级权限)。"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app import admin as admin_svc
from app.api.deps import ConfigIn, require_perm
from app.auth import require_admin
from app.db import get_db
from app.db.models import User
from app.services.push_task_history import push_task_history
from app.utils import get_logger

logger = get_logger(__name__)
router = APIRouter()
DbSession = Annotated[Session, Depends(get_db)]

# 原来没有响应模型的接口显式保留 response_model=None，避免返回注解改变序列化和 OpenAPI。


@router.get("/api/admin/me", response_model=None)
def admin_me(user: Annotated[User, Depends(require_admin)]) -> dict:
    return {"role": user.role, "username": user.username, "perms": admin_svc.perms_list(user.role)}


@router.get("/api/admin/dashboard")
def admin_dashboard(user: Annotated[User, Depends(require_perm("dashboard.view"))], db: DbSession) -> dict:
    try:
        return admin_svc.dashboard(db)
    except Exception as exc:
        logger.exception("读取管理工作台失败")
        raise HTTPException(500, "读取管理工作台失败，请稍后重试") from exc


@router.get("/api/admin/insights")
def admin_insights(user: Annotated[User, Depends(require_perm("data.view"))], db: DbSession) -> dict:
    try:
        return admin_svc.insights(db)
    except Exception as exc:
        logger.exception("读取智能体洞察失败")
        raise HTTPException(500, "读取智能体洞察失败，请稍后重试") from exc


@router.get("/api/admin/health", response_model=None)
def admin_collection_health(user: Annotated[User, Depends(require_perm("logs.view"))], db: DbSession) -> dict:
    """采集健康度:各平台最近采集状态 + 数据写入 + 飞书推送 + Cookie 配置(运维一键看)。"""
    try:
        return admin_svc.collection_health(db)
    except Exception as exc:
        logger.exception("读取采集健康度失败")
        raise HTTPException(500, "读取采集健康度失败，请稍后重试") from exc


@router.get("/api/admin/push-tasks")
def admin_push_tasks(user: Annotated[User, Depends(require_perm("logs.view"))],
                     db: DbSession,
                     limit: Annotated[int, Query(ge=1, le=100)] = 20, attention_only: bool = False) -> dict:
    """只读查询本实例推送任务。异常筛选在截取最近记录之前执行。"""
    try:
        return push_task_history(db, limit, attention_only)
    except Exception as exc:
        logger.exception("读取推送执行记录失败")
        raise HTTPException(500, "读取推送执行记录失败，请稍后重试") from exc


@router.get("/api/admin/pan/self-check", response_model=None)
def admin_pan_self_check(user_id: int | None = None, *,
                         user: Annotated[User, Depends(require_perm("logs.view"))],
                         db: DbSession) -> dict:
    """只读检查清理作业、盘容量、资源库复用、百度清单和配置。

    省略 `user_id` 时检查当前管理员。判据与定时自检相同，执行时间由 `pan_self_check_cron` 配置。
    """
    from app.services.pan_self_check import run_checks
    from config.settings import get_settings

    return run_checks(db, int(user_id or user.id), get_settings())


@router.get("/api/admin/users", response_model=None)
def admin_users(q: str = "", *,
                user: Annotated[User, Depends(require_perm("users.view"))], db: DbSession) -> list[dict]:
    return admin_svc.list_users(db, q)


@router.post("/api/admin/users/{user_id}/toggle", response_model=None)
def admin_users_toggle(user_id: int,
                       user: Annotated[User, Depends(require_perm("users.toggle"))], db: DbSession) -> dict:
    try:
        res = admin_svc.toggle_user(db, user_id, operator=user)
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    if res is None:
        raise HTTPException(404, "用户不存在")
    admin_svc.log_admin(db, user, "toggle_user", f"user#{user_id}", f"enabled={res['enabled']}")
    return res


@router.delete("/api/admin/users/{user_id}", response_model=None)
def admin_users_del(user_id: int,
                    user: Annotated[User, Depends(require_perm("users.delete"))], db: DbSession) -> dict[str, bool]:
    if user_id == user.id:
        raise HTTPException(400, "不能删除自己")
    ok = admin_svc.delete_user(db, user_id)
    if not ok:
        raise HTTPException(404, "用户不存在")
    admin_svc.log_admin(db, user, "delete_user", f"user#{user_id}")
    return {"deleted": True}


@router.get("/api/admin/logins", response_model=None)
def admin_logins(user: Annotated[User, Depends(require_perm("logs.view"))], db: DbSession) -> list[dict]:
    return admin_svc.list_logins(db)


@router.get("/api/admin/logs", response_model=None)
def admin_logs(user: Annotated[User, Depends(require_perm("logs.view"))], db: DbSession) -> list[dict]:
    return admin_svc.list_admin_logs(db)


@router.get("/api/admin/config", response_model=None)
def admin_config(user: Annotated[User, Depends(require_perm("config.view"))], db: DbSession) -> list[dict]:
    return admin_svc.config_get(db)


@router.put("/api/admin/config/{key}", response_model=None)
def admin_config_set(key: str, body: ConfigIn,
                     user: Annotated[User, Depends(require_perm("config.set"))], db: DbSession) -> dict[str, str]:
    admin_svc.config_set(db, key, body.value)
    admin_svc.log_admin(db, user, "set_config", key, body.value)
    return {"key": key, "value": body.value}


@router.get("/api/admin/export/users")
def admin_export_users(user: Annotated[User, Depends(require_perm("data.export"))], db: DbSession) -> PlainTextResponse:
    return PlainTextResponse(admin_svc.export_users(db), media_type="text/csv")


@router.get("/api/admin/export/alerts")
def admin_export_alerts(user: Annotated[User, Depends(require_perm("data.export"))], db: DbSession) -> PlainTextResponse:
    return PlainTextResponse(admin_svc.export_alerts(db), media_type="text/csv")


@router.get("/api/admin/users/{user_id}", response_model=None)
def admin_user_detail(user_id: int,
                      user: Annotated[User, Depends(require_perm("users.view"))], db: DbSession) -> dict:
    detail = admin_svc.user_detail(db, user_id)
    if detail is None:
        raise HTTPException(404, "用户不存在")
    return detail


@router.post("/api/admin/import/users", response_model=None)
def admin_import_users(body: dict,
                       user: Annotated[User, Depends(require_perm("users.import"))], db: DbSession) -> dict:
    text = str(body.get("text", ""))
    res = admin_svc.import_users(db, text)
    admin_svc.log_admin(db, user, "import_users", f"created={res['created']} skipped={res['skipped']}")
    return res


@router.get("/api/admin/data/{section}", response_model=None)
def admin_data(section: str, user_id: int | None = None, limit: int = 50, *,
               user: Annotated[User, Depends(require_perm("data.view"))], db: DbSession) -> list[dict]:
    return admin_svc.data_browse(db, section, user_id, limit)


@router.get("/api/admin/categories", response_model=None)
def admin_categories(user: Annotated[User, Depends(require_perm("dashboard.view"))], db: DbSession) -> list[dict]:
    return admin_svc.category_dist(db)


@router.get("/api/admin/runs/failed", response_model=None)
def admin_runs_failed(user: Annotated[User, Depends(require_perm("logs.view"))], db: DbSession) -> list[dict]:
    return admin_svc.failed_runs(db)


@router.get("/api/admin/alert-trend")
def admin_alert_trend(user: Annotated[User, Depends(require_perm("dashboard.view"))],
                      db: DbSession, days: int = 30) -> list[dict]:
    try:
        return admin_svc.alert_trend(db, days)
    except Exception as exc:
        logger.exception("读取告警趋势失败")
        raise HTTPException(500, "读取告警趋势失败，请稍后重试") from exc


@router.get("/api/admin/category-pie", response_model=None)
def admin_category_pie(user: Annotated[User, Depends(require_perm("dashboard.view"))], db: DbSession) -> dict:
    return admin_svc.category_pie(db)


@router.post("/api/admin/runs/{run_id}/retry", response_model=None)
def admin_run_retry(run_id: str, user: Annotated[User, Depends(require_perm("users.toggle"))], db: DbSession) -> dict:
    res = admin_svc.retry_run(db, run_id)
    admin_svc.log_admin(db, user, "retry_run", run_id, "ok" if res.get("ok") else str(res.get("msg", "")))
    return res
