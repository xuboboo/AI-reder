from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlparse

import httpx


class UnsafeSourceUrl(ValueError):
    pass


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
    **kwargs,
) -> httpx.Response:
    current = url
    for redirect_count in range(max_redirects + 1):
        await ensure_safe_source_url(
            current,
            allowed_ports=allowed_ports,
            allow_private_networks=allow_private_networks,
        )
        response = await client.get(current, follow_redirects=False, **kwargs)
        await assert_post_connect_safe(current, allow_private_networks=allow_private_networks)
        if response.status_code not in {301, 302, 303, 307, 308}:
            return response
        location = response.headers.get("location")
        if not location:
            return response
        if redirect_count >= max_redirects:
            await response.aclose()
            raise UnsafeSourceUrl("自定义来源重定向次数过多")
        current = urljoin(str(response.url), location)
        await response.aclose()
    raise UnsafeSourceUrl("自定义来源重定向失败")
