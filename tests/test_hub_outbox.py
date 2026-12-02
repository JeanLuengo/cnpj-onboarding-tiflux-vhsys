"""O2.2 — submit dry-run outbox + HMAC callback (ADR-0003)."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.config import clear_settings_cache
from src.quotes.sent_tiflux import clear_quote_sent_caches
from src.hub.hmac import SIGNATURE_HEADER, sign_body, verify_signature
from src.hub.store import get_hub_db, reset_hub_db_cache

CNPJ = "11222333000181"

QUOTE_PAYLOAD = {
    "cnpj": CNPJ,
    "client_name": "Empresa Teste LTDA",
    "billed_by_type": "distribuidor",
    "billed_by_name": "Parceiro X",
    "items": [
        {
            "section": "implantacao",
            "name": "Setup inicial",
            "qty": 1,
            "unit_value": 1500.0,
            "sort_order": 0,
        }
    ],
}

SECRET = "test-n8n-hmac-secret-o22"
_PDF_NAME = "12345678-1234-1234-1234-123456789abc.pdf"
_PDF_BYTES = b"%PDF-1.4 test"


def _prepare_submit(outbox_env: Path, quote_id: int) -> None:
    pdf_dir = outbox_env.parent / "hub_pdfs"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    (pdf_dir / _PDF_NAME).write_bytes(_PDF_BYTES)
    conn = sqlite3.connect(outbox_env)
    conn.execute(
        "UPDATE quotes SET client_email = ?, pdf_path = ? WHERE id = ?",
        ("cliente@example.com", _PDF_NAME, quote_id),
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def outbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    hub_path = tmp_path / "hub.db"
    pdf_dir = tmp_path / "hub_pdfs"
    monkeypatch.setenv("HUB_DB_PATH", str(hub_path))
    monkeypatch.setenv("HUB_PDF_DIR", str(pdf_dir))
    monkeypatch.setenv("HUB_DRY_RUN", "true")
    monkeypatch.setenv("HUB_DRY_RUN_NOTIFY_N8N", "false")
    monkeypatch.setenv("N8N_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("N8N_COMMERCIAL_WEBHOOK_URL", "")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("APP_BASE_URL", "http://testserver")
    clear_settings_cache()
    reset_hub_db_cache()
    yield hub_path
    reset_hub_db_cache()
    clear_settings_cache()


@pytest.fixture()
def outbox_client(outbox_env: Path):
    from src.main import app

    with TestClient(app) as client:
        yield client


def test_hmac_sign_verify_roundtrip() -> None:
    body = b'{"event":"quote.submit","resource_id":1}'
    sig = sign_body(SECRET, body)
    assert verify_signature(SECRET, body, sig)
    assert not verify_signature(SECRET, body, "deadbeef")
    assert not verify_signature(SECRET, b"tampered", sig)
    assert not verify_signature("", body, sig)


def _insert_submit_outbox(outbox_env: Path, quote_id: int) -> int:
    conn = sqlite3.connect(outbox_env)
    cur = conn.execute(
        """
        INSERT INTO webhook_outbox (
            event, payload_json, status, attempts, idempotency_key, created_at, updated_at
        ) VALUES (
            'quote.submit', ?, 'sent', 1, ?, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
        )
        """,
        (
            json.dumps({"event": "quote.submit", "resource_id": quote_id}),
            f"quote.submit:quote:{quote_id}:direct",
        ),
    )
    outbox_id = int(cur.lastrowid)
    conn.commit()
    conn.close()
    return outbox_id


def test_callback_hmac_invalid_returns_401(outbox_client: TestClient) -> None:
    payload = {
        "event": "quote.submit",
        "resource_type": "quote",
        "resource_id": 1,
        "status": "ok",
        "outbox_id": 1,
        "dry_run": True,
    }
    raw = json.dumps(payload).encode("utf-8")
    res = outbox_client.post(
        "/webhooks/n8n/callback",
        content=raw,
        headers={"Content-Type": "application/json", SIGNATURE_HEADER: "invalid"},
    )
    assert res.status_code == 401


def test_callback_hmac_missing_returns_401(outbox_client: TestClient) -> None:
    payload = {
        "event": "quote.submit",
        "resource_type": "quote",
        "resource_id": 1,
        "status": "ok",
        "outbox_id": 1,
    }
    res = outbox_client.post("/webhooks/n8n/callback", json=payload)
    assert res.status_code == 401


def test_callback_valid_path_smoke(outbox_client: TestClient, outbox_env: Path) -> None:
    created = outbox_client.post("/orcamentos", json=QUOTE_PAYLOAD)
    quote_id = created.json()["id"]
    outbox_id = _insert_submit_outbox(outbox_env, quote_id)

    callback_body = {
        "event": "quote.submit",
        "resource_type": "quote",
        "resource_id": quote_id,
        "status": "ok",
        "outbox_id": outbox_id,
        "external": {
            "tiflux_ticket_number": "T-999",
            "vhsys_os_id": "OS-42",
        },
        "dry_run": True,
    }
    raw = json.dumps(callback_body).encode("utf-8")
    sig = hmac.new(SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()

    res = outbox_client.post(
        "/webhooks/n8n/callback",
        content=raw,
        headers={"Content-Type": "application/json", SIGNATURE_HEADER: sig},
    )
    assert res.status_code == 200, res.text
    assert res.json()["ok"] is True
    assert res.json()["status"] == "ok"

    db = get_hub_db()
    with db.connect() as conn:
        outbox = conn.execute(
            "SELECT status, acked_at FROM webhook_outbox WHERE id = ?",
            (outbox_id,),
        ).fetchone()
        quote = conn.execute(
            "SELECT tiflux_ticket_number, vhsys_os_id, ticket_link_status FROM quotes WHERE id = ?",
            (quote_id,),
        ).fetchone()
    assert outbox is not None
    assert outbox["status"] == "acked"
    assert outbox["acked_at"] is not None
    assert quote is not None
    assert quote["tiflux_ticket_number"] == "T-999"
    assert quote["vhsys_os_id"] == "OS-42"
    assert quote["ticket_link_status"] == "novo"


def test_mark_sent_dry_run_skips_outbox(outbox_client: TestClient, outbox_env: Path) -> None:
    created = outbox_client.post("/orcamentos", json=QUOTE_PAYLOAD)
    quote_id = created.json()["id"]
    marked = outbox_client.post(f"/orcamentos/{quote_id}/mark-sent")
    assert marked.status_code == 202, marked.text
    body = marked.json()
    assert body["status"] == "sent"
    assert body["dry_run"] is True
    assert body["tiflux"]["dry_run"] is True
    assert "outbox_status" not in body
    assert any("não vinculado" in item for item in body["tiflux"]["errors"])
    assert body["warnings"] == [
        "Orçamento sem ticket TiFlux vinculado — status/estágio não atualizados"
    ]
    conn = sqlite3.connect(outbox_env)
    row = conn.execute(
        "SELECT id FROM webhook_outbox WHERE event = 'quote.sent'"
    ).fetchone()
    assert row is None


def test_mark_sent_without_token_is_503_and_keeps_submitted(
    outbox_client: TestClient, outbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = outbox_client.post("/orcamentos", json=QUOTE_PAYLOAD)
    quote_id = created.json()["id"]
    monkeypatch.setenv("HUB_DRY_RUN", "false")
    monkeypatch.setenv("TIFLUX_API_TOKEN", "")
    marked = outbox_client.post(f"/orcamentos/{quote_id}/mark-sent")
    assert marked.status_code == 503
    assert marked.json()["detail"] == "Credenciais TiFlux não configuradas."
    current = outbox_client.get(f"/orcamentos/{quote_id}")
    assert current.json()["status"] == "draft"


def test_mark_sent_applies_tiflux_and_skips_n8n(
    outbox_client: TestClient,
    outbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = outbox_client.post("/orcamentos", json=QUOTE_PAYLOAD)
    quote_id = created.json()["id"]
    _prepare_submit(outbox_env, quote_id)
    pdf_name = "12345678-1234-1234-1234-123456789abc.pdf"
    pdf_dir = outbox_env.parent / "hub_pdfs"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    (pdf_dir / pdf_name).write_bytes(b"%PDF-test")
    conn = sqlite3.connect(outbox_env)
    conn.execute(
        "UPDATE quotes SET tiflux_ticket_number = ?, pdf_path = ? WHERE id = ?",
        ("55", pdf_name, quote_id),
    )
    conn.commit()
    conn.close()

    calls: dict[str, list] = {"update": [], "answer": [], "reads": []}

    class _Fake:
        def __init__(self, _settings: object) -> None:
            pass

        async def get_ticket_by_number(self, number: str, **_kwargs: object) -> dict:
            calls["reads"].append(number)
            current = len(calls["reads"]) == 1
            return {
                "ticket_number": str(number),
                "desk": {"id": 10003},
                "stage": {"id": 1 if current else 7},
                "status": {"id": 2 if current else 3},
                "responsible": {"id": 4 if current else 9},
            }

        async def list_desk_stages(self, _desk_id: int) -> list:
            return [{"id": 7, "name": "2 - Orcamento Enviado"}]

        async def list_desk_statuses(self, _desk_id: int) -> list:
            return [{"id": 3, "name": "Comercial - Aguardando cliente"}]

        async def find_user_id_by_name(self, name: str) -> int:
            assert name == "Responsável Comercial"
            return 9

        async def update_ticket(self, ticket_id: int, **kwargs: object) -> dict:
            calls["update"].append((ticket_id, kwargs))
            return {}

        async def create_ticket_answer(self, ticket_number: str, **kwargs: object) -> dict:
            calls["answer"].append((ticket_number, kwargs))
            return {}

    monkeypatch.setattr("src.quotes.router.TifluxClient", _Fake)
    monkeypatch.setenv("HUB_DRY_RUN", "false")
    monkeypatch.setenv("TIFLUX_API_TOKEN", "test-token")
    monkeypatch.setenv("TIFLUX_QUOTE_SENT_RESPONSIBLE_ID", "0")

    sent = outbox_client.post(
        f"/orcamentos/{quote_id}/mark-sent",
        json={"free_message": "Texto livre."},
    )
    assert sent.status_code == 202, sent.text
    body = sent.json()
    assert body["dry_run"] is False
    assert body["tiflux"]["stage_ok"] is True
    assert body["tiflux"]["status_ok"] is True
    assert body["tiflux"]["responsible_ok"] is True
    assert body["tiflux"]["answer_ok"] is False
    assert calls["answer"] == []
    ticket_number, update_kwargs = calls["update"][0]
    assert ticket_number == "55"
    assert update_kwargs["stage_id"] == 7
    assert update_kwargs["status_id"] == 3
    assert update_kwargs["responsible_id"] == 9
    assert "stage_name" not in update_kwargs
    assert pdf_name
    conn = sqlite3.connect(outbox_env)
    row = conn.execute(
        "SELECT id FROM webhook_outbox WHERE event = 'quote.sent'"
    ).fetchone()
    assert row is None


def test_mark_sent_dry_run_with_token_calls_tiflux(
    outbox_client: TestClient, outbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = outbox_client.post("/orcamentos", json=QUOTE_PAYLOAD)
    quote_id = created.json()["id"]
    conn = sqlite3.connect(outbox_env)
    conn.execute(
        "UPDATE quotes SET tiflux_ticket_number = ? WHERE id = ?",
        ("55", quote_id),
    )
    conn.commit()
    conn.close()
    calls: list[int] = []
    reads = {"n": 0}

    class _Fake:
        def __init__(self, _settings: object) -> None:
            pass

        async def get_ticket_by_number(self, number: str, **_kwargs: object) -> dict:
            reads["n"] += 1
            current = reads["n"] == 1
            return {
                "ticket_number": str(number),
                "desk": {"id": 10003},
                "stage": {"id": 1 if current else 7},
                "status": {"id": 2 if current else 3},
                "responsible": {"id": 4 if current else 9},
            }

        async def list_desk_stages(self, _desk_id: int) -> list:
            return [{"id": 7, "name": "2 - Orcamento Enviado"}]

        async def list_desk_statuses(self, _desk_id: int) -> list:
            return [{"id": 3, "name": "Comercial - Aguardando cliente"}]

        async def find_user_id_by_name(self, name: str) -> int:
            assert name == "Responsável Comercial"
            return 9

        async def update_ticket(self, ticket_id: int, **_kwargs: object) -> dict:
            calls.append(ticket_id)
            return {}

        async def create_ticket_answer(self, _ticket_number: str, **_kwargs: object) -> dict:
            return {}

    monkeypatch.setattr("src.quotes.router.TifluxClient", _Fake)
    monkeypatch.setenv("TIFLUX_API_TOKEN", "test-token")
    sent = outbox_client.post(f"/orcamentos/{quote_id}/mark-sent")
    assert sent.status_code == 202, sent.text
    body = sent.json()
    assert body["dry_run"] is True
    assert calls == ["55"]
    assert body["tiflux"]["applied"] is True
    assert body["tiflux"]["stage_ok"] is True
    assert body["tiflux"]["status_ok"] is True
    assert "warnings" not in body
    again = outbox_client.post(f"/orcamentos/{quote_id}/mark-sent")
    assert again.status_code == 409
    assert again.json()["detail"] == "Orçamento já marcado como enviado."
    assert calls == ["55"]


def test_mark_sent_tiflux_error_is_502(
    outbox_client: TestClient, outbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.integrations.tiflux_client import TifluxApiError

    created = outbox_client.post("/orcamentos", json=QUOTE_PAYLOAD)
    quote_id = created.json()["id"]
    conn = sqlite3.connect(outbox_env)
    conn.execute(
        "UPDATE quotes SET tiflux_ticket_number = ? WHERE id = ?",
        ("55", quote_id),
    )
    conn.commit()
    conn.close()

    class _Fake:
        def __init__(self, _settings: object) -> None:
            pass

        async def get_ticket_by_number(self, number: str, **_kwargs: object) -> dict:
            return {
                "ticket_number": str(number),
                "desk": {"id": 10003},
                "stage": {"id": 1},
                "status": {"id": 2},
                "responsible": {"id": 4},
            }

        async def list_desk_stages(self, _desk_id: int) -> list:
            return [{"id": 7, "name": "2 - Orçamento Enviado"}]

        async def list_desk_statuses(self, _desk_id: int) -> list:
            return [{"id": 3, "name": "Comercial - Aguardando Cliente"}]

        async def find_user_id_by_name(self, _name: str) -> int:
            return 9

        async def update_ticket(self, _ticket_id: int, **_kwargs: object) -> dict:
            raise TifluxApiError("Erro ao atualizar chamado: 500.", 500)

        async def create_ticket_answer(self, _ticket_number: str, **_kwargs: object) -> dict:
            raise AssertionError("resposta não deve sair se o update falhou")

    monkeypatch.setattr("src.quotes.router.TifluxClient", _Fake)
    monkeypatch.setenv("HUB_DRY_RUN", "false")
    monkeypatch.setenv("TIFLUX_API_TOKEN", "test-token")
    sent = outbox_client.post(f"/orcamentos/{quote_id}/mark-sent")
    assert sent.status_code == 502, sent.text
    assert "TiFlux não foi atualizado" in sent.json()["detail"]
    conn = sqlite3.connect(outbox_env)
    status = conn.execute("SELECT status FROM quotes WHERE id = ?", (quote_id,)).fetchone()
    assert status is not None
    assert status[0] == "sent"


def _ticket_quote(outbox_client: TestClient, outbox_env: Path) -> int:
    created = outbox_client.post("/orcamentos", json=QUOTE_PAYLOAD)
    quote_id = created.json()["id"]
    conn = sqlite3.connect(outbox_env)
    conn.execute(
        "UPDATE quotes SET tiflux_ticket_number = ? WHERE id = ?",
        ("55", quote_id),
    )
    conn.commit()
    conn.close()
    _prepare_submit(outbox_env, int(quote_id))
    return int(quote_id)


def test_submit_with_ticket_puts_stage_status_and_responsible(
    outbox_client: TestClient, outbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_quote_sent_caches()
    quote_id = _ticket_quote(outbox_client, outbox_env)
    seen: dict[str, object] = {}

    class _Fake:
        def __init__(self, _settings: object) -> None:
            pass

        async def get_ticket_by_number(self, number: str, **_kwargs: object) -> dict:
            pending = "update" not in seen
            return {
                "ticket_number": str(number),
                "desk_id": 10003,
                "stage": {"id": 1 if pending else 90001},
                "status": {"id": 2 if pending else 90002},
                "responsible": {"id": 4 if pending else 9936},
            }

        async def list_desk_stages(self, _desk_id: int) -> list:
            return [{"id": 90001, "name": "2 - Orcamento Enviado"}]

        async def list_desk_statuses(self, _desk_id: int) -> list:
            return [{"id": 90002, "name": "Comercial - Aguardando cliente"}]

        async def find_user_id_by_name(self, name: str) -> int:
            assert name == "Responsável Comercial"
            return 9936

        async def update_ticket(self, ticket_id: int, **kwargs: object) -> dict:
            seen["update"] = (ticket_id, kwargs)
            return {}

        async def create_ticket_answer(self, _number: str, **_kwargs: object) -> dict:
            seen["answer"] = True
            return {}

    monkeypatch.setattr("src.quotes.router.TifluxClient", _Fake)
    monkeypatch.setenv("TIFLUX_API_TOKEN", "test-token")
    submitted = outbox_client.post(f"/orcamentos/{quote_id}/mark-sent")
    assert submitted.status_code == 202, submitted.text
    body = submitted.json()
    assert body["tiflux"]["applied"] is True
    ticket_number, update_kwargs = seen["update"]
    assert ticket_number == "55"
    assert update_kwargs == {
        "stage_id": 90001,
        "status_id": 90002,
        "responsible_id": 9936,
    }
    assert "answer" not in seen
    conn = sqlite3.connect(outbox_env)
    sent = conn.execute(
        "SELECT sent_at FROM quotes WHERE id = ?",
        (quote_id,),
    ).fetchone()
    assert sent is not None
    assert sent[0]


def test_submit_empty_desk_lists_warns_without_put(
    outbox_client: TestClient, outbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_quote_sent_caches()
    quote_id = _ticket_quote(outbox_client, outbox_env)

    class _Fake:
        def __init__(self, _settings: object) -> None:
            pass

        async def get_ticket_by_number(self, number: str, **_kwargs: object) -> dict:
            return {"ticket_number": str(number), "desk_id": 10003}

        async def list_desk_stages(self, _desk_id: int) -> list:
            return []

        async def list_desk_statuses(self, _desk_id: int) -> list:
            return []

        async def find_user_id_by_name(self, _name: str) -> None:
            return None

        async def update_ticket(self, _ticket_id: int, **_kwargs: object) -> dict:
            raise AssertionError("listas vazias não fazem PUT")

        async def create_ticket_answer(self, _number: str, **_kwargs: object) -> dict:
            return {}

    monkeypatch.setattr("src.quotes.router.TifluxClient", _Fake)
    monkeypatch.setenv("TIFLUX_API_TOKEN", "test-token")
    submitted = outbox_client.post(f"/orcamentos/{quote_id}/mark-sent")
    assert submitted.status_code == 202, submitted.text
    warnings = submitted.json()["warnings"]
    assert any(item.startswith("Estágio ") for item in warnings)
    assert any(item.startswith("Status ") for item in warnings)
    assert any(item.startswith("Responsável ") for item in warnings)


