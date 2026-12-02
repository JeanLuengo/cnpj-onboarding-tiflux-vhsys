import logging
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from src.auth.deps import require_permission, require_user
from src.auth.audit import log_action
from src.auth.permissions import (
    PERMISSION_CADASTRAR,
    PERMISSION_CONSULTAR,
    PERMISSION_EMPRESAS_INATIVAS,
    PERMISSION_INATIVAR,
)
from src.security import CsrfMiddleware, SecurityHeadersMiddleware, safe_error_message, validate_security_settings
from src.auth.local import RememberMeMiddleware
from src.auth.router import build_auth_router
from src.config import get_settings
from src.hub.store import get_hub_db
from src.integrations.tiflux_client import TifluxApiError
from src.billing import build_billing_router
from src.documents import build_documents_router
from src.quotes import build_quotes_router
from src.debug_reports import build_debug_reports_router
from src.hub.webhooks import build_webhooks_router
from src.orchestrator import (
    OrchestratorError,
    execute_inactivate,
    fetch_consult_detail,
    fetch_tiflux_catalog,
    integrate_company,
    integration_failure_message,
    preview_cnpj,
    preview_consult_client,
    preview_inactivate_client,
    scan_dormant_clients,
    update_consult_tiflux_bindings,
)
from src.stats import compute_stats

load_dotenv()

settings = get_settings()
validate_security_settings(settings)


def _configure_app_logging(level_name: str) -> None:
    """src.* no journal. Não cria handler se o uvicorn já configurou o root."""
    level = getattr(logging, level_name.strip().upper(), logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO
    logging.getLogger("src").setLevel(level)
    root = logging.getLogger()
    if root.handlers:
        if root.level == logging.NOTSET or root.level > level:
            root.setLevel(level)
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    root.addHandler(handler)
    root.setLevel(level)


_configure_app_logging(settings.log_level)
# Bootstrap hub.db (schema docs/hub/schema/hub_v1.sql) — P0.4
get_hub_db(settings)

app = FastAPI(
    title="CNPJ Onboarding",
    version="1.4.0",
)

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RememberMeMiddleware)
app.add_middleware(CsrfMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    same_site="lax",
    https_only=settings.app_base_url.startswith("https://"),
    max_age=settings.session_idle_hours * 3600,
)

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT_DIR / "static"
FRONTEND_DIST = ROOT_DIR / "frontend" / "dist"


def _spa_dev() -> bool:
    """True só no `npm run dev:local` (scripts/dev-api.cjs). Produção e pytest não setam."""
    return os.getenv("APP_SPA_DEV", "").strip().lower() in {"1", "true", "yes"}


def _vite_origin(request: Request | None) -> str:
    override = os.getenv("APP_VITE_ORIGIN", "").strip().rstrip("/")
    if override:
        return override
    host = (request.headers.get("host") if request else "") or "127.0.0.1:8000"
    hostname = host.split(":")[0] or "127.0.0.1"
    if hostname not in {"127.0.0.1", "localhost", "::1"}:
        hostname = "127.0.0.1"
    return f"http://{hostname}:5173"


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

if not _spa_dev() and (FRONTEND_DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="frontend-assets")

app.include_router(build_auth_router())
app.include_router(build_quotes_router())
app.include_router(build_billing_router())
app.include_router(build_documents_router())
app.include_router(build_debug_reports_router())
app.include_router(build_webhooks_router())


def _parse_id_list(value: Any) -> list[int]:
    if not isinstance(value, list):
        return []
    result: list[int] = []
    for item in value:
        try:
            result.append(int(item))
        except (TypeError, ValueError):
            continue
    return result


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _spa_index(request: Request | None = None) -> FileResponse | HTMLResponse | RedirectResponse:
    if _spa_dev():
        path = request.url.path if request else "/"
        query = f"?{request.url.query}" if request and request.url.query else ""
        target = f"{_vite_origin(request)}{path}{query}"
        return RedirectResponse(url=target, status_code=307)
    index = FRONTEND_DIST / "index.html"
    if index.is_file():
        return FileResponse(index)
    return HTMLResponse(
        "Frontend build ausente. Produção: cd frontend && npm run build. Dev: use http://127.0.0.1:5173",
        status_code=503,
    )


