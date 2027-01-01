"""用真实回环端口模拟已运行的服务，禁止打开无关页面。"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

import binggo_launcher as launcher
from src.app_paths import __version__


@pytest.fixture
def service(isolated_home, monkeypatch):
    observed = SimpleNamespace(opened=[], errors=[], requests=[], status=200, payload={})

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            observed.requests.append(self.path)
            self.send_response(observed.status)
            self.send_header("Content-Type", "application/json")
            if observed.status == 302:
                self.send_header("Location", "/other")
            self.end_headers()
            self.wfile.write(json.dumps(observed.payload).encode())

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_port
        observed.payload = dict(ok=True, service="binggo", pid=81, version=__version__,
                                user_home=str(isolated_home), bind_host="127.0.0.1", bind_port=port)
        monkeypatch.setattr(launcher, "DASHBOARD_PORT", port)
        monkeypatch.setattr(launcher, "DASHBOARD_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setattr(launcher, "_acquire_single_instance", lambda: True)
        monkeypatch.setattr(launcher, "_spawn_server_process", lambda: pytest.fail("重复启动"))
        monkeypatch.setattr(launcher.webbrowser, "open", observed.opened.append)
        monkeypatch.setattr(launcher, "_show_error", observed.errors.append)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield observed
        finally:
            server.shutdown()
            thread.join(2)


@pytest.mark.parametrize("changes", [
    {"service": "other"}, {"version": "0.0.0"}, {"bind_port": 0},
    {"user_home": "other"}, {"ok": 1}, {"pid": None},
])
def test_foreign_service_never_opens_browser(service, changes):
    service.payload.update(changes)
    assert launcher.main() == 1
    assert not service.opened and service.errors


@pytest.mark.parametrize("mutex_available", [False, True])
def test_reopen_only_verified_dashboard(service, monkeypatch, mutex_available):
    monkeypatch.setattr(launcher, "_acquire_single_instance", lambda: mutex_available)
    assert launcher.main() == 0
    assert service.requests == ["/api/runtime"]
    assert service.opened == [launcher.DASHBOARD_URL] and not service.errors


def test_mutex_conflict_does_not_follow_redirect(service, monkeypatch):
    monkeypatch.setattr(launcher, "_acquire_single_instance", lambda: False)
    service.status = 302
    assert launcher.main() == 1
    assert service.requests == ["/api/runtime"] and not service.opened


def test_startup_wait_requires_correct_child(service):
    child = SimpleNamespace(pid=80, poll=lambda: None)
    assert not launcher._wait_for_server(child, timeout_sec=0.15)
    child.pid = 81
    assert launcher._wait_for_server(child, timeout_sec=1)
    child.poll = lambda: 1
    assert not launcher._wait_for_server(child, timeout_sec=1)


@pytest.mark.parametrize("frozen", [False, True])
def test_serve_command_uses_correct_entry_point(isolated_home, monkeypatch, frozen):
    monkeypatch.setattr("src.app_paths.is_frozen", lambda: frozen)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda args, **kwargs: args)
    command = launcher._spawn_server_process()
    assert command[0] == launcher.sys.executable
    assert command[-1] == "--serve"
    assert command[1:-1] == ([] if frozen else [str(launcher.ROOT / "binggo_launcher.py")])
