"""Independent, single-flight checks with visible recovery and bounded retries."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from typing import Callable


def readable_error(exc: Exception) -> str:
    text = str(exc)
    if any(word in text.lower() for word in ("curl: (56)", "connection closed", "remotedisconnected", "connection aborted")):
        return "行情连接中途断开"
    if any(word in text.lower() for word in ("timeout", "timed out", "curl: (28)")):
        return "行情请求超时"
    return text.split(" See https://curl.se/")[0][:250]


class BackgroundChecks:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: dict[str, dict] = {}

    def launch(self, name: str, work: Callable, *, interval: float = 30.) -> bool:
        with self._lock:
            item = self._items.setdefault(name, {"name": name, "running": False, "failures": 0,
                                                "error": None, "due": 0.})
            if item["running"] or time.monotonic() < item["due"]:
                return False
            item["running"] = True
        threading.Thread(target=self._run, args=(name, work, interval),
                         name=f"paper-check-{name}", daemon=True).start()
        return True

    def _run(self, name: str, work: Callable, interval: float) -> None:
        try:
            checked = work()
        except Exception as exc:  # Fail one check, never the order-matching loop.
            with self._lock:
                item = self._items[name]
                item["failures"] += 1
                delay = min(300., 30.*2**min(item["failures"]-1, 4))
                item.update(error=readable_error(exc), detail=str(exc),
                            failed_at=datetime.now().isoformat(timespec="seconds"),
                            retry_at=(datetime.now()+timedelta(seconds=delay)).isoformat(timespec="seconds"),
                            due=time.monotonic()+delay)
        else:
            with self._lock:
                item = self._items[name]
                # A skipped check is not evidence that an outage recovered.
                if checked is not False:
                    item.update(failures=0, error=None, detail=None, retry_at=None,
                                last_success_at=datetime.now().isoformat(timespec="seconds"))
                item["due"] = time.monotonic()+interval
        finally:
            with self._lock:
                self._items[name]["running"] = False

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [{k: v for k, v in row.items() if k != "due"} for row in self._items.values()]
