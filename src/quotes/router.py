from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, ValidationError
import httpx

from src.auth.audit import log_action
from src.auth.deps import require_permission
from src.auth.permissions import (
    PERMISSION_APROVAR_ORCAMENTO,
    PERMISSION_CADASTRAR,
    PERMISSION_MANAGE_USERS,
    PERMISSION_ORCAMENTOS,
)
from src.cnpj.validator import normalize_cnpj, validate_cpf
from src.config import get_settings
from src.hub.store import get_hub_db
from src.integrations.tiflux_client import TifluxApiError, TifluxClient
from src.integrations.vhsys_client import (
    VhsysApiError,
    VhsysClient,
    normalize_vhsys_party,
)
from src.orchestrator import (
    IntegrationResult,
    OrchestratorError,
    integrate_company,
    integration_failure_message,
    partial_registration_message,
    preview_cnpj,
    preview_pf,
)
from src.quotes.margin import (
    compute_quote_margin,
    infer_margin_kind_from_product,
    unit_cost_from_product,
)
from src.quotes.schemas import (
    LeadTemperature,
    QuoteModuleTemplateUpdate,
    QuoteModuleTemplateWrite,
    QuoteProposalTemplateUpdate,
    QuoteProposalTemplateWrite,
    QuoteStatus,
    QuoteTemplateUpdate,
    QuoteTemplateWrite,
    QuoteUpdate,
    QuoteWrite,
    QuoteBulkDeleteBody,
    QuoteMarkSentBody,
    QuoteSubmitBody,
    QuoteMonthlyDraftWrite,
    QuoteMonthlySuggestBody,
    QuoteRead,
    QuoteTicketLinkBody,
    QuoteTicketLinkRefreshFailure,
    QuoteTicketLinksRefreshBody,
    QuoteTicketLinksRefreshResult,
    QuoteTicketCreateBody,
    QuoteTicketCreateDefaults,
    TifluxNamedOption,
    TifluxRequestorOption,
    TifluxTicketPreview,
    VhsysCatalogCreateBody,
)
from src.security import safe_error_message
from src.quotes.ticket_link import (
    build_create_ticket_payload,
    build_ticket_preview,
    default_ticket_description,
    default_ticket_title,
    extract_ticket_number,
    option_id,
    option_name,
    pick_default_priority_id,
    unwrap_ticket_payload,
    extract_ticket_activity_at,
    ticket_activity_fingerprint,
)
from src.quotes.pdf_filename import PdfDownloadName, quote_pdf_download_name_from_quote
from src.quotes.send_ticket import QuoteSendError, publish_quote_on_ticket
from src.quotes.sent_tiflux import (
    apply_stage_status_responsible,
    read_quote_pdf_base64,
    simulate_quote_sent_tiflux,
)
from src.quotes.service import (
    QuoteConflictError,
    QuoteNotFoundError,
    QuoteService,
    build_monthly_suggestion,
    stored_pdf_is_current,
)

_logger = logging.getLogger(__name__)


def _sent_field_warnings(summary: dict[str, Any], settings: Any, number: str) -> list[str]:
    warnings: list[str] = []
    if not summary.get("stage_ok"):
        warnings.append(
            f"Estágio '{settings.tiflux_quote_sent_stage_name}' não aplicado no ticket {number}."
        )
    if not summary.get("status_ok"):
        warnings.append(
            f"Status '{settings.tiflux_quote_sent_status_name}' não aplicado no ticket {number}."
        )
    if not summary.get("responsible_ok"):
        name = str(settings.tiflux_quote_sent_responsible_name or "").strip() or "Responsável Comercial"
        warnings.append(f"Responsável '{name}' não aplicado no ticket {number}.")
    return warnings


def _failed_tiflux_summary(exc: TifluxApiError) -> dict[str, Any]:
    return {
        "dry_run": False,
        "applied": False,
        "stage_ok": False,
        "status_ok": False,
        "responsible_ok": False,
        "answer_ok": False,
        "attachment_ok": False,
        "followers_ok": False,
        "errors": [str(exc)],
    }


def _tiflux_http_error(exc: TifluxApiError) -> HTTPException:
    status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
    return HTTPException(status_code=status, detail=str(exc))


def _comercial_desk_id() -> int:
    settings = get_settings()
    desk_id = int(settings.tiflux_desk_comercial_id) if settings.tiflux_desk_comercial_id else 0
    if desk_id < 1:
        raise HTTPException(status_code=503, detail="Mesa Comercial TiFlux não configurada.")
    return desk_id


def _named_option(row: dict[str, Any]) -> TifluxNamedOption | None:
    oid = option_id(row)
    name = option_name(row)
    if oid is None or not name:
        return None
    return TifluxNamedOption(id=oid, name=name)


def _requestor_option(row: dict[str, Any]) -> TifluxRequestorOption | None:
    oid = option_id(row)
    if oid is None:
        return None
    name_raw = row.get("name")
    email_raw = row.get("email")
    name = str(name_raw).strip() if name_raw else None
    email = str(email_raw).strip() if email_raw else None
    return TifluxRequestorOption(id=oid, name=name or None, email=email or None)


def _user_id(user: dict[str, Any]) -> int | None:
    raw = user.get("id")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _service() -> QuoteService:
    return QuoteService(get_hub_db())


def _pdf_download(path: Any, name: PdfDownloadName) -> FileResponse:
    return FileResponse(
        path,
        media_type="application/pdf",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "Content-Disposition": name.content_disposition(),
        },
    )


def _technician_name(quote: Any, user: dict[str, Any]) -> str:
    created_by = getattr(quote, "created_by", None)
    if created_by is not None:
        try:
            from src.auth.store import get_auth_db

            db_user = get_auth_db().get_user_by_id(int(created_by))
            if db_user and (db_user.name or "").strip():
                return db_user.name.strip()
        except Exception:
            pass
    name = str(user.get("name") or "").strip()
    return name or "-"


def _normalize_tiflux_quote_client(row: dict) -> dict[str, Any] | None:
    raw_id = row.get("id")
    try:
        client_id = int(raw_id)
    except (TypeError, ValueError):
        return None
    name = str(row.get("name") or row.get("social") or "").strip()
    cnpj_digits = normalize_cnpj(str(row.get("social_revenue") or ""))
    return {
        "id": client_id,
        "name": name or f"Cliente #{client_id}",
        "cnpj": cnpj_digits if len(cnpj_digits) in {11, 14} else None,
    }


