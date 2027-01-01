"""Binggo 启动器：启动本地控制台并打开浏览器。"""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.dashboard_server import DASHBOARD_HOST, DASHBOARD_PORT, DASHBOARD_URL

MUTEX_NAME = "Global\\BilibiliBinggoDashboard"
SERVE_FLAG = "--serve"
STARTUP_TIMEOUT_SEC = 45.0
CREATE_NO_WINDOW = 0x08000000

# 非 Windows 文件锁句柄，进程存活期间保持打开
_LOCK_FH = None


def _show_error(message: str) -> None:
    print(message, file=sys.stderr)
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(  # type: ignore[attr-defined]
                None,
                message,
                "Binggo 启动失败",
                0x10,
            )
        except Exception:
            pass
        return
    if sys.platform == "darwin":
        # 经 argv 传文案，避免路径/引号破坏 AppleScript
        try:
            script = (
                "on run argv\n"
                '  display dialog (item 1 of argv) with title "Binggo 启动失败" '
                'buttons {"好"} default button 1 with icon stop\n'
                "end run"
            )
            subprocess.run(
                ["osascript", "-e", script, message[:1200]],
                check=False,
                capture_output=True,
                timeout=30,
            )
        except Exception:
            pass


def _dashboard_ready(expected_pid: int | None = None) -> bool:
    from src.app_paths import __version__, user_home

    # 只向本机读取运行信息，不使用系统代理或跟随重定向。
    conn = http.client.HTTPConnection(DASHBOARD_HOST, DASHBOARD_PORT, timeout=1.5)
    try:
        conn.request("GET", "/api/runtime")
        response = conn.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            return False
        raw = response.read(65537)
        if len(raw) > 65536:
            return False
        data = json.loads(raw)
        return (
            isinstance(data, dict) and data.get("ok") is True
            and data.get("service") == "binggo" and data.get("version") == __version__
            and data.get("bind_host") == DASHBOARD_HOST and data.get("bind_port") == DASHBOARD_PORT
            and isinstance(data.get("user_home"), str) and Path(data["user_home"]) == user_home()
            and type(data.get("pid")) is int and data["pid"] > 0
            and (expected_pid is None or data["pid"] == expected_pid)
        )
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return False
    finally:
        conn.close()


def _port_available(host: str, port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        option = socket.SO_EXCLUSIVEADDRUSE if sys.platform == "win32" else socket.SO_REUSEADDR
        sock.setsockopt(socket.SOL_SOCKET, option, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def _acquire_windows_mutex() -> bool:
    if sys.platform != "win32":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.CreateMutexW(None, False, MUTEX_NAME)
        return kernel32.GetLastError() != 183
    except Exception:
        return True


def _acquire_file_lock() -> bool:
    """非 Windows 使用文件锁避免双开，交给主流程确认已有服务。"""
    global _LOCK_FH
    if sys.platform == "win32":
        return True
    try:
        import errno
        import fcntl

        from src.app_paths import data_dir, ensure_user_dirs

        ensure_user_dirs()
        lock_path = data_dir() / ".instance.lock"
        fh = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            # 仅「已被占用」视为单实例冲突；其它锁错误不阻断启动
            busy = isinstance(exc, BlockingIOError) or getattr(exc, "errno", None) in {
                errno.EAGAIN,
                errno.EWOULDBLOCK,
                errno.EACCES,
            }
            return not busy
        _LOCK_FH = fh
        return True
    except Exception:
        return True


def _acquire_single_instance() -> bool:
    if not _acquire_windows_mutex():
        return False
    return _acquire_file_lock()


def _wait_for_server(proc: subprocess.Popen, timeout_sec: float = STARTUP_TIMEOUT_SEC) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline and proc.poll() is None:
        if _dashboard_ready(proc.pid):
            return True
        time.sleep(0.25)
    return False


def _spawn_server_process() -> subprocess.Popen[bytes]:
    from src.app_paths import bundle_root, data_dir, is_frozen

    args = [sys.executable, SERVE_FLAG] if is_frozen() else [sys.executable, str(Path(__file__).resolve()), SERVE_FLAG]
    kwargs: dict = {"cwd": str(bundle_root())}
    if sys.platform == "win32":
        kwargs["creationflags"] = CREATE_NO_WINDOW
        # 子进程 stderr/stdout 重定向到数据目录，便于排查启动失败
        logs_dir = data_dir() / "logs"
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            err_file = (logs_dir / "server-stderr.log").open("ab", buffering=0)
            out_file = (logs_dir / "server-stdout.log").open("ab", buffering=0)
            kwargs["stdout"] = out_file
            kwargs["stderr"] = err_file
        except OSError:
            pass
    return subprocess.Popen(args, **kwargs)


def _stop_process(proc: subprocess.Popen[bytes]) -> int | None:
    exit_code = proc.poll()
    if exit_code is not None:
        return exit_code
    try:
        proc.terminate()
        return proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            return proc.wait(timeout=2)
        except Exception:
            return proc.poll()


def _startup_failure_message(*, log_path: Path, data_root: Path, exit_code: int | None) -> str:
    code_text = str(exit_code) if exit_code is not None else "仍在运行"
    return (
        "控制台服务未能就绪。\n\n"
        f"请查看日志：{log_path}\n"
        f"数据目录：{data_root}\n"
        f"服务进程退出码：{code_text}\n\n"
        f"可尝试关闭占用 {DASHBOARD_PORT} 端口的程序后重试。\n"
        "若控制台曾能打开，可在概览导出诊断包。"
    )


def run_server_mode() -> int:
    from src.app_logging import get_logger, setup_logging
    from src.app_paths import ensure_user_dirs
    from src.dashboard_server import run_dashboard_server

    try:
        ensure_user_dirs()
        setup_logging(console=False)
        logger = get_logger("launcher")
        logger.info("Binggo 服务进程启动，监听 %s", DASHBOARD_URL)
        run_dashboard_server()
        return 0
    except RuntimeError as exc:
        _show_error(str(exc))
        return 1
    except Exception:
        try:
            get_logger("launcher").exception("Binggo 服务进程异常退出")
        except Exception:
            pass
        return 1


def main() -> int:
    from src.app_logging import setup_logging
    from src.app_paths import ensure_user_dirs, runtime_label, user_home

    if not _acquire_single_instance() or not _port_available(DASHBOARD_HOST, DASHBOARD_PORT):
        if _dashboard_ready():
            webbrowser.open(DASHBOARD_URL)
            return 0
        _show_error(f"未能确认端口 {DASHBOARD_PORT} 上的控制台。请等待启动完成，或检查版本、数据目录和端口占用。")
        return 1

    try:
        ensure_user_dirs()
    except RuntimeError as exc:
        _show_error(str(exc))
        return 1

    home = user_home()
    log_path = setup_logging(console=False)
    print(f"Binggo 运行模式: {runtime_label()}")
    print(f"数据目录: {home}")
    print(f"日志文件: {log_path}")
    print(f"控制台: {DASHBOARD_URL}")

    proc = _spawn_server_process()
    if not _wait_for_server(proc):
        exit_code = _stop_process(proc)
        _show_error(
            _startup_failure_message(
                log_path=Path(log_path),
                data_root=home,
                exit_code=exit_code,
            )
        )
        return 1

    webbrowser.open(DASHBOARD_URL)

    try:
        while proc.poll() is None:
            time.sleep(0.5)
    except KeyboardInterrupt:
        _stop_process(proc)
    return 0


if __name__ == "__main__":
    if SERVE_FLAG in sys.argv:
        raise SystemExit(run_server_mode())
    raise SystemExit(main())
