"""Silent background launcher for PA_Rule_Engine Dashboard (used by Windows Task Scheduler).

- Runs cleanly under pythonw.exe (no console window, no browser pop-up).
- Waits up to 30 seconds for the local bind address to become available; falls back to 127.0.0.1.
- Exits cleanly if port 8669 is already bound (prevents duplicate instances).
- Writes UTF-8 logs to logs/dashboard_autostart.log (auto-trimmed when > 5 MB).
"""
from __future__ import annotations

import os
import socket
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOST_FILE = ROOT / "dashboard_host.local.txt"
PREFERRED_HOST = HOST_FILE.read_text(encoding="utf-8-sig").strip() if HOST_FILE.is_file() else "127.0.0.1"
FALLBACK_HOST = "127.0.0.1"
PORT = 8669
WAIT_IP_SECONDS = 30
MAX_LOG_BYTES = 5 * 1024 * 1024


def _ip_available(ip: str) -> bool:
    try:
        # Attempt a brief bind test on ephemeral port 0 to confirm local interface owns `ip`
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((ip, 0))
            return True
    except OSError:
        return False


def _port_in_use(host: str, port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            return s.connect_ex((host, port)) == 0
    except OSError:
        return False


def _resolve_bind_host() -> str:
    deadline = time.monotonic() + WAIT_IP_SECONDS
    while True:
        if _ip_available(PREFERRED_HOST):
            return PREFERRED_HOST
        if time.monotonic() >= deadline:
            return FALLBACK_HOST
        time.sleep(2.0)


def _open_log() -> Path:
    log_dir = ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "dashboard_autostart.log"
    if log_path.exists() and log_path.stat().st_size > MAX_LOG_BYTES:
        backup = log_dir / "dashboard_autostart.prev.log"
        try:
            if backup.exists():
                backup.unlink()
            log_path.rename(backup)
        except OSError:
            pass
    return log_path


def main() -> int:
    os.chdir(ROOT)
    # Ensure project root is first; append bundled .deps as fallback only
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    deps_dir = ROOT / ".deps"
    if deps_dir.exists() and str(deps_dir) not in sys.path:
        sys.path.append(str(deps_dir))

    sys.dont_write_bytecode = True
    if sys.argv[1:2] == ["--interactive"]:
        from pa_rule_engine.cli import main as cli_main

        return cli_main(["dashboard", "--host", _resolve_bind_host(), "--port", str(PORT), *sys.argv[2:]])

    log_path = _open_log()
    log_file = log_path.open("a", encoding="utf-8", buffering=1)
    sys.stdout = log_file
    sys.stderr = log_file

    now = datetime.now().isoformat(timespec="seconds")
    print(f"\n[{now}] === PA_Rule_Engine 静默后台自启开始 ===", flush=True)

    bind_host = _resolve_bind_host()
    if _port_in_use(bind_host, PORT) or _port_in_use(FALLBACK_HOST, PORT):
        print(
            f"[{datetime.now().isoformat(timespec='seconds')}] "
            f"端口 {PORT} 已有看板进程在运行，跳过重复启动。",
            flush=True,
        )
        return 0

    print(
        f"[{datetime.now().isoformat(timespec='seconds')}] "
        f"监听地址：http://{bind_host}:{PORT}（无浏览器弹窗模式）",
        flush=True,
    )
    from pa_rule_engine.cli import main as cli_main  # noqa: E402

    return cli_main(
        ["dashboard", "--host", bind_host, "--port", str(PORT), "--no-browser"]
    )


if __name__ == "__main__":
    raise SystemExit(main())
