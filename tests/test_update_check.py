from __future__ import annotations

import io
import re
import runpy
from contextlib import redirect_stdout
from pathlib import Path

import httpx
from PIL import Image

from src.update_check import GITHUB_API_LATEST, GITHUB_RELEASES_PAGE, GITHUB_REPO, check_for_updates


def test_all_distribution_entries_use_the_project_repository():
    root = Path(__file__).resolve().parents[1]
    assert GITHUB_REPO == "selinyi123/bil-1"
    url = f"https://github.com/{GITHUB_REPO}"
    assert GITHUB_API_LATEST == f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    assert GITHUB_RELEASES_PAGE == f"{url}/releases"
    page = (root / "web/frontend/index.html").read_text(encoding="utf-8")
    assert f'href="{url}"' in page and f'id="open-releases" href="{url}/releases"' in page
    installer = (root / "packaging/windows/installer.iss").read_text(encoding="utf-8")
    assert f'#define AppURL "{url}"' in installer
    assert "AppUpdatesURL={#AppURL}/releases" in installer
    assert "SetupIconFile=binggo.ico" in installer
    spec_win = (root / "packaging/windows/binggo.spec").read_text(encoding="utf-8")
    assert 'Path(SPECPATH).resolve() / "binggo.ico"' in spec_win
    assert "icon=str(icon_path)," in spec_win
    assert "taskkill" not in installer.lower() and "CloseApplications=force" not in installer
    for os_name in ("windows", "macos"):
        spec = (root / f"packaging/{os_name}/binggo.spec").read_text(encoding="utf-8")
        configs = re.findall(r'root / "config" / "([^"]+)"', spec)
        assert configs and sorted(configs) == sorted(path.name for path in (root / "config").glob("*.example"))
    spec_mac = (root / "packaging/macos/binggo.spec").read_text(encoding="utf-8")
    assert 'Path(SPECPATH).resolve() / "binggo.icns"' in spec_mac
    assert (root / "packaging/macos/binggo.icns").is_file()


def test_windows_icon_includes_small_and_large_sizes(tmp_path):
    folder = Path(__file__).resolve().parents[1] / "packaging/windows"
    generate = runpy.run_path(str(folder / "generate_icon.py"))["main"]
    output = tmp_path / "图标.ico"
    with io.TextIOWrapper(io.BytesIO(), encoding="cp1252") as log, redirect_stdout(log):
        generate(output)
    for path in (output, folder / "binggo.ico"):
        with Image.open(path) as image:
            assert image.ico.sizes() == {(n, n) for n in (16, 24, 32, 48, 64, 128, 256)}


class _FakeResp:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("GET", "https://api.github.com/")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError("error", request=request, response=response)

    def json(self) -> object:
        return self._payload


class _FakeClient:
    def __init__(self, resp: _FakeResp | Exception) -> None:
        self._resp = resp

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def get(self, *args: object, **kwargs: object) -> _FakeResp:
        if isinstance(self._resp, Exception):
            raise self._resp
        return self._resp


def test_check_update_available(monkeypatch) -> None:
    download = f"{GITHUB_RELEASES_PAGE}/download/v4.0.3/Binggo-Setup-win64.exe"
    payload = {
        "tag_name": "v4.0.3",
        "html_url": f"{GITHUB_RELEASES_PAGE}/tag/v4.0.3",
        "body": "notes",
        "assets": [
            {
                "name": "Binggo-Setup-win64.exe",
                "browser_download_url": download,
            }
        ],
    }
    monkeypatch.setattr("src.update_check.get_version", lambda: "4.0.2")
    monkeypatch.setattr(
        "src.update_check.httpx.Client",
        lambda **kwargs: _FakeClient(_FakeResp(payload)),
    )
    result = check_for_updates(platform="windows")
    assert result.ok is True
    assert result.update_available is True
    assert result.latest == "4.0.3"
    assert result.release_url == f"{GITHUB_RELEASES_PAGE}/tag/v4.0.3"
    assert result.download_url == download
    assert "4.0.3" in result.message


def test_check_already_latest(monkeypatch) -> None:
    payload = {
        "tag_name": "v4.0.2",
        "html_url": "https://github.com/example/releases/tag/v4.0.2",
        "body": "",
        "assets": [{"name": "Binggo-macos-arm64.dmg", "browser_download_url": "https://example.org/fake.dmg"}],
    }
    monkeypatch.setattr("src.update_check.get_version", lambda: "4.0.2")
    monkeypatch.setattr(
        "src.update_check.httpx.Client",
        lambda **kwargs: _FakeClient(_FakeResp(payload)),
    )
    result = check_for_updates(platform="macos")
    assert result.ok is True
    assert result.update_available is False
    assert result.release_url == GITHUB_RELEASES_PAGE
    assert result.download_url is None
    assert "最新" in result.message
    assert "dmg" in (result.hint or "").lower() or "macOS-arm64" in (result.hint or "")


def test_check_network_failure(monkeypatch) -> None:
    monkeypatch.setattr("src.update_check.get_version", lambda: "4.0.2")
    monkeypatch.setattr(
        "src.update_check.httpx.Client",
        lambda **kwargs: _FakeClient(httpx.TimeoutException("timeout")),
    )
    result = check_for_updates(platform="windows")
    assert result.ok is False
    assert result.error_kind == "network"
    assert result.update_available is False


def test_check_bad_json(monkeypatch) -> None:
    monkeypatch.setattr("src.update_check.get_version", lambda: "4.0.2")
    monkeypatch.setattr(
        "src.update_check.httpx.Client",
        lambda **kwargs: _FakeClient(_FakeResp(["not", "a", "dict"])),
    )
    result = check_for_updates()
    assert result.ok is False
    assert result.error_kind == "parse"


def test_check_http_status_friendly(monkeypatch) -> None:
    request = httpx.Request("GET", "https://api.github.com/")
    response = httpx.Response(404, request=request)
    err = httpx.HTTPStatusError("missing", request=request, response=response)

    class _BoomClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get(self, *args, **kwargs):
            raise err

    monkeypatch.setattr("src.update_check.get_version", lambda: "4.0.2")
    monkeypatch.setattr("src.update_check.httpx.Client", lambda **kwargs: _BoomClient())
    result = check_for_updates(platform="windows")
    assert result.ok is False
    assert result.error_kind == "network"
    assert "Release" in result.message
    assert "404" not in result.message