def _skip_spa_html(path: str) -> bool:
    if path in {"/health", "/openapi.json", "/docs", "/redoc"}:
        return True
    return path.startswith(("/static/", "/assets/", "/webhooks/", "/docs/", "/redoc/", "/auth/"))


class SpaHtmlNavigationMiddleware(BaseHTTPMiddleware):
    """Deploy: GET com Accept text/html serve o SPA; fetch JSON da API segue intacto."""

    async def dispatch(self, request: Request, call_next):
        accept = (request.headers.get("accept") or "").lower()
        html_nav = request.method == "GET" and "text/html" in accept
        path = request.url.path
        serve_spa = html_nav and not _skip_spa_html(path)
        if serve_spa:
            return _spa_index(request)
        return await call_next(request)


app.add_middleware(SpaHtmlNavigationMiddleware)


@app.get("/", response_class=HTMLResponse, response_model=None)
async def index(request: Request):
    return _spa_index(request)


@app.post("/preview")
async def preview(
    request: Request,
    cnpj: str = Form(default=""),
    _user: dict = Depends(require_permission(PERMISSION_CADASTRAR)),
):
    raw = cnpj.strip()
    if not raw and "application/json" in request.headers.get("content-type", ""):
        body = await request.json()
        raw = str(body.get("cnpj", "")).strip()

    if not raw:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "CNPJ é obrigatório."},
        )

    try:
        result = await preview_cnpj(raw, get_settings())
        return JSONResponse(content=result.to_dict())
    except OrchestratorError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"success": False, "error": safe_error_message(exc), "cnpj": raw},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": safe_error_message(exc), "cnpj": raw},
        )


@app.post("/integrar")
async def integrar(request: Request, user: dict = Depends(require_permission(PERMISSION_CADASTRAR))):
    content_type = request.headers.get("content-type", "")

    if "application/json" in content_type:
        body = await request.json()
        company_data = body.get("company") or body
        desk_ids = _parse_id_list(body.get("desk_ids"))
        technical_group_ids = _parse_id_list(body.get("technical_group_ids"))
        override_inactive = bool(body.get("override_inactive_registration"))
        raw_targets = body.get("targets")
        targets = [str(t) for t in raw_targets] if isinstance(raw_targets, list) else None
        raw_cnpj = str(company_data.get("cnpj_digits") or company_data.get("cnpj") or "")
    else:
        form = await request.form()
        raw_cnpj = str(form.get("cnpj", "")).strip()
        company_data = {
            "cnpj_digits": raw_cnpj,
            "trade_name": form.get("trade_name"),
            "legal_name": form.get("legal_name"),
            "phone": form.get("phone"),
            "email": form.get("email"),
            "status_active": form.get("status_active") in ("true", "on", "1"),
            "registration_status": str(form.get("registration_status") or "").strip().upper(),
            "address": {
                "street": form.get("street"),
                "number": form.get("number"),
                "complement": form.get("complement"),
                "district": form.get("district"),
                "city": form.get("city"),
                "state": form.get("state"),
                "zip_code": form.get("zip_code"),
            },
        }
        desk_ids = _parse_id_list(form.getlist("desk_ids"))
        technical_group_ids = _parse_id_list(form.getlist("technical_group_ids"))
        override_inactive = form.get("override_inactive_registration") in ("true", "on", "1")

    if not raw_cnpj and not company_data.get("cnpj_digits"):
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "CNPJ é obrigatório."},
        )

    try:
        result = await integrate_company(
            company_data,
            desk_ids=desk_ids,
            technical_group_ids=technical_group_ids,
            settings=get_settings(),
            override_inactive_registration=override_inactive,
            targets=targets,
        )
    except OrchestratorError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"success": False, "error": str(exc)},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": safe_error_message(exc)},
        )

    payload = result.to_dict()
    if result.all_duplicates:
        payload["error"] = "Cliente já cadastrado nos sistemas selecionados."
        status = 409
    elif result.success:
        status = 200
        log_action(
            request,
            action="integrar",
            resource=str(raw_cnpj or company_data.get("cnpj_digits") or ""),
            detail={"success": True, "targets": targets},
            user=user,
        )
    elif result.partial:
        status = 207
        log_action(
            request,
            action="integrar.partial",
            resource=str(raw_cnpj or company_data.get("cnpj_digits") or ""),
            detail={"partial": True},
            user=user,
        )
    else:
        status = 502
        payload["error"] = integration_failure_message(result)

    return JSONResponse(status_code=status, content=payload)


