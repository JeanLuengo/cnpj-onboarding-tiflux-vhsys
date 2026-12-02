"""POST /tickets/{n}/answers no formato do MCP createTicketAnswer."""

from __future__ import annotations

import asyncio

import httpx

from src.config import Settings
from src.integrations.tiflux_client import TifluxClient


def test_answer_text_then_pdf_uses_multipart_name_and_files(monkeypatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"id": len(seen)})

    transport = httpx.MockTransport(handler)

    class _Bound(httpx.AsyncClient):
        def __init__(self, **kwargs: object) -> None:
            kwargs.pop("transport", None)
            super().__init__(transport=transport, **kwargs)

    monkeypatch.setattr("src.integrations.tiflux_client.httpx.AsyncClient", _Bound)
    client = TifluxClient(
        Settings(
            tiflux_api_token="test-token",
            tiflux_base_url="https://api.tiflux.com/api/v2",
            tiflux_min_request_interval_ms=0,
        )
    )

    asyncio.run(client.create_ticket_answer("55", answer="<p>Oi</p>"))
    asyncio.run(
        client.create_ticket_answer(
            "55",
            answer="<p>Oi</p>",
            files=[("Orcamento-M1.pdf", b"%PDF-1.4", "application/pdf")],
        )
    )

    text_req, file_req = seen
    assert text_req.method == "POST"
    assert str(text_req.url).endswith("/tickets/55/answers")
    assert text_req.headers["content-type"].startswith("multipart/form-data")
    assert b'name="name"' in text_req.content
    assert b"<p>Oi</p>" in text_req.content
    assert b'name="with_signature"' in text_req.content
    assert b'name="files[]"' not in text_req.content
    assert b"files_base64" not in text_req.content
    assert b'name="answer"' not in text_req.content
    assert b'name="files[]"; filename="Orcamento-M1.pdf"' in file_req.content
    assert b"Content-Type: application/pdf" in file_req.content
    assert b"%PDF-1.4" in file_req.content
    assert b"files_base64" not in file_req.content
    assert "test-token" not in file_req.content.decode("latin1")
