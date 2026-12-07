"""Чтение каталога чужого MCP-сервера для формы «Подключить свой сервер».

Форма публичная и заставляет наш сервер ходить по адресу посетителя, поэтому
каждое правило здесь закрывает конкретный способ дотянуться до внутренней сети:
адрес разрешается в IP до подключения, проверяются все ответы DNS, а соединение
открывается именно с проверенным IP, чтобы между проверкой и запросом имя нельзя
было подменить. Учётных данных посетителя и токенов продавца здесь нет вовсе.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

import httpx2
from httpcore2 import AsyncNetworkBackend, AsyncNetworkStream
from httpcore2._backends.auto import AutoBackend

from rubl402.upstream import McpUpstream, ToolDef

MAX_URL = 300
MAX_BYTES = 256 * 1024
TOTAL_TIMEOUT_S = 8.0
MAX_ADDRESSES = 16

MSG_URL = "Укажите адрес вида https://хост/путь без логина, пароля и фрагмента"
MSG_FORBIDDEN = "Адрес не разрешён"
MSG_CONNECT = "Не удалось подключиться"
MSG_NOT_MCP = "Сервер не ответил как MCP"
MSG_TOO_LARGE = "Ответ сервера слишком большой"

# Сети, которые is_global считает глобальными или не описывает: переходные
# механизмы IPv6 прячут внутри обычный IPv4, и по ним можно дойти до внутренней сети.
_BLOCKED_V6 = tuple(
    ipaddress.ip_network(n)
    for n in (
        "::/96",
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "100::/64",
        "2001::/32",
        "2002::/16",
    )
)
_BLOCKED_V4 = (ipaddress.ip_network("192.88.99.0/24"),)

Resolver = Callable[[str, int], Awaitable[list[str]]]


class ProbeError(Exception):
    """Ошибка, текст которой можно показать посетителю: без адресов и деталей сети."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def ip_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip_allowed(ip.ipv4_mapped)
        if any(ip in net for net in _BLOCKED_V6):
            return False
    elif any(ip in net for net in _BLOCKED_V4):
        return False
    return bool(
        ip.is_global
        and not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    )


async def system_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    return [str(info[4][0]).split("%", 1)[0] for info in infos]


@dataclass
class Target:
    url: str
    host: str
    port: int
    ips: list[str]


@dataclass
class Examples:
    """Продавцы самого стенда: единственные внутренние адреса, которые форма видит."""

    names: Mapping[str, int] = field(default_factory=dict)  # внутреннее имя → порт
    loopback_ports: frozenset[int] = frozenset()  # порты, доступные по 127.0.0.1


def parse_url(raw: object) -> httpx2.URL:
    if (
        not isinstance(raw, str)
        or not raw
        or len(raw) > MAX_URL
        or not raw.isprintable()
        or any(c.isspace() for c in raw)
    ):
        raise ProbeError(MSG_URL)
    try:
        url = httpx2.URL(raw)
    except httpx2.InvalidURL:
        raise ProbeError(MSG_URL) from None
    if (
        url.scheme not in ("http", "https")
        or not url.host
        or url.userinfo
        or url.fragment
    ):
        raise ProbeError(MSG_URL)
    return url


async def resolve_target(raw: object, resolver: Resolver, examples: Examples) -> Target:
    url = parse_url(raw)
    host = url.host.lower().rstrip(".")
    if url.scheme == "http" and url.path == "/mcp" and not url.query:
        # пример стенда: адрес заменяется на настоящий внутренний, DNS не нужен
        port = examples.names.get(host) if url.port is None else None
        if (
            port is None
            and host in ("127.0.0.1", "localhost")
            and url.port in examples.loopback_ports
        ):
            port = url.port
        if port is not None:
            return Target(
                f"http://127.0.0.1:{port}/mcp", "127.0.0.1", port, ["127.0.0.1"]
            )
    port = url.port or (443 if url.scheme == "https" else 80)
    try:
        found = await resolver(host, port)
    except (OSError, UnicodeError):
        raise ProbeError(MSG_CONNECT) from None
    if not found or len(found) > MAX_ADDRESSES:
        raise ProbeError(MSG_FORBIDDEN)
    ips = []
    for text in found:
        try:
            ip = ipaddress.ip_address(text)
        except ValueError:
            raise ProbeError(MSG_FORBIDDEN) from None
        if not ip_allowed(ip):
            raise ProbeError(MSG_FORBIDDEN)
        if text not in ips:
            ips.append(text)
    return Target(str(url), host, port, ips)


