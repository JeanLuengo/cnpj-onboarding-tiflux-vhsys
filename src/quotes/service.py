from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from src.config import Settings, get_settings
from src.hub.models import HubDatabase
from src.hub.outbox import OutboxConflictError, OutboxError, insert_pending
from src.quotes.pdf_parties import QuotePdfClient, QuotePdfIssuer
from src.quotes.sent_tiflux import read_quote_pdf_base64
from src.quotes.schemas import (
    QuoteItemRead,
    QuoteItemWrite,
    QuoteModule,
    QuoteModuleTemplateRead,
    QuoteModuleTemplateUpdate,
    QuoteModuleTemplateWrite,
    QuoteProposalTemplateRead,
    QuoteProposalTemplateUpdate,
    QuoteProposalTemplateWrite,
    QuoteRead,
    QuoteMonthlyAllocationWrite,
    QuoteMonthlyDraftWrite,
    QuoteVersionRead,
    QuoteTemplateLine,
    QuoteTemplateRead,
    QuoteTemplateUpdate,
    QuoteTemplateWrite,
    QuoteSubmitBody,
    QuoteUpdate,
    QuoteWrite,
    TicketLinkStatus,
    TifluxTicketPreview,
    seed_default_modules,
    seed_quote_notes,
    validate_modules_and_items,
    is_template_placeholder_cnpj,
)
from src.quotes.ticket_link import (
    TICKET_LINK_STATUSES,
    followup_state,
    resolve_ticket_activity_at,
)

logger = logging.getLogger(__name__)

_UUID_PDF_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.pdf$",
    re.IGNORECASE,
)

_QUOTE_COLUMNS = (
    "id",
    "cnpj",
    "client_name",
    "tiflux_client_id",
    "vhsys_client_id",
    "status",
    "lead_temperature",
    "billed_by_type",
    "billed_by_name",
    "active_quote_version_id",
    "current_version_number",
    "implant_payment_plan",
    "implant_discount_pct",
    "implant_discount_value",
    "implant_labor_hours",
    "implant_labor_hourly_rate",
    "monthly_payment_plan",
    "monthly_discount_pct",
    "monthly_discount_value",
    "monthly_labor_hours",
    "monthly_labor_hourly_rate",
    "analyst_hourly_cost",
    "implementation_hours",
    "modules_json",
    "client_email",
    "contact_name",
    "contact_email",
    "contact_phone",
    "recipient_name",
    "recipient_tiflux_id",
    "extra_recipients",
    "monthly_draft_json",
    "notes",
    "internal_notes",
    "title",
    "tiflux_ticket_number",
    "ticket_link_status",
    "ticket_link_catalog",
    "ticket_link_checked_at",
    "ticket_link_snapshot_json",
    "ticket_activity_at",
    "ticket_activity_fingerprint",
    "vhsys_os_id",
    "pdf_path",
    "created_by",
    "created_at",
    "updated_at",
    "submitted_at",
    "sent_at",
    "tiflux_sent_applied_at",
    "last_submit_subject",
    "last_submit_message",
    "approved_at",
)

_QUOTE_VERSION_COLUMNS = (
    "id",
    "quote_id",
    "version_number",
    "snapshot_modules_json",
    "snapshot_items_json",
    "snapshot_notes",
    "snapshot_monthly_json",
    "pdf_path",
    "created_at",
    "updated_at",
)

_EDITABLE_STATUSES = frozenset({"draft", "submitted", "sent"})
_TERMINAL_TICKET_LINKS = frozenset({"aprovado", "rejeitado"})
_APPROVABLE_STATUSES = frozenset({"draft", "submitted", "sent"})
_MARK_SENT_STATUSES = frozenset({"draft", "submitted"})


class QuoteNotFoundError(Exception):
    pass


class QuoteConflictError(Exception):
    pass


def _reject_if_locked(row: sqlite3.Row) -> None:
    quote_id = int(row["id"])
    status = str(row["status"])
    if status not in _EDITABLE_STATUSES:
        raise QuoteConflictError(
            f"Orçamento {quote_id} com status '{status}' não pode ser editado."
        )
    link = str(row["ticket_link_status"] or "")
    if link in _TERMINAL_TICKET_LINKS:
        raise QuoteConflictError(
            f"Orçamento {quote_id} com ticket {link} não pode ser editado."
        )


class QuoteSubmitResult:
    """Quote + outbox após submit/mark-sent."""

    __slots__ = ("quote", "outbox_id", "outbox_status", "dry_run")

    def __init__(
        self,
        quote: QuoteRead,
        *,
        outbox_id: int,
        outbox_status: str,
        dry_run: bool,
    ) -> None:
        self.quote = quote
        self.outbox_id = outbox_id
        self.outbox_status = outbox_status
        self.dry_run = dry_run

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.quote.model_dump(),
            "outbox_id": self.outbox_id,
            "outbox_status": self.outbox_status,
            "dry_run": self.dry_run,
        }


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _optional_int(row: sqlite3.Row, key: str) -> int | None:
    if key not in row.keys():
        return None
    raw = row[key]
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _optional_float(row: sqlite3.Row, key: str) -> float | None:
    try:
        raw = row[key]
    except (KeyError, IndexError):
        return None
    if raw is None:
        return None
    return float(raw)


def _optional_margin_kind(row: sqlite3.Row, key: str = "margin_kind") -> str | None:
    try:
        raw = row[key]
    except (KeyError, IndexError):
        return None
    if raw is None:
        return None
    cleaned = str(raw).strip().lower()
    if cleaned in {"implantacao", "licenca", "produto"}:
        return cleaned
    return None


def _optional_title(row: sqlite3.Row) -> str | None:
    if "title" not in row.keys():
        return None
    raw = row["title"]
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def _optional_contact_field(row: sqlite3.Row, key: str) -> str | None:
    if key not in row.keys():
        return None
    raw = row[key]
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def _optional_positive_int(row: sqlite3.Row, key: str) -> int | None:
    if key not in row.keys() or row[key] is None:
        return None
    try:
        value = int(row[key])
    except (TypeError, ValueError):
        return None
    return value if value >= 1 else None


def parse_quote_search_money(raw: str) -> float | None:
    cleaned = raw.strip().replace("R$", "").replace(" ", "")
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        return round(float(cleaned), 2)
    except ValueError:
        return None


def parse_quote_number(raw: str | None) -> int | None:
    if raw is None:
        return None
    cleaned = raw.strip().upper().replace(" ", "")
    if cleaned.startswith("M"):
        cleaned = cleaned[1:]
    if not cleaned.isdigit():
        return None
    return int(cleaned)


def build_monthly_suggestion(
    item: QuoteItemRead,
    product: dict[str, Any] | None,
    *,
    intermediador_name: str,
) -> QuoteMonthlyAllocationWrite:
    """Custo VHSYS = fornecedor; margem = intermediador. Soma = total da linha."""
    from src.quotes.totals import round_money

    line_total = round_money(float(item.total_value))
    qty = float(item.qty)
    warning: str | None = None
    source: str = "manual"
    supplier = "Fornecedor"
    cost_unit: float | None = None
    product_id = item.vhsys_product_id
    if product:
        source = "vhsys"
        raw_cost = product.get("cost_value")
        if raw_cost is not None:
            try:
                cost_unit = float(raw_cost)
            except (TypeError, ValueError):
                cost_unit = None
        name = str(product.get("supplier_name") or "").strip()
        if name:
            supplier = name
        pid = product.get("id")
        if pid is not None:
            try:
                product_id = int(pid)
            except (TypeError, ValueError):
                pass
    if cost_unit is None:
        warning = "Custo VHSYS ausente; ajuste manual se necessário."
        fornecedor_amount = 0.0
        intermediador_amount = line_total
        if product is None:
            warning = "Produto VHSYS não encontrado; preencha manualmente."
            source = "manual"
    else:
        raw_forn = round_money(max(0.0, cost_unit * qty))
        if raw_forn > line_total:
            warning = "Custo VHSYS maior que o total da linha; fornecedor limitado ao total."
            fornecedor_amount = line_total
            intermediador_amount = 0.0
        else:
            fornecedor_amount = raw_forn
            intermediador_amount = round_money(line_total - fornecedor_amount)
    inter_name = (intermediador_name or "").strip() or "EMPRESA EXEMPLO LTDA"
    return QuoteMonthlyAllocationWrite(
        item_id=int(item.id),
        fornecedor_name=supplier,
        fornecedor_amount=fornecedor_amount,
        intermediador_name=inter_name,
        intermediador_amount=intermediador_amount,
        vhsys_product_id=product_id,
        source=source if source in ("vhsys", "manual") else "manual",
        warning=warning,
    )


def _last_submit_view(conn: sqlite3.Connection, quote_id: int) -> tuple[str | None, str | None]:
    exact = f"quote.submit:quote:{quote_id}"
    row = conn.execute(
        """
        SELECT status, last_error
        FROM webhook_outbox
        WHERE event = 'quote.submit'
          AND (idempotency_key = ? OR idempotency_key LIKE ?)
        ORDER BY id DESC
        LIMIT 1
        """,
        (exact, f"{exact}:%"),
    ).fetchone()
    if row is None:
        return None, None
    raw = str(row["status"])
    if raw == "pending":
        return "pendente", None
    if raw in ("sent", "acked"):
        return "enviado", None
    if raw == "error":
        error = str(row["last_error"]).strip() if row["last_error"] else None
        return "erro", error or None
    return None, None


