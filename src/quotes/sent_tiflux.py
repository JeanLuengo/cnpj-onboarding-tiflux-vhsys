"""Aplica quote.sent no TiFlux. Sem outbox e sem POST ao n8n."""

from __future__ import annotations

import base64
import html
import logging
import re
from pathlib import Path
from typing import Any

from src.config import Settings
from src.integrations.tiflux_client import TifluxApiError, TifluxClient, fold_label
from src.quotes.schemas import QuoteMarkSentBody, QuoteRead
from src.quotes.sent_message import RESPONSIBLE_NAME, message_text_for
from src.quotes.ticket_link import fingerprint_after_sent, ticket_activity_fingerprint

logger = logging.getLogger(__name__)

_UUID_PDF_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.pdf$",
    re.IGNORECASE,
)
_MAX_PDF_BYTES = 25 * 1024 * 1024
_STAGE_KEYS = ("stages", "stage")
_STATUS_KEYS = ("statuses", "status", "ticket_statuses")
_FOLLOWERS_PENDING = "Seguidores pendentes: TifluxClient sem método de seguidores."

_name_id_cache: dict[tuple[str, int, str], int] = {}


def clear_quote_sent_caches() -> None:
    _name_id_cache.clear()


def message_to_html(text: str) -> str:
    return html.escape(text).replace("\n", "<br>\n")


def find_id_by_name(payloads: list[object], keys: tuple[str, ...], target: str) -> int | None:
    wanted = fold_label(target)
    for record in _named_records(payloads, keys):
        raw_name = record.get("name") or record.get("stage_name") or record.get("status_name")
        if fold_label(str(raw_name or "")) != wanted:
            continue
        found = _positive_int(record.get("id"))
        if found is not None:
            return found
    return None


def read_quote_pdf_base64(
    pdf_name: str | None,
    settings: Settings,
) -> tuple[dict[str, str] | None, str | None]:
    if not pdf_name:
        return None, "PDF ausente; mensagem segue sem anexo."
    name = Path(pdf_name).name
    if name != pdf_name or not _UUID_PDF_RE.match(name):
        return None, "PDF inválido; mensagem segue sem anexo."
    root = Path(settings.hub_pdf_dir).expanduser().resolve()
    target = (root / name).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return None, "PDF não encontrado em disco; mensagem segue sem anexo."
    data = target.read_bytes()
    if len(data) > _MAX_PDF_BYTES:
        return None, "PDF acima de 25 MB; mensagem segue sem anexo."
    return {
        "filename": name,
        "base64": base64.b64encode(data).decode("ascii"),
    }, None


def simulate_quote_sent_tiflux(
    quote: QuoteRead,
    body: QuoteMarkSentBody | None,
    settings: Settings,
) -> dict[str, Any]:
    """Dry-run: não chama o TiFlux. Valida ticket e PDF locais."""
    sent = body or QuoteMarkSentBody()
    result = _blank(dry_run=True)
    number = str(quote.tiflux_ticket_number or "").strip()
    if not number:
        result["errors"].append("Chamado TiFlux não vinculado ao orçamento.")
        _mark_followers(result, sent)
        return result
    result["stage_ok"] = True
    result["status_ok"] = True
    result["responsible_ok"] = True
    result["answer_ok"] = True
    _file, warning = read_quote_pdf_base64(quote.pdf_path, settings)
    if warning:
        logger.warning("quote.sent dry-run: %s", warning)
        result["errors"].append(warning)
    else:
        result["attachment_ok"] = True
    stage_name, status_name, _responsible_name = _sent_targets(settings)
    responsible_id = settings.tiflux_quote_sent_responsible_id
    synthetic: dict[str, Any] = {
        "stage": {"name": stage_name},
        "status": {"name": status_name},
    }
    if quote.ticket_link_catalog:
        synthetic["services_catalog"] = {"item_name": quote.ticket_link_catalog}
    if responsible_id > 0:
        synthetic["responsible_id"] = responsible_id
    result["activity_fingerprint"] = ticket_activity_fingerprint(synthetic)
    _mark_followers(result, sent)
    return result


