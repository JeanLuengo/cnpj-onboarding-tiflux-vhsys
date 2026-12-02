"""Enviar publica a mensagem e o PDF como resposta pública do ticket."""

from __future__ import annotations

import base64
import logging
from typing import Any

from src.config import Settings
from src.integrations.tiflux_client import TifluxApiError, TifluxClient
from src.quotes.schemas import QuoteRead, QuoteSubmitBody
from src.quotes.sent_message import greeting_text
from src.quotes.sent_tiflux import apply_stage_status_responsible, message_to_html
from src.quotes.service import QuoteService
from src.quotes.ticket_link import (
    build_create_ticket_payload,
    build_ticket_preview,
    default_ticket_description,
    default_ticket_title,
    extract_ticket_closed,
    extract_ticket_number,
    pick_default_priority_id,
    unwrap_ticket_payload,
)

logger = logging.getLogger(__name__)


class QuoteSendError(Exception):
    def __init__(self, stage: str, message: str, status: int) -> None:
        self.stage = stage
        self.status = status
        super().__init__(f"{stage}: {message}")


def public_answer_text(quote: QuoteRead, message: str) -> str:
    text = message.strip()
    if text:
        return text
    recipient = quote.recipient_display_name
    lines = [greeting_text(recipient)]
    for item in quote.items:
        lines.append(f"- {item.name} ({item.qty:g}) — {item.total_value:.2f}")
    total = sum(float(item.total_value or 0) for item in quote.items)
    lines.append(f"Total: {total:.2f}")
    return "\n".join(lines)


def extract_ticket_client_id(ticket: dict[str, Any]) -> int | None:
    raw = ticket.get("client_id")
    if raw is None and isinstance(ticket.get("client"), dict):
        raw = ticket["client"].get("id")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def extract_answer_id(payload: dict[str, Any]) -> str | None:
    for key in ("id", "answer_id"):
        raw = payload.get(key)
        if raw is not None and str(raw).strip():
            return str(raw).strip()
    for nest in ("answer", "ticket_answer", "data"):
        node = payload.get(nest)
        if isinstance(node, dict):
            found = extract_answer_id(node)
            if found:
                return found
    return None


def _requestor_pair(ticket: dict[str, Any]) -> tuple[int | None, str]:
    node = ticket.get("requestor")
    if isinstance(node, dict):
        raw_id = node.get("id")
        email = str(node.get("email") or "").strip()
    else:
        raw_id = ticket.get("requestor_id")
        email = str(ticket.get("requestor_email") or "").strip()
    try:
        requestor_id = int(raw_id) if raw_id is not None else None
    except (TypeError, ValueError):
        requestor_id = None
    if requestor_id is not None and requestor_id < 1:
        requestor_id = None
    return requestor_id, email


def _match_requestor(rows: list[dict[str, Any]], email: str) -> int | None:
    wanted = email.strip().casefold()
    for row in rows:
        current = str(row.get("email") or "").strip().casefold()
        if current != wanted:
            continue
        try:
            found = int(row.get("id"))
        except (TypeError, ValueError):
            continue
        if found > 0:
            return found
    return None


async def publish_quote_on_ticket(
    quote: QuoteRead,
    body: QuoteSubmitBody,
    settings: Settings,
    *,
    client: TifluxClient,
    svc: QuoteService,
    pdf_base64: str,
    actor_email: str | None,
    desk_id: int,
) -> dict[str, Any]:
    """Ticket, solicitante, associações e answer. sent_at só depois da answer."""
    ticket, number = await _resolve_ticket(quote, body, settings, client, svc, desk_id)
    if extract_ticket_closed(ticket):
        raise QuoteSendError("ticket", "Chamado fechado.", 409)

    await _ensure_requestor(client, ticket, number, body.to, quote)
    try:
        summary = await apply_stage_status_responsible(
            number,
            settings,
            client=client,
            ticket=ticket,
        )
    except TifluxApiError as exc:
        raise QuoteSendError("associações", str(exc), 502) from exc
    if not summary.get("stage_ok") or not summary.get("status_ok"):
        detail = "; ".join(str(item) for item in summary.get("errors") or []) or (
            "Estágio ou status não aplicado."
        )
        raise QuoteSendError("associações", detail, 502)

    text = public_answer_text(quote, body.message)
    filename = f"Orcamento-M{quote.id}.pdf"
    try:
        posted = await client.create_ticket_answer(
            number,
            answer=message_to_html(text),
            files=[(filename, base64.b64decode(pdf_base64), "application/pdf")],
        )
    except TifluxApiError as exc:
        raise QuoteSendError("resposta", f"Falha ao publicar a resposta: {exc}", 502) from exc
    except Exception as exc:
        logger.warning("quote.submit answer ticket=%s erro=%s", number, exc)
        raise QuoteSendError("resposta", f"Falha ao publicar a resposta: {exc}", 502) from exc

    answer_id = extract_answer_id(posted) if isinstance(posted, dict) else None
    saved = svc.record_ticket_reply(
        quote.id,
        ticket_number=number,
        answer_id=answer_id,
        actor_email=actor_email,
        client_email=body.to,
        message=text,
    )
    payload = saved.model_dump()
    payload["ticket_number"] = number
    payload["answer_id"] = answer_id
    return payload