async def _inativar_preview_handler(request: Request):
    raw = ""
    if "application/json" in request.headers.get("content-type", ""):
        body = await request.json()
        raw = str(body.get("query", "")).strip()
    else:
        form = await request.form()
        raw = str(form.get("query", "")).strip()

    if not raw:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "Informe CNPJ ou nome para buscar."},
        )

    try:
        result = await preview_inactivate_client(raw, get_settings())
        return JSONResponse(content=result.to_dict())
    except OrchestratorError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"success": False, "error": str(exc), "query": raw},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": safe_error_message(exc), "query": raw},
        )


@app.post("/inativar/preview")
async def inativar_preview(
    request: Request,
    _user: dict = Depends(require_permission(PERMISSION_INATIVAR)),
):
    return await _inativar_preview_handler(request)


@app.post("/excluir/preview")
async def excluir_preview(
    request: Request,
    _user: dict = Depends(require_permission(PERMISSION_INATIVAR)),
):
    return await _inativar_preview_handler(request)


async def _inativar_execute_handler(request: Request, user: dict | None = None):
    if "application/json" not in request.headers.get("content-type", ""):
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "Use JSON no corpo da requisição."},
        )

    body = await request.json()
    raw_query = str(body.get("query", "")).strip()
    tiflux_id = _optional_int(body.get("tiflux_client_id"))

    if not raw_query:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "Campo query é obrigatório."},
        )

    try:
        result = await execute_inactivate(raw_query, get_settings(), tiflux_client_id=tiflux_id)
    except OrchestratorError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"success": False, "error": str(exc)},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": safe_error_message(exc)},
        )

    payload = result.to_dict()
    status = 200 if result.success else 502
    if result.success and user:
        log_action(
            request,
            action="inativar",
            resource=raw_query,
            detail={"tiflux_client_id": tiflux_id},
            user=user,
        )
    return JSONResponse(status_code=status, content=payload)


@app.post("/inativar")
async def inativar_cliente(
    request: Request,
    user: dict = Depends(require_permission(PERMISSION_INATIVAR)),
):
    return await _inativar_execute_handler(request, user)


@app.post("/excluir")
async def excluir_cliente(
    request: Request,
    user: dict = Depends(require_permission(PERMISSION_INATIVAR)),
):
    return await _inativar_execute_handler(request, user)


@app.post("/consulta/preview")
async def consulta_preview(
    request: Request,
    _user: dict = Depends(require_permission(PERMISSION_CONSULTAR)),
):
    raw = ""
    if "application/json" in request.headers.get("content-type", ""):
        body = await request.json()
        raw = str(body.get("query", "")).strip()
    else:
        form = await request.form()
        raw = str(form.get("query", "")).strip()

    if not raw:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "Informe CNPJ ou nome para buscar."},
        )

    try:
        result = await preview_consult_client(raw, get_settings())
        return JSONResponse(content=result.to_dict())
    except OrchestratorError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"success": False, "error": str(exc), "query": raw},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": safe_error_message(exc), "query": raw},
        )


@app.post("/consulta/detalhe")
async def consulta_detalhe(
    request: Request,
    user: dict = Depends(require_permission(PERMISSION_CONSULTAR)),
):
    if "application/json" not in request.headers.get("content-type", ""):
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "Use JSON no corpo da requisição."},
        )

    body = await request.json()
    raw_query = str(body.get("query", "")).strip()
    tiflux_id = _optional_int(body.get("tiflux_client_id"))
    vhsys_id = _optional_int(body.get("vhsys_client_id"))

    if not raw_query:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "Campo query é obrigatório."},
        )

    try:
        result = await fetch_consult_detail(
            raw_query,
            get_settings(),
            tiflux_client_id=tiflux_id,
            vhsys_client_id=vhsys_id,
        )
    except OrchestratorError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"success": False, "error": str(exc)},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": safe_error_message(exc)},
        )

    payload = result.to_dict()
    status = 200 if result.success else 502
    if result.success:
        log_action(
            request,
            action="consulta.detalhe",
            resource=raw_query,
            detail={"tiflux_client_id": tiflux_id, "vhsys_client_id": vhsys_id},
            user=user,
        )
    return JSONResponse(status_code=status, content=payload)