@dataclass
class _State:
    connected: bool = False
    too_large: bool = False
    used: int = 0


class _TooLarge(Exception):
    pass


class _CountingStream(AsyncNetworkStream):
    """Считает все прочитанные байты соединения, в том числе после TLS."""

    def __init__(self, inner: AsyncNetworkStream, state: _State) -> None:
        self._inner = inner
        self._state = state

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        data = await self._inner.read(max_bytes, timeout)
        self._state.used += len(data)
        if self._state.used > MAX_BYTES:
            self._state.too_large = True
            raise _TooLarge
        return data

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        await self._inner.write(buffer, timeout)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        upgraded = await self._inner.start_tls(ssl_context, server_hostname, timeout)
        return _CountingStream(upgraded, self._state)

    def get_extra_info(self, info: str):
        return self._inner.get_extra_info(info)


class PinnedBackend(AsyncNetworkBackend):
    """Открывает соединение только с проверенными IP, имя в сеть не уходит.

    Заголовок Host и имя для TLS остаются исходными: подменяется лишь то, куда
    идёт TCP.
    """

    def __init__(
        self,
        target: Target,
        state: _State,
        inner: AsyncNetworkBackend | None = None,
    ) -> None:
        self._target = target
        self._state = state
        self._inner = inner or AutoBackend()

    async def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        if host.lower().rstrip(".") != self._target.host or port != self._target.port:
            raise ProbeError(MSG_FORBIDDEN)
        last: Exception | None = None
        for ip in self._target.ips:
            try:
                stream = await self._inner.connect_tcp(
                    ip, port, timeout, local_address, socket_options
                )
            except Exception as exc:  # noqa: BLE001 - пробуем следующий проверенный IP
                last = exc
                continue
            self._state.connected = True
            return _CountingStream(stream, self._state)
        raise last or ProbeError(MSG_CONNECT)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


async def probe_catalog(
    raw_url: object,
    *,
    resolver: Resolver = system_resolver,
    examples: Examples | None = None,
    inner_backend: AsyncNetworkBackend | None = None,
    token: str | None = None,
) -> tuple[Target, list[ToolDef]]:
    """tools/list чужого сервера без перенаправлений, за ≤ 8 секунд.

    Токен нужен только кабинету сервиса: он уходит на адрес, прошедший ту же
    проверку, что и без токена. Форма демо токена не передаёт.
    """
    state = _State()
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT_S):
            target = await resolve_target(raw_url, resolver, examples or Examples())
            transport = httpx2.AsyncHTTPTransport(
                trust_env=False,
                retries=0,
                limits=httpx2.Limits(max_connections=2, max_keepalive_connections=0),
            )
            # у httpx2 нет публичного места для своего сетевого уровня
            transport._pool._network_backend = PinnedBackend(
                target, state, inner_backend
            )
            try:
                upstream = McpUpstream(
                    target.url, token, timeout=TOTAL_TIMEOUT_S, transport=transport
                )
                return target, await upstream.list_tools()
            finally:
                await transport.aclose()
    except ProbeError:
        raise
    except Exception:  # noqa: BLE001 - посетителю уходит только категория сбоя
        if state.too_large:
            raise ProbeError(MSG_TOO_LARGE) from None
        raise ProbeError(MSG_NOT_MCP if state.connected else MSG_CONNECT) from None
