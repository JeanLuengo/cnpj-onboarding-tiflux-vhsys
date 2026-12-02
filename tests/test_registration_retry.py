import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.integrations.retry_budget import (
    REGISTRATION_BUDGET_S,
    call_within,
    is_transient_registration_error,
    registration_deadline,
)
from src.integrations.tiflux_client import TifluxApiError
from src.main import app
from src.mapping.canonical import from_brasilapi
from src.orchestrator import IntegrationResult, SystemResult, integrate_company, integration_failure_message

SAMPLE = {
    "cnpj": "30000003000196",
    "razao_social": "EMPRESA TESTE LTDA",
    "nome_fantasia": "EMPRESA TESTE",
    "cep": "30130100",
    "logradouro": "RUA EXEMPLO",
    "numero": "100",
    "complemento": "",
    "bairro": "CENTRO",
    "municipio": "BELO HORIZONTE",
    "uf": "MG",
    "ddd_telefone_1": "3133334444",
    "email": None,
    "descricao_situacao_cadastral": "ATIVA",
    "cnae_fiscal": 4761001,
    "cnae_fiscal_descricao": "Comércio",
}

client = TestClient(app)


def test_registration_budget_is_ten_seconds():
    assert REGISTRATION_BUDGET_S == 10
    remaining = registration_deadline() - time.monotonic()
    assert 9 <= remaining <= 10


@pytest.mark.asyncio
async def test_call_within_succeeds_after_two_502s():
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise TifluxApiError("Erro ao criar cliente TiFlux: 502.", 502)
        return "ok"

    result = await call_within(
        time.monotonic() + 5,
        flaky,
        is_transient_registration_error,
    )
    assert result == "ok"
    assert calls == 3


@pytest.mark.asyncio
async def test_call_within_422_does_not_retry():
    calls = 0

    async def rejected() -> None:
        nonlocal calls
        calls += 1
        raise TifluxApiError("Selecione ao menos uma mesa de serviço no TiFlux.", 422)

    started = time.monotonic()
    with pytest.raises(TifluxApiError, match="mesa"):
        await call_within(time.monotonic() + 5, rejected, is_transient_registration_error)
    assert calls == 1
    assert time.monotonic() - started < 1


@pytest.mark.asyncio
async def test_call_within_returns_last_error_when_deadline_ends():
    async def always_502() -> None:
        raise TifluxApiError("ultimo 502", 502)

    started = time.monotonic()
    with pytest.raises(TifluxApiError, match="ultimo 502"):
        await call_within(time.monotonic() + 0.35, always_502, is_transient_registration_error)
    assert time.monotonic() - started < 1.5


@pytest.mark.asyncio
async def test_hung_call_does_not_start_a_second_attempt():
    calls = 0

    async def hang() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(5)
        return "ok"

    with pytest.raises(TimeoutError):
        await call_within(time.monotonic() + 0.2, hang, is_transient_registration_error)
    assert calls == 1


@pytest.mark.asyncio
async def test_integrate_422_does_not_retry_create():
    company = from_brasilapi(SAMPLE)
    create = AsyncMock(side_effect=TifluxApiError("Selecione ao menos uma mesa de serviço no TiFlux.", 422))

    with (
        patch("src.orchestrator._ensure_credentials"),
        patch("src.orchestrator._refresh_registration_status", new_callable=AsyncMock),
        patch("src.orchestrator.TifluxClient") as mock_tf_cls,
        patch("src.orchestrator.VhsysClient") as mock_vh_cls,
    ):
        mock_tf_cls.return_value.find_by_cnpj = AsyncMock(return_value=None)
        mock_tf_cls.return_value.create_client = create
        mock_vh_cls.return_value.find_by_cnpj = AsyncMock(return_value=None)

        started = time.monotonic()
        result = await integrate_company(
            company.__dict__ | {"cnpj_digits": company.cnpj_digits},
            desk_ids=[1],
            technical_group_ids=[1],
            settings=MagicMock(),
            targets=["tiflux"],
        )

    assert time.monotonic() - started < 1
    assert create.await_count == 1
    assert result.tiflux.success is False
    assert result.tiflux.error is not None
    assert "mesa" in result.tiflux.error


