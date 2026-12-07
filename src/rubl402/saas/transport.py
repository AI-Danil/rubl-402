"""Защищённый транспорт ко всем серверам продавцов.

Адрес сервера задаёт посторонний человек, поэтому правила demo/probe.py
действуют не только при сохранении, но и при каждом обращении шлюза: имя
разрешается заново, проверяются все ответы DNS, соединение открывается именно
с проверенным IP. Сохранённая проверка не защищает: за час имя может начать
указывать во внутреннюю сеть.
"""

import httpx2
from httpcore2 import AsyncNetworkBackend
from httpcore2._backends.auto import AutoBackend

from rubl402.demo.probe import (
    MSG_FORBIDDEN,
    Examples,
    ProbeError,
    Resolver,
    parse_url,
    resolve_target,
    system_resolver,
)


class CheckedBackend(AsyncNetworkBackend):
    """Каждое соединение проходит проверку адреса заново, имя второй раз не разрешается."""

    def __init__(
        self,
        url: str,
        resolver: Resolver,
        examples: Examples,
        inner: AsyncNetworkBackend | None = None,
    ) -> None:
        parsed = parse_url(url)
        self._url = url
        self._host = parsed.host.lower().rstrip(".")
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._resolver = resolver
        self._examples = examples
        self._inner = inner or AutoBackend()

    async def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        # соединение — только с тем именем, что сохранено; другое имя
        # (например, из перенаправления) сюда не пройдёт
        if host.lower().rstrip(".") != self._host or port != self._port:
            raise ProbeError(MSG_FORBIDDEN)
        target = await resolve_target(self._url, self._resolver, self._examples)
        last: Exception | None = None
        for ip in target.ips:
            try:
                return await self._inner.connect_tcp(
                    ip, port, timeout, local_address, socket_options
                )
            except Exception as exc:  # noqa: BLE001 - пробуем следующий проверенный IP
                last = exc
        raise last or ProbeError(MSG_FORBIDDEN)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _KeepOpen(httpx2.AsyncBaseTransport):
    """McpUpstream открывает новый клиент на каждый вызов, а клиент закрывает
    свой транспорт при выходе. Закрытие здесь отложено до закрытия шлюза."""

    def __init__(self, inner: httpx2.AsyncHTTPTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request):
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        return None

    async def close_for_real(self) -> None:
        await self._inner.aclose()


def checked_transport(
    url: str,
    *,
    resolver: Resolver = system_resolver,
    examples: Examples | None = None,
    inner_backend: AsyncNetworkBackend | None = None,
) -> _KeepOpen:
    """Без перенаправлений (их выключает McpUpstream), без прокси из окружения,
    без повторного использования соединений: проверка идёт на каждом."""
    transport = httpx2.AsyncHTTPTransport(
        trust_env=False,
        retries=0,
        limits=httpx2.Limits(max_connections=8, max_keepalive_connections=0),
    )
    # у httpx2 нет публичного места для своего сетевого уровня
    transport._pool._network_backend = CheckedBackend(
        url, resolver, examples or Examples(), inner_backend
    )
    return _KeepOpen(transport)
