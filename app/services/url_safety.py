from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlparse

import httpx
import httpcore


class UnsafeSourceUrl(ValueError):
    pass


class _PublicNetworkBackend(httpcore.AsyncNetworkBackend):
    """Resolve once, validate, then connect to a numeric IP; TLS keeps its SNI."""

    def __init__(self, backend):
        self.backend = backend

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            async with asyncio.timeout(timeout):
                infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
                addresses = list(dict.fromkeys(info[4][0] for info in infos))
                if not addresses or any(_is_blocked_ip(address.split("%", 1)[0]) for address in addresses):
                    raise UnsafeSourceUrl("连接目标解析到非公网地址，已拒绝建立连接")
                last_error = None
                for address in addresses:
                    try:
                        return await self.backend.connect_tcp(address, port, timeout=timeout,
                                                              local_address=local_address, socket_options=socket_options)
                    except httpcore.ConnectError as exc:
                        last_error = exc
                raise last_error or httpcore.ConnectError("域名没有可用公网地址")
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("公网目标解析或连接超时") from exc
        except socket.gaierror as exc:
            raise httpcore.ConnectError("无法解析公网目标") from exc

    async def connect_unix_socket(self, *args, **kwargs):
        raise UnsafeSourceUrl("公网请求禁止使用本机 Unix socket")

    async def sleep(self, seconds):
        await self.backend.sleep(seconds)


class PublicNetworkTransport(httpx.AsyncHTTPTransport):
    """Transport for untrusted outbound URLs, including redirected requests.

    The adapter uses the pool backend slot in the pinned httpx 0.28.1 /
    httpcore 1.0.9 pair. Fail closed if that layout changes on an upgrade.
    Clients must set trust_env=False so environment proxies cannot replace it.
    """

    def __init__(self, *, allow_private_networks=False, **kwargs):
        super().__init__(**kwargs)
        if not allow_private_networks:
            self._pool._network_backend = _PublicNetworkBackend(self._pool._network_backend)


def same_origin(first: str, second: str) -> bool:
    """Compare scheme, host and effective port before forwarding POST secrets."""
    def origin(url: str):
        parsed = urlparse(url)
        return parsed.scheme.lower(), parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
    return origin(first) == origin(second)


async def safe_post(client: httpx.AsyncClient, url: str, *, max_redirects: int = 5, **kwargs) -> httpx.Response:
    current = url
    for count in range(max_redirects + 1):
        await ensure_safe_source_url(current)
        response = await client.post(current, follow_redirects=False, **kwargs)
        await assert_post_connect_safe(current)
        location = response.headers.get("location")
        if response.status_code not in {301, 302, 303, 307, 308} or not location:
            return response
        target = urljoin(str(response.url), location)
        await response.aclose()
        if count >= max_redirects or not same_origin(current, target):
            raise UnsafeSourceUrl("通知重定向次数过多或跨越来源，已拒绝转发凭据")
        current = target
    raise UnsafeSourceUrl("通知重定向失败")


def _is_blocked_ip(value: str) -> bool:
    ip = ipaddress.ip_address(value)
    # IPv4-mapped IPv6 (::ffff:a.b.c.d) 按其内嵌 IPv4 判定：否则
    # ::ffff:224.0.0.1 会借 v4 组播的 is_global=True 溜过组播检查。
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # Python 3.12 的 is_global 对组播(224.0.0.0/4、ff00::/8)和部分保留段
    # (如 NAT64 64:ff9b::/96)返回 True——组播/保留/链路本地一律显式阻断，
    # 不得只依赖 is_global。
    return (
        not ip.is_global
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_link_local
        or ip.is_loopback
        or ip.is_private
    )


