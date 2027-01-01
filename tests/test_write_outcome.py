from __future__ import annotations

import httpx
import pytest

from src.bilibili_client import BilibiliClient


@pytest.mark.parametrize("method", ["post_form", "post_json"])
@pytest.mark.parametrize("failure", ["timeout", "redirect", "server", "html", "empty", "bad_code"])
def test_ambiguous_write_is_not_replayed(isolated_home, monkeypatch, method, failure):
    calls = []

    def send(_transport, request):
        calls.append(request.method)
        if len(calls) > 1:
            return httpx.Response(200, json={"code": 0})
        if failure == "timeout":
            raise httpx.ReadTimeout("sensitive transport detail", request=request)
        return {
            "redirect": httpx.Response(307, headers={"location": "/again"}),
            "server": httpx.Response(503),
            "html": httpx.Response(200, text="<html>error</html>"),
            "empty": httpx.Response(200, json={}),
            "bad_code": httpx.Response(200, json={"code": False}),
        }[failure]

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    monkeypatch.setattr("src.bilibili_client.time.sleep", lambda _: None)
    monkeypatch.setattr("src.bilibili_client.acquire_bilibili_request_slot", lambda: None)
    with BilibiliClient(warmup=False) as client:
        with pytest.raises(RuntimeError, match="结果未知") as err:
            getattr(client, method)("https://api.bilibili.com/test-write", {}, raise_on_code=False)
    assert "sensitive" not in str(err.value)
    assert calls == ["POST"]


@pytest.mark.parametrize("method", ["post_form", "post_json"])
def test_only_explicit_business_throttling_allows_backoff(isolated_home, monkeypatch, method):
    replies = iter([-509, 0, 22014, -352, -352])
    delays = []
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request",
                        lambda *_: httpx.Response(200, json={"code": next(replies)}))
    monkeypatch.setattr("src.bilibili_client.time.sleep", delays.append)
    monkeypatch.setattr("src.bilibili_client.acquire_bilibili_request_slot", lambda: None)
    with BilibiliClient(warmup=False) as client:
        post = getattr(client, method)
        url = "https://api.bilibili.com/test-write"
        assert post(url, {})["code"] == 0
        assert post(url, {}, raise_on_code=False)["code"] == 22014
        with pytest.raises(RuntimeError, match="-352"):
            post(url, {}, retries=1)
    assert len(delays) == 2