@pytest.mark.asyncio
async def test_integrate_duplicate_error_resolves_as_existing():
    company = from_brasilapi(SAMPLE)
    find = AsyncMock(side_effect=[None, {"id": 7}])
    create = AsyncMock(
        side_effect=TifluxApiError("document number already in use", 422, "42202"),
    )

    with (
        patch("src.orchestrator._ensure_credentials"),
        patch("src.orchestrator._refresh_registration_status", new_callable=AsyncMock),
        patch("src.orchestrator.TifluxClient") as mock_tf_cls,
        patch("src.orchestrator.VhsysClient") as mock_vh_cls,
    ):
        mock_tf_cls.return_value.find_by_cnpj = find
        mock_tf_cls.return_value.create_client = create
        mock_vh_cls.return_value.find_by_cnpj = AsyncMock(return_value=None)

        result = await integrate_company(
            company.__dict__ | {"cnpj_digits": company.cnpj_digits},
            desk_ids=[1],
            technical_group_ids=[1],
            settings=MagicMock(),
            targets=["tiflux"],
        )

    assert create.await_count == 1
    assert result.success is True
    assert result.all_duplicates is False
    assert result.tiflux.skipped is False
    assert result.tiflux.data == {"id": 7}


@pytest.mark.asyncio
async def test_integrate_create_502_retries_lookup_without_second_post():
    company = from_brasilapi(SAMPLE)
    find = AsyncMock(side_effect=[None, {"id": 42}])
    create = AsyncMock(side_effect=TifluxApiError("Erro ao criar cliente TiFlux: 502.", 502))

    with (
        patch("src.orchestrator._ensure_credentials"),
        patch("src.orchestrator._refresh_registration_status", new_callable=AsyncMock),
        patch("src.orchestrator.TifluxClient") as mock_tf_cls,
        patch("src.orchestrator.VhsysClient") as mock_vh_cls,
    ):
        mock_tf_cls.return_value.find_by_cnpj = find
        mock_tf_cls.return_value.create_client = create
        mock_vh_cls.return_value.find_by_cnpj = AsyncMock(return_value=None)

        started = time.monotonic()
        result = await integrate_company(
            company.__dict__ | {"cnpj_digits": company.cnpj_digits},
            desk_ids=[1],
            technical_group_ids=[1],
            settings=MagicMock(),
            targets=["tiflux"],
        )

    assert time.monotonic() - started < 2
    assert create.await_count == 1
    assert find.await_count == 2
    assert result.success is True
    assert result.all_duplicates is False
    assert result.tiflux.success is True
    assert result.tiflux.skipped is False
    assert result.tiflux.data == {"id": 42}


def test_integration_failure_message_joins_system_errors():
    result = IntegrationResult(cnpj="30.000.003/0001-96")
    result.tiflux = SystemResult(success=False, error="Erro ao criar cliente TiFlux: 502.")
    result.vhsys = SystemResult(success=False, error="Erro HTTP VHSYS: 502.")
    text = integration_failure_message(result)
    assert "TiFlux: 502" in text
    assert "VHSYS: 502" in text


def test_integrar_502_exposes_upstream_error(monkeypatch):
    async def _fake(*_args, **_kwargs):
        result = IntegrationResult(cnpj="30.000.003/0001-96")
        result.tiflux = SystemResult(success=False, error="Erro ao criar cliente TiFlux: 502.")
        result.vhsys = SystemResult(success=False, error="Erro HTTP VHSYS: 502.")
        return result

    monkeypatch.setattr("src.main.integrate_company", _fake)
    response = client.post(
        "/integrar",
        json={
            "company": {
                "cnpj_digits": "30000003000196",
                "legal_name": "EMPRESA TESTE LTDA",
                "trade_name": "EMPRESA TESTE",
            },
            "desk_ids": [1],
            "technical_group_ids": [2],
        },
    )
    assert response.status_code == 502
    body = response.json()
    assert "TiFlux: 502" in body["error"]
    assert "VHSYS: 502" in body["error"]


def test_register_quote_client_502_exposes_upstream_error(monkeypatch):
    async def _fake(*_args, **_kwargs):
        result = IntegrationResult(cnpj="30.000.003/0001-96")
        result.tiflux = SystemResult(success=False, error="Erro ao criar cliente TiFlux: 502.")
        result.vhsys = SystemResult(success=True, skipped=True, message="fora")
        return result

    monkeypatch.setattr("src.quotes.router.integrate_company", _fake)
    response = client.post(
        "/orcamentos/clientes",
        json={
            "company": {
                "person_type": "PJ",
                "cnpj_digits": "30000003000196",
                "legal_name": "EMPRESA TESTE LTDA",
                "trade_name": "EMPRESA TESTE",
            },
            "desk_ids": [1],
            "technical_group_ids": [2],
        },
    )
    assert response.status_code == 502
    assert response.json()["error"] == "Erro ao criar cliente TiFlux: 502."
