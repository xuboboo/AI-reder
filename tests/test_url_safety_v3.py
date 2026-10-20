import pytest

from app.services.url_safety import UnsafeSourceUrl, validate_url_syntax


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/update.json",
    "http://169.254.169.254/latest/meta-data",
    "http://10.0.0.1/feed.xml",
    "http://[::1]/feed.xml",
    "http://localhost/feed.xml",
    "http://service.local/feed.xml",
    # 组播与保留段：Python 3.12 的 is_global 对其返回 True（审计 security-0），
    # 必须显式拦截——SSDP(239.255.255.250)、全节点(ff02::1)、NAT64 合成环回
    # (64:ff9b::/96)、IPv4-mapped 组播(::ffff:224.0.0.1)、广播(255.255.255.255)。
    "http://224.0.0.1/feed.xml",
    "http://239.255.255.250/feed.xml",
    "http://[ff02::1]/feed.xml",
    "http://[64:ff9b::7f00:1]/feed.xml",
    "http://[::ffff:224.0.0.1]/feed.xml",
    "http://255.255.255.255/feed.xml",
])
def test_blocks_private_and_local_source_urls(url: str) -> None:
    with pytest.raises(UnsafeSourceUrl):
        validate_url_syntax(url, allowed_ports={80, 443})


def test_allows_public_https_source_url() -> None:
    assert validate_url_syntax("https://updates.example.com/feed.json", allowed_ports={80, 443}) == ("updates.example.com", 443)


def test_blocks_unapproved_port() -> None:
    with pytest.raises(UnsafeSourceUrl):
        validate_url_syntax("https://updates.example.com:8443/feed.json", allowed_ports={80, 443})


def test_private_network_override_is_explicit() -> None:
    assert validate_url_syntax("http://10.0.0.5/feed.json", allowed_ports={80, 443}, allow_private_networks=True) == ("10.0.0.5", 80)

@pytest.mark.asyncio
async def test_safe_get_revalidates_redirect_targets() -> None:
    import httpx
    from app.services.url_safety import safe_get

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/admin"}, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(UnsafeSourceUrl):
            await safe_get(client, "https://93.184.216.34/feed.json", allowed_ports={80, 443})