def _delete_confirm_reason(row: sqlite3.Row) -> str | None:
    bits: list[str] = []
    number = str(row["tiflux_ticket_number"] or "").strip()
    if number:
        bits.append(f"este orçamento tem ticket #{number}")
    if str(row["status"]) == "approved":
        bits.append("foi aprovado")
    if not bits:
        return None
    return f"Orçamento {int(row['id'])}: " + " / ".join(bits) + "."


def _quote_pdf_names(
    conn: sqlite3.Connection,
    quote_id: int,
    quote_pdf: object,
) -> list[str]:
    names: list[str] = []
    raw = str(quote_pdf or "").strip()
    if raw:
        names.append(raw)
    versions = conn.execute(
        "SELECT pdf_path FROM quote_versions WHERE quote_id = ?",
        (quote_id,),
    ).fetchall()
    for version in versions:
        stored = str(version["pdf_path"] or "").strip()
        if stored and stored not in names:
            names.append(stored)
    return names


def _parse_extra_recipients(raw: object) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        return [str(x).strip().lower() for x in raw if str(x).strip()]
    try:
        data = json.loads(str(raw))
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [str(x).strip().lower() for x in data if str(x).strip()]


def _dump_extra_recipients(emails: list[str] | None) -> str | None:
    if not emails:
        return None
    return json.dumps(list(emails), ensure_ascii=False)


def _optional_notes_like(row: sqlite3.Row, key: str) -> str | None:
    if key not in row.keys():
        return None
    raw = row[key]
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def _optional_notes(row: sqlite3.Row) -> str | None:
    return _optional_notes_like(row, "notes")


def _optional_internal_notes(row: sqlite3.Row) -> str | None:
    if "internal_notes" not in row.keys():
        return None
    raw = row["internal_notes"]
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def _dump_modules(modules: list[QuoteModule]) -> str:
    return json.dumps([m.model_dump() for m in modules], ensure_ascii=False)


def _dump_items(items: list[QuoteItemRead]) -> str:
    """Serializa quote_items para snapshot de versão (PDF)."""
    return json.dumps([i.model_dump() for i in items], ensure_ascii=False)


def _legacy_flat_from_modules(modules: list[QuoteModule]) -> dict[str, Any]:
    """Espelha módulos legacy_kind → colunas implant_*/monthly_*; ausentes → None."""
    flat: dict[str, Any] = {
        "implant_payment_plan": None,
        "implant_discount_pct": None,
        "implant_discount_value": None,
        "implant_labor_hours": None,
        "implant_labor_hourly_rate": None,
        "monthly_payment_plan": None,
        "monthly_discount_pct": None,
        "monthly_discount_value": None,
        "monthly_labor_hours": None,
        "monthly_labor_hourly_rate": None,
    }
    for mod in modules:
        if mod.legacy_kind == "implantacao":
            flat["implant_payment_plan"] = mod.payment_plan
            flat["implant_discount_pct"] = mod.discount_pct
            flat["implant_discount_value"] = mod.discount_value
            flat["implant_labor_hours"] = None
            flat["implant_labor_hourly_rate"] = None
        elif mod.legacy_kind == "mensalidade":
            flat["monthly_payment_plan"] = mod.payment_plan
            flat["monthly_discount_pct"] = mod.discount_pct
            flat["monthly_discount_value"] = mod.discount_value
            flat["monthly_labor_hours"] = mod.labor_hours if mod.show_labor else None
            flat["monthly_labor_hourly_rate"] = (
                mod.labor_hourly_rate if mod.show_labor else None
            )
    return flat


def _modules_from_flat_row(row: sqlite3.Row) -> list[QuoteModule]:
    """Legado sem modules_json → sintetiza seed a partir das colunas flat."""
    return [
        QuoteModule(
            id="implantacao",
            title="Implantação",
            legacy_kind="implantacao",
            show_labor=False,
            payment_plan=row["implant_payment_plan"],
            discount_pct=row["implant_discount_pct"],
            discount_value=row["implant_discount_value"],
            labor_hours=None,
            labor_hourly_rate=None,
            sort_order=0,
        ),
        QuoteModule(
            id="mensalidade",
            title="Mensalidade",
            legacy_kind="mensalidade",
            show_labor=True,
            payment_plan=row["monthly_payment_plan"],
            discount_pct=row["monthly_discount_pct"],
            discount_value=row["monthly_discount_value"],
            labor_hours=_optional_float(row, "monthly_labor_hours"),
            labor_hourly_rate=_optional_float(row, "monthly_labor_hourly_rate"),
            sort_order=1,
        ),
    ]


def _parse_modules(row: sqlite3.Row) -> list[QuoteModule]:
    if "modules_json" not in row.keys():
        return _modules_from_flat_row(row)
    raw = row["modules_json"]
    if raw is None or str(raw).strip() == "":
        return _modules_from_flat_row(row)
    try:
        data = json.loads(str(raw))
    except (TypeError, json.JSONDecodeError):
        return _modules_from_flat_row(row)
    if not isinstance(data, list):
        return _modules_from_flat_row(row)
    if len(data) == 0:
        return []
    try:
        return [QuoteModule.model_validate(item) for item in data]
    except Exception:
        return _modules_from_flat_row(row)


def _row_to_item(row: sqlite3.Row) -> QuoteItemRead:
    return QuoteItemRead(
        id=int(row["id"]),
        quote_id=int(row["quote_id"]),
        section=row["section"],
        name=str(row["name"]),
        qty=float(row["qty"]),
        unit_value=float(row["unit_value"]),
        total_value=float(row["total_value"]),
        template_key=row["template_key"],
        vhsys_product_id=_optional_int(row, "vhsys_product_id"),
        unit_cost=_optional_float(row, "unit_cost"),
        margin_kind=_optional_margin_kind(row),
        sort_order=int(row["sort_order"]),
    )


def _parse_ticket_snapshot(raw: object) -> TifluxTicketPreview | None:
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, dict):
        return None
    try:
        return TifluxTicketPreview.model_validate(raw)
    except (TypeError, ValueError):
        return None


def _dump_ticket_snapshot(snapshot: TifluxTicketPreview | dict[str, Any] | None) -> str | None:
    if snapshot is None:
        return None
    if isinstance(snapshot, TifluxTicketPreview):
        return json.dumps(snapshot.model_dump(), ensure_ascii=False)
    return json.dumps(snapshot, ensure_ascii=False)


def _optional_ticket_link_status(row: sqlite3.Row) -> TicketLinkStatus | None:
    if "ticket_link_status" not in row.keys():
        return None
    raw = row["ticket_link_status"]
    if raw is None:
        return None
    text = str(raw).strip()
    if text in TICKET_LINK_STATUSES:
        return cast(TicketLinkStatus, text)
    return None


def _row_to_quote(row: sqlite3.Row, items: list[QuoteItemRead]) -> QuoteRead:
    modules = _parse_modules(row)
    activity_at = _optional_notes_like(row, "ticket_activity_at")
    stale, idle_days = followup_state(
        status=str(row["status"]),
        ticket_link_status=_optional_ticket_link_status(row),
        ticket_number=None if row["tiflux_ticket_number"] is None else str(row["tiflux_ticket_number"]),
        sent_at=None if row["sent_at"] is None else str(row["sent_at"]),
        activity_at=activity_at,
        now=datetime.now(timezone.utc),
    )
    return QuoteRead(
        id=int(row["id"]),
        cnpj=str(row["cnpj"]),
        client_name=row["client_name"],
        tiflux_client_id=row["tiflux_client_id"],
        vhsys_client_id=row["vhsys_client_id"],
        status=row["status"],
        lead_temperature=row["lead_temperature"],
        billed_by_type=row["billed_by_type"],
        billed_by_name=row["billed_by_name"],
        active_quote_version_id=(
            int(row["active_quote_version_id"])
            if "active_quote_version_id" in row.keys() and row["active_quote_version_id"] is not None
            else None
        ),
        current_version_number=(
            int(row["current_version_number"])
            if "current_version_number" in row.keys() and row["current_version_number"] is not None
            else None
        ),
        implant_payment_plan=row["implant_payment_plan"],
        implant_discount_pct=row["implant_discount_pct"],
        implant_discount_value=row["implant_discount_value"],
        implant_labor_hours=_optional_float(row, "implant_labor_hours"),
        implant_labor_hourly_rate=_optional_float(row, "implant_labor_hourly_rate"),
        monthly_payment_plan=row["monthly_payment_plan"],
        monthly_discount_pct=row["monthly_discount_pct"],
        monthly_discount_value=row["monthly_discount_value"],
        monthly_labor_hours=_optional_float(row, "monthly_labor_hours"),
        monthly_labor_hourly_rate=_optional_float(row, "monthly_labor_hourly_rate"),
        analyst_hourly_cost=_optional_float(row, "analyst_hourly_cost"),
        implementation_hours=_optional_float(row, "implementation_hours"),
        modules=modules,
        client_email=(str(row["client_email"]).strip() if row["client_email"] else None),
        contact_name=_optional_contact_field(row, "contact_name"),
        contact_email=_optional_contact_field(row, "contact_email"),
        contact_phone=_optional_contact_field(row, "contact_phone"),
        recipient_name=_optional_contact_field(row, "recipient_name"),
        recipient_tiflux_id=_optional_positive_int(row, "recipient_tiflux_id"),
        extra_recipients=_parse_extra_recipients(
            row["extra_recipients"] if "extra_recipients" in row.keys() else None
        ),
        monthly_draft_json=(str(row["monthly_draft_json"]) if "monthly_draft_json" in row.keys() else None),
        notes=_optional_notes(row),
        internal_notes=_optional_internal_notes(row),
        title=_optional_title(row),
        tiflux_ticket_number=row["tiflux_ticket_number"],
        ticket_link_status=_optional_ticket_link_status(row),
        ticket_link_catalog=_optional_notes_like(row, "ticket_link_catalog"),
        ticket_link_checked_at=_optional_notes_like(row, "ticket_link_checked_at"),
        ticket_link_snapshot=_parse_ticket_snapshot(
            row["ticket_link_snapshot_json"]
            if "ticket_link_snapshot_json" in row.keys()
            else None
        ),
        vhsys_os_id=row["vhsys_os_id"],
        pdf_path=row["pdf_path"],
        created_by=row["created_by"],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        submitted_at=row["submitted_at"],
        sent_at=row["sent_at"],
        tiflux_sent_applied_at=_optional_notes_like(row, "tiflux_sent_applied_at"),
        last_submit_subject=_optional_notes_like(row, "last_submit_subject"),
        last_submit_message=_optional_notes_like(row, "last_submit_message"),
        approved_at=row["approved_at"],
        followup_stale=stale,
        followup_idle_days=idle_days,
        items=items,
    )


