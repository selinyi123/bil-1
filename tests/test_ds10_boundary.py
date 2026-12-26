"""外部源配置、连接、错误共同遵守 I19；全程使用模拟传输。"""
import json
import socket
import traceback

import httpx
import pytest

from src import source_settings as settings
from src.log_redact import redact_text
from src.sources import ds10_api as ds10
from web.user_messages import sanitize_log

URL = "https://user-demo:pass-demo@feed.example:8443/signed-demo?token=query-demo#frag-demo"
IP = "93.184.216.34"


@pytest.fixture
def requests(monkeypatch):
    monkeypatch.setattr("src.proxy_config.get_proxy_url", lambda: None)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", (IP, port))])
    calls = []

    def send(self, request):
        calls.append(request)
        return httpx.Response(200, json={"dynamic_ids": []}, headers={"ETag": "new"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    return calls


@pytest.mark.parametrize("host", [
    "localhost", "127.0.0.1", "0.0.0.0", "10.0.0.1", "169.254.1.1",
    "224.0.0.1", "100.64.0.1", "[::]", "[::1]", "[fe80::1]", "[::ffff:127.0.0.1]",
])
def test_private_source_is_rejected_in_settings_and_before_request(host, requests):
    url = f"http://{host}/feed"
    with pytest.raises(ValueError):
        settings.validate_external_source(url)
    with pytest.raises(RuntimeError):
        ds10._fetch_payload_with_meta(url, None)
    assert not requests


def test_connect_only_to_verified_ip_and_keep_origin_and_auth(requests, monkeypatch):
    resolutions = []

    def resolve(host, port, **kwargs):
        resolutions.append(host)
        return [(2, 1, 6, "", (IP if len(resolutions) == 1 else "127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    data, meta = ds10._fetch_payload_with_meta(URL, {"etag": "old"})
    assert data == {"dynamic_ids": []} and meta == {"etag": "new"}
    assert resolutions == ["feed.example"]
    [req] = requests
    assert req.url.host == IP and req.headers["Host"] == "feed.example:8443"
    assert req.extensions["sni_hostname"] == "feed.example"
    assert req.headers["authorization"].startswith("Basic ")
    assert req.headers["if-none-match"] == "old"


def test_mixed_dns_fails_before_connect(monkeypatch, requests):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (2, 1, 6, "", (ip, 443)) for ip in (IP, "192.168.0.1")
    ])
    with pytest.raises(RuntimeError):
        ds10._fetch_payload_with_meta(URL, None)
    assert not requests


@pytest.mark.parametrize("location", ["https://[::1]/feed", "http://feed.example/", "file:///data.json",
                                      "https://other.example/feed"])
def test_each_redirect_checked_and_no_cross_origin_secrets(monkeypatch, requests, location):
    def send(self, request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(302, headers={"location": location})
        return httpx.Response(200, json=[])

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    if "other.example" in location:
        assert ds10._fetch_payload_with_meta(URL, {"etag": "old"})[0] == []
        assert len(requests) == 2
        second = requests[1]
        assert second.headers["host"] == "other.example"
        assert not {"authorization", "if-none-match", "cookie"}.intersection(second.headers)
    else:
        with pytest.raises(RuntimeError):
            ds10._fetch_payload_with_meta(URL, None)
        assert len(requests) == 1


@pytest.mark.parametrize("failure", ["transport", "status", "json"])
def test_secrets_absent_from_errors_logs_and_diagnostics(
    monkeypatch, isolated_home, tmp_path, requests, failure, caplog
):
    def send(self, request):
        if failure == "transport":
            raise httpx.ConnectError("failed " + URL)
        return httpx.Response(403 if failure == "status" else 200, text=URL)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    config = tmp_path / "api_sources.txt"
    config.write_text("# example\n" + URL, encoding="utf-8")
    monkeypatch.setattr(ds10, "CONFIG_FILE", config)
    caplog.set_level("INFO")
    with pytest.raises(RuntimeError) as single:
        ds10._fetch_payload_with_meta(URL, None)
    with pytest.raises(RuntimeError, match="全部外部源失败") as batch:
        ds10.check_update()
    assert settings.external_source_id(URL)[:12] in str(batch.value)
    assert ds10._read_sources() == [URL]
    trace = "".join(traceback.format_exception(single.value))
    for out in (trace, str(batch.value), redact_text(URL), sanitize_log(URL), caplog.text):
        assert "-demo" not in out and "feed.example" not in out


def test_manual_entries_masked_and_encoded_local_file_readable(tmp_path, monkeypatch):
    malformed = "https://user-demo:pass-demo@[broken/signed-demo"
    monkeypatch.setattr(settings, "get_ds10_sources", lambda: [malformed])
    assert "-demo" not in json.dumps(settings.list_ds10_entries())
    with pytest.raises(ValueError):
        settings.validate_external_source(malformed)
    path = tmp_path / "中文 sample.json"
    path.write_text("[1]", encoding="utf-8")
    assert ds10._fetch_payload_with_meta(path.as_uri(), None)[0] == [1]
    missing = (tmp_path / "private-demo.json").as_uri()
    with pytest.raises(RuntimeError) as exc:
        ds10._fetch_payload_with_meta(missing, None)
    assert "private-demo" not in "".join(traceback.format_exception(exc.value))
    with pytest.raises(ValueError):
        settings.validate_external_source("file://remote.invalid/path", web_safe_file=False)


def test_proxy_preserves_verified_tls_and_ipv6_target(requests, monkeypatch):
    import ssl

    target = "2606:4700:4700::1111"
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(23, 1, 6, "", (target, 443, 0, 0))])
    monkeypatch.setattr("src.proxy_config.get_proxy_url", lambda: "http://proxy.example:8080")
    init = httpx.HTTPTransport.__init__
    seen = []

    def capture(self, **kwargs):
        seen.append(kwargs)
        init(self, **kwargs)

    monkeypatch.setattr(httpx.HTTPTransport, "__init__", capture)
    ds10._fetch_payload_with_meta(URL, None)
    assert requests[0].url.host == target
    assert seen[0]["proxy"] == "http://proxy.example:8080"
    ctx = seen[0]["verify"]
    assert ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED
    ssl_obj = ctx.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname=target)
    assert ssl_obj.server_hostname == "feed.example"