def validate_url_syntax(
    url: str,
    *,
    allowed_ports: set[int] | None = None,
    allow_private_networks: bool = False,
) -> tuple[str, int]:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise UnsafeSourceUrl("自定义来源仅允许 http/https")
    if not parsed.hostname or parsed.username or parsed.password:
        raise UnsafeSourceUrl("自定义来源 URL 缺少有效主机名或包含用户凭据")
    hostname = parsed.hostname.rstrip(".").casefold()
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith((".localhost", ".local")):
        raise UnsafeSourceUrl("禁止访问本机或 .local 地址")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if allowed_ports and port not in allowed_ports:
        raise UnsafeSourceUrl(f"自定义来源端口 {port} 不在允许列表")
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and not allow_private_networks:
        # 同 _is_blocked_ip：组播/保留地址（如 224.0.0.1、64:ff9b::/96 NAT64）
        # 在 Python 3.12 里 is_global=True，必须显式拦下。
        if isinstance(literal_ip, ipaddress.IPv6Address) and literal_ip.ipv4_mapped is not None:
            literal_ip = literal_ip.ipv4_mapped
        if (
            not literal_ip.is_global
            or literal_ip.is_multicast
            or literal_ip.is_reserved
            or literal_ip.is_link_local
            or literal_ip.is_loopback
            or literal_ip.is_private
        ):
            raise UnsafeSourceUrl("禁止访问私网、环回、组播、链路本地或保留地址")
    return hostname, port


async def ensure_safe_source_url(
    url: str,
    *,
    allowed_ports: set[int] | None = None,
    allow_private_networks: bool = False,
) -> None:
    hostname, port = validate_url_syntax(
        url,
        allowed_ports=allowed_ports,
        allow_private_networks=allow_private_networks,
    )
    try:
        ipaddress.ip_address(hostname)
        return
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UnsafeSourceUrl(f"无法解析自定义来源域名：{hostname}") from exc
    addresses = {info[4][0].split("%", 1)[0] for info in infos}
    if not addresses:
        raise UnsafeSourceUrl(f"自定义来源域名没有可用地址：{hostname}")
    if not allow_private_networks:
        blocked = sorted(address for address in addresses if _is_blocked_ip(address))
        if blocked:
            raise UnsafeSourceUrl(f"自定义来源解析到非公网地址：{', '.join(blocked[:3])}")


async def assert_post_connect_safe(
    url: str,
    *,
    allow_private_networks: bool = False,
) -> None:
    """Re-resolve after the connection was made: DNS-rebinding guard.

    A rebinding attacker serves a global IP during the pre-check and a
    private/metadata address to the actual connection. The pre-check cannot
    pin anything, so refuse the response when the name now maps to blocked
    addresses.
    """
    hostname = urlparse(url).hostname
    if not hostname:
        return
    try:
        ipaddress.ip_address(hostname.rstrip("."))
        return  # literal IP: pre-check already screened it
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return  # transient failure: pre-check already passed
    addresses = {info[4][0].split("%", 1)[0] for info in infos}
    if allow_private_networks:
        return
    blocked = sorted(address for address in addresses if _is_blocked_ip(address))
    if blocked:
        raise UnsafeSourceUrl(
            f"自定义来源域名解析发生重绑定：{hostname} 解析到非公网地址 {', '.join(blocked[:3])}"
        )


async def safe_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    allowed_ports: set[int] | None = None,
    allow_private_networks: bool = False,
    max_redirects: int = 5,
    max_response_bytes: int = 8 * 1024 * 1024,
    **kwargs,
) -> httpx.Response:
    current = url
    for redirect_count in range(max_redirects + 1):
        await ensure_safe_source_url(
            current,
            allowed_ports=allowed_ports,
            allow_private_networks=allow_private_networks,
        )
        async with client.stream("GET", current, follow_redirects=False, **kwargs) as response:
            await assert_post_connect_safe(current, allow_private_networks=allow_private_networks)
            location = response.headers.get("location")
            if response.status_code in {301, 302, 303, 307, 308} and location:
                if redirect_count >= max_redirects:
                    raise UnsafeSourceUrl("自定义来源重定向次数过多")
                current = urljoin(str(response.url), location)
                continue
            chunks = []
            total = 0
            async for chunk in response.aiter_bytes(chunk_size=min(64 * 1024, max_response_bytes + 1)):
                total += len(chunk)
                if total > max_response_bytes:
                    raise ValueError("自定义来源响应超过大小限制")
                chunks.append(chunk)
            # aiter_bytes has decoded compression; drop encoding/length headers
            # so the buffered Response does not try to decompress a second time.
            headers = [(k, v) for k, v in response.headers.multi_items()
                       if k.lower() not in {"content-encoding", "content-length"}]
            return httpx.Response(response.status_code, headers=headers, content=b"".join(chunks),
                                  request=response.request, extensions=response.extensions)
    raise UnsafeSourceUrl("自定义来源重定向失败")