@app.get("/consulta/tiflux/opcoes")
async def consulta_tiflux_opcoes(_user: dict = Depends(require_permission(PERMISSION_CONSULTAR))):
    try:
        catalog = await fetch_tiflux_catalog(get_settings())
        return JSONResponse(content={"success": True, **catalog})
    except OrchestratorError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"success": False, "error": str(exc)},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": safe_error_message(exc)},
        )


@app.post("/consulta/tiflux/vinculos")
async def consulta_tiflux_vinculos(
    request: Request,
    _user: dict = Depends(require_permission(PERMISSION_CONSULTAR)),
):
    if "application/json" not in request.headers.get("content-type", ""):
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "Use JSON no corpo da requisição."},
        )

    body = await request.json()
    client_id = _optional_int(body.get("tiflux_client_id"))
    desk_ids = _parse_id_list(body.get("desk_ids"))
    technical_group_ids = _parse_id_list(body.get("technical_group_ids"))

    if client_id is None:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "Informe tiflux_client_id."},
        )

    try:
        profile = await update_consult_tiflux_bindings(
            client_id,
            desk_ids,
            technical_group_ids,
            get_settings(),
        )
        return JSONResponse(
            content={
                "success": True,
                "tiflux": {"success": True, "data": profile},
            },
        )
    except OrchestratorError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"success": False, "error": str(exc)},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": safe_error_message(exc)},
        )


def _dormant_error_response(exc: Exception) -> tuple[int, dict[str, Any]]:
    if isinstance(exc, OrchestratorError):
        return exc.status_code, {"success": False, "error": str(exc)}
    if isinstance(exc, TifluxApiError):
        return exc.status_code or 502, {"success": False, "error": str(exc)}
    return 500, {"success": False, "error": safe_error_message(exc)}


@app.get("/relatorio/empresas-inativas")
async def relatorio_empresas_inativas(
    request: Request,
    months: int = 24,
    limit: int = 0,
    user: dict = Depends(require_permission(PERMISSION_EMPRESAS_INATIVAS)),
):
    try:
        result = await scan_dormant_clients(get_settings(), months=months, limit=limit)
        log_action(
            request,
            action="relatorio.empresas_inativas",
            resource="dormant",
            detail={"months": months, "limit": limit, "count": len(result.clients)},
            user=user,
        )
        return JSONResponse(content=result.to_dict())
    except (OrchestratorError, TifluxApiError, Exception) as exc:
        status, payload = _dormant_error_response(exc)
        return JSONResponse(status_code=status, content=payload)


@app.get("/relatorio/empresas-inativas/stream")
async def relatorio_empresas_inativas_stream(
    request: Request,
    months: int = 24,
    limit: int = 0,
    user: dict = Depends(require_permission(PERMISSION_EMPRESAS_INATIVAS)),
):
    import asyncio
    import contextlib
    import json

    queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

    async def on_progress(payload: dict[str, Any]) -> None:
        await queue.put(("progress", payload))

    async def run_scan() -> None:
        try:
            result = await scan_dormant_clients(
                get_settings(),
                months=months,
                limit=limit,
                on_progress=on_progress,
            )
            await queue.put(("done", result.to_dict()))
            log_action(
                request,
                action="relatorio.empresas_inativas.stream",
                resource="dormant",
                detail={"months": months, "limit": limit, "count": len(result.clients)},
                user=user,
            )
        except Exception as exc:
            status, payload = _dormant_error_response(exc)
            await queue.put(("error", {**payload, "status": status}))

    async def event_stream():
        task = asyncio.create_task(run_scan())
        try:
            while True:
                kind, payload = await queue.get()
                yield f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                if kind in ("done", "error"):
                    break
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/stats")
async def stats(_user: dict = Depends(require_user)):
    try:
        result = await compute_stats(get_settings())
        return JSONResponse(content=result)
    except OrchestratorError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"success": False, "error": str(exc)},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": safe_error_message(exc)},
        )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "app": "CNPJ Onboarding", "version": "1.4.0"}


@app.get("/{full_path:path}", response_class=HTMLResponse, response_model=None)
async def spa_fallback(request: Request, full_path: str):
    if full_path.startswith(
        ("api/", "auth/", "static/", "assets/", "webhooks/", "orcamentos/", "faturamento/")
    ):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    return _spa_index(request)