def _fetch_items(conn: sqlite3.Connection, quote_id: int) -> list[QuoteItemRead]:
    rows = conn.execute(
        """
        SELECT id, quote_id, section, name, qty, unit_value, total_value,
               template_key, vhsys_product_id, unit_cost, margin_kind, sort_order
        FROM quote_items
        WHERE quote_id = ?
        ORDER BY section, sort_order, id
        """,
        (quote_id,),
    ).fetchall()
    return [_row_to_item(row) for row in rows]


def _insert_items(conn: sqlite3.Connection, quote_id: int, items: list[QuoteItemWrite]) -> None:
    for item in items:
        conn.execute(
            """
            INSERT INTO quote_items (
                quote_id, section, name, qty, unit_value, total_value,
                template_key, vhsys_product_id, unit_cost, margin_kind, sort_order
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                quote_id,
                item.section,
                item.name,
                item.qty,
                item.unit_value,
                item.computed_total(),
                item.template_key,
                item.vhsys_product_id,
                item.unit_cost,
                item.margin_kind,
                item.sort_order,
            ),
        )


def _replace_items(conn: sqlite3.Connection, quote_id: int, items: list[QuoteItemWrite]) -> None:
    """Upsert por id (mantém ids p/ mensalidades); remove linhas omitidas."""
    existing_rows = {
        int(row["id"]): row
        for row in conn.execute(
            "SELECT id, unit_cost, margin_kind FROM quote_items WHERE quote_id = ?",
            (quote_id,),
        ).fetchall()
    }
    existing = set(existing_rows)
    keep: set[int] = set()
    for item in items:
        total = item.computed_total()
        unit_cost = item.unit_cost
        margin_kind = item.margin_kind
        if item.id is not None and item.id in existing_rows:
            prev = existing_rows[item.id]
            if unit_cost is None:
                unit_cost = _optional_float(prev, "unit_cost")
            if margin_kind is None:
                margin_kind = _optional_margin_kind(prev)
        if item.id is not None and item.id in existing:
            conn.execute(
                """
                UPDATE quote_items
                SET section = ?, name = ?, qty = ?, unit_value = ?, total_value = ?,
                    template_key = ?, vhsys_product_id = ?, unit_cost = ?,
                    margin_kind = ?, sort_order = ?
                WHERE id = ? AND quote_id = ?
                """,
                (
                    item.section,
                    item.name,
                    item.qty,
                    item.unit_value,
                    total,
                    item.template_key,
                    item.vhsys_product_id,
                    unit_cost,
                    margin_kind,
                    item.sort_order,
                    item.id,
                    quote_id,
                ),
            )
            keep.add(item.id)
        else:
            cur = conn.execute(
                """
                INSERT INTO quote_items (
                    quote_id, section, name, qty, unit_value, total_value,
                    template_key, vhsys_product_id, unit_cost, margin_kind, sort_order
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    quote_id,
                    item.section,
                    item.name,
                    item.qty,
                    item.unit_value,
                    total,
                    item.template_key,
                    item.vhsys_product_id,
                    unit_cost,
                    margin_kind,
                    item.sort_order,
                ),
            )
            keep.add(int(cur.lastrowid))
    for leftover in existing - keep:
        conn.execute(
            "DELETE FROM quote_items WHERE id = ? AND quote_id = ?",
            (leftover, quote_id),
        )


def _get_quote_row(conn: sqlite3.Connection, quote_id: int) -> sqlite3.Row | None:
    cols = ", ".join(_QUOTE_COLUMNS)
    return conn.execute(
        f"SELECT {cols} FROM quotes WHERE id = ?",
        (quote_id,),
    ).fetchone()


