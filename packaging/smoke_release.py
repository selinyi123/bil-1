import os
import re
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from binggo_launcher import _port_available
from src.app_paths import __version__


def check_package(program: Path, home: Path) -> None:
    if not _port_available("127.0.0.1", 8181):
        raise RuntimeError("Port 8181 is busy")
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("BINGGO_", "BILI_", "LLM_"))}
    env["BINGGO_HOME"] = str(home)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.Popen([program, "--serve"], cwd=program.parent, env=env, creationflags=flags)
    try:
        url = "http://127.0.0.1:8181"
        with httpx.Client(base_url=url, headers={"Origin": url}, trust_env=False, timeout=10) as client:
            deadline = time.monotonic() + 60
            while True:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"Server failed to start, return code {proc.returncode}")
                try:
                    runtime = client.get("/api/runtime").raise_for_status().json()
                    break
                except httpx.TransportError:
                    time.sleep(0.25)
            assert runtime["pid"] == proc.pid and runtime["service"] == "binggo"
            assert runtime["version"] == __version__ and Path(runtime["user_home"]).samefile(home)
            page = client.get("/").raise_for_status().text
            assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', page)
            assert 'id="backup-rehearse"' in page and len(assets) >= 2
            for path in assets:
                assert client.get(path).raise_for_status().content
            for template in (ROOT / "config").glob("*.example"):
                assert (home / "config" / template.name).read_bytes() == template.read_bytes()
            assert not client.get("/api/accounts").raise_for_status().json()["accounts"]
            backup = client.post("/api/backups", json={}).raise_for_status().json()
            report = client.post("/api/backups/rehearse", json={"backup_id": backup["id"]}).raise_for_status().json()
            assert report["backup"] == backup and not report["accounts"]
            assert report["schema_version"] == backup["schema_version"]
            print(f"{program.name} {__version__} OK on 8181, {len(assets)} assets, snapshot v{report['schema_version']}")
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=20)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run this smoke test without Python optimization")
    with TemporaryDirectory(prefix="binggo-smoke-") as tmp:
        check_package(Path(sys.argv[1]).resolve(strict=True), Path(tmp))
