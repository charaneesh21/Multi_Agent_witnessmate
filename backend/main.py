"""backend/main.py
FastAPI application entry point.

Run with:
    uvicorn backend.main:app --reload --port 8000

Portals (served as static sites):
    http://localhost:8000/employee/   →  Employee login + dashboard
    http://localhost:8000/admin/        →  Admin dashboard

API:
    http://localhost:8000/api/auth/*
    http://localhost:8000/api/employee/*
    http://localhost:8000/api/admin/*
    http://localhost:8000/docs        →  Swagger UI
"""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import yaml
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from backend.database.connection import init_db
from backend.middleware.ai_gateway import AIGatewayMiddleware
from backend.middleware.allowed_websites import AllowedWebsitesMiddleware
from backend.routers import auth as auth_router
from backend.routers import admin as admin_router
from backend.routers import employee as employee_router
from config.settings import get_settings, split_list
from governance.gateway import AIUnavailable
from governance.policy import PolicyBlocked
from governance.tracing import setup_tracing, shutdown_tracing

_settings = get_settings()
_FRONTEND = Path(__file__).parent.parent / "frontend"


# ---------------------------------------------------------------------------
# Startup / shutdown
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    setup_tracing(_settings.otel_mode, _settings.otel_exporter_otlp_endpoint)
    yield
    # In a thread, because sending the last spans can take a few seconds
    await asyncio.to_thread(shutdown_tracing)


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Multi-Agent System",
    description="Employee portal + CEO intelligence dashboard backed by Groq agents.",
    version="1.0.0",
    lifespan=lifespan,
    swagger_ui_parameters={"persistAuthorization": True},
)


# ---------------------------------------------------------------------------
# Swagger Bearer Auth button
# ---------------------------------------------------------------------------
def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    schema["components"]["securitySchemes"] = {
        "BearerAuth": {
            "type": "http",
            "scheme": "bearer",
        }
    }
    for path in schema["paths"].values():
        for method in path.values():
            method["security"] = [{"BearerAuth": []}]
    app.openapi_schema = schema
    return schema

app.openapi = custom_openapi


# ---------------------------------------------------------------------------
# Governance: a blocked agent action becomes a clear 403 instead of a 500
# ---------------------------------------------------------------------------
@app.exception_handler(PolicyBlocked)
async def policy_blocked_handler(_request: Request, _exc: PolicyBlocked):
    return JSONResponse(
        status_code=403,
        content={"detail": "This action was blocked by the AI governance policy."},
    )


@app.exception_handler(AIUnavailable)
async def ai_unavailable_handler(_request: Request, _exc: AIUnavailable):
    return JSONResponse(
        status_code=503,
        content={
            "detail": "The AI service is unavailable or busy right now. "
            "Please try again in a few minutes."
        },
    )


# ---------------------------------------------------------------------------
# Middleware: code that every request passes through. The LAST one added runs
# FIRST, so read this list from the bottom up:
#   real visitor IP -> website allowed? -> CORS headers -> rate limits -> the app
# ---------------------------------------------------------------------------
def _load_config() -> dict:
    with open(_settings.active_template_path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


app.add_middleware(AIGatewayMiddleware, config=_load_config())

_allowed_origins = split_list(_settings.allowed_origins)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_methods=["GET", "POST", "PATCH"],
    allow_headers=["Authorization", "Content-Type"],
)
app.add_middleware(AllowedWebsitesMiddleware, allowed_origins=_allowed_origins)

# Behind Nginx every visitor seems to have Nginx's IP. Nginx puts the real one in
# the X-Forwarded-For header, which we believe only when Nginx itself sent it.
_trusted_proxies = split_list(_settings.trusted_proxies)
if _trusted_proxies:
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=_trusted_proxies)


# ---------------------------------------------------------------------------
# API routers
# ---------------------------------------------------------------------------
app.include_router(auth_router.router)
app.include_router(employee_router.router)
app.include_router(admin_router.router)


# ---------------------------------------------------------------------------
# Static frontends
# ---------------------------------------------------------------------------

app.mount(
    "/employee/register",
    StaticFiles(directory=str(_FRONTEND / "employee" / "register"), html=True),
    name="employee-register",
)
app.mount(
    "/employee",
    StaticFiles(directory=str(_FRONTEND / "employee"), html=True),
    name="employee-portal",
)
app.mount(
    "/admin",
    StaticFiles(directory=str(_FRONTEND / "admin"), html=True),
    name="admin-dashboard",
)

app.mount(
    "/register",
    StaticFiles(directory=str(_FRONTEND / "register"), html=True),
    name="register",
)


# ---------------------------------------------------------------------------
# Utility endpoints
# ---------------------------------------------------------------------------
@app.get("/health", tags=["meta"])
async def health():
    return {"status": "ok", "version": "1.0.0"}


@app.get("/", tags=["meta"])
async def root():
    return {
        "employee_portal": "/employee/",
        "admin_dashboard": "/admin/",
        "register": "/register/",
        "api_docs": "/docs",
    }
    