def quote_pdf_fingerprint(quote: QuoteRead) -> str:
    """Hash de itens e valores que o PDF imprime. Não inclui sent_at nem ticket."""
    items = [
        {
            "section": item.section,
            "name": item.name,
            "qty": item.qty,
            "unit_value": item.unit_value,
            "total_value": item.total_value,
            "sort_order": item.sort_order,
        }
        for item in quote.items
    ]
    modules = [
        {
            "id": mod.id,
            "title": mod.title,
            "discount_pct": mod.discount_pct,
            "discount_value": mod.discount_value,
            "is_mensalidade": mod.is_mensalidade,
            "sort_order": mod.sort_order,
        }
        for mod in quote.modules
    ]
    payload = {
        "items": items,
        "modules": modules,
        "notes": quote.notes,
        "client_name": quote.client_name,
        "cnpj": quote.cnpj,
        "implant_discount_pct": quote.implant_discount_pct,
        "implant_discount_value": quote.implant_discount_value,
        "monthly_discount_pct": quote.monthly_discount_pct,
        "monthly_discount_value": quote.monthly_discount_value,
        "monthly_draft_json": quote.monthly_draft_json,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def stored_pdf_is_current(quote: QuoteRead, settings: Settings) -> bool:
    entry, _warning = read_quote_pdf_base64(quote.pdf_path, settings)
    if entry is None or not quote.pdf_path:
        return False
    root = Path(settings.hub_pdf_dir).expanduser().resolve()
    stamp = (root / quote.pdf_path).resolve().with_suffix(".stamp")
    if not stamp.is_file() or not stamp.is_relative_to(root):
        return False
    return stamp.read_text(encoding="utf-8").strip() == quote_pdf_fingerprint(quote)


class QuoteService:
    def __init__(self, db: HubDatabase) -> None:
        self._db = db

    def create(self, data: QuoteWrite, *, created_by: int | None) -> QuoteRead:
        now = _utcnow_iso()
        modules = list(data.modules if data.modules is not None else seed_default_modules())
        modules = validate_modules_and_items(modules, data.items)
        flat = _legacy_flat_from_modules(modules)
        with self._db.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO quotes (
                    cnpj, client_name, tiflux_client_id, vhsys_client_id,
                    status, lead_temperature, billed_by_type, billed_by_name,
                    implant_payment_plan, implant_discount_pct, implant_discount_value,
                    implant_labor_hours, implant_labor_hourly_rate,
                    monthly_payment_plan, monthly_discount_pct, monthly_discount_value,
                    monthly_labor_hours, monthly_labor_hourly_rate,
                    modules_json,
                    client_email, contact_name, contact_email, contact_phone,
                    recipient_name, recipient_tiflux_id,
                    extra_recipients, notes, internal_notes, title,
                    analyst_hourly_cost, implementation_hours,
                    created_by, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?,
                    'draft', ?, ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?, ?
                )
                """,
                (
                    data.cnpj,
                    data.client_name,
                    data.tiflux_client_id,
                    data.vhsys_client_id,
                    data.lead_temperature,
                    data.billed_by_type,
                    data.billed_by_name,
                    flat["implant_payment_plan"],
                    flat["implant_discount_pct"],
                    flat["implant_discount_value"],
                    None,  # implant labor always null
                    None,
                    flat["monthly_payment_plan"],
                    flat["monthly_discount_pct"],
                    flat["monthly_discount_value"],
                    flat["monthly_labor_hours"],
                    flat["monthly_labor_hourly_rate"],
                    _dump_modules(modules),
                    data.client_email,
                    data.contact_name,
                    data.contact_email,
                    data.contact_phone,
                    data.recipient_name,
                    data.recipient_tiflux_id,
                    _dump_extra_recipients(data.extra_recipients),
                    seed_quote_notes(data.notes, ticket=None),
                    (data.internal_notes.strip() if data.internal_notes else None),
                    data.title,
                    data.analyst_hourly_cost,
                    data.implementation_hours,
                    created_by,
                    now,
                    now,
                ),
            )
            quote_id = int(cur.lastrowid)
            _insert_items(conn, quote_id, data.items)
            row = _get_quote_row(conn, quote_id)
            assert row is not None
            return _row_to_quote(row, _fetch_items(conn, quote_id))

    def list(
        self,
        *,
        status: str | None = None,
        lead_temperature: str | None = None,
        client: str | None = None,
        number: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        q: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[QuoteRead]:
        limit = max(1, min(limit, 500))
        offset = max(0, offset)
        cols = ", ".join(f"q.{c}" for c in _QUOTE_COLUMNS)
        sql = f"SELECT {cols} FROM quotes q"
        where: list[str] = []
        params: list[Any] = []
        if status:
            where.append("q.status = ?")
            params.append(status)
        if lead_temperature:
            where.append("q.lead_temperature = ?")
            params.append(lead_temperature)
            # Filtro de lead = pipeline aberto (ainda não aprovados / contratados).
            where.append("q.status NOT IN ('approved', 'contracted')")
            where.append("(q.ticket_link_status IS NULL OR q.ticket_link_status = 'novo')")
        if client:
            term = client.strip()
            digits = re.sub(r"\D", "", term)
            like = f"%{term}%"
            if digits:
                where.append(
                    "(LOWER(IFNULL(q.client_name, '')) LIKE LOWER(?) OR q.cnpj LIKE ?)"
                )
                params.extend([like, f"%{digits}%"])
            else:
                where.append("LOWER(IFNULL(q.client_name, '')) LIKE LOWER(?)")
                params.append(like)
        quote_id = parse_quote_number(number)
        if quote_id is not None:
            where.append("q.id = ?")
            params.append(quote_id)
        if date_from:
            where.append("substr(q.created_at, 1, 10) >= ?")
            params.append(date_from.strip()[:10])
        if date_to:
            where.append("substr(q.created_at, 1, 10) <= ?")
            params.append(date_to.strip()[:10])
        if q:
            term = q.strip()
            like = f"%{term}%"
            or_parts = [
                "LOWER(IFNULL(q.client_name, '')) LIKE LOWER(?)",
                "LOWER(IFNULL(q.title, '')) LIKE LOWER(?)",
                "LOWER(IFNULL(q.internal_notes, '')) LIKE LOWER(?)",
                "CAST(q.id AS TEXT) LIKE ?",
                "('M' || CAST(q.id AS TEXT)) LIKE UPPER(?)",
                """EXISTS (
                    SELECT 1 FROM quote_items qi
                    WHERE qi.quote_id = q.id AND LOWER(qi.name) LIKE LOWER(?)
                )""",
            ]
            q_params: list[Any] = [like, like, like, like, like, like]
            digits = re.sub(r"\D", "", term)
            if digits:
                or_parts.append("q.cnpj LIKE ?")
                q_params.append(f"%{digits}%")
            money = parse_quote_search_money(term)
            if money is not None:
                or_parts.append(
                    """EXISTS (
                        SELECT 1 FROM quote_items qi
                        WHERE qi.quote_id = q.id AND ROUND(qi.total_value, 2) = ?
                    )"""
                )
                or_parts.append(
                    """(
                        SELECT ROUND(SUM(qi.total_value), 2) FROM quote_items qi
                        WHERE qi.quote_id = q.id
                    ) = ?"""
                )
                q_params.extend([money, money])
            qid = parse_quote_number(term)
            if qid is not None:
                or_parts.append("q.id = ?")
                q_params.append(qid)
            where.append("(" + " OR ".join(or_parts) + ")")
            params.extend(q_params)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY q.updated_at DESC, q.id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        with self._db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [
                _row_to_quote(row, _fetch_items(conn, int(row["id"])))
                for row in rows
            ]

    def get(self, quote_id: int) -> QuoteRead:
        with self._db.connect() as conn:
            row = _get_quote_row(conn, quote_id)
            if row is None:
                raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
            quote = _row_to_quote(row, _fetch_items(conn, quote_id))
            status, error = _last_submit_view(conn, quote_id)
            if status is None:
                return quote
            return quote.model_copy(
                update={"last_submit_status": status, "last_submit_error": error}
            )

    def link_ticket(
        self,
        quote_id: int,
        ticket_number: str,
        *,
        catalog: str | None,
        link_status: TicketLinkStatus,
        snapshot: TifluxTicketPreview | dict[str, Any] | None,
        checked_at: str | None = None,
    ) -> QuoteRead:
        now = checked_at or _utcnow_iso()
        with self._db.connect() as conn:
            row = _get_quote_row(conn, quote_id)
            if row is None:
                raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
            conn.execute(
                """
                UPDATE quotes
                SET tiflux_ticket_number = ?,
                    ticket_link_status = ?,
                    ticket_link_catalog = ?,
                    ticket_link_checked_at = ?,
                    ticket_link_snapshot_json = ?,
                    ticket_activity_at = NULL,
                    ticket_activity_fingerprint = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    ticket_number,
                    link_status,
                    catalog,
                    now,
                    _dump_ticket_snapshot(snapshot),
                    now,
                    quote_id,
                ),
            )
            updated = _get_quote_row(conn, quote_id)
            assert updated is not None
            return _row_to_quote(updated, _fetch_items(conn, quote_id))

    def unlink_ticket(self, quote_id: int) -> QuoteRead:
        now = _utcnow_iso()
        with self._db.connect() as conn:
            row = _get_quote_row(conn, quote_id)
            if row is None:
                raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
            conn.execute(
                """
                UPDATE quotes
                SET tiflux_ticket_number = NULL,
                    ticket_link_status = NULL,
                    ticket_link_catalog = NULL,
                    ticket_link_checked_at = NULL,
                    ticket_link_snapshot_json = NULL,
                    ticket_activity_at = NULL,
                    ticket_activity_fingerprint = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (now, quote_id),
            )
            updated = _get_quote_row(conn, quote_id)
            assert updated is not None
            return _row_to_quote(updated, _fetch_items(conn, quote_id))

    def list_refreshable_ticket_links(self, quote_ids: list[int]) -> list[QuoteRead]:
        if not quote_ids:
            return []
        placeholders = ",".join("?" for _ in quote_ids)
        cols = ", ".join(f"q.{c}" for c in _QUOTE_COLUMNS)
        sql = (
            f"SELECT {cols} FROM quotes q "
            f"WHERE q.id IN ({placeholders}) "
            "AND q.ticket_link_status = 'novo' "
            "AND q.tiflux_ticket_number IS NOT NULL "
            "AND TRIM(q.tiflux_ticket_number) != ''"
        )
        with self._db.connect() as conn:
            rows = conn.execute(sql, quote_ids).fetchall()
            return [
                _row_to_quote(row, _fetch_items(conn, int(row["id"])))
                for row in rows
            ]

    def apply_ticket_link_updates(
        self,
        updates: list[dict[str, Any]],
    ) -> list[QuoteRead]:
        """Aplica classificações já resolvidas (idempotente). Cada item: quote_id + campos."""
        if not updates:
            return []
        now = _utcnow_iso()
        updated: list[QuoteRead] = []
        with self._db.connect() as conn:
            for item in updates:
                quote_id = int(item["quote_id"])
                row = _get_quote_row(conn, quote_id)
                if row is None:
                    continue
                if str(row["ticket_link_status"] or "") != "novo":
                    continue
                checked_at = str(item.get("checked_at") or now)
                activity_sets = ""
                activity_params: list[Any] = []
                if "fingerprint" in item:
                    payload_fp = item.get("fingerprint")
                    fingerprint = "" if payload_fp is None else str(payload_fp)
                    payload_at = item.get("activity_at")
                    resolved_at = resolve_ticket_activity_at(
                        stored_at=_optional_notes_like(row, "ticket_activity_at"),
                        stored_fingerprint=_optional_notes_like(row, "ticket_activity_fingerprint"),
                        payload_at=None if payload_at is None else str(payload_at),
                        payload_fingerprint=fingerprint,
                        now=checked_at,
                    )
                    activity_sets = """,
                        ticket_activity_at = ?,
                        ticket_activity_fingerprint = ?"""
                    activity_params = [resolved_at, fingerprint]
                conn.execute(
                    f"""
                    UPDATE quotes
                    SET ticket_link_status = ?,
                        ticket_link_catalog = ?,
                        ticket_link_checked_at = ?,
                        ticket_link_snapshot_json = ?,
                        updated_at = ?{activity_sets}
                    WHERE id = ?
                      AND ticket_link_status = 'novo'
                    """,
                    (
                        item["link_status"],
                        item.get("catalog"),
                        checked_at,
                        _dump_ticket_snapshot(item.get("snapshot")),
                        checked_at,
                        *activity_params,
                        quote_id,
                    ),
                )
                refreshed = _get_quote_row(conn, quote_id)
                if refreshed is None:
                    continue
                updated.append(_row_to_quote(refreshed, _fetch_items(conn, quote_id)))
        return updated

    def update(self, quote_id: int, data: QuoteUpdate) -> QuoteRead:
        with self._db.connect() as conn:
            row = _get_quote_row(conn, quote_id)
            if row is None:
                raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
            _reject_if_locked(row)

            patch = data.model_dump(exclude_unset=True)
            items_raw = patch.pop("items", None)
            modules_raw = patch.pop("modules", None)
            # Implantação: mão de obra sempre null (schema mantém colunas)
            if "implant_labor_hours" in patch:
                patch["implant_labor_hours"] = None
            if "implant_labor_hourly_rate" in patch:
                patch["implant_labor_hourly_rate"] = None
            if "extra_recipients" in patch:
                patch["extra_recipients"] = _dump_extra_recipients(patch["extra_recipients"])
            if "notes" in patch:
                raw_notes = patch["notes"]
                patch["notes"] = (str(raw_notes).strip() if raw_notes else None) or None
            if "internal_notes" in patch:
                raw = patch["internal_notes"]
                patch["internal_notes"] = (str(raw).strip() if raw else None) or None

            typed_items: list[QuoteItemWrite] | None = None
            if items_raw is not None:
                typed_items = [QuoteItemWrite.model_validate(item) for item in items_raw]

            current_modules = _parse_modules(row)
            if modules_raw is not None:
                mods = [QuoteModule.model_validate(m) for m in modules_raw]
                item_check = typed_items if typed_items is not None else [
                    QuoteItemWrite(
                        section=i.section,
                        name=i.name,
                        qty=i.qty,
                        unit_value=i.unit_value,
                        template_key=i.template_key,
                        vhsys_product_id=i.vhsys_product_id,
                        unit_cost=i.unit_cost,
                        margin_kind=i.margin_kind,
                        sort_order=i.sort_order,
                    )
                    for i in _fetch_items(conn, quote_id)
                ]
                mods = validate_modules_and_items(mods, item_check)
                flat = _legacy_flat_from_modules(mods)
                patch.update(flat)
                patch["modules_json"] = _dump_modules(mods)
            elif typed_items is not None:
                # Itens mudaram sem modules — revalidar contra módulos atuais
                validate_modules_and_items(current_modules, typed_items)
            elif any(
                k.startswith("implant_") or k.startswith("monthly_") for k in patch
            ):
                # Patch flat legado → espelhar nos modules
                mods = list(current_modules)
                updated: list[QuoteModule] = []
                for mod in mods:
                    if mod.legacy_kind == "implantacao":
                        updated.append(
                            mod.model_copy(
                                update={
                                    "payment_plan": patch.get(
                                        "implant_payment_plan", mod.payment_plan
                                    ),
                                    "discount_pct": patch.get(
                                        "implant_discount_pct", mod.discount_pct
                                    ),
                                    "discount_value": patch.get(
                                        "implant_discount_value", mod.discount_value
                                    ),
                                    "labor_hours": None,
                                    "labor_hourly_rate": None,
                                    "show_labor": False,
                                }
                            )
                        )
                    elif mod.legacy_kind == "mensalidade":
                        updated.append(
                            mod.model_copy(
                                update={
                                    "payment_plan": patch.get(
                                        "monthly_payment_plan", mod.payment_plan
                                    ),
                                    "discount_pct": patch.get(
                                        "monthly_discount_pct", mod.discount_pct
                                    ),
                                    "discount_value": patch.get(
                                        "monthly_discount_value", mod.discount_value
                                    ),
                                    "labor_hours": patch.get(
                                        "monthly_labor_hours", mod.labor_hours
                                    ),
                                    "labor_hourly_rate": patch.get(
                                        "monthly_labor_hourly_rate",
                                        mod.labor_hourly_rate,
                                    ),
                                }
                            )
                        )
                    else:
                        updated.append(mod)
                patch["modules_json"] = _dump_modules(updated)

            now = _utcnow_iso()
            if patch:
                sets = ", ".join(f"{key} = ?" for key in patch)
                values = list(patch.values())
                values.extend([now, quote_id])
                conn.execute(
                    f"UPDATE quotes SET {sets}, updated_at = ? WHERE id = ?",
                    values,
                )
            else:
                conn.execute(
                    "UPDATE quotes SET updated_at = ? WHERE id = ?",
                    (now, quote_id),
                )

            if typed_items is not None:
                _replace_items(conn, quote_id, typed_items)

            updated = _get_quote_row(conn, quote_id)
            assert updated is not None
            return _row_to_quote(updated, _fetch_items(conn, quote_id))

    def delete(self, quote_id: int, *, confirm: bool = False) -> None:
        self.delete_many([quote_id], confirm=confirm)

    def delete_many(self, quote_ids: list[int], *, confirm: bool = False) -> None:
        unique = list(dict.fromkeys(quote_ids))
        if not unique:
            raise QuoteConflictError("Nenhum orçamento selecionado.")
        with self._db.connect() as conn:
            rows = []
            for quote_id in unique:
                row = _get_quote_row(conn, quote_id)
                if row is None:
                    raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
                rows.append(row)
            blocked = [
                text
                for text in (_delete_confirm_reason(row) for row in rows)
                if text and not confirm
            ]
            if blocked:
                raise QuoteConflictError(" ".join(blocked))
            pdf_names: list[str] = []
            for row in rows:
                pdf_names.extend(_quote_pdf_names(conn, int(row["id"]), row["pdf_path"]))
            for quote_id in unique:
                conn.execute("DELETE FROM quotes WHERE id = ?", (quote_id,))
            for name in pdf_names:
                try:
                    path = self._resolve_stored_pdf(name)
                except QuoteNotFoundError:
                    continue
                if path.is_file():
                    path.unlink()

    def approve(self, quote_id: int) -> QuoteRead:
        """Transição local → approved. Outbox quote.approved = O3/fast-follow (não dispara)."""
        with self._db.connect() as conn:
            row = _get_quote_row(conn, quote_id)
            if row is None:
                raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
            current = str(row["status"])
            if current == "approved":
                return _row_to_quote(row, _fetch_items(conn, quote_id))
            if current not in _APPROVABLE_STATUSES:
                raise QuoteConflictError(
                    f"Não é possível aprovar orçamento com status '{current}'."
                )
            now = _utcnow_iso()
            conn.execute(
                """
                UPDATE quotes
                SET status = 'approved', approved_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, quote_id),
            )
            updated = _get_quote_row(conn, quote_id)
            assert updated is not None
            return _row_to_quote(updated, _fetch_items(conn, quote_id))

    def _pdf_for_submit(
        self,
        quote_id: int,
        pdf_path: str | None,
        settings: Settings,
    ) -> dict[str, str]:
        """Gera o PDF se não houver arquivo e devolve o anexo do outbox."""
        stored = str(pdf_path or "").strip() or None
        entry, warning = read_quote_pdf_base64(stored, settings)
        missing = entry is None and (
            not stored
            or (warning or "").startswith("PDF ausente")
            or "não encontrado" in (warning or "")
        )
        if missing:
            try:
                generated, _dest = self.generate_pdf(quote_id)
            except Exception as exc:
                logger.warning("quote.submit pdf quote_id=%s erro=%s", quote_id, exc)
                raise QuoteConflictError(
                    "Não foi possível gerar o PDF do orçamento"
                ) from exc
            stored = generated.pdf_path
            entry, warning = read_quote_pdf_base64(stored, settings)
        if entry is None:
            if warning and warning.startswith("PDF acima"):
                raise QuoteConflictError("PDF acima de 25 MB.")
            if warning and warning.startswith("PDF inválido"):
                raise QuoteConflictError("PDF inválido.")
            raise QuoteConflictError("Não foi possível gerar o PDF do orçamento")
        return {
            "filename": f"Orcamento-M{quote_id}.pdf",
            "content_base64": entry["base64"],
        }

    def submit(
        self,
        quote_id: int,
        body: QuoteSubmitBody,
        *,
        settings: Settings | None = None,
    ) -> tuple[QuoteSubmitResult, int]:
        """Novo quote.submit. Não muda status e não fala com o TiFlux."""
        cfg = settings or get_settings()
        dry_run = bool(cfg.hub_dry_run)
        with self._db.connect() as conn:
            row = _get_quote_row(conn, quote_id)
            if row is None:
                raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
            if is_template_placeholder_cnpj(str(row["cnpj"])):
                raise QuoteConflictError(
                    "Vincule um cliente TiFlux (CPF ou CNPJ) antes de enviar o orçamento."
                )
            pdf_path = str(row["pdf_path"]).strip() if row["pdf_path"] else None
        pdf = self._pdf_for_submit(quote_id, pdf_path, cfg)
        suffix = uuid.uuid4().hex
        with self._db.connect() as conn:
            row = _get_quote_row(conn, quote_id)
            if row is None:
                raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
            now = _utcnow_iso()
            conn.execute(
                """
                UPDATE quotes
                SET updated_at = ?, client_email = ?, extra_recipients = ?,
                    last_submit_subject = ?, last_submit_message = ?
                WHERE id = ?
                """,
                (
                    now,
                    body.to,
                    _dump_extra_recipients(body.cc),
                    body.subject,
                    body.message,
                    quote_id,
                ),
            )
            updated = _get_quote_row(conn, quote_id)
            assert updated is not None
            quote = _row_to_quote(updated, _fetch_items(conn, quote_id))
            try:
                outbox_id, _envelope = insert_pending(
                    conn,
                    event="quote.submit",
                    resource_type="quote",
                    resource_id=quote_id,
                    payload={
                        "quote": quote.model_dump(),
                        "pdf_path": quote.pdf_path,
                        "pdf": {
                            "filename": pdf["filename"],
                            "content_base64": pdf["content_base64"],
                        },
                        "email": {
                            "subject": body.subject,
                            "message": body.message,
                        },
                        "recipients": {
                            "to": body.to,
                            "to_name": quote.recipient_display_name,
                            "to_registered": bool((quote.recipient_name or "").strip()),
                            "cc": list(body.cc),
                        },
                    },
                    dry_run=dry_run,
                    settings=cfg,
                    idempotency_suffix=suffix,
                )
            except OutboxConflictError as exc:
                raise QuoteConflictError(str(exc)) from exc
            except OutboxError as exc:
                raise QuoteConflictError(str(exc)) from exc

            result = QuoteSubmitResult(
                quote,
                outbox_id=outbox_id,
                outbox_status="pending",
                dry_run=dry_run,
            )
            return result, outbox_id

    def mark_sent(self, quote_id: int) -> QuoteRead:
        """draft|submitted → sent. Segunda vez é 409. TiFlux fica no router."""
        with self._db.connect() as conn:
            row = _get_quote_row(conn, quote_id)
            if row is None:
                raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
            current = str(row["status"])
            sent_at = str(row["sent_at"] or "").strip()
            if sent_at or current == "sent":
                raise QuoteConflictError("Orçamento já marcado como enviado.")
            if current not in _MARK_SENT_STATUSES:
                raise QuoteConflictError(
                    f"Só é possível mark-sent com status draft ou submitted (atual: '{current}')."
                )
            now = _utcnow_iso()
            conn.execute(
                """
                UPDATE quotes
                SET status = 'sent', sent_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, quote_id),
            )
            updated = _get_quote_row(conn, quote_id)
            assert updated is not None
            return _row_to_quote(updated, _fetch_items(conn, quote_id))

    def record_ticket_reply(
        self,
        quote_id: int,
        *,
        ticket_number: str,
        answer_id: str | None,
        actor_email: str | None,
        client_email: str,
        message: str,
    ) -> QuoteRead:
        """Histórico da answer. sent_at e status=sent só na primeira resposta."""
        now = _utcnow_iso()
        with self._db.connect() as conn:
            row = _get_quote_row(conn, quote_id)
            if row is None:
                raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
            conn.execute(
                """
                INSERT INTO quote_ticket_replies
                    (quote_id, ticket_number, answer_id, actor_email, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (quote_id, ticket_number, answer_id, actor_email, now),
            )
            already = str(row["sent_at"] or "").strip()
            if already:
                conn.execute(
                    """
                    UPDATE quotes
                    SET updated_at = ?, client_email = ?, last_submit_message = ?
                    WHERE id = ?
                    """,
                    (now, client_email, message, quote_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE quotes
                    SET status = CASE WHEN status = 'approved' THEN status ELSE 'sent' END,
                        sent_at = ?,
                        updated_at = ?,
                        client_email = ?,
                        last_submit_message = ?
                    WHERE id = ?
                    """,
                    (now, now, client_email, message, quote_id),
                )
            updated = _get_quote_row(conn, quote_id)
            assert updated is not None
            return _row_to_quote(updated, _fetch_items(conn, quote_id))

    def mark_tiflux_sent_applied(self, quote_id: int) -> QuoteRead:
        """Marca a primeira publicação de mensagem/anexo no ticket. Idempotente."""
        now = _utcnow_iso()
        with self._db.connect() as conn:
            conn.execute(
                """
                UPDATE quotes
                SET tiflux_sent_applied_at = COALESCE(tiflux_sent_applied_at, ?),
                    updated_at = ?
                WHERE id = ?
                """,
                (now, now, quote_id),
            )
            updated = _get_quote_row(conn, quote_id)
            if updated is None:
                raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
            return _row_to_quote(updated, _fetch_items(conn, quote_id))

    def record_sent_activity(
        self,
        quote_id: int,
        *,
        activity_at: str,
        fingerprint: str | None,
    ) -> QuoteRead:
        """Baseline do relógio no mark-sent. Não mexe em quotes.updated_at."""
        with self._db.connect() as conn:
            row = _get_quote_row(conn, quote_id)
            if row is None:
                raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
            conn.execute(
                """
                UPDATE quotes
                SET ticket_activity_at = ?,
                    ticket_activity_fingerprint = ?
                WHERE id = ?
                """,
                (activity_at, fingerprint, quote_id),
            )
            updated = _get_quote_row(conn, quote_id)
            assert updated is not None
            return _row_to_quote(updated, _fetch_items(conn, quote_id))

    def list_templates(self) -> list[QuoteTemplateRead]:
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, key, name, section, lines_json, created_at
                FROM quote_templates
                ORDER BY section, name, id
                """
            ).fetchall()
        return [self._row_to_template(row) for row in rows]

    def get_template(self, template_id: int) -> QuoteTemplateRead:
        with self._db.connect() as conn:
            row = conn.execute(
                """
                SELECT id, key, name, section, lines_json, created_at
                FROM quote_templates
                WHERE id = ?
                """,
                (template_id,),
            ).fetchone()
        if row is None:
            raise QuoteNotFoundError(f"Modelo {template_id} não encontrado.")
        return self._row_to_template(row)

    def create_template(self, data: QuoteTemplateWrite) -> QuoteTemplateRead:
        lines = self._normalize_template_lines(data.lines)
        key = data.key or self._allocate_template_key(data.name, data.section)
        now = _utcnow_iso()
        with self._db.connect() as conn:
            existing = conn.execute(
                "SELECT id FROM quote_templates WHERE key = ?",
                (key,),
            ).fetchone()
            if existing is not None:
                raise QuoteConflictError(f"Já existe modelo com key '{key}'.")
            cur = conn.execute(
                """
                INSERT INTO quote_templates (key, name, section, lines_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (key, data.name, data.section, json.dumps(lines, ensure_ascii=False), now),
            )
            template_id = int(cur.lastrowid)
        return self.get_template(template_id)

    def update_template(
        self, template_id: int, data: QuoteTemplateUpdate
    ) -> QuoteTemplateRead:
        current = self.get_template(template_id)
        name = data.name if data.name is not None else current.name
        section = data.section if data.section is not None else current.section
        if data.lines is not None:
            lines = self._normalize_template_lines(data.lines)
        else:
            lines = [
                {
                    "name": line.name,
                    "qty": line.qty,
                    "unit_value": line.unit_value,
                    "sort_order": line.sort_order,
                }
                for line in current.lines
            ]
        with self._db.connect() as conn:
            cur = conn.execute(
                """
                UPDATE quote_templates
                SET name = ?, section = ?, lines_json = ?
                WHERE id = ?
                """,
                (name, section, json.dumps(lines, ensure_ascii=False), template_id),
            )
            if cur.rowcount == 0:
                raise QuoteNotFoundError(f"Modelo {template_id} não encontrado.")
        return self.get_template(template_id)

    def delete_template(self, template_id: int) -> None:
        with self._db.connect() as conn:
            cur = conn.execute(
                "DELETE FROM quote_templates WHERE id = ?",
                (template_id,),
            )
            if cur.rowcount == 0:
                raise QuoteNotFoundError(f"Modelo {template_id} não encontrado.")

    def list_module_templates(self) -> list[QuoteModuleTemplateRead]:
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, key, name, title, show_labor, notes, billed_by_name,
                       billed_by_cnpj, simplified, display_name, is_mensalidade,
                       lines_json, created_at
                FROM quote_module_templates
                ORDER BY name, id
                """
            ).fetchall()
        return [self._row_to_module_template(row) for row in rows]

    def get_module_template(self, template_id: int) -> QuoteModuleTemplateRead:
        with self._db.connect() as conn:
            row = conn.execute(
                """
                SELECT id, key, name, title, show_labor, notes, billed_by_name,
                       billed_by_cnpj, simplified, display_name, is_mensalidade,
                       lines_json, created_at
                FROM quote_module_templates
                WHERE id = ?
                """,
                (template_id,),
            ).fetchone()
        if row is None:
            raise QuoteNotFoundError(f"Modelo de módulo {template_id} não encontrado.")
        return self._row_to_module_template(row)

    def create_module_template(
        self, data: QuoteModuleTemplateWrite
    ) -> QuoteModuleTemplateRead:
        lines = self._normalize_template_lines(data.lines)
        key = data.key or self._allocate_module_template_key(data.name)
        now = _utcnow_iso()
        with self._db.connect() as conn:
            existing = conn.execute(
                "SELECT id FROM quote_module_templates WHERE key = ?",
                (key,),
            ).fetchone()
            if existing is not None:
                raise QuoteConflictError(f"Já existe modelo de módulo com key '{key}'.")
            cur = conn.execute(
                """
                INSERT INTO quote_module_templates
                    (key, name, title, show_labor, notes, billed_by_name,
                     billed_by_cnpj, simplified, display_name, is_mensalidade,
                     lines_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key,
                    data.name,
                    data.title,
                    1 if data.show_labor else 0,
                    data.notes,
                    data.billed_by_name,
                    data.billed_by_cnpj,
                    1 if data.simplified else 0,
                    data.display_name,
                    1 if data.is_mensalidade else 0,
                    json.dumps(lines, ensure_ascii=False),
                    now,
                ),
            )
            template_id = int(cur.lastrowid)
        return self.get_module_template(template_id)

    def update_module_template(
        self, template_id: int, data: QuoteModuleTemplateUpdate
    ) -> QuoteModuleTemplateRead:
        current = self.get_module_template(template_id)
        name = data.name if data.name is not None else current.name
        title = data.title if data.title is not None else current.title
        show_labor = (
            data.show_labor if data.show_labor is not None else current.show_labor
        )
        notes = data.notes if "notes" in data.model_fields_set else current.notes
        billed_by_name = (
            data.billed_by_name
            if "billed_by_name" in data.model_fields_set
            else current.billed_by_name
        )
        billed_by_cnpj = (
            data.billed_by_cnpj
            if "billed_by_cnpj" in data.model_fields_set
            else current.billed_by_cnpj
        )
        simplified = (
            data.simplified if data.simplified is not None else current.simplified
        )
        is_mensalidade = (
            data.is_mensalidade
            if data.is_mensalidade is not None
            else current.is_mensalidade
        )
        display_name = (
            data.display_name
            if "display_name" in data.model_fields_set
            else current.display_name
        )
        if data.lines is not None:
            lines = self._normalize_template_lines(data.lines)
        else:
            lines = [
                {
                    "name": line.name,
                    "qty": line.qty,
                    "unit_value": line.unit_value,
                    "sort_order": line.sort_order,
                }
                for line in current.lines
            ]
        with self._db.connect() as conn:
            cur = conn.execute(
                """
                UPDATE quote_module_templates
                SET name = ?, title = ?, show_labor = ?, notes = ?, billed_by_name = ?,
                    billed_by_cnpj = ?, simplified = ?, display_name = ?,
                    is_mensalidade = ?,
                    lines_json = ?
                WHERE id = ?
                """,
                (
                    name,
                    title,
                    1 if show_labor else 0,
                    notes,
                    billed_by_name,
                    billed_by_cnpj,
                    1 if simplified else 0,
                    display_name,
                    1 if is_mensalidade else 0,
                    json.dumps(lines, ensure_ascii=False),
                    template_id,
                ),
            )
            if cur.rowcount == 0:
                raise QuoteNotFoundError(
                    f"Modelo de módulo {template_id} não encontrado."
                )
        return self.get_module_template(template_id)

    def delete_module_template(self, template_id: int) -> None:
        with self._db.connect() as conn:
            cur = conn.execute(
                "DELETE FROM quote_module_templates WHERE id = ?",
                (template_id,),
            )
            if cur.rowcount == 0:
                raise QuoteNotFoundError(
                    f"Modelo de módulo {template_id} não encontrado."
                )

    @staticmethod
    def _row_to_template(row: sqlite3.Row) -> QuoteTemplateRead:
        raw = json.loads(str(row["lines_json"]))
        lines = [QuoteTemplateLine.model_validate(line) for line in raw]
        return QuoteTemplateRead(
            id=int(row["id"]),
            key=str(row["key"]),
            name=str(row["name"]),
            section=row["section"],
            lines=lines,
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_module_template(row: sqlite3.Row) -> QuoteModuleTemplateRead:
        raw = json.loads(str(row["lines_json"]))
        lines = [QuoteTemplateLine.model_validate(line) for line in raw]
        return QuoteModuleTemplateRead(
            id=int(row["id"]),
            key=str(row["key"]),
            name=str(row["name"]),
            title=str(row["title"]),
            show_labor=bool(row["show_labor"]),
            notes=row["notes"],
            billed_by_name=row["billed_by_name"],
            billed_by_cnpj=row["billed_by_cnpj"] if "billed_by_cnpj" in row.keys() else None,
            simplified=bool(row["simplified"]) if "simplified" in row.keys() else False,
            display_name=row["display_name"] if "display_name" in row.keys() else None,
            is_mensalidade=(
                bool(row["is_mensalidade"]) if "is_mensalidade" in row.keys() else False
            ),
            lines=lines,
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _normalize_template_lines(lines: list[QuoteTemplateLine]) -> list[dict[str, Any]]:
        ordered = sorted(enumerate(lines), key=lambda pair: (pair[1].sort_order, pair[0]))
        return [
            {
                "name": line.name,
                "qty": line.qty,
                "unit_value": line.unit_value,
                "sort_order": idx,
            }
            for idx, (_orig_i, line) in enumerate(ordered)
        ]

    def _allocate_template_key(self, name: str, section: str) -> str:
        base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        if not base:
            base = "modelo"
        prefix = f"{section}_{base}"[:72]
        candidate = prefix
        with self._db.connect() as conn:
            n = 2
            while True:
                exists = conn.execute(
                    "SELECT 1 FROM quote_templates WHERE key = ?",
                    (candidate,),
                ).fetchone()
                if exists is None:
                    return candidate
                candidate = f"{prefix}_{n}"[:80]
                n += 1

    def _allocate_module_template_key(self, name: str) -> str:
        base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        if not base:
            base = "modulo"
        prefix = f"mod_{base}"[:72]
        candidate = prefix
        with self._db.connect() as conn:
            n = 2
            while True:
                exists = conn.execute(
                    "SELECT 1 FROM quote_module_templates WHERE key = ?",
                    (candidate,),
                ).fetchone()
                if exists is None:
                    return candidate
                candidate = f"{prefix}_{n}"[:80]
                n += 1

    def list_proposal_templates(self) -> list[QuoteProposalTemplateRead]:
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, name, modules_json, items_json, created_at, updated_at
                FROM quote_proposal_templates
                ORDER BY name, id
                """
            ).fetchall()
        return [self._row_to_proposal_template(row) for row in rows]

    def get_proposal_template(self, template_id: int) -> QuoteProposalTemplateRead:
        with self._db.connect() as conn:
            row = conn.execute(
                """
                SELECT id, name, modules_json, items_json, created_at, updated_at
                FROM quote_proposal_templates
                WHERE id = ?
                """,
                (template_id,),
            ).fetchone()
        if row is None:
            raise QuoteNotFoundError(f"Modelo de orçamento {template_id} não encontrado.")
        return self._row_to_proposal_template(row)

    def create_proposal_template(
        self, data: QuoteProposalTemplateWrite
    ) -> QuoteProposalTemplateRead:
        now = _utcnow_iso()
        modules_json = json.dumps(
            [m.model_dump() for m in data.modules], ensure_ascii=False
        )
        items_json = json.dumps(
            [i.model_dump() for i in data.items], ensure_ascii=False
        )
        with self._db.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO quote_proposal_templates
                    (name, modules_json, items_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (data.name, modules_json, items_json, now, now),
            )
            template_id = int(cur.lastrowid)
        return self.get_proposal_template(template_id)

    def update_proposal_template(
        self, template_id: int, data: QuoteProposalTemplateUpdate
    ) -> QuoteProposalTemplateRead:
        current = self.get_proposal_template(template_id)
        name = data.name if data.name is not None else current.name
        modules = data.modules if data.modules is not None else current.modules
        items = data.items if data.items is not None else current.items
        if data.modules is not None:
            items = data.items if data.items is not None else []
            modules = validate_modules_and_items(modules, items)
        now = _utcnow_iso()
        with self._db.connect() as conn:
            cur = conn.execute(
                """
                UPDATE quote_proposal_templates
                SET name = ?, modules_json = ?, items_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name,
                    json.dumps([m.model_dump() for m in modules], ensure_ascii=False),
                    json.dumps([i.model_dump() for i in items], ensure_ascii=False),
                    now,
                    template_id,
                ),
            )
            if cur.rowcount == 0:
                raise QuoteNotFoundError(
                    f"Modelo de orçamento {template_id} não encontrado."
                )
        return self.get_proposal_template(template_id)

    def delete_proposal_template(self, template_id: int) -> None:
        with self._db.connect() as conn:
            cur = conn.execute(
                "DELETE FROM quote_proposal_templates WHERE id = ?",
                (template_id,),
            )
            if cur.rowcount == 0:
                raise QuoteNotFoundError(
                    f"Modelo de orçamento {template_id} não encontrado."
                )

    @staticmethod
    def _row_to_proposal_template(row: sqlite3.Row) -> QuoteProposalTemplateRead:
        modules_raw = json.loads(str(row["modules_json"]))
        items_raw = json.loads(str(row["items_json"]))
        modules = [QuoteModule.model_validate(m) for m in modules_raw]
        items = [QuoteItemWrite.model_validate(i) for i in items_raw]
        return QuoteProposalTemplateRead(
            id=int(row["id"]),
            name=str(row["name"]),
            modules=modules,
            items=items,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _pdf_root(self) -> Path:
        root = Path(get_settings().hub_pdf_dir).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _resolve_stored_pdf(self, filename: str) -> Path:
        """Resolve filename UUID sob HUB_PDF_DIR — rejeita path traversal."""
        name = Path(filename).name
        if name != filename or not _UUID_PDF_RE.match(name):
            raise QuoteNotFoundError("PDF inválido ou ausente.")
        root = self._pdf_root()
        target = (root / name).resolve()
        if not target.is_relative_to(root):
            raise QuoteNotFoundError("PDF inválido ou ausente.")
        return target

    def _discard_stored_pdf(self, filename: str) -> None:
        try:
            path = self._resolve_stored_pdf(filename)
        except QuoteNotFoundError:
            return
        if path.is_file():
            path.unlink()
        stamp = path.with_suffix(".stamp")
        if stamp.is_file():
            stamp.unlink()

    def update_monthly_draft(
        self,
        quote_id: int,
        draft: QuoteMonthlyDraftWrite,
    ) -> QuoteRead:
        # valida e persiste rascunho; o snapshot da versão só é criado no clique em "Salvar orçamento"
        allocs = draft.allocations
        with self._db.connect() as conn:
            if allocs:
                license_ids = [a.item_id for a in allocs]
                placeholders = ",".join("?" for _ in license_ids)
                rows = conn.execute(
                    f"""
                    SELECT id, total_value
                    FROM quote_items
                    WHERE quote_id = ? AND id IN ({placeholders})
                    """,
                    (quote_id, *license_ids),
                ).fetchall()
                by_id = {int(r["id"]): float(r["total_value"]) for r in rows}
                if len(by_id) != len(license_ids):
                    raise QuoteNotFoundError(
                        "Mensalidades: alguns quote_items selecionados não pertencem ao orçamento."
                    )
                for a in allocs:
                    line_total = round(by_id[a.item_id], 2)
                    split = round(float(a.fornecedor_amount) + float(a.intermediador_amount), 2)
                    if abs(line_total - split) > 0.01:
                        raise QuoteConflictError(
                            f"Mensalidades inválidas: fornecedor+intermediador ({split}) "
                            f"deve bater com a linha {a.item_id} ({line_total})."
                        )
                monthly_json = json.dumps(draft.model_dump(), ensure_ascii=False)
            else:
                monthly_json = None
            now = _utcnow_iso()
            conn.execute(
                """
                UPDATE quotes
                SET monthly_draft_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (monthly_json, now, quote_id),
            )
            updated_row = _get_quote_row(conn, quote_id)
            assert updated_row is not None
            return _row_to_quote(updated_row, _fetch_items(conn, quote_id))

    def apply_item_unit_costs(
        self,
        quote_id: int,
        costs: dict[int, float | None],
        kinds: dict[int, str | None] | None = None,
    ) -> QuoteRead:
        kind_map = kinds or {}
        with self._db.connect() as conn:
            row = _get_quote_row(conn, quote_id)
            if row is None:
                raise QuoteNotFoundError(f"Orçamento {quote_id} não encontrado.")
            _reject_if_locked(row)
            now = _utcnow_iso()
            item_ids = set(costs) | set(kind_map)
            for item_id in item_ids:
                unit_cost = costs[item_id] if item_id in costs else None
                kind = kind_map.get(item_id)
                if item_id in costs and item_id in kind_map:
                    conn.execute(
                        """
                        UPDATE quote_items
                        SET unit_cost = ?,
                            margin_kind = CASE
                                WHEN (margin_kind IS NULL OR trim(margin_kind) = '')
                                     AND ? IS NOT NULL THEN ?
                                ELSE margin_kind
                            END
                        WHERE id = ? AND quote_id = ?
                        """,
                        (unit_cost, kind, kind, item_id, quote_id),
                    )
                elif item_id in costs:
                    conn.execute(
                        """
                        UPDATE quote_items SET unit_cost = ?
                        WHERE id = ? AND quote_id = ?
                        """,
                        (unit_cost, item_id, quote_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE quote_items
                        SET margin_kind = CASE
                            WHEN (margin_kind IS NULL OR trim(margin_kind) = '')
                                 AND ? IS NOT NULL THEN ?
                            ELSE margin_kind
                        END
                        WHERE id = ? AND quote_id = ?
                        """,
                        (kind, kind, item_id, quote_id),
                    )
            conn.execute(
                "UPDATE quotes SET updated_at = ? WHERE id = ?",
                (now, quote_id),
            )
            updated = _get_quote_row(conn, quote_id)
            assert updated is not None
            return _row_to_quote(updated, _fetch_items(conn, quote_id))

    def list_versions(self, quote_id: int, *, limit: int = 100) -> list[QuoteVersionRead]:
        limit = max(1, min(limit, 200))
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, quote_id, version_number, snapshot_notes, snapshot_monthly_json,
                       pdf_path, created_at
                FROM quote_versions
                WHERE quote_id = ?
                ORDER BY version_number DESC, id DESC
                LIMIT ?
                """,
                (quote_id, limit),
            ).fetchall()
        return [
            QuoteVersionRead(
                id=int(r["id"]),
                quote_id=int(r["quote_id"]),
                version_number=int(r["version_number"]),
                snapshot_notes=r["snapshot_notes"],
                snapshot_monthly_json=r["snapshot_monthly_json"],
                pdf_path=r["pdf_path"],
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    def _row_to_version(self, row: sqlite3.Row) -> QuoteVersionRead:
        return QuoteVersionRead(
            id=int(row["id"]),
            quote_id=int(row["quote_id"]),
            version_number=int(row["version_number"]),
            snapshot_notes=row["snapshot_notes"],
            snapshot_monthly_json=row["snapshot_monthly_json"],
            pdf_path=row["pdf_path"],
            created_at=str(row["created_at"]),
        )

    def get_version(self, quote_id: int, version_id: int) -> QuoteVersionRead:
        with self._db.connect() as conn:
            row = conn.execute(
                """
                SELECT id, quote_id, version_number, snapshot_notes, snapshot_monthly_json,
                       pdf_path, created_at
                FROM quote_versions
                WHERE id = ? AND quote_id = ?
                """,
                (version_id, quote_id),
            ).fetchone()
        if row is None:
            raise QuoteNotFoundError(
                f"Versão {version_id} não encontrada no orçamento {quote_id}."
            )
        return self._row_to_version(row)

    def create_version(
        self,
        quote_id: int,
        *,
        created_by: int | None,
        settings: Settings | None = None,
    ) -> QuoteVersionRead:
        # settings / created_by: snapshot usa Settings; created_by reservado
        _ = created_by
        quote = self.get(quote_id)
        snapshot_modules_json = _dump_modules(quote.modules)
        snapshot_items_json = _dump_items(quote.items)
        from src.quotes.margin import compute_quote_margin

        cfg = settings or get_settings()
        snapshot_margin_json = compute_quote_margin(
            quote, default_analyst_hourly_cost=cfg.quote_analyst_hourly_cost
        ).model_dump_json()
        now = _utcnow_iso()
        with self._db.connect() as conn:
            cur = conn.execute(
                """
                SELECT COALESCE(MAX(version_number), 0) + 1 AS next_v
                FROM quote_versions
                WHERE quote_id = ?
                """,
                (quote_id,),
            )
            next_v = int(cur.fetchone()["next_v"])
            cur2 = conn.execute(
                """
                INSERT INTO quote_versions (
                    quote_id, version_number,
                    snapshot_modules_json, snapshot_items_json,
                    snapshot_notes, snapshot_monthly_json, snapshot_margin_json,
                    pdf_path,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    quote_id,
                    next_v,
                    snapshot_modules_json,
                    snapshot_items_json,
                    quote.notes,
                    quote.monthly_draft_json,
                    snapshot_margin_json,
                    now,
                    now,
                ),
            )
            version_id = int(cur2.lastrowid)
            conn.execute(
                """
                UPDATE quotes
                SET active_quote_version_id = ?, current_version_number = ?, updated_at = ?
                WHERE id = ?
                """,
                (version_id, next_v, now, quote_id),
            )

        self.generate_pdf(quote_id, version_id=version_id)
        return self.get_version(quote_id, version_id)

    def generate_pdf(
        self,
        quote_id: int,
        *,
        issuer: QuotePdfIssuer | None = None,
        client: QuotePdfClient | None = None,
        version_id: int | None = None,
        from_live: bool = False,
        technician_name: str | None = None,
    ) -> tuple[QuoteRead, Path]:
        """Gera PDF da versão pedida (default: ativa) e salva UUID sob HUB_PDF_DIR."""
        quote = self.get(quote_id)
        if from_live:
            target_version_id = None
            version_number = quote.current_version_number
            snapshot_monthly_json = quote.monthly_draft_json
            old_version_pdf = None
        else:
            target_version_id = version_id if version_id is not None else quote.active_quote_version_id
            version_number = None
            snapshot_monthly_json = quote.monthly_draft_json
            old_version_pdf = None
            if target_version_id is not None:
                with self._db.connect() as conn:
                    v = conn.execute(
                        """
                        SELECT version_number, snapshot_modules_json, snapshot_items_json,
                               snapshot_notes, snapshot_monthly_json, id, pdf_path
                        FROM quote_versions
                        WHERE id = ? AND quote_id = ?
                        """,
                        (target_version_id, quote_id),
                    ).fetchone()
                    if v is None:
                        target_version_id = None
                    else:
                        version_number = int(v["version_number"])
                        snapshot_monthly_json = v["snapshot_monthly_json"]
                        snapshot_notes = v["snapshot_notes"]
                        old_version_pdf = v["pdf_path"]
                        modules_raw = json.loads(str(v["snapshot_modules_json"] or "[]"))
                        items_raw = json.loads(str(v["snapshot_items_json"] or "[]"))
                        modules = [QuoteModule.model_validate(m) for m in modules_raw]
                        items = [QuoteItemRead.model_validate(i) for i in items_raw]
                        quote = quote.model_copy(
                            update={
                                "modules": modules,
                                "items": items,
                                "notes": snapshot_notes,
                            }
                        )
        root = self._pdf_root()
        filename = f"{uuid.uuid4()}.pdf"
        dest = (root / filename).resolve()
        if not dest.is_relative_to(root):
            raise QuoteConflictError("Falha ao resolver path do PDF.")

        from src.quotes.pdf import render_quote_pdf

        render_quote_pdf(
            quote,
            dest,
            issuer=issuer,
            client=client,
            version_number=version_number,
            monthly_draft_json=snapshot_monthly_json,
            technician_name=technician_name,
        )
        dest.with_suffix(".stamp").write_text(
            quote_pdf_fingerprint(quote),
            encoding="utf-8",
        )

        now = _utcnow_iso()
        with self._db.connect() as conn:
            if target_version_id is not None:
                if old_version_pdf and old_version_pdf != filename:
                    self._discard_stored_pdf(str(old_version_pdf))
                conn.execute(
                    """
                    UPDATE quote_versions
                    SET pdf_path = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (filename, now, target_version_id),
                )
                live = _get_quote_row(conn, quote_id)
                active = (
                    int(live["active_quote_version_id"])
                    if live is not None and live["active_quote_version_id"] is not None
                    else None
                )
                if active == target_version_id:
                    conn.execute(
                        """
                        UPDATE quotes
                        SET pdf_path = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (filename, now, quote_id),
                    )
            else:
                old_name = quote.pdf_path
                if old_name and old_name != filename:
                    self._discard_stored_pdf(old_name)
                conn.execute(
                    """
                    UPDATE quotes
                    SET pdf_path = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (filename, now, quote_id),
                )

            row = _get_quote_row(conn, quote_id)
            assert row is not None
            updated = _row_to_quote(row, _fetch_items(conn, quote_id))

        return updated, dest

    def get_pdf_file(self, quote_id: int) -> Path:
        """Regenera PDF live e devolve o Path (layout sempre atual)."""
        _, dest = self.generate_pdf(quote_id, from_live=True)
        return dest

    def get_version_pdf_file(self, quote_id: int, version_id: int) -> Path:
        with self._db.connect() as conn:
            row = conn.execute(
                """
                SELECT pdf_path
                FROM quote_versions
                WHERE id = ? AND quote_id = ?
                """,
                (version_id, quote_id),
            ).fetchone()
        if row is None:
            raise QuoteNotFoundError(f"Versão {version_id} não encontrada no orçamento {quote_id}.")
        _, dest = self.generate_pdf(quote_id, version_id=version_id)
        return dest
