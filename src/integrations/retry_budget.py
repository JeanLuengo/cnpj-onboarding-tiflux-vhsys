import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx

REGISTRATION_BUDGET_S = 10.0
RETRY_PAUSE_S = 0.3

_TRANSIENT_STATUS = frozenset({408, 429, 500, 502, 503, 504})

T = TypeVar("T")


def registration_deadline() -> float:
    return time.monotonic() + REGISTRATION_BUDGET_S


def registration_error_text(exc: BaseException) -> str:
    text = str(exc).strip()
    if text:
        return text
    return "Tempo esgotado ao contatar o serviço externo."


def is_transient_registration_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, httpx.TransportError)):
        return True
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and status in _TRANSIENT_STATUS


async def call_within(
    deadline: float,
    factory: Callable[[], Awaitable[T]],
    is_retryable: Callable[[BaseException], bool],
) -> T:
    """Repete falha transitória até o deadline.

    A chamada em voo usa o prazo restante. Timeout encerra: não abre outro POST
    enquanto o anterior pode ainda estar gravando no servidor.
    """
    last: BaseException | None = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            return await asyncio.wait_for(factory(), remaining)
        except TimeoutError as exc:
            last = exc
            break
        except Exception as exc:
            if not is_retryable(exc):
                raise
            last = exc
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(RETRY_PAUSE_S, remaining))
    if last is None:
        raise TimeoutError("Prazo de 10s do cadastro esgotado.")
    raise last


async def create_until_found(
    deadline: float,
    *,
    create: Callable[[], Awaitable[T]],
    find: Callable[[], Awaitable[T | None]],
    is_duplicate: Callable[[BaseException], bool] | None = None,
) -> tuple[str, T]:
    """POST com nova busca antes de repetir. Retorna (`created`|`found`, payload)."""
    posted = False

    async def _attempt() -> tuple[str, T]:
        nonlocal posted
        if posted:
            verified = await find()
            if verified is not None:
                return ("found", verified)
        posted = True
        try:
            data = await create()
        except Exception as exc:
            if is_duplicate is not None and is_duplicate(exc):
                verified = await find()
                if verified is not None:
                    return ("found", verified)
            raise
        return ("created", data)

    return await call_within(deadline, _attempt, is_transient_registration_error)
