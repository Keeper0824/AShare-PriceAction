"""Independent, single-flight checks with visible recovery and bounded retries."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

_CN_TZ = timezone(timedelta(hours=8))
_STDLIB_DATETIME = datetime


def _cn_now_naive(dt_cls: Any = None) -> datetime:
    cls = _STDLIB_DATETIME if dt_cls is None else dt_cls
    if cls is _STDLIB_DATETIME:
        return _STDLIB_DATETIME.now(tz=_CN_TZ).replace(tzinfo=None)
    try:
        dt = cls.now(_CN_TZ)
    except TypeError:
        dt = cls.now()
    if getattr(dt, "tzinfo", None) is not None and dt.utcoffset() is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt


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

    def launch(
        self,
        name: str,
        work: Callable,
        *,
        interval: float = 30.,
        max_backoff_seconds: float = 300.,
        retry_deadline_clock: tuple[int, int, int] | None = None,
        retry_deadline_clocks: tuple[tuple[int, int, int], ...] | None = None,
    ) -> bool:
        with self._lock:
            item = self._items.setdefault(name, {"name": name, "running": False, "failures": 0,
                                                "error": None, "due": 0., "started_at": 0., "reset_gen": 0})
            now_mono = time.monotonic()
            # When switching from an off-session 30s cadence into an active 10s cadence
            # (with no active failure backoff), tighten normal due to started_at + interval
            # so a leftover 30s lunch/pre-open wait never delays session open by up to 29s.
            effective_due = (
                item["due"]
                if int(item.get("failures") or 0) > 0 or not item.get("started_at")
                else min(float(item["due"]), float(item["started_at"]) + interval)
            )
            if item["running"] or now_mono < effective_due:
                return False
            prev_started_at = item["started_at"]
            item["running"] = True
            item["started_at"] = now_mono
            start_reset_gen = int(item.get("reset_gen", 0))
        deadlines = retry_deadline_clocks
        if deadlines is None and retry_deadline_clock is not None:
            deadlines = (retry_deadline_clock,)
        try:
            threading.Thread(
                target=self._run,
                args=(name, work, interval, now_mono, max_backoff_seconds, deadlines, start_reset_gen),
                name=f"paper-check-{name}",
                daemon=True,
            ).start()
        except BaseException:
            with self._lock:
                cur = self._items.get(name)
                if cur is not None:
                    cur["running"] = False
                    cur["started_at"] = prev_started_at
            raise
        return True

    def reset_normal_due(self, name: str) -> None:
        """Clear a normal inter-poll wait on session-open transitions without bypassing error backoff."""
        with self._lock:
            item = self._items.get(name)
            if item is None:
                return
            if int(item.get("failures") or 0) == 0:
                item["reset_gen"] = int(item.get("reset_gen", 0)) + 1
                item["due"] = 0.0
            elif item.get("running"):
                # R33-A13: Record session-open transition during an in-flight recovery run so
                # if recovery succeeds (`failures -> 0`), the next active tick fires immediately.
                item["reset_gen"] = int(item.get("reset_gen", 0)) + 1

    def _run(
        self,
        name: str,
        work: Callable,
        interval: float,
        started_at: float | None = None,
        max_backoff_seconds: float = 300.,
        retry_deadline_clock: tuple[int, int, int] | tuple[tuple[int, int, int], ...] | None = None,
        start_reset_gen: int | None = None,
    ) -> None:
        started = started_at if started_at is not None else time.monotonic()
        if start_reset_gen is None:
            with self._lock:
                start_reset_gen = int(self._items.get(name, {}).get("reset_gen", 0))
        try:
            checked = work()
        except Exception as exc:  # Fail one check, never the order-matching loop.
            with self._lock:
                item = self._items[name]
                item["failures"] += 1
                cap = max(float(interval), float(max_backoff_seconds))
                delay = min(cap, 30.*2**min(item["failures"]-1, 4))
                now_dt = _cn_now_naive(datetime)
                if retry_deadline_clock is not None:
                    if (
                        isinstance(retry_deadline_clock, tuple)
                        and len(retry_deadline_clock) == 3
                        and all(isinstance(x, int) for x in retry_deadline_clock)
                    ):
                        clocks = (retry_deadline_clock,)
                    else:
                        clocks = tuple(retry_deadline_clock)
                    for clk in clocks:
                        dl_dt = now_dt.replace(
                            hour=int(clk[0]),
                            minute=int(clk[1]),
                            second=int(clk[2]),
                            microsecond=0,
                        )
                        if now_dt < dl_dt < now_dt + timedelta(seconds=delay):
                            delay = min(delay, max(1.0, (dl_dt - now_dt).total_seconds()))
                item.update(error=readable_error(exc), detail=str(exc),
                            failed_at=now_dt.isoformat(timespec="seconds"),
                            retry_at=(now_dt+timedelta(seconds=delay)).isoformat(timespec="seconds"),
                            due=time.monotonic()+delay)
        else:
            with self._lock:
                item = self._items[name]
                # A skipped check is not evidence that an outage recovered.
                if checked is not False:
                    item.update(failures=0, error=None, detail=None, retry_at=None,
                                last_success_at=_cn_now_naive(datetime).isoformat(timespec="seconds"))
                # Anchor normal cadence to task START time so a 0.25s-3s request does not
                # drift past the next scheduler wake and double a 10s poll into 20s.
                # C4-8 + R33-A13: Preserve any mid-flight `reset_normal_due` call once recovered!
                if int(item.get("reset_gen", 0)) != start_reset_gen and int(item.get("failures") or 0) == 0:
                    item["due"] = 0.0
                else:
                    item["due"] = started + interval
                item["started_at"] = started
        finally:
            with self._lock:
                self._items[name]["running"] = False

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [
                {k: v for k, v in row.items() if k not in {"due", "started_at", "reset_gen"}}
                for row in self._items.values()
            ]