def _map_tiflux_requestor(row: dict[str, Any], *, scope: str) -> dict[str, Any]:
    first = str(row.get("first_name") or "").strip()
    last = str(row.get("last_name") or "").strip()
    composed = f"{first} {last}".strip()
    name = (
        str(row.get("name") or row.get("full_name") or row.get("contact_name") or composed).strip()
        or None
    )
    client = row.get("client") or row.get("company") or {}
    company_name = None
    if isinstance(client, dict):
        company_name = (
            str(client.get("name") or client.get("company_name") or "").strip() or None
        )
    if not company_name:
        company_name = (
            str(row.get("client_name") or row.get("company_name") or "").strip() or None
        )
    raw_id = row.get("id")
    try:
        requestor_id = int(raw_id) if raw_id is not None else None
    except (TypeError, ValueError):
        requestor_id = None
    if requestor_id is not None and requestor_id < 1:
        requestor_id = None
    return {
        "id": requestor_id,
        "name": name,
        "email": str(row.get("email") or "").strip() or None,
        "phone": str(
            row.get("phone")
            or row.get("phone_number")
            or row.get("telephone")
            or row.get("mobile")
            or ""
        ).strip()
        or None,
        "company_name": company_name,
        "scope": scope,
    }


def _tiflux_requestor_key(row: dict[str, Any]) -> str:
    email = str(row.get("email") or "").strip().lower()
    if email:
        return f"e:{email}"
    name = str(row.get("name") or "").strip().lower()
    phone = str(row.get("phone") or "").strip()
    return f"n:{name}|{phone}"


def _tiflux_requestor_matches(row: dict[str, Any], needle: str) -> bool:
    blob = (
        f"{row.get('name') or ''} {row.get('email') or ''} {row.get('phone') or ''} "
        f"{row.get('company_name') or ''}"
    )
    return needle in blob.casefold()


