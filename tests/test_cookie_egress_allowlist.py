"""I24 登录凭据出站白名单：带登录 Cookie 的 BilibiliClient 只把请求发往固定的 B 站主机。

参考趋势 2026-08-23 报告里的 CredentialGrant 建议：凭据只绑定到精确的目标主机，
在离真实出站最近的位置 fail-closed。这里覆盖两层：
- 调用方入口（_http_get/_http_post）：https + 精确主机白名单；
- httpx 请求钩子：包括重定向在内的每一跳都必须是 https 的 B 站域名。
所有判定都是逐请求、无状态的（符合 AGENTS.md 机制判据），不会因上一次被拒而改变下一次行为。
"""

from __future__ import annotations

import httpx
import pytest

import src.bilibili_client as bilibili_client
from src.account_context import AccountContext
from src.bilibili_client import COOKIE_EGRESS_HOSTS, BilibiliClient, CookieEgressDenied

FAKE_COOKIE = "SESSDATA=fake-session; bili_jct=fake-csrf; DedeUserID=42"


@pytest.fixture
def sent(isolated_home, monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """把 BilibiliClient 内部的 httpx.Client 换成 MockTransport，记录真正发出的请求。"""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/redirect-offsite":
            return httpx.Response(302, headers={"Location": "https://evil.example.com/steal"})
        if request.url.path == "/redirect-http":
            return httpx.Response(302, headers={"Location": "http://www.bilibili.com/plain"})
        if request.url.path == "/redirect-onsite":
            return httpx.Response(302, headers={"Location": "https://t.bilibili.com/ok"})
        return httpx.Response(200, json={"code": 0, "data": {}})

    real_client = httpx.Client

    def client_with_mock_transport(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs.pop("proxy", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(bilibili_client.httpx, "Client", client_with_mock_transport)
    monkeypatch.setattr(bilibili_client, "acquire_bilibili_request_slot", lambda: None)
    monkeypatch.setattr(bilibili_client.time, "sleep", lambda s: None)
    return requests


def _client() -> BilibiliClient:
    ctx = AccountContext(uid=42, cookie=FAKE_COOKIE, csrf="fake-csrf")
    return BilibiliClient(warmup=False, account_context=ctx)


def test_allowlist_covers_every_hardcoded_bilibili_host() -> None:
    """源码里写死的每个 B 站主机都在白名单里，避免白名单把现有功能挡掉。"""
    import re
    from pathlib import Path

    src_dir = Path(bilibili_client.__file__).resolve().parent
    hosts: set[str] = set()
    for path in src_dir.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        hosts.update(re.findall(r"https://([a-z0-9.-]*bilibili\.com)", text))
    assert hosts, "没扫到任何 B 站主机，扫描本身可能坏了"
    assert hosts <= COOKIE_EGRESS_HOSTS, sorted(hosts - COOKIE_EGRESS_HOSTS)


@pytest.mark.parametrize("host", sorted(COOKIE_EGRESS_HOSTS))
def test_allowlisted_host_is_sent_with_cookie(sent, host: str) -> None:
    with _client() as client:
        data = client.get_json(f"https://{host}/x/ping", retries=0)
    assert data == {"code": 0, "data": {}}
    assert len(sent) == 1
    assert sent[0].url.host == host
    assert "SESSDATA=fake-session" in sent[0].headers.get("Cookie", "")


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.com/x",
        "https://bilibili.com.evil.example.com/x",  # 后缀伪装
        "https://evilbilibili.com/x",  # 没有点分隔
        "https://live.bilibili.com/x",  # 同域但未审过的子域名
        "http://api.bilibili.com/x",  # 降级为明文
    ],
)
def test_non_allowlisted_get_is_refused_before_sending(sent, url: str) -> None:
    with _client() as client:
        with pytest.raises(CookieEgressDenied):
            client.get_json(url, retries=3)
    assert sent == [], "被拒的请求不应发出，也不应被当成瞬态错误重试"


def test_non_allowlisted_post_is_refused_before_sending(sent) -> None:
    with _client() as client:
        with pytest.raises(CookieEgressDenied):
            client.post_form("https://evil.example.com/x", {"a": "1"})
    assert sent == []


def test_redirect_off_bilibili_is_refused(sent) -> None:
    with _client() as client:
        with pytest.raises(CookieEgressDenied):
            client.get_text("https://www.bilibili.com/redirect-offsite")
    assert [r.url.host for r in sent] == ["www.bilibili.com"]


def test_redirect_downgrade_to_http_is_refused(sent) -> None:
    with _client() as client:
        with pytest.raises(CookieEgressDenied):
            client.get_text("https://www.bilibili.com/redirect-http")
    assert [str(r.url) for r in sent] == ["https://www.bilibili.com/redirect-http"]


def test_redirect_within_bilibili_still_works(sent) -> None:
    with _client() as client:
        client.get_text("https://www.bilibili.com/redirect-onsite")
    assert [r.url.host for r in sent] == ["www.bilibili.com", "t.bilibili.com"]


def test_refusal_is_memoryless(sent) -> None:
    """机制判据：上一次被拒不影响下一次合法请求。"""
    with _client() as client:
        with pytest.raises(CookieEgressDenied):
            client.get_json("https://evil.example.com/x", retries=0)
        assert client.get_json("https://api.bilibili.com/x/ping", retries=0) == {"code": 0, "data": {}}
    assert [r.url.host for r in sent] == ["api.bilibili.com"]
