"""Destinatário do orçamento: nome TiFlux ou e-mail digitado."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.config import clear_settings_cache
from src.hub.store import get_hub_db, reset_hub_db_cache
from src.quotes.schemas import QuoteMarkSentBody, QuoteRead, QuoteSubmitBody
from src.quotes.send_ticket import public_answer_text
from src.quotes.sent_message import message_text_for
from src.quotes.service import QuoteService

CNPJ = "11222333000181"
QUOTE_PAYLOAD = {
    "cnpj": CNPJ,
    "client_name": "Empresa Teste LTDA",
    "lead_temperature": "quente",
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


@pytest.fixture()
def quotes_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    hub_path = tmp_path / "hub.db"
    monkeypatch.setenv("HUB_DB_PATH", str(hub_path))
    monkeypatch.setenv("HUB_PDF_DIR", str(tmp_path / "hub_pdfs"))
    monkeypatch.setenv("HUB_DRY_RUN", "true")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("TIFLUX_API_TOKEN", "tf-tok")
    clear_settings_cache()
    reset_hub_db_cache()
    yield hub_path
    reset_hub_db_cache()
    clear_settings_cache()


@pytest.fixture()
def quotes_client(quotes_env: Path):
    from src.main import app

    with TestClient(app) as client:
        yield client


def _create(quotes_client: TestClient) -> int:
    created = quotes_client.post("/orcamentos", json=QUOTE_PAYLOAD)
    assert created.status_code == 201, created.text
    return int(created.json()["id"])


def test_recipient_display_name_and_roundtrip(quotes_client: TestClient) -> None:
    quote_id = _create(quotes_client)
    named = quotes_client.put(
        f"/orcamentos/{quote_id}",
        json={
            "client_email": "ana@example.com",
            "recipient_name": "Ana Silva",
            "recipient_tiflux_id": 77,
        },
    )
    assert named.status_code == 200, named.text
    body = named.json()
    assert body["recipient_name"] == "Ana Silva"
    assert body["recipient_tiflux_id"] == 77
    assert body["recipient_display_name"] == "Ana Silva"

    email_only = quotes_client.put(
        f"/orcamentos/{quote_id}",
        json={"recipient_name": None, "recipient_tiflux_id": None},
    )
    assert email_only.status_code == 200, email_only.text
    cleared = email_only.json()
    assert cleared["recipient_name"] is None
    assert cleared["recipient_tiflux_id"] is None
    assert cleared["recipient_display_name"] == "ana@example.com"

    quote = QuoteRead.model_validate(body)
    assert "Ana Silva" in public_answer_text(quote, "")
    assert "Ana Silva" in message_text_for(quote, QuoteMarkSentBody())
    unnamed = QuoteRead.model_validate(cleared)
    assert "ana@example.com" in public_answer_text(unnamed, "")
    assert "ana@example.com" in message_text_for(unnamed, QuoteMarkSentBody())


def test_submit_outbox_recipients(
    quotes_client: TestClient,
    quotes_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote_id = _create(quotes_client)
    saved = quotes_client.put(
        f"/orcamentos/{quote_id}",
        json={
            "client_email": "ana@example.com",
            "recipient_name": "Ana Silva",
            "recipient_tiflux_id": 77,
        },
    )
    assert saved.status_code == 200, saved.text
    monkeypatch.setattr(
        QuoteService,
        "_pdf_for_submit",
        lambda self, quote_id, pdf_path, settings: {
            "filename": "Orcamento.pdf",
            "content_base64": "YQ==",
        },
    )
    QuoteService(get_hub_db()).submit(
        quote_id,
        QuoteSubmitBody(
            to="ana@example.com",
            cc=["copia@example.com"],
            subject="Orcamento",
            message="Segue.",
        ),
    )
    conn = sqlite3.connect(quotes_env)
    raw = conn.execute("SELECT payload_json FROM webhook_outbox").fetchone()
    assert raw is not None
    payload = json.loads(raw[0])
    recipients = payload["payload"]["recipients"]
    assert recipients["to"] == "ana@example.com"
    assert recipients["to_name"] == "Ana Silva"
    assert recipients["to_registered"] is True
    assert recipients["cc"] == ["copia@example.com"]