async def apply_stage_status_responsible(
    ticket_number: str,
    settings: Settings,
    *,
    client: TifluxClient,
    ticket: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve e aplica estágio, status e responsável. Sem mensagem e sem PDF."""
    result = _blank(dry_run=False)
    number = str(ticket_number).strip()
    if not number:
        result["errors"].append("Chamado TiFlux não vinculado ao orçamento.")
        return result

    stage_name, status_name, _responsible_name = _sent_targets(settings)
    if ticket is None:
        try:
            ticket = await client.get_ticket_by_number(number)
        except TifluxApiError:
            raise
        except Exception as exc:
            logger.warning("quote.sent: falha ao consultar chamado %s: %s", number, exc)
            result["errors"].append(f"Falha ao consultar chamado: {_short(exc)}")
            return result
    if not ticket:
        result["errors"].append(f"Chamado {number} não encontrado no TiFlux.")
        return result
    result["_consulted"] = True

    desk_id = _desk_id(ticket) or _positive_int(settings.tiflux_desk_comercial_id)
    stage_rows: list[dict] = []
    status_rows: list[dict] = []
    configured_status = _positive_int(settings.tiflux_quote_sent_status_id)
    if desk_id:
        stage_rows = await client.list_desk_stages(desk_id)
        if configured_status is None:
            status_rows = await client.list_desk_statuses(desk_id)
    stage_id = _cached("stage", desk_id, stage_name) or find_id_by_name(
        [{"stages": stage_rows}], _STAGE_KEYS, stage_name
    )
    status_id = configured_status
    if status_id is None:
        status_id = _cached("status", desk_id, status_name) or find_id_by_name(
            [{"statuses": status_rows}], _STATUS_KEYS, status_name
        )
    if stage_id is None:
        _log_unresolved("estágio", stage_name, desk_id, [{"stages": stage_rows}], _STAGE_KEYS)
    if configured_status is None and status_id is None:
        _log_unresolved("status", status_name, desk_id, [{"statuses": status_rows}], _STATUS_KEYS)
    if desk_id and stage_id:
        _remember("stage", desk_id, stage_name, stage_id)
    if desk_id and status_id:
        _remember("status", desk_id, status_name, status_id)

    responsible_id = await _resolve_responsible(client, settings, result)
    await _update_ticket(
        client,
        number,
        stage_id=stage_id,
        stage_name=stage_name,
        status_id=status_id,
        status_name=status_name,
        responsible_id=responsible_id,
        ticket=ticket,
        result=result,
    )
    if result["stage_ok"]:
        result["activity_fingerprint"] = fingerprint_after_sent(
            ticket,
            stage_name=stage_name,
            status_name=status_name,
            status_id=status_id,
            responsible_id=responsible_id,
        )
    else:
        result["activity_fingerprint"] = ticket_activity_fingerprint(ticket)
    return result


async def apply_quote_sent_to_tiflux(
    quote: QuoteRead,
    body: QuoteMarkSentBody | None,
    settings: Settings,
    *,
    client: TifluxClient,
) -> dict[str, Any]:
    sent = body or QuoteMarkSentBody()
    number = str(quote.tiflux_ticket_number or "").strip()
    if not number:
        result = _blank(dry_run=False)
        result["errors"].append("Chamado TiFlux não vinculado ao orçamento.")
        _mark_followers(result, sent)
        return result
    result = await apply_stage_status_responsible(number, settings, client=client)
    consulted = bool(result.pop("_consulted", False))
    if not consulted:
        _mark_followers(result, sent)
        return result
    if getattr(quote, "tiflux_sent_applied_at", None):
        result["answer_ok"] = True
        result["attachment_ok"] = True
    else:
        await _post_answer(client, quote, sent, number, settings, result)
    _mark_followers(result, sent)
    return result


def _sent_targets(settings: Settings) -> tuple[str, str, str]:
    stage = settings.tiflux_quote_sent_stage_name.strip() or "2 - Orçamento Enviado"
    status = settings.tiflux_quote_sent_status_name.strip() or "Comercial - Aguardando Cliente"
    responsible = settings.tiflux_quote_sent_responsible_name.strip() or RESPONSIBLE_NAME
    return stage, status, responsible


def _record_names(payloads: list[dict | None], keys: tuple[str, ...]) -> list[str]:
    names: list[str] = []
    present = [item for item in payloads if isinstance(item, dict)]
    for record in _named_records(present, keys):
        raw = record.get("name") or record.get("stage_name") or record.get("status_name")
        text = str(raw or "").strip()
        if text and text not in names:
            names.append(text)
    return names


def _log_unresolved(
    kind: str,
    expected: str,
    desk_id: int | None,
    payloads: list[dict | None],
    keys: tuple[str, ...],
) -> None:
    names = _record_names(payloads, keys)
    logger.warning(
        "quote.sent: %s '%s' não encontrado na mesa %s. Disponíveis: %s",
        kind,
        expected,
        desk_id,
        ", ".join(names) or "(nenhum)",
    )


def _blank(*, dry_run: bool) -> dict[str, Any]:
    return {
        "dry_run": dry_run,
        "stage_ok": False,
        "status_ok": False,
        "responsible_ok": False,
        "answer_ok": False,
        "attachment_ok": False,
        "followers_ok": False,
        "errors": [],
    }


def _mark_followers(result: dict[str, Any], body: QuoteMarkSentBody) -> None:
    if not body.followers:
        result["followers_ok"] = True
        return
    logger.warning("quote.sent: %s", _FOLLOWERS_PENDING)
    result["errors"].append(_FOLLOWERS_PENDING)


async def _resolve_responsible(
    client: TifluxClient,
    settings: Settings,
    result: dict[str, Any],
) -> int | None:
    configured = _positive_int(settings.tiflux_quote_sent_responsible_id)
    if configured is not None:
        return configured
    _stage_name, _status_name, responsible_name = _sent_targets(settings)
    try:
        found = await client.find_user_id_by_name(responsible_name)
    except TifluxApiError:
        raise
    except Exception as exc:
        logger.warning("quote.sent: falha ao buscar responsável: %s", exc)
        result["errors"].append(f"Responsável {responsible_name} não resolvido: {_short(exc)}")
        return None
    if found is None:
        logger.warning("quote.sent: usuário %s não encontrado", responsible_name)
        result["errors"].append(
            f"Responsável {responsible_name} não encontrado; chamado segue sem responsável."
        )
    return found


def _nested_id(ticket: dict, key: str) -> int | None:
    node = ticket.get(key)
    if not isinstance(node, dict):
        return None
    return _positive_int(node.get("id"))


async def _update_ticket(
    client: TifluxClient,
    ticket_number: str,
    *,
    stage_id: int | None,
    stage_name: str,
    status_id: int | None,
    status_name: str,
    responsible_id: int | None,
    ticket: dict[str, Any],
    result: dict[str, Any],
) -> None:
    if stage_id is None:
        result["errors"].append(f"Estágio '{stage_name}' não encontrado na mesa.")
    if status_id is None:
        result["errors"].append(f"Status '{status_name}' não encontrado na mesa.")
    if stage_id is None and status_id is None:
        return
    current_stage = _nested_id(ticket, "stage")
    current_status = _nested_id(ticket, "status")
    current_responsible = _nested_id(ticket, "responsible")
    send_stage = stage_id if stage_id is not None and stage_id != current_stage else None
    send_status = status_id if status_id is not None and status_id != current_status else None
    send_responsible = (
        responsible_id
        if responsible_id is not None and responsible_id != current_responsible
        else None
    )
    if send_stage is None and send_status is None and send_responsible is None:
        result["stage_ok"] = stage_id is not None and current_stage == stage_id
        result["status_ok"] = status_id is not None and current_status == status_id
        result["responsible_ok"] = (
            responsible_id is not None and current_responsible == responsible_id
        )
        return
    try:
        await client.update_ticket(
            ticket_number,
            stage_id=send_stage,
            status_id=send_status,
            responsible_id=send_responsible,
        )
    except TifluxApiError:
        raise
    except Exception as exc:
        logger.warning("quote.sent: falha ao atualizar ticket %s: %s", ticket_number, exc)
        result["errors"].append(f"Falha ao atualizar chamado: {_short(exc)}")
        return
    try:
        fresh = await client.get_ticket_by_number(ticket_number)
    except TifluxApiError:
        raise
    except Exception as exc:
        logger.warning("quote.sent: falha ao reler ticket %s: %s", ticket_number, exc)
        result["errors"].append(f"Falha ao reler chamado: {_short(exc)}")
        return
    if not fresh:
        result["errors"].append(f"Chamado {ticket_number} não encontrado após o PUT.")
        return
    result["stage_ok"] = stage_id is not None and _nested_id(fresh, "stage") == stage_id
    result["status_ok"] = status_id is not None and _nested_id(fresh, "status") == status_id
    result["responsible_ok"] = (
        responsible_id is not None and _nested_id(fresh, "responsible") == responsible_id
    )


async def _post_answer(
    client: TifluxClient,
    quote: QuoteRead,
    body: QuoteMarkSentBody,
    number: str,
    settings: Settings,
    result: dict[str, Any],
) -> None:
    file_entry, warning = read_quote_pdf_base64(quote.pdf_path, settings)
    if warning:
        logger.warning("quote.sent: %s", warning)
        result["errors"].append(warning)
    files = None
    if file_entry:
        files = [
            (
                file_entry["filename"],
                base64.b64decode(file_entry["base64"]),
                "application/pdf",
            )
        ]
    answer = message_to_html(message_text_for(quote, body))
    try:
        await client.create_ticket_answer(number, answer=answer, files=files)
    except Exception as exc:
        logger.warning("quote.sent: falha ao publicar mensagem no chamado %s: %s", number, exc)
        result["errors"].append(f"Falha ao publicar mensagem: {_short(exc)}")
        return
    result["answer_ok"] = True
    result["attachment_ok"] = file_entry is not None


def _cached(kind: str, desk_id: int | None, name: str) -> int | None:
    if desk_id is None:
        return None
    return _name_id_cache.get((kind, desk_id, fold_label(name)))


def _remember(kind: str, desk_id: int, name: str, value: int) -> None:
    _name_id_cache[(kind, desk_id, fold_label(name))] = value


def _desk_id(ticket: dict) -> int | None:
    desk = ticket.get("desk")
    if isinstance(desk, dict):
        found = _positive_int(desk.get("id"))
        if found is not None:
            return found
    return _positive_int(ticket.get("desk_id"))


def _named_records(payloads: list[object], keys: tuple[str, ...]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for payload in payloads:
        _walk(payload, keys, found, depth=0)
    return found


def _walk(node: object, keys: tuple[str, ...], found: list[dict[str, Any]], *, depth: int) -> None:
    if depth > 5:
        return
    if isinstance(node, dict):
        for key in keys:
            value = node.get(key)
            if isinstance(value, dict):
                found.append(value)
            elif isinstance(value, list):
                found.extend(item for item in value if isinstance(item, dict))
        for value in node.values():
            if isinstance(value, (dict, list)):
                _walk(value, keys, found, depth=depth + 1)
        return
    if isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                _walk(item, keys, found, depth=depth + 1)


def _positive_int(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def _short(exc: BaseException) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return text[:300]
