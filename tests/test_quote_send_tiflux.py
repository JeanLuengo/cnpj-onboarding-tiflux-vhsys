"""Enviar publica a resposta no ticket. Sem outbox."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.config import clear_settings_cache
from src.hub.store import reset_hub_db_cache
from src.integrations.tiflux_client import TifluxApiError
from src.quotes.sent_tiflux import clear_quote_sent_caches

CNPJ = "11222333000181"
PDF_NAME = "12345678-1234-1234-1234-123456789abc.pdf"
PDF_BYTES = b"%PDF-1.4 quote"
CLIENT_ID = 10

QUOTE_PAYLOAD = {
    "cnpj": CNPJ,
    "client_name": "Empresa Teste LTDA",
    "tiflux_client_id": CLIENT_ID,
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


def _body(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "to": "cliente@example.com",
        "message": "Segue o orçamento.",
        "create_ticket": True,
    }
    payload.update(overrides)
    return payload


class _Fake:
    def __init__(self, _settings: object) -> None:
        self.creates: list[dict] = []
        self.updates: list[dict] = []
        self.answers: list[dict] = []
        self.ticket_client_id = CLIENT_ID
        self.closed = False
        self.fail_answer = False
        self.number = "77"

    async def get_client_requestors(self, _client_id: int, **_kwargs: object) -> list[dict]:
        return [{"id": 3, "email": "cliente@example.com"}]

    async def list_desk_priorities(self, _desk_id: int) -> list[dict]:
        return [{"id": 1, "name": "Baixa", "order": 1}]

    async def create_ticket(self, payload: dict) -> dict:
        self.creates.append(payload)
        return {
            "ticket_number": self.number,
            "client": {"id": CLIENT_ID},
            "is_closed": False,
        }

    async def get_ticket_by_number(self, number: str, **_kwargs: object) -> dict:
        matched = bool(self.updates) or self.closed or self.ticket_client_id != CLIENT_ID
        return {
            "ticket_number": str(number),
            "desk_id": 10003,
            "client": {"id": self.ticket_client_id},
            "is_closed": self.closed,
            "requestor": {"id": 3, "email": "cliente@example.com"},
            "stage": {"id": 7 if matched else 1},
            "status": {"id": 3 if matched else 2},
            "responsible": {"id": 9 if matched else 4},
        }

    async def list_desk_stages(self, _desk_id: int) -> list[dict]:
        return [{"id": 7, "name": "2 - Orcamento Enviado"}]

    async def list_desk_statuses(self, _desk_id: int) -> list[dict]:
        return [{"id": 3, "name": "Comercial - Aguardando cliente"}]

    async def find_user_id_by_name(self, name: str) -> int:
        assert name == "Responsável Comercial"
        return 9

    async def update_ticket(self, _ticket_id: int, **kwargs: object) -> dict:
        self.updates.append(dict(kwargs))
        return {}

    async def create_ticket_answer(self, _number: str, **kwargs: object) -> dict:
        if self.fail_answer:
            raise TifluxApiError("timeout", 502)
        self.answers.append(dict(kwargs))
        return {"id": len(self.answers)}


@pytest.fixture()
def send_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    hub_path = tmp_path / "hub.db"
    pdf_dir = tmp_path / "hub_pdfs"
    monkeypatch.setenv("HUB_DB_PATH", str(hub_path))
    monkeypatch.setenv("HUB_PDF_DIR", str(pdf_dir))
    monkeypatch.setenv("HUB_DRY_RUN", "true")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("TIFLUX_API_TOKEN", "test-token")
    monkeypatch.setenv("TIFLUX_DESK_COMERCIAL_ID", "10003")
    monkeypatch.setenv("TIFLUX_QUOTE_SENT_RESPONSIBLE_ID", "0")
    monkeypatch.setenv("TIFLUX_MIN_REQUEST_INTERVAL_MS", "0")
    clear_settings_cache()
    reset_hub_db_cache()
    clear_quote_sent_caches()
    yield hub_path
    reset_hub_db_cache()
    clear_settings_cache()
    clear_quote_sent_caches()


@pytest.fixture()
def send_client(send_env: Path):
    from src.main import app

    with TestClient(app) as client:
        yield client


def _quote(client: TestClient, hub: Path, *, pdf: bool = True) -> int:
    created = client.post("/orcamentos", json=QUOTE_PAYLOAD)
    assert created.status_code == 201, created.text
    quote_id = int(created.json()["id"])
    if not pdf:
        return quote_id
    pdf_dir = hub.parent / "hub_pdfs"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    dest = pdf_dir / PDF_NAME
    dest.write_bytes(PDF_BYTES)
    conn = sqlite3.connect(hub)
    conn.execute("UPDATE quotes SET pdf_path = ? WHERE id = ?", (PDF_NAME, quote_id))
    conn.commit()
    conn.close()
    from src.hub.store import get_hub_db
    from src.quotes.service import QuoteService, quote_pdf_fingerprint

    quote = QuoteService(get_hub_db()).get(quote_id)
    dest.with_suffix(".stamp").write_text(quote_pdf_fingerprint(quote), encoding="utf-8")
    return quote_id


def _install(monkeypatch: pytest.MonkeyPatch, fake: _Fake) -> None:
    monkeypatch.setattr("src.quotes.router.TifluxClient", lambda _settings: fake)


def test_create_ticket_posts_answer_and_marks_sent(
    send_client: TestClient, send_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote_id = _quote(send_client, send_env)
    fake = _Fake(None)
    _install(monkeypatch, fake)
    res = send_client.post(f"/orcamentos/{quote_id}/submit", json=_body())
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "sent"
    assert body["sent_at"]
    assert body["ticket_number"] == "77"
    assert body["answer_id"] == "1"
    assert len(fake.creates) == 1
    assert fake.creates[0]["desk_id"] == 10003
    assert fake.creates[0]["requestor_id"] == 3
    assert len(fake.updates) == 1
    assert fake.updates[0]["stage_id"] == 7
    assert len(fake.answers) == 1
    files = fake.answers[0]["files"]
    assert files[0][0] == f"Orcamento-M{quote_id}.pdf"
    assert files[0][2] == "application/pdf"
    assert files[0][1] == PDF_BYTES
    conn = sqlite3.connect(send_env)
    reply = conn.execute(
        "SELECT ticket_number, answer_id FROM quote_ticket_replies WHERE quote_id = ?",
        (quote_id,),
    ).fetchone()
    conn.close()
    assert reply == ("77", "1")


def test_other_client_ticket_is_409_without_answer(
    send_client: TestClient, send_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote_id = _quote(send_client, send_env)
    fake = _Fake(None)
    fake.ticket_client_id = 99
    _install(monkeypatch, fake)
    res = send_client.post(
        f"/orcamentos/{quote_id}/submit",
        json=_body(create_ticket=False, ticket_number="88"),
    )
    assert res.status_code == 409, res.text
    assert "outro cliente" in res.json()["detail"]
    assert fake.answers == []


def test_closed_ticket_is_409_without_answer(
    send_client: TestClient, send_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote_id = _quote(send_client, send_env)
    conn = sqlite3.connect(send_env)
    conn.execute(
        "UPDATE quotes SET tiflux_ticket_number = ? WHERE id = ?",
        ("55", quote_id),
    )
    conn.commit()
    conn.close()
    fake = _Fake(None)
    fake.closed = True
    _install(monkeypatch, fake)
    res = send_client.post(
        f"/orcamentos/{quote_id}/submit",
        json=_body(create_ticket=False),
    )
    assert res.status_code == 409, res.text
    assert "fechado" in res.json()["detail"].lower()
    assert fake.answers == []
    assert fake.updates == []


def test_second_send_adds_answer_without_second_put(
    send_client: TestClient, send_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote_id = _quote(send_client, send_env)
    fake = _Fake(None)
    _install(monkeypatch, fake)
    first = send_client.post(f"/orcamentos/{quote_id}/submit", json=_body())
    assert first.status_code == 200, first.text
    sent_at = first.json()["sent_at"]
    second = send_client.post(
        f"/orcamentos/{quote_id}/submit",
        json=_body(create_ticket=False, message="Segunda mensagem."),
    )
    assert second.status_code == 200, second.text
    assert second.json()["sent_at"] == sent_at
    assert second.json()["answer_id"] == "2"
    assert len(fake.updates) == 1
    assert len(fake.answers) == 2
    assert len(fake.creates) == 1


def test_answer_failure_keeps_ticket_and_clears_sent(
    send_client: TestClient, send_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote_id = _quote(send_client, send_env)
    fake = _Fake(None)
    fake.fail_answer = True
    _install(monkeypatch, fake)
    res = send_client.post(f"/orcamentos/{quote_id}/submit", json=_body())
    assert res.status_code == 502, res.text
    assert res.json()["detail"].startswith("resposta: Falha ao publicar a resposta:")
    conn = sqlite3.connect(send_env)
    row = conn.execute(
        "SELECT tiflux_ticket_number, sent_at FROM quotes WHERE id = ?",
        (quote_id,),
    ).fetchone()
    replies = conn.execute(
        "SELECT COUNT(*) FROM quote_ticket_replies WHERE quote_id = ?",
        (quote_id,),
    ).fetchone()
    conn.close()
    assert row == ("77", None)
    assert replies == (0,)


def test_missing_pdf_is_generated_and_attached(
    send_client: TestClient, send_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote_id = _quote(send_client, send_env, pdf=False)
    generated = {"n": 0}

    def _gen(self: object, qid: int, **_kwargs: object) -> tuple[object, Path]:
        generated["n"] += 1
        pdf_dir = send_env.parent / "hub_pdfs"
        pdf_dir.mkdir(parents=True, exist_ok=True)
        dest = pdf_dir / PDF_NAME
        dest.write_bytes(PDF_BYTES)
        conn = sqlite3.connect(send_env)
        conn.execute("UPDATE quotes SET pdf_path = ? WHERE id = ?", (PDF_NAME, qid))
        conn.commit()
        conn.close()
        from src.quotes.service import QuoteService, quote_pdf_fingerprint

        service = self if isinstance(self, QuoteService) else QuoteService(send_env)
        quote = service.get(qid)
        dest.with_suffix(".stamp").write_text(quote_pdf_fingerprint(quote), encoding="utf-8")
        return quote, dest

    async def _parties(_quote_obj: object, _settings: object) -> tuple[None, None]:
        return None, None

    monkeypatch.setattr("src.quotes.pdf_parties.resolve_pdf_parties", _parties)
    monkeypatch.setattr("src.quotes.service.QuoteService.generate_pdf", _gen)
    fake = _Fake(None)
    _install(monkeypatch, fake)
    res = send_client.post(f"/orcamentos/{quote_id}/submit", json=_body())
    assert res.status_code == 200, res.text
    assert generated["n"] == 1
    assert fake.answers[0]["files"][0][0] == f"Orcamento-M{quote_id}.pdf"
    assert fake.answers[0]["files"][0][1] == PDF_BYTES


def test_stale_pdf_is_regenerated(
    send_client: TestClient, send_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote_id = _quote(send_client, send_env)
    stamp = send_env.parent / "hub_pdfs" / PDF_NAME
    stamp.with_suffix(".stamp").write_text("desatualizado", encoding="utf-8")
    generated = {"n": 0}

    def _gen(self: object, qid: int, **_kwargs: object) -> tuple[object, Path]:
        generated["n"] += 1
        from src.hub.store import get_hub_db
        from src.quotes.service import QuoteService, quote_pdf_fingerprint

        quote = QuoteService(get_hub_db()).get(qid)
        dest = send_env.parent / "hub_pdfs" / PDF_NAME
        dest.write_bytes(PDF_BYTES)
        dest.with_suffix(".stamp").write_text(quote_pdf_fingerprint(quote), encoding="utf-8")
        return quote, dest

    async def _parties(_quote_obj: object, _settings: object) -> tuple[None, None]:
        return None, None

    monkeypatch.setattr("src.quotes.pdf_parties.resolve_pdf_parties", _parties)
    monkeypatch.setattr("src.quotes.service.QuoteService.generate_pdf", _gen)
    fake = _Fake(None)
    _install(monkeypatch, fake)
    res = send_client.post(f"/orcamentos/{quote_id}/submit", json=_body())
    assert res.status_code == 200, res.text
    assert generated["n"] == 1


def test_answer_failure_retry_reuses_ticket(
    send_client: TestClient, send_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote_id = _quote(send_client, send_env)
    fake = _Fake(None)
    fake.fail_answer = True
    _install(monkeypatch, fake)
    first = send_client.post(f"/orcamentos/{quote_id}/submit", json=_body())
    assert first.status_code == 502, first.text
    fake.fail_answer = False
    second = send_client.post(f"/orcamentos/{quote_id}/submit", json=_body(create_ticket=False))
    assert second.status_code == 200, second.text
    assert len(fake.creates) == 1
    assert second.json()["ticket_number"] == "77"