async def _resolve_ticket(
    quote: QuoteRead,
    body: QuoteSubmitBody,
    settings: Settings,
    client: TifluxClient,
    svc: QuoteService,
    desk_id: int,
) -> tuple[dict[str, Any], str]:
    linked = str(quote.tiflux_ticket_number or "").strip()
    if linked:
        return await _load_ticket(client, linked), linked
    if body.ticket_number:
        ticket = await _load_ticket(client, body.ticket_number)
        _assert_same_client(ticket, quote)
        return _link(svc, quote, ticket, body.ticket_number), body.ticket_number
    if body.create_ticket:
        return await _create_and_link(quote, body, settings, client, svc, desk_id)
    raise QuoteSendError("ticket", "Informe o número do chamado ou crie um novo.", 409)


async def _load_ticket(client: TifluxClient, number: str) -> dict[str, Any]:
    try:
        ticket = await client.get_ticket_by_number(number)
    except TifluxApiError as exc:
        status = 404 if exc.status_code == 404 else 502
        raise QuoteSendError("ticket", str(exc), status) from exc
    if not ticket:
        raise QuoteSendError("ticket", "Ticket TiFlux não encontrado.", 404)
    return ticket


def _assert_same_client(ticket: dict[str, Any], quote: QuoteRead) -> None:
    expected = quote.tiflux_client_id
    found = extract_ticket_client_id(ticket)
    if expected is None or int(expected) < 1:
        raise QuoteSendError("ticket", "Vincule um cliente TiFlux antes de enviar.", 409)
    if found != int(expected):
        raise QuoteSendError("ticket", "O chamado pertence a outro cliente.", 409)


def _link(
    svc: QuoteService,
    quote: QuoteRead,
    ticket: dict[str, Any],
    fallback_number: str,
) -> dict[str, Any]:
    preview = build_ticket_preview(ticket)
    number = extract_ticket_number(ticket) or fallback_number
    svc.link_ticket(
        quote.id,
        number,
        catalog=preview.get("catalog"),
        link_status=preview["suggested_link_status"],
        snapshot=preview,
    )
    return ticket


async def _create_and_link(
    quote: QuoteRead,
    body: QuoteSubmitBody,
    settings: Settings,
    client: TifluxClient,
    svc: QuoteService,
    desk_id: int,
) -> tuple[dict[str, Any], str]:
    if desk_id < 1:
        raise QuoteSendError("ticket", "Mesa Comercial TiFlux não configurada.", 503)
    client_id = quote.tiflux_client_id
    if client_id is None or int(client_id) < 1:
        raise QuoteSendError("ticket", "Vincule um cliente TiFlux antes de enviar.", 409)
    requestor_id = await _find_requestor(client, int(client_id), body.to)
    priority_id = await _default_priority(client, desk_id)
    payload = build_create_ticket_payload(
        title=default_ticket_title(
            quote_id=quote.id,
            title=quote.title,
        ),
        description=default_ticket_description(
            quote_id=quote.id,
            title=quote.title,
        ),
        client_id=int(client_id),
        desk_id=desk_id,
        priority_id=priority_id,
        requestor_id=requestor_id,
        requestor_name=quote.contact_name,
        requestor_email=body.to,
    )
    try:
        created = await client.create_ticket(payload)
    except TifluxApiError as exc:
        raise QuoteSendError("ticket", str(exc), 502) from exc
    ticket = unwrap_ticket_payload(created) or created
    if not isinstance(ticket, dict):
        raise QuoteSendError("ticket", "TiFlux criou o ticket sem número.", 502)
    number = extract_ticket_number(ticket)
    if not number:
        raise QuoteSendError("ticket", "TiFlux criou o ticket sem número.", 502)
    _link(svc, quote, ticket, number)
    ticket["requestor"] = {"id": requestor_id, "email": body.to}
    return ticket, number


async def _default_priority(client: TifluxClient, desk_id: int) -> int | None:
    try:
        rows = await client.list_desk_priorities(desk_id)
    except TifluxApiError:
        return None
    return pick_default_priority_id(rows if isinstance(rows, list) else [])


async def _ensure_requestor(
    client: TifluxClient,
    ticket: dict[str, Any],
    number: str,
    email: str,
    quote: QuoteRead,
) -> None:
    _current_id, current_email = _requestor_pair(ticket)
    if current_email.casefold() == email.casefold():
        return
    client_id = extract_ticket_client_id(ticket) or quote.tiflux_client_id
    if client_id is None:
        raise QuoteSendError("solicitante", "Vincule um cliente TiFlux antes de enviar.", 409)
    requestor_id = await _find_requestor(client, int(client_id), email)
    try:
        await client.update_ticket(number, requestor_id=requestor_id)
    except TifluxApiError as exc:
        raise QuoteSendError("solicitante", str(exc), 502) from exc
    ticket["requestor"] = {"id": requestor_id, "email": email}


async def _find_requestor(client: TifluxClient, client_id: int, email: str) -> int:
    try:
        rows = await client.get_client_requestors(client_id)
    except TifluxApiError as exc:
        raise QuoteSendError("solicitante", str(exc), 502) from exc
    found = _match_requestor(rows, email)
    if found is None:
        raise QuoteSendError(
            "solicitante",
            "Não há solicitante com este e-mail neste cliente.",
            409,
        )
    return found
