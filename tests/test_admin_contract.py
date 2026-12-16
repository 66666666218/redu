"""校验后台路由注册及对外参数，无需启动平台服务或访问数据库。"""
from __future__ import annotations

from inspect import getclosurevars

from fastapi import FastAPI
from fastapi.routing import APIRoute

from app.api.admin import router
from app.auth import require_admin
from app.db import get_db

# 用同一方法和相对路径标识一个操作，含 GET 和 DELETE 共用的用户详情路径。
OPERATIONS = {
    None: {"GET me"},
    "dashboard.view": {"GET dashboard", "GET categories", "GET alert-trend", "GET category-pie"},
    "data.view": {"GET insights", "GET data/{section}"},
    "logs.view": {"GET health", "GET push-tasks", "GET pan/self-check", "GET logins", "GET logs", "GET runs/failed"},
    "users.view": {"GET users", "GET users/{user_id}"},
    "users.toggle": {"POST users/{user_id}/toggle", "POST runs/{run_id}/retry"},
    "users.delete": {"DELETE users/{user_id}"},
    "users.import": {"POST import/users"},
    "config.view": {"GET config"},
    "config.set": {"PUT config/{key}"},
    "data.export": {"GET export/users", "GET export/alerts"},
}


def test_registered_admin_dependencies() -> None:
    expected = {f"{verb} /api/admin/{path}": permission for permission, ops in OPERATIONS.items()
                for verb, path in (op.split() for op in ops)}
    registered = {}
    for route in router.routes:
        assert isinstance(route, APIRoute)
        deps = {dep.name: dep for dep in route.dependant.dependencies}
        user = deps["user"]
        if user.call is require_admin:
            assert set(deps) == {"user"}
            permission = None
        else:
            assert set(deps) == {"user", "db"} and deps["db"].call is get_db
            assert [dep.call for dep in user.dependencies] == [require_admin]
            permission = getclosurevars(user.call).nonlocals["perm"]
        for method in route.methods:
            key = f"{method} {route.path}"
            assert key not in registered
            registered[key] = permission
    assert registered == expected


def test_public_request_parameters() -> None:
    app = FastAPI()
    app.include_router(router)
    schema = app.openapi()
    queries = {}
    bodies = {}
    for url, paths in schema["paths"].items():
        for method, definition in paths.items():
            for param in definition.get("parameters", []):
                if param["in"] == "path":
                    assert param["required"] and "{" + param["name"] + "}" in url
                elif param["in"] == "query":
                    assert not param["required"] and method == "get"
                    queries.setdefault(url, {})[param["name"]] = param["schema"].get("default")
                else:
                    assert (param["in"], param["name"]) == ("header", "authorization")
            if body := definition.get("requestBody"):
                assert body["required"]
                bodies[url] = body["content"]["application/json"]["schema"]
    assert queries == {
        "/api/admin/push-tasks": {"limit": 20, "attention_only": False},
        "/api/admin/pan/self-check": {"user_id": None},
        "/api/admin/users": {"q": ""},
        "/api/admin/data/{section}": {"user_id": None, "limit": 50},
        "/api/admin/alert-trend": {"days": 30},
    }
    assert set(bodies) == {"/api/admin/import/users", "/api/admin/config/{key}"}
    assert bodies["/api/admin/import/users"]["type"] == "object"
    assert bodies["/api/admin/config/{key}"]["$ref"] == "#/components/schemas/ConfigIn"
    assert schema["components"]["schemas"]["ConfigIn"]["required"] == ["value"]