def _dedupe_tiflux_requestors(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        key = _tiflux_requestor_key(row)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


class QuoteClientAddressIn(BaseModel):
    street: str = ""
    number: str = ""
    complement: str = ""
    district: str = ""
    city: str = ""
    state: str = ""
    zip_code: str = ""


class QuoteClientCompanyIn(BaseModel):
    person_type: Literal["PJ", "PF"] = "PJ"
    cnpj_digits: str = ""
    cnpj: str = ""
    legal_name: str = ""
    trade_name: str = ""
    phone: str = ""
    email: str = ""
    status_active: bool = True
    registration_status: str = ""
    address: QuoteClientAddressIn = Field(default_factory=QuoteClientAddressIn)


class QuoteClientPreviewIn(BaseModel):
    person_type: Literal["PJ", "PF"] = "PJ"
    document: str = ""


class QuoteClientRegisterIn(BaseModel):
    company: QuoteClientCompanyIn
    desk_ids: list[int] = Field(default_factory=list)
    technical_group_ids: list[int] = Field(default_factory=list)
    override_inactive_registration: bool = False


class QuoteRequestorCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(min_length=3, max_length=200)
    telephone: str = Field(min_length=1, max_length=40)


def _integration_http_status(result: IntegrationResult) -> int:
    if result.all_duplicates:
        return 409
    if result.success:
        return 207 if result.partial else 200
    return 502


def build_quotes_router() -> APIRouter:
    router = APIRouter(prefix="/orcamentos", tags=["orcamentos"])

    @router.get("/templates")
    async def list_templates(
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        templates = _service().list_templates()
        return {"templates": [t.model_dump() for t in templates]}

    @router.post("/templates", status_code=201)
    async def create_template(
        request: Request,
        body: QuoteTemplateWrite,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        try:
            template = _service().create_template(body)
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.template.create",
            resource=str(template.id),
            detail={"key": template.key, "section": template.section},
            user=user,
        )
        return template.model_dump()

    @router.put("/templates/{template_id}")
    async def update_template(
        request: Request,
        template_id: int,
        body: QuoteTemplateUpdate,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        try:
            template = _service().update_template(template_id, body)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.template.update",
            resource=str(template.id),
            detail={"key": template.key, "section": template.section},
            user=user,
        )
        return template.model_dump()

    @router.delete("/templates/{template_id}", status_code=204)
    async def delete_template(
        request: Request,
        template_id: int,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> None:
        try:
            _service().delete_template(template_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.template.delete",
            resource=str(template_id),
            detail={},
            user=user,
        )

    @router.get("/module-templates")
    async def list_module_templates(
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        templates = _service().list_module_templates()
        return {"templates": [t.model_dump() for t in templates]}

    @router.post("/module-templates", status_code=201)
    async def create_module_template(
        request: Request,
        body: QuoteModuleTemplateWrite,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        try:
            template = _service().create_module_template(body)
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.module_template.create",
            resource=str(template.id),
            detail={"key": template.key},
            user=user,
        )
        return template.model_dump()

    @router.patch("/module-templates/{template_id}")
    async def update_module_template(
        request: Request,
        template_id: int,
        body: QuoteModuleTemplateUpdate,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        try:
            template = _service().update_module_template(template_id, body)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.module_template.update",
            resource=str(template.id),
            detail={"key": template.key},
            user=user,
        )
        return template.model_dump()

    @router.delete("/module-templates/{template_id}", status_code=204)
    async def delete_module_template(
        request: Request,
        template_id: int,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> None:
        try:
            _service().delete_module_template(template_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.module_template.delete",
            resource=str(template_id),
            detail={},
            user=user,
        )

    @router.get("/proposal-templates")
    async def list_proposal_templates(
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        templates = _service().list_proposal_templates()
        return {"templates": [t.model_dump() for t in templates]}

    @router.post("/proposal-templates", status_code=201)
    async def create_proposal_template(
        request: Request,
        body: QuoteProposalTemplateWrite,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        template = _service().create_proposal_template(body)
        log_action(
            request,
            action="orcamento.proposal_template.create",
            resource=str(template.id),
            detail={"name": template.name},
            user=user,
        )
        return template.model_dump()

    @router.patch("/proposal-templates/{template_id}")
    async def update_proposal_template(
        request: Request,
        template_id: int,
        body: QuoteProposalTemplateUpdate,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        try:
            template = _service().update_proposal_template(template_id, body)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.proposal_template.update",
            resource=str(template.id),
            detail={"name": template.name},
            user=user,
        )
        return template.model_dump()

    @router.delete("/proposal-templates/{template_id}", status_code=204)
    async def delete_proposal_template(
        request: Request,
        template_id: int,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> None:
        try:
            _service().delete_proposal_template(template_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.proposal_template.delete",
            resource=str(template_id),
            detail={},
            user=user,
        )

    @router.get("/tiflux/clients")
    async def search_tiflux_clients(
        q: str = Query(default="", max_length=200),
        limit: int = Query(default=20, ge=1, le=50),
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        """Autocomplete clientes TiFlux (CNPJ ou nome) para o passo Cliente do wizard."""
        settings = get_settings()
        if not settings.tiflux_api_token:
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        term = q.strip()
        if len(term) < 2:
            return {"clients": [], "query": term}
        client = TifluxClient(settings)
        try:
            digits = normalize_cnpj(term)
            use_document = len(digits) == 14 or (len(digits) == 11 and validate_cpf(digits))
            if use_document:
                raw = await client.find_matches_by_cnpj(digits, limit=limit)
            else:
                raw = await client.find_by_name(term, limit=limit, active=True)
        except TifluxApiError as exc:
            status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        clients = [c for c in (_normalize_tiflux_quote_client(r) for r in raw) if c is not None]
        return {"clients": clients[:limit], "query": term}

    @router.get("/tiflux/requestors")
    async def search_tiflux_requestors(
        client_id: int = Query(..., ge=1),
        q: str = Query(default="", max_length=200),
        limit: int = Query(default=40, ge=1, le=80),
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        """Solicitantes: primeiro os do cliente; depois matches globais (GET /requestors)."""
        settings = get_settings()
        if not settings.tiflux_api_token:
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        term = q.strip()
        client = TifluxClient(settings)
        try:
            company_raw = await client.get_client_requestors(client_id)
        except TifluxApiError as exc:
            status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        company = _dedupe_tiflux_requestors(
            [_map_tiflux_requestor(row, scope="company") for row in company_raw]
        )
        needle = term.casefold()
        if needle:
            company_hits = [row for row in company if _tiflux_requestor_matches(row, needle)]
        else:
            company_hits = company
        seen = {_tiflux_requestor_key(row) for row in company_hits}
        others: list[dict[str, Any]] = []
        global_raw: list[dict[str, Any]] = []
        if needle:
            try:
                global_raw, global_status = await client.search_requestors(term, limit=limit)
            except TifluxApiError as exc:
                status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
                raise HTTPException(status_code=status, detail=str(exc)) from exc
            if global_status == 403 or not global_raw:
                _logger.warning(
                    "TiFlux GET /requestors sem lista global (status=%s, client_id=%s, q=%r); "
                    "fallback para GET /clients/%s/requestors",
                    global_status,
                    client_id,
                    term,
                    client_id,
                )
            for row in global_raw:
                mapped = _map_tiflux_requestor(row, scope="other")
                if not _tiflux_requestor_matches(mapped, needle):
                    continue
                key = _tiflux_requestor_key(mapped)
                if key in seen:
                    continue
                seen.add(key)
                others.append(mapped)
                if len(company_hits) + len(others) >= limit:
                    break
        contacts = (company_hits + others)[:limit]
        return {"contacts": contacts, "query": term}

    @router.post("/tiflux/clients/{client_id}/requestors")
    async def create_tiflux_client_requestor(
        request: Request,
        client_id: int,
        body: QuoteRequestorCreateIn,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_CADASTRAR)),
    ) -> dict[str, Any]:
        """Cria solicitante no cliente TiFlux e devolve o contato do orçamento."""
        if client_id < 1:
            raise HTTPException(status_code=422, detail="Cliente TiFlux inválido.")
        name = body.name.strip()
        email = body.email.strip()
        telephone = "".join(ch for ch in body.telephone if ch.isdigit())
        if not name:
            raise HTTPException(status_code=422, detail="Nome do contato é obrigatório.")
        if "@" not in email or "." not in email.split("@")[-1]:
            raise HTTPException(status_code=422, detail="E-mail do contato inválido.")
        if len(telephone) < 8:
            raise HTTPException(status_code=422, detail="Telefone do contato inválido.")
        settings = get_settings()
        if not settings.tiflux_api_token:
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        client = TifluxClient(settings)
        try:
            created = await client.create_client_requestor(
                client_id,
                name=name,
                email=email,
                telephone=telephone,
            )
        except TifluxApiError as exc:
            status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        mapped = _map_tiflux_requestor(created, scope="company")
        contact = {
            "name": mapped["name"] or name,
            "email": mapped["email"] or email,
            "phone": mapped["phone"] or telephone,
        }
        log_action(
            request,
            action="orcamento.contato.criar",
            resource=str(client_id),
            detail={"email": contact["email"]},
            user=user,
        )
        return contact

    @router.get("/tiflux/clients/{client_id}/contacts")
    async def list_tiflux_client_contacts(
        client_id: int,
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> list[dict[str, Any]]:
        """Lista solicitantes (contatos) TiFlux do cliente — GET /clients/{id}/requestors."""
        settings = get_settings()
        if not settings.tiflux_api_token:
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        client = TifluxClient(settings)
        try:
            contacts = await client.get_client_requestors(client_id)
        except TifluxApiError as exc:
            status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        result: list[dict[str, Any]] = []
        for c in contacts:
            mapped = _map_tiflux_requestor(c, scope="company")
            result.append({k: mapped[k] for k in ("name", "email", "phone")})
        return result

    @router.get("/tiflux/clients/{client_id}")
    async def get_tiflux_client_contact(
        client_id: int,
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        """E-mail do cliente TiFlux (contacts) — prefill do campo Para no envio."""
        from src.quotes.pdf_parties import _pick_email

        settings = get_settings()
        if not settings.tiflux_api_token:
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        client = TifluxClient(settings)
        try:
            detail = await client.get_by_id(client_id, show_entities=False)
            contacts = await client.get_client_contacts(client_id)
        except TifluxApiError as exc:
            status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        if not detail:
            raise HTTPException(status_code=404, detail="Cliente TiFlux não encontrado.")
        name = str(detail.get("name") or detail.get("social") or "").strip() or None
        email = _pick_email(contacts if isinstance(contacts, list) else []) or None
        # Fallback: campos diretos no cadastro do cliente
        if not email:
            for key in ("email", "email_financial", "email_commercial"):
                raw = str(detail.get(key) or "").strip()
                if raw:
                    email = raw
                    break
        return {"id": client_id, "name": name, "email": email}

    @router.get("/tiflux/tickets")
    async def list_tiflux_tickets(
        client_id: int = Query(..., ge=1),
        limit: int = Query(default=50, ge=1, le=200),
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        settings = get_settings()
        if not settings.tiflux_api_token:
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        desk_id = int(settings.tiflux_desk_comercial_id) if settings.tiflux_desk_comercial_id else 0
        if desk_id < 1:
            raise HTTPException(status_code=503, detail="Mesa Comercial TiFlux não configurada.")
        client = TifluxClient(settings)
        try:
            raw_tickets = await client.list_tickets(
                client_id=client_id,
                desk_id=desk_id,
                limit=limit,
            )
        except TifluxApiError as exc:
            raise _tiflux_http_error(exc) from exc
        previews: list[TifluxTicketPreview] = []
        seen: set[str] = set()
        for raw in raw_tickets:
            ticket = unwrap_ticket_payload(raw) or raw
            if not isinstance(ticket, dict):
                continue
            try:
                preview = TifluxTicketPreview.model_validate(build_ticket_preview(ticket))
            except (TypeError, ValueError, ValidationError):
                continue
            number = preview.ticket_number.strip()
            if not number or number in seen:
                continue
            seen.add(number)
            previews.append(preview)
        previews.sort(key=lambda item: (item.closed, -int(item.ticket_number or 0)))
        return {
            "tickets": [item.model_dump() for item in previews],
            "client_id": client_id,
            "desk_id": desk_id,
        }

    @router.get("/tiflux/tickets/{ticket_number}")
    async def get_tiflux_ticket(
        ticket_number: str,
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        settings = get_settings()
        if not settings.tiflux_api_token:
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        number = ticket_number.strip()
        if not number.isdigit():
            raise HTTPException(status_code=422, detail="Número de ticket inválido.")
        client = TifluxClient(settings)
        try:
            ticket = await client.get_ticket_by_number(number)
        except TifluxApiError as exc:
            raise _tiflux_http_error(exc) from exc
        if ticket is None:
            raise HTTPException(status_code=404, detail="Ticket TiFlux não encontrado.")
        return TifluxTicketPreview.model_validate(build_ticket_preview(ticket)).model_dump()

    @router.post("/refresh-ticket-links")
    async def refresh_ticket_links(
        request: Request,
        body: QuoteTicketLinksRefreshBody,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        settings = get_settings()
        if not settings.tiflux_api_token:
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        svc = _service()
        targets = svc.list_refreshable_ticket_links(body.quote_ids)
        if not targets:
            return QuoteTicketLinksRefreshResult(updated=[], failures=[]).model_dump()

        tiflux = TifluxClient(settings)
        failures: list[QuoteTicketLinkRefreshFailure] = []
        resolved: list[dict[str, Any]] = []

        async with httpx.AsyncClient(timeout=30.0) as http:
            async def _refresh_one(quote: QuoteRead) -> None:
                number = str(quote.tiflux_ticket_number or "").strip()
                try:
                    ticket = await tiflux.get_ticket_by_number(number, http=http)
                except TifluxApiError as exc:
                    _logger.warning(
                        "Falha ao consultar ticket %s do orçamento %s: %s",
                        number,
                        quote.id,
                        exc,
                    )
                    failures.append(
                        QuoteTicketLinkRefreshFailure(
                            quote_id=quote.id,
                            ticket_number=number or None,
                            error=str(exc),
                            status_code=exc.status_code,
                        )
                    )
                    return
                except Exception as exc:  # noqa: BLE001 — lote resiliente
                    _logger.exception(
                        "Erro inesperado ao consultar ticket %s do orçamento %s",
                        number,
                        quote.id,
                    )
                    failures.append(
                        QuoteTicketLinkRefreshFailure(
                            quote_id=quote.id,
                            ticket_number=number or None,
                            error=str(exc),
                            status_code=None,
                        )
                    )
                    return
                if ticket is None:
                    failures.append(
                        QuoteTicketLinkRefreshFailure(
                            quote_id=quote.id,
                            ticket_number=number or None,
                            error="Ticket TiFlux não encontrado.",
                            status_code=404,
                        )
                    )
                    return
                preview = TifluxTicketPreview.model_validate(build_ticket_preview(ticket))
                resolved.append(
                    {
                        "quote_id": quote.id,
                        "link_status": preview.suggested_link_status,
                        "catalog": preview.catalog,
                        "snapshot": preview,
                        "activity_at": extract_ticket_activity_at(ticket),
                        "fingerprint": ticket_activity_fingerprint(ticket),
                    }
                )

            await asyncio.gather(*[_refresh_one(quote) for quote in targets])

        updated = svc.apply_ticket_link_updates(resolved)
        log_action(
            request,
            action="orcamento.ticket.refresh",
            resource="quotes",
            detail={
                "requested": len(body.quote_ids),
                "targets": len(targets),
                "updated": len(updated),
                "failures": len(failures),
            },
            user=user,
        )
        return QuoteTicketLinksRefreshResult(updated=updated, failures=failures).model_dump()

    @router.get("/vhsys/categories")
    async def list_vhsys_categories(
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        """Categorias + subcategorias VHSYS — filtro do catálogo no wizard."""
        settings = get_settings()
        if not settings.vhsys_access_token or not settings.vhsys_secret_access_token:
            raise HTTPException(
                status_code=503,
                detail="Credenciais VHSYS não configuradas.",
            )
        try:
            categories = await VhsysClient(settings).list_catalog_categories()
        except VhsysApiError as exc:
            status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
            if status == 401:
                raise HTTPException(status_code=502, detail="Tokens VHSYS inválidos.") from exc
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return {"categories": categories, "count": len(categories)}

    @router.get("/vhsys/catalog")
    async def search_vhsys_catalog(
        q: str = Query(default="", max_length=200),
        limit: int = Query(
            default=0,
            ge=0,
            le=10_000,
            description="0 = catálogo completo (paginação VHSYS).",
        ),
        category_id: int | None = Query(default=None, ge=1),
        subcategory_id: int | None = Query(default=None, ge=1),
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        """Autocomplete catálogo VHSYS. Default: puxa tudo (paginado no client VHSYS)."""
        settings = get_settings()
        if not settings.vhsys_access_token or not settings.vhsys_secret_access_token:
            raise HTTPException(
                status_code=503,
                detail="Credenciais VHSYS não configuradas.",
            )
        try:
            items = await VhsysClient(settings).search_catalog_items(
                q,
                limit=limit,
                category_id=category_id,
                subcategory_id=subcategory_id,
            )
        except VhsysApiError as exc:
            status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
            if status == 401:
                raise HTTPException(status_code=502, detail="Tokens VHSYS inválidos.") from exc
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return {
            "items": items,
            "query": q.strip(),
            "count": len(items),
            "category_id": category_id,
            "subcategory_id": subcategory_id,
        }

    @router.post("/vhsys/catalog")
    async def create_vhsys_catalog_item(
        request: Request,
        body: VhsysCatalogCreateBody,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        """Via dupla: find-or-create produto/serviço no VHSYS (POST /produtos se novo)."""
        settings = get_settings()
        if not settings.vhsys_access_token or not settings.vhsys_secret_access_token:
            raise HTTPException(
                status_code=503,
                detail="Credenciais VHSYS não configuradas.",
            )
        try:
            item, created = await VhsysClient(settings).find_or_create_catalog_item(
                name=body.name,
                unit_value=body.unit_value,
                tipo_produto=body.tipo_produto,
                unidade_produto=body.unidade_produto,
                id_categoria=body.id_categoria,
                id_subcategoria=body.id_subcategoria,
                cost_value=body.cost_value,
                observacao=body.observacao,
                status_produto=body.status_produto,
                marca=body.marca,
                descricao=body.descricao,
            )
        except VhsysApiError as exc:
            status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
            if status == 401:
                raise HTTPException(status_code=502, detail="Tokens VHSYS inválidos.") from exc
            if status == 422:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            raise HTTPException(status_code=status, detail=str(exc)) from exc

        log_action(
            request,
            action="quotes.vhsys.catalog.create" if created else "quotes.vhsys.catalog.reuse",
            resource=f"vhsys_product:{item.get('id')}",
            detail={
                "name": item.get("name"),
                "created": created,
                "category_id": body.id_categoria,
                "subcategory_id": body.id_subcategoria,
            },
            user=user,
        )
        return {"item": item, "created": created}

    @router.get("/vhsys/parties")
    async def search_vhsys_parties(
        q: str = Query(default="", max_length=200),
        limit: int = Query(default=20, ge=1, le=50),
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        """Autocomplete 'Faturado por' — clientes VHSYS por nome."""
        settings = get_settings()
        if not settings.vhsys_access_token or not settings.vhsys_secret_access_token:
            raise HTTPException(
                status_code=503,
                detail="Credenciais VHSYS não configuradas.",
            )
        term = q.strip()
        if len(term) < 2:
            return {"parties": [], "query": term}
        try:
            raw = await VhsysClient(settings).find_matches_by_name(term, limit=limit)
        except VhsysApiError as exc:
            status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
            if status == 401:
                raise HTTPException(status_code=502, detail="Tokens VHSYS inválidos.") from exc
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        parties = [p for p in (normalize_vhsys_party(r) for r in raw) if p is not None]
        return {"parties": parties[:limit], "query": term}

    @router.get("/vhsys/clients/{client_id}")
    async def get_vhsys_client_contact(
        client_id: int,
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        """Contato do cliente VHSYS — e-mail sugerido para envio do orçamento."""
        settings = get_settings()
        if not settings.vhsys_access_token or not settings.vhsys_secret_access_token:
            raise HTTPException(
                status_code=503,
                detail="Credenciais VHSYS não configuradas.",
            )
        try:
            row = await VhsysClient(settings).get_by_id(client_id)
        except VhsysApiError as exc:
            status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
            if status == 401:
                raise HTTPException(status_code=502, detail="Tokens VHSYS inválidos.") from exc
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        if not row:
            raise HTTPException(status_code=404, detail="Cliente VHSYS não encontrado.")
        email = str(row.get("email_cliente") or "").strip() or None
        name = str(
            row.get("razao_cliente") or row.get("fantasia_cliente") or ""
        ).strip() or None
        return {
            "id": client_id,
            "name": name,
            "email": email,
        }

    @router.post("/clientes/preview")
    async def preview_quote_client(
        body: QuoteClientPreviewIn,
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_CADASTRAR)),
    ) -> JSONResponse:
        """Preview do cadastro no wizard: PJ via BrasilAPI, PF só dedup + mesas."""
        settings = get_settings()
        try:
            if body.person_type == "PF":
                result = await preview_pf(body.document, settings)
            else:
                result = await preview_cnpj(body.document, settings)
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
        return JSONResponse(content=result.to_dict())

    @router.post("/clientes")
    async def register_quote_client(
        request: Request,
        body: QuoteClientRegisterIn,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_CADASTRAR)),
    ) -> JSONResponse:
        """Cadastro TiFlux+VHSYS a partir do wizard. Delega a integrate_company."""
        settings = get_settings()
        company = body.company.model_dump()
        try:
            result = await integrate_company(
                company,
                desk_ids=body.desk_ids,
                technical_group_ids=body.technical_group_ids,
                settings=settings,
                override_inactive_registration=body.override_inactive_registration,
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
        notice = partial_registration_message(result)
        if notice:
            payload["partial_message"] = notice
        status = _integration_http_status(result)
        resource = str(company.get("cnpj_digits") or company.get("cnpj") or "")
        if result.all_duplicates:
            payload["error"] = "Cliente já cadastrado no TiFlux e no VHSYS."
        elif status == 502:
            payload["error"] = integration_failure_message(result)
        if result.success:
            log_action(
                request,
                action="orcamento.cliente.integrar" if status == 200 else "orcamento.cliente.integrar.partial",
                resource=resource,
                detail={
                    "partial": result.partial,
                    "person_type": company.get("person_type"),
                    "tiflux_ok": result.tiflux.success,
                    "vhsys_ok": result.vhsys.success,
                },
                user=user,
            )
        return JSONResponse(status_code=status, content=payload)

    @router.get("")
    async def list_quotes(
        status: QuoteStatus | None = Query(default=None),
        lead_temperature: LeadTemperature | None = Query(default=None),
        client: str | None = Query(default=None, max_length=300),
        number: str | None = Query(default=None, max_length=32),
        date_from: str | None = Query(default=None, max_length=10),
        date_to: str | None = Query(default=None, max_length=10),
        q: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        quotes = _service().list(
            status=status,
            lead_temperature=lead_temperature,
            client=client,
            number=number,
            date_from=date_from,
            date_to=date_to,
            q=q,
            limit=limit,
            offset=offset,
        )
        return {"quotes": [q.model_dump() for q in quotes]}

    @router.post("", status_code=201)
    async def create_quote(
        request: Request,
        body: QuoteWrite,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        quote = _service().create(body, created_by=_user_id(user))
        log_action(
            request,
            action="orcamento.create",
            resource=str(quote.id),
            detail={"status": quote.status, "cnpj": quote.cnpj},
            user=user,
        )
        return quote.model_dump()

    @router.get("/{quote_id}")
    async def get_quote(
        quote_id: int,
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        try:
            quote = _service().get(quote_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return quote.model_dump()

    @router.get("/{quote_id}/ticket-defaults")
    async def get_quote_ticket_defaults(
        quote_id: int,
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        settings = get_settings()
        if not settings.tiflux_api_token:
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        try:
            quote = _service().get(quote_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        client_id = quote.tiflux_client_id
        if client_id is None or int(client_id) < 1:
            raise HTTPException(
                status_code=422,
                detail="Orçamento sem cliente TiFlux. Vincule o cliente no passo 1.",
            )
        desk_id = _comercial_desk_id()
        tiflux = TifluxClient(settings)
        try:
            desk, priorities_raw, requestors_raw = await asyncio.gather(
                tiflux.get_desk(desk_id),
                tiflux.list_desk_priorities(desk_id),
                tiflux.get_client_requestors(int(client_id), limit=40),
            )
        except TifluxApiError as exc:
            raise _tiflux_http_error(exc) from exc
        priorities = [
            item for item in (_named_option(row) for row in priorities_raw) if item is not None
        ]
        requestors = [
            item
            for item in (_requestor_option(row) for row in requestors_raw)
            if item is not None
        ]
        desk_name = None
        if isinstance(desk, dict):
            desk_name = str(desk.get("display_name") or desk.get("name") or "").strip() or None
        defaults = QuoteTicketCreateDefaults(
            desk_id=desk_id,
            desk_name=desk_name,
            client_id=int(client_id),
            client_name=quote.client_name,
            title=default_ticket_title(
                quote_id=quote.id,
                title=quote.title,
            ),
            description=default_ticket_description(
                quote_id=quote.id,
                title=quote.title,
            ),
            priorities=priorities,
            default_priority_id=pick_default_priority_id(priorities_raw),
            requestors=requestors,
            default_requestor_id=requestors[0].id if requestors else None,
        )
        return defaults.model_dump()

    @router.post("/{quote_id}/ticket")
    async def link_quote_ticket(
        request: Request,
        quote_id: int,
        body: QuoteTicketLinkBody,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        settings = get_settings()
        if not settings.tiflux_api_token:
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        svc = _service()
        try:
            svc.get(quote_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        client = TifluxClient(settings)
        try:
            ticket = await client.get_ticket_by_number(body.ticket_number)
        except TifluxApiError as exc:
            raise _tiflux_http_error(exc) from exc
        if ticket is None:
            raise HTTPException(status_code=404, detail="Ticket TiFlux não encontrado.")
        preview = TifluxTicketPreview.model_validate(build_ticket_preview(ticket))
        quote = svc.link_ticket(
            quote_id,
            preview.ticket_number or body.ticket_number,
            catalog=preview.catalog,
            link_status=preview.suggested_link_status,
            snapshot=preview,
        )
        log_action(
            request,
            action="orcamento.ticket.link",
            resource=str(quote.id),
            detail={
                "ticket_number": quote.tiflux_ticket_number,
                "ticket_link_status": quote.ticket_link_status,
            },
            user=user,
        )
        return quote.model_dump()

    @router.post("/{quote_id}/ticket/create")
    async def create_quote_ticket(
        request: Request,
        quote_id: int,
        body: QuoteTicketCreateBody,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        settings = get_settings()
        if not settings.tiflux_api_token:
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        svc = _service()
        try:
            quote = svc.get(quote_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if quote.tiflux_ticket_number:
            raise HTTPException(
                status_code=409,
                detail=f"Orçamento já vinculado ao ticket #{quote.tiflux_ticket_number}.",
            )
        client_id = quote.tiflux_client_id
        if client_id is None or int(client_id) < 1:
            raise HTTPException(
                status_code=422,
                detail="Orçamento sem cliente TiFlux. Vincule o cliente no passo 1.",
            )
        desk_id = _comercial_desk_id()
        payload = build_create_ticket_payload(
            title=body.title,
            description=body.description,
            client_id=int(client_id),
            desk_id=desk_id,
            priority_id=body.priority_id,
            requestor_id=body.requestor_id,
            requestor_name=body.requestor_name,
            requestor_email=body.requestor_email,
        )
        tiflux = TifluxClient(settings)
        try:
            created = await tiflux.create_ticket(payload)
        except TifluxApiError as exc:
            raise _tiflux_http_error(exc) from exc
        ticket = unwrap_ticket_payload(created) or created
        number = extract_ticket_number(ticket) if isinstance(ticket, dict) else None
        if not number:
            raise HTTPException(status_code=502, detail="TiFlux criou o ticket sem número.")
        apply_warnings: list[str] = []
        try:
            summary = await apply_stage_status_responsible(
                number,
                settings,
                client=tiflux,
                ticket=ticket if isinstance(ticket, dict) else None,
            )
        except TifluxApiError as exc:
            apply_warnings.append(
                "Ticket criado, mas estágio/status/responsável não foram aplicados: "
                f"{exc}"
            )
        else:
            apply_warnings.extend(str(item) for item in summary.get("errors") or [])
            if not apply_warnings and not (
                summary.get("stage_ok") and summary.get("status_ok") and summary.get("responsible_ok")
            ):
                apply_warnings.extend(_sent_field_warnings(summary, settings, number))
        if isinstance(ticket, dict) and ticket.get("is_closed") is not None:
            preview_source = ticket
        else:
            try:
                fetched = await tiflux.get_ticket_by_number(number)
            except TifluxApiError as exc:
                raise _tiflux_http_error(exc) from exc
            if fetched is None:
                raise HTTPException(status_code=502, detail="Ticket criado, mas não foi possível consultá-lo.")
            preview_source = fetched
        preview = TifluxTicketPreview.model_validate(build_ticket_preview(preview_source))
        linked = svc.link_ticket(
            quote_id,
            preview.ticket_number or number,
            catalog=preview.catalog,
            link_status=preview.suggested_link_status,
            snapshot=preview,
        )
        log_action(
            request,
            action="orcamento.ticket.create",
            resource=str(linked.id),
            detail={
                "ticket_number": linked.tiflux_ticket_number,
                "ticket_link_status": linked.ticket_link_status,
                "desk_id": desk_id,
                "warnings": apply_warnings,
            },
            user=user,
        )
        payload_out = linked.model_dump()
        if apply_warnings:
            payload_out["warnings"] = apply_warnings
        return payload_out

    @router.delete("/{quote_id}/ticket")
    async def unlink_quote_ticket(
        request: Request,
        quote_id: int,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        svc = _service()
        try:
            quote = svc.unlink_ticket(quote_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.ticket.unlink",
            resource=str(quote_id),
            detail={},
            user=user,
        )
        return quote.model_dump()

    @router.put("/{quote_id}")
    async def update_quote(
        request: Request,
        quote_id: int,
        body: QuoteUpdate,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        try:
            quote = _service().update(quote_id, body)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc
        log_action(
            request,
            action="orcamento.update",
            resource=str(quote.id),
            detail={"status": quote.status},
            user=user,
        )
        return quote.model_dump()

    @router.post("/bulk-delete")
    async def bulk_delete_quotes(
        request: Request,
        body: QuoteBulkDeleteBody,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_MANAGE_USERS)),
    ) -> dict[str, Any]:
        try:
            _service().delete_many(body.ids, confirm=body.confirm)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.bulk_delete",
            resource="quotes",
            detail={"ids": body.ids, "confirm": body.confirm},
            user=user,
        )
        return {"deleted": body.ids}

    @router.delete("/{quote_id}", status_code=204)
    async def delete_quote(
        request: Request,
        quote_id: int,
        confirm: bool = Query(False),
        user: dict[str, Any] = Depends(require_permission(PERMISSION_MANAGE_USERS)),
    ) -> None:
        try:
            _service().delete(quote_id, confirm=confirm)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.delete",
            resource=str(quote_id),
            detail={"confirm": confirm},
            user=user,
        )

    @router.post("/{quote_id}/approve")
    async def approve_quote(
        request: Request,
        quote_id: int,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_APROVAR_ORCAMENTO)),
    ) -> dict[str, Any]:
        """Transição status→approved. Outbox quote.approved = O3 (não dispara aqui)."""
        try:
            before = _service().get(quote_id)
            quote = _service().approve(quote_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if before.status != quote.status:
            log_action(
                request,
                action="quote.approve",
                resource=f"quote:{quote.id}",
                detail={"from": before.status, "to": quote.status},
                user=user,
            )
        return quote.model_dump()

    @router.post("/{quote_id}/submit")
    async def submit_quote(
        request: Request,
        quote_id: int,
        body: QuoteSubmitBody,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        """Resposta pública no ticket. Não grava outbox. HUB_DRY_RUN não se aplica."""
        settings = get_settings()
        svc = _service()
        try:
            quote = svc.get(quote_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not settings.tiflux_api_token.strip():
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        if not stored_pdf_is_current(quote, settings):
            from src.quotes.pdf_parties import resolve_pdf_parties

            try:
                issuer, party = await resolve_pdf_parties(quote, settings)
                quote, _path = svc.generate_pdf(
                    quote_id,
                    issuer=issuer,
                    client=party,
                    from_live=True,
                    technician_name=_technician_name(quote, user),
                )
            except QuoteNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except QuoteConflictError as exc:
                raise HTTPException(status_code=409, detail=f"PDF: {exc}") from exc
            except Exception as exc:
                _logger.warning("quote.submit pdf quote_id=%s erro=%s", quote_id, exc)
                raise HTTPException(
                    status_code=409,
                    detail="PDF: Não foi possível gerar o PDF do orçamento",
                ) from exc
        entry, warning = read_quote_pdf_base64(quote.pdf_path, settings)
        if entry is None:
            raise HTTPException(
                status_code=409,
                detail=f"PDF: {warning or 'Não foi possível gerar o PDF do orçamento'}",
            )
        actor = str(user.get("email") or "").strip() or None
        try:
            payload = await publish_quote_on_ticket(
                quote,
                body,
                settings,
                client=TifluxClient(settings),
                svc=svc,
                pdf_base64=entry["base64"],
                actor_email=actor,
                desk_id=int(settings.tiflux_desk_comercial_id or 0),
            )
        except QuoteSendError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        log_action(
            request,
            action="quote.submit",
            resource=f"quote:{quote_id}",
            detail={
                "ticket_number": payload.get("ticket_number"),
                "answer_id": payload.get("answer_id"),
            },
            user=user,
        )
        _logger.info(
            "quote.submit quote_id=%s ticket=%s answer_id=%s",
            quote_id,
            payload.get("ticket_number"),
            payload.get("answer_id"),
        )
        return payload

    @router.post("/{quote_id}/mark-sent", status_code=202)
    async def mark_sent_quote(
        request: Request,
        quote_id: int,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
        body: QuoteMarkSentBody | None = Body(default=None),
    ) -> dict[str, Any]:
        """draft|submitted → sent e associações no TiFlux. Sem answer. Segunda vez: 409."""
        settings = get_settings()
        if not settings.hub_dry_run and not settings.tiflux_api_token.strip():
            raise HTTPException(status_code=503, detail="Credenciais TiFlux não configuradas.")
        svc = _service()
        try:
            quote = svc.mark_sent(quote_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        sent_body = body or QuoteMarkSentBody()
        number = str(quote.tiflux_ticket_number or "").strip()
        token = settings.tiflux_api_token.strip()
        warnings: list[str] = []
        tiflux_error: TifluxApiError | None = None
        if number and token:
            try:
                tiflux = await apply_stage_status_responsible(
                    number,
                    settings,
                    client=TifluxClient(settings),
                )
            except TifluxApiError as exc:
                tiflux_error = exc
                tiflux = _failed_tiflux_summary(exc)
                _logger.warning(
                    "quote.sent tiflux erro quote_id=%s ticket=%s erro=%s",
                    quote_id,
                    number,
                    exc,
                )
        else:
            if not number:
                warnings.append(
                    "Orçamento sem ticket TiFlux vinculado — status/estágio não atualizados"
                )
            tiflux = simulate_quote_sent_tiflux(quote, sent_body, settings)
        tiflux["applied"] = bool(
            tiflux.get("stage_ok") and tiflux.get("status_ok") and tiflux.get("responsible_ok")
        )
        if tiflux_error is None and number and token and not tiflux["applied"]:
            _logger.warning(
                "quote.sent incompleto quote_id=%s ticket=%s stage_ok=%s status_ok=%s responsible_ok=%s",
                quote_id,
                number,
                tiflux.get("stage_ok"),
                tiflux.get("status_ok"),
                tiflux.get("responsible_ok"),
            )
            warnings.extend(_sent_field_warnings(tiflux, settings, number))
        if tiflux_error is None and number and quote.sent_at:
            raw_fp = tiflux.get("activity_fingerprint")
            quote = svc.record_sent_activity(
                quote.id,
                activity_at=quote.sent_at,
                fingerprint=None if raw_fp is None else str(raw_fp),
            )

        log_action(
            request,
            action="quote.sent",
            resource=f"quote:{quote_id}",
            detail={
                "dry_run": settings.hub_dry_run,
                "tiflux": tiflux,
                "warnings": warnings,
            },
            user=user,
        )
        if tiflux_error is not None:
            raise HTTPException(
                status_code=502,
                detail=(
                    "Orçamento marcado como enviado, mas o TiFlux não foi atualizado: "
                    f"{tiflux_error}"
                ),
            )
        payload = quote.model_dump()
        payload["dry_run"] = settings.hub_dry_run
        payload["tiflux"] = tiflux
        if warnings:
            payload["warnings"] = warnings
        return payload

    @router.post("/{quote_id}/mensalidades/sugerir")
    async def suggest_quote_monthly(
        quote_id: int,
        body: QuoteMonthlySuggestBody,
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        settings = get_settings()
        if not settings.vhsys_access_token or not settings.vhsys_secret_access_token:
            raise HTTPException(status_code=503, detail="Credenciais VHSYS não configuradas.")
        try:
            quote = _service().get(quote_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        wanted = set(body.item_ids)
        items = [i for i in quote.items if i.id in wanted]
        if len(items) != len(wanted):
            raise HTTPException(
                status_code=404,
                detail="Mensalidades: alguns quote_items não pertencem ao orçamento.",
            )
        issuer_name = (settings.quote_issuer_name or "EMPRESA EXEMPLO LTDA").strip() or "EMPRESA EXEMPLO LTDA"
        vhsys = VhsysClient(settings)
        allocations = []
        try:
            for item in items:
                product = None
                if item.vhsys_product_id:
                    product = await vhsys.get_product(item.vhsys_product_id)
                if product is None and (item.name or "").strip():
                    found = await vhsys.search_catalog_items(item.name.strip(), limit=20)
                    needle = item.name.strip().casefold()
                    product = next(
                        (p for p in found if str(p.get("name") or "").strip().casefold() == needle),
                        None,
                    )
                alloc = build_monthly_suggestion(
                    item, product, intermediador_name=issuer_name
                )
                allocations.append(alloc.model_dump())
        except VhsysApiError as exc:
            status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
            if status == 401:
                raise HTTPException(status_code=502, detail="Tokens VHSYS inválidos.") from exc
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return {"allocations": allocations}

    @router.put("/{quote_id}/mensalidades", status_code=200)
    async def update_quote_monthly_draft(
        request: Request,
        quote_id: int,
        body: QuoteMonthlyDraftWrite,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        """Atualiza rascunho de mensalidades (validado) no quote (draft)."""
        try:
            updated = _service().update_monthly_draft(quote_id, body)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.mensalidades.draft.update",
            resource=str(quote_id),
            detail={"has_charges": True},
            user=user,
        )
        return updated.model_dump()

    @router.get("/{quote_id}/margem")
    async def get_quote_margin(
        quote_id: int,
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        try:
            quote = _service().get(quote_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        default = get_settings().quote_analyst_hourly_cost
        return compute_quote_margin(quote, default_analyst_hourly_cost=default).model_dump()

    @router.post("/{quote_id}/margem/refresh-costs")
    async def refresh_quote_margin_costs(
        request: Request,
        quote_id: int,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        settings = get_settings()
        if not settings.vhsys_access_token or not settings.vhsys_secret_access_token:
            raise HTTPException(status_code=503, detail="Credenciais VHSYS não configuradas.")
        try:
            quote = _service().get(quote_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        vhsys = VhsysClient(settings)
        costs: dict[int, float | None] = {}
        kinds: dict[int, str | None] = {}
        try:
            for item in quote.items:
                product = None
                if item.vhsys_product_id:
                    product = await vhsys.get_product(item.vhsys_product_id)
                if product is None and (item.name or "").strip():
                    found = await vhsys.search_catalog_items(item.name.strip(), limit=20)
                    needle = item.name.strip().casefold()
                    product = next(
                        (p for p in found if str(p.get("name") or "").strip().casefold() == needle),
                        None,
                    )
                item_id = int(item.id)
                costs[item_id] = unit_cost_from_product(product)
                kinds[item_id] = infer_margin_kind_from_product(
                    product, fallback_name=item.name
                )
        except VhsysApiError as exc:
            status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
            if status == 401:
                raise HTTPException(status_code=502, detail="Tokens VHSYS inválidos.") from exc
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        try:
            updated = _service().apply_item_unit_costs(quote_id, costs, kinds)
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.margem.refresh_costs",
            resource=str(quote_id),
            detail={"items": len(costs)},
            user=user,
        )
        return compute_quote_margin(
            updated, default_analyst_hourly_cost=settings.quote_analyst_hourly_cost
        ).model_dump()

    @router.get("/{quote_id}/versions")
    async def list_quote_versions(
        quote_id: int,
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        versions = _service().list_versions(quote_id)
        return {"versions": [v.model_dump() for v in versions]}

    @router.post("/{quote_id}/versions", status_code=201)
    async def create_quote_version(
        request: Request,
        quote_id: int,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> dict[str, Any]:
        try:
            created_by = _user_id(user)
            version = _service().create_version(quote_id, created_by=created_by)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.version.create",
            resource=str(quote_id),
            detail={"version_number": version.version_number},
            user=user,
        )
        return version.model_dump()

    @router.get("/{quote_id}/versions/{version_id}/pdf")
    async def download_quote_version_pdf(
        quote_id: int,
        version_id: int,
        _user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> FileResponse:
        try:
            version = _service().get_version(quote_id, version_id)
            path = _service().get_version_pdf_file(quote_id, version_id)
            quote = _service().get(quote_id)
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _pdf_download(
            path,
            quote_pdf_download_name_from_quote(quote, version.version_number),
        )

    @router.post("/{quote_id}/pdf")
    async def generate_quote_pdf(
        request: Request,
        quote_id: int,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> FileResponse:
        """Gera PDF local (UUID sob HUB_PDF_DIR) e devolve o arquivo."""
        from src.quotes.pdf_parties import resolve_pdf_parties

        try:
            quote = _service().get(quote_id)
            issuer, client = await resolve_pdf_parties(quote, get_settings())
            quote, path = _service().generate_pdf(
                quote_id,
                issuer=issuer,
                client=client,
                from_live=True,
                technician_name=_technician_name(quote, user),
            )
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        log_action(
            request,
            action="orcamento.pdf",
            resource=str(quote.id),
            detail={"pdf_path": quote.pdf_path},
            user=user,
        )
        return _pdf_download(path, quote_pdf_download_name_from_quote(quote))

    @router.get("/{quote_id}/pdf")
    async def download_quote_pdf(
        quote_id: int,
        user: dict[str, Any] = Depends(require_permission(PERMISSION_ORCAMENTOS)),
    ) -> FileResponse:
        """Regenera PDF (layout atual) e devolve o arquivo."""
        from src.quotes.pdf_parties import resolve_pdf_parties

        try:
            quote = _service().get(quote_id)
            issuer, client = await resolve_pdf_parties(quote, get_settings())
            quote, path = _service().generate_pdf(
                quote_id,
                issuer=issuer,
                client=client,
                from_live=True,
                technician_name=_technician_name(quote, user),
            )
        except QuoteNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuoteConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _pdf_download(path, quote_pdf_download_name_from_quote(quote))

    return router
