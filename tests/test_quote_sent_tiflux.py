"""Aplicação direta do quote.sent no TiFlux."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from src.config import Settings
from src.integrations.tiflux_client import TifluxApiError, TifluxClient, match_user_id
from src.quotes.schemas import QuoteMarkSentBody, QuoteRead
from src.quotes.sent_message import message_text_for
from src.quotes.sent_tiflux import (
    apply_quote_sent_to_tiflux,
    clear_quote_sent_caches,
    find_id_by_name,
    message_to_html,
    simulate_quote_sent_tiflux,
)

DESK = {
    "id": 10003,
    "stages": [
        {"id": 1, "name": "Triagem"},
        {"id": 7, "name": "2 - Orçamento Enviado"},
    ],
    "statuses": [{"id": 3, "name": "Comercial - Aguardando Cliente"}],
}


def _quote(**overrides: object) -> QuoteRead:
    data: dict[str, object] = {
        "id": 1,
        "cnpj": "11222333000181",
        "client_name": "Empresa",
        "contact_name": "Ana",
        "tiflux_ticket_number": "55",
        "pdf_path": None,
        "status": "sent",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    data.update(overrides)
    return QuoteRead.model_construct(**data)


def test_find_stage_and_status_by_name() -> None:
    assert find_id_by_name([DESK], ("stages", "stage"), "2 - Orçamento Enviado") == 7
    assert find_id_by_name([DESK], ("statuses", "status"), "Comercial - Aguardando Cliente") == 3
    assert find_id_by_name([DESK], ("stages", "stage"), "Inexistente") is None
    assert (
        find_id_by_name(
            [{"stages": [{"id": 90001, "name": "2 - Orcamento Enviado"}]}],
            ("stages",),
            "2 - Orçamento Enviado",
        )
        == 90001
    )


def test_user_match_ignores_accent() -> None:
    rows = [
        {"id": 9936, "name": "Responsável Comercial"},
        {"id": 90003, "name": "Responsável Comercial - Teste"},
    ]
    assert match_user_id(rows, "Responsável Comercial") == 9936
    assert match_user_id(rows, "Responsável Comercial") == 9936


def test_answer_html_and_base64_file(tmp_path: Path) -> None:
    clear_quote_sent_caches()
    pdf_name = "12345678-1234-1234-1234-123456789abc.pdf"
    (tmp_path / pdf_name).write_bytes(b"%PDF-1")
    quote = _quote(pdf_path=pdf_name)
    body = QuoteMarkSentBody(free_message="Linha <extra>")
    settings = Settings(
        hub_pdf_dir=str(tmp_path),
        tiflux_quote_sent_responsible_id=9,
        tiflux_desk_comercial_id=10003,
        tiflux_min_request_interval_ms=0,
    )
    seen: dict[str, object] = {}

    class _Fake:
        async def get_ticket_by_number(self, number: str, **_kwargs: object) -> dict:
            return {
                "ticket_number": number,
                "desk": DESK,
                "stage": {"id": 7},
                "status": {"id": 3},
                "responsible": {"id": 9},
            }

        async def list_desk_stages(self, _desk_id: int) -> list:
            return list(DESK["stages"])

        async def list_desk_statuses(self, _desk_id: int) -> list:
            return list(DESK["statuses"])

        async def find_user_id_by_name(self, _name: str) -> int:
            raise AssertionError("id configurado não busca usuário")

        async def update_ticket(self, ticket_id: int, **kwargs: object) -> dict:
            seen["update"] = (ticket_id, kwargs)
            return {}

        async def create_ticket_answer(self, ticket_number: str, **kwargs: object) -> dict:
            seen["answer"] = (ticket_number, kwargs)
            return {}

    result = asyncio.run(
        apply_quote_sent_to_tiflux(quote, body, settings, client=_Fake())  # type: ignore[arg-type]
    )
    assert result["stage_ok"] is True
    assert result["status_ok"] is True
    assert result["responsible_ok"] is True
    assert result["attachment_ok"] is True
    _number, answer_kwargs = seen["answer"]
    assert isinstance(answer_kwargs, dict)
    html = str(answer_kwargs["answer"])
    assert html == message_to_html(message_text_for(quote, body))
    assert "Linha &lt;extra&gt;" in html
    assert "<br>" in html
    files = answer_kwargs["files"]
    assert isinstance(files, list)
    assert files[0][0] == pdf_name
    assert files[0][2] == "application/pdf"
    assert files[0][1]


def test_update_api_error_propagates(tmp_path: Path) -> None:
    clear_quote_sent_caches()
    quote = _quote()
    settings = Settings(
        hub_pdf_dir=str(tmp_path),
        tiflux_quote_sent_responsible_id=0,
        tiflux_desk_comercial_id=10003,
        tiflux_min_request_interval_ms=0,
    )

    class _Fake:
        async def get_ticket_by_number(self, number: str, **_kwargs: object) -> dict:
            return {
                "ticket_number": number,
                "desk_id": 10003,
                "stage": {"id": 1},
                "status": {"id": 3},
                "responsible": {"id": 9},
            }

        async def get_desk(self, _desk_id: int) -> dict:
            return DESK

        async def list_desk_stages(self, _desk_id: int) -> list:
            return list(DESK["stages"])

        async def list_desk_statuses(self, _desk_id: int) -> list:
            return list(DESK["statuses"])

        async def find_user_id_by_name(self, name: str) -> None:
            assert name == "Responsável Comercial"
            return None

        async def update_ticket(self, _ticket_id: int, **_kwargs: object) -> dict:
            raise TifluxApiError("Erro ao atualizar chamado: 500.", 500)

        async def create_ticket_answer(self, _ticket_number: str, **kwargs: object) -> dict:
            assert kwargs.get("files") is None
            return {}

    with pytest.raises(TifluxApiError, match="atualizar"):
        asyncio.run(
            apply_quote_sent_to_tiflux(
                quote,
                QuoteMarkSentBody(),
                settings,
                client=_Fake(),  # type: ignore[arg-type]
            )
        )


def test_unresolved_name_stays_in_summary(tmp_path: Path) -> None:
    clear_quote_sent_caches()
    quote = _quote()
    settings = Settings(
        hub_pdf_dir=str(tmp_path),
        tiflux_quote_sent_responsible_id=9,
        tiflux_desk_comercial_id=10003,
        tiflux_min_request_interval_ms=0,
    )

    class _Fake:
        async def get_ticket_by_number(self, number: str, **_kwargs: object) -> dict:
            return {
                "ticket_number": number,
                "desk_id": 10003,
                "stage": {"id": 7},
                "status": {"id": 3},
                "responsible": {"id": 9},
            }

        async def list_desk_stages(self, _desk_id: int) -> list:
            return [{"id": 1, "name": "Triagem"}]

        async def list_desk_statuses(self, _desk_id: int) -> list:
            return [{"id": 2, "name": "Aberto"}]

        async def update_ticket(self, _ticket_id: int, **_kwargs: object) -> dict:
            raise AssertionError("listas sem o nome não fazem PUT")

        async def create_ticket_answer(self, _ticket_number: str, **_kwargs: object) -> dict:
            return {}

    result = asyncio.run(
        apply_quote_sent_to_tiflux(
            quote,
            QuoteMarkSentBody(),
            settings,
            client=_Fake(),  # type: ignore[arg-type]
        )
    )
    assert result["stage_ok"] is False
    assert result["status_ok"] is False
    assert result["responsible_ok"] is False
    assert any("2 - Orçamento Enviado" in item for item in result["errors"])
    assert any("Comercial - Aguardando Cliente" in item for item in result["errors"])


def test_second_apply_skips_answer(tmp_path: Path) -> None:
    clear_quote_sent_caches()
    quote = _quote(tiflux_sent_applied_at="2026-01-02T00:00:00+00:00")
    settings = Settings(
        hub_pdf_dir=str(tmp_path),
        tiflux_quote_sent_responsible_id=9,
        tiflux_desk_comercial_id=10003,
        tiflux_min_request_interval_ms=0,
    )

    class _Fake:
        async def get_ticket_by_number(self, number: str, **_kwargs: object) -> dict:
            return {
                "ticket_number": number,
                "desk_id": 10003,
                "stage": {"id": 7},
                "status": {"id": 3},
                "responsible": {"id": 9},
            }

        async def list_desk_stages(self, _desk_id: int) -> list:
            return list(DESK["stages"])

        async def list_desk_statuses(self, _desk_id: int) -> list:
            return list(DESK["statuses"])

        async def update_ticket(self, _ticket_id: int, **_kwargs: object) -> dict:
            return {}

        async def create_ticket_answer(self, _ticket_number: str, **_kwargs: object) -> dict:
            raise AssertionError("mensagem já publicada")

    result = asyncio.run(
        apply_quote_sent_to_tiflux(
            quote,
            QuoteMarkSentBody(),
            settings,
            client=_Fake(),  # type: ignore[arg-type]
        )
    )
    assert result["stage_ok"] is True
    assert result["answer_ok"] is True


def test_dry_run_does_not_need_client() -> None:
    quote = _quote(tiflux_ticket_number=None)
    result = simulate_quote_sent_tiflux(quote, QuoteMarkSentBody(), Settings())
    assert result["dry_run"] is True
    assert result["stage_ok"] is False
    assert any("não vinculado" in item for item in result["errors"])


def test_put_uses_ticket_number_without_internal_id(tmp_path: Path) -> None:
    clear_quote_sent_caches()
    quote = _quote()
    settings = Settings(
        hub_pdf_dir=str(tmp_path),
        tiflux_quote_sent_responsible_id=9,
        tiflux_desk_comercial_id=10003,
        tiflux_min_request_interval_ms=0,
    )
    seen: dict[str, object] = {}
    reads = {"n": 0}

    class _Fake:
        async def get_ticket_by_number(self, number: str, **_kwargs: object) -> dict:
            assert "id" not in seen
            reads["n"] += 1
            current = reads["n"] == 1
            return {
                "ticket_number": number,
                "desk_id": 10003,
                "stage": {"id": 1 if current else 7},
                "status": {"id": 2 if current else 3},
                "responsible": {"id": 4 if current else 9},
            }

        async def list_desk_stages(self, _desk_id: int) -> list:
            return list(DESK["stages"])

        async def list_desk_statuses(self, _desk_id: int) -> list:
            return list(DESK["statuses"])

        async def update_ticket(self, ticket_number: str, **kwargs: object) -> dict:
            seen["put"] = (ticket_number, kwargs)
            return {}

        async def create_ticket_answer(self, _ticket_number: str, **_kwargs: object) -> dict:
            return {}

    result = asyncio.run(
        apply_quote_sent_to_tiflux(
            quote,
            QuoteMarkSentBody(),
            settings,
            client=_Fake(),  # type: ignore[arg-type]
        )
    )
    assert seen["put"] == (
        "55",
        {"stage_id": 7, "status_id": 3, "responsible_id": 9},
    )
    assert result["stage_ok"] is True
    assert result["status_ok"] is True
    assert result["responsible_ok"] is True


def test_reread_mismatch_keeps_flags_false(tmp_path: Path) -> None:
    clear_quote_sent_caches()
    quote = _quote()
    settings = Settings(
        hub_pdf_dir=str(tmp_path),
        tiflux_quote_sent_responsible_id=9,
        tiflux_desk_comercial_id=10003,
        tiflux_min_request_interval_ms=0,
    )

    class _Fake:
        def __init__(self) -> None:
            self.calls = 0

        async def get_ticket_by_number(self, number: str, **_kwargs: object) -> dict:
            self.calls += 1
            if self.calls == 1:
                return {"ticket_number": number, "desk_id": 10003}
            return {
                "ticket_number": number,
                "stage": {"id": 1},
                "status": {"id": 1},
                "responsible": {"id": 1},
            }

        async def list_desk_stages(self, _desk_id: int) -> list:
            return list(DESK["stages"])

        async def list_desk_statuses(self, _desk_id: int) -> list:
            return list(DESK["statuses"])

        async def update_ticket(self, _ticket_number: str, **_kwargs: object) -> dict:
            return {}

        async def create_ticket_answer(self, _ticket_number: str, **_kwargs: object) -> dict:
            return {}

    result = asyncio.run(
        apply_quote_sent_to_tiflux(
            quote,
            QuoteMarkSentBody(),
            settings,
            client=_Fake(),  # type: ignore[arg-type]
        )
    )
    assert result["stage_ok"] is False
    assert result["status_ok"] is False
    assert result["responsible_ok"] is False


def test_update_ticket_puts_exact_json(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        captured["type"] = request.headers.get("content-type")
        return httpx.Response(200, json={"ticket_number": "55"})

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    client = TifluxClient(
        Settings(
            tiflux_api_token="test-token",
            tiflux_base_url="https://api.tiflux.com/api/v2",
            tiflux_min_request_interval_ms=0,
        )
    )
    asyncio.run(client.update_ticket("55", stage_id=7, status_id=3, responsible_id=9))
    assert captured["path"] == "/api/v2/tickets/55"
    assert captured["body"] == {"stage_id": 7, "status_id": 3, "responsible_id": 9}
    assert "stage_name" not in captured["body"]
    assert str(captured["type"]).startswith("application/json")


def test_update_ticket_rejects_non_numeric_and_empty_body() -> None:
    client = TifluxClient(
        Settings(tiflux_api_token="test-token", tiflux_min_request_interval_ms=0)
    )
    with pytest.raises(TifluxApiError) as bad_number:
        asyncio.run(client.update_ticket("55a", stage_id=1))
    assert bad_number.value.status_code == 422
    with pytest.raises(TifluxApiError) as empty:
        asyncio.run(client.update_ticket("55"))
    assert empty.value.status_code == 422
