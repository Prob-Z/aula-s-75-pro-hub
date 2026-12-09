"""Thread-safe NOR flash wear-guard for AULA S75 Pro screen writes."""

from __future__ import annotations

import datetime
import json
import math
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .branding import user_data_dir


def get_default_stats_path() -> Path:
    """Return the frozen-safe default path for flash wear telemetry."""
    return user_data_dir() / "flash_stats.json"


DEFAULT_STATS_PATH = get_default_stats_path()


class FlashWearGuard:
    """Enforces daily caps and cooldown intervals for NOR flash writes.

    Persists write counters and timestamps atomically via temp-file replacement
    so that flash wear telemetry cannot be corrupted on crashes.
    """

    def __init__(
        self,
        stats_path: str | os.PathLike[str] | None = None,
        min_auto_interval_sec: float = 45.0,
        min_manual_interval_sec: float = 5.0,
        max_daily_writes: int = 300,
    ) -> None:
        self.stats_path = (
            Path(stats_path) if stats_path is not None else get_default_stats_path()
        )
        self.min_auto_interval_sec = float(min_auto_interval_sec)
        self.min_manual_interval_sec = float(min_manual_interval_sec)
        self.max_daily_writes = int(max_daily_writes)
        self._lock = threading.Lock()
        self._stats = self._load_stats()

    @staticmethod
    def _today_for_ts(ts: float) -> str:
        return datetime.date.fromtimestamp(ts).strftime("%Y-%m-%d")

    def _default_stats(self, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        return {
            "total_writes": 0,
            "daily_date": self._today_for_ts(ts),
            "daily_writes": 0,
            "last_write_ts": 0.0,
            "last_reason": "",
            "last_frames": 0,
        }

    def _load_stats(self) -> dict[str, Any]:
        defaults = self._default_stats()
        if not self.stats_path.exists():
            return defaults
        try:
            raw = json.loads(self.stats_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return defaults
        if not isinstance(raw, dict):
            return defaults

        stats = dict(defaults)
        for key in ("total_writes", "daily_writes", "last_frames"):
            val = raw.get(key, defaults[key])
            if isinstance(val, bool):
                stats[key] = defaults[key]
                continue
            try:
                if isinstance(val, (int, float)) and not math.isfinite(val):
                    stats[key] = defaults[key]
                    continue
                stats[key] = max(0, int(val))
            except (ValueError, TypeError, OverflowError):
                stats[key] = defaults[key]

        daily_date = raw.get("daily_date")
        if isinstance(daily_date, str) and len(daily_date) == 10:
            stats["daily_date"] = daily_date

        last_ts = raw.get("last_write_ts", 0.0)
        if isinstance(last_ts, bool) or last_ts is None:
            stats["last_write_ts"] = 0.0
        else:
            try:
                parsed_ts = float(last_ts)
                stats["last_write_ts"] = (
                    parsed_ts if (math.isfinite(parsed_ts) and parsed_ts >= 0.0) else 0.0
                )
            except (ValueError, TypeError, OverflowError):
                stats["last_write_ts"] = 0.0

        last_reason = raw.get("last_reason", "")
        stats["last_reason"] = str(last_reason) if last_reason is not None else ""

        return stats

    def _rollover_if_needed_locked(self, now: float) -> None:
        today = self._today_for_ts(now)
        if self._stats.get("daily_date") != today:
            self._stats["daily_date"] = today
            self._stats["daily_writes"] = 0

    def _save_atomic_locked(self) -> None:
        self.stats_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.stats_path.parent),
            prefix=f".{self.stats_path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._stats, fh, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.stats_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def can_write(self, manual: bool = False) -> tuple[bool, str]:
        """Check whether a NOR flash write is allowed right now."""
        with self._lock:
            now = time.time()
            self._rollover_if_needed_locked(now)

            daily_writes = int(self._stats["daily_writes"])
            if daily_writes >= self.max_daily_writes:
                return (
                    False,
                    f"Daily write cap reached ({daily_writes}/{self.max_daily_writes})",
                )

            last_ts = float(self._stats.get("last_write_ts") or 0.0)
            min_interval = (
                self.min_manual_interval_sec if manual else self.min_auto_interval_sec
            )
            if last_ts > 0.0 and min_interval > 0.0:
                elapsed = now - last_ts
                if elapsed < min_interval:
                    rem = min_interval - elapsed
                    mode = "manual" if manual else "auto"
                    return (
                        False,
                        f"{mode} cooldown active: {rem:.1f}s remaining",
                    )

            return (True, "OK")

    def record_write(self, frames_count: int, reason: str) -> None:
        """Record a completed NOR flash write and persist stats atomically."""
        with self._lock:
            now = time.time()
            self._rollover_if_needed_locked(now)
            self._stats["total_writes"] = int(self._stats["total_writes"]) + 1
            self._stats["daily_writes"] = int(self._stats["daily_writes"]) + 1
            self._stats["last_write_ts"] = float(now)
            self._stats["last_reason"] = str(reason)
            self._stats["last_frames"] = int(frames_count)
            self._save_atomic_locked()

    def get_stats(self) -> dict[str, Any]:
        """Return current flash wear counters and remaining daily/cooldown budgets."""
        with self._lock:
            now = time.time()
            self._rollover_if_needed_locked(now)

            daily_writes = int(self._stats["daily_writes"])
            last_ts = float(self._stats.get("last_write_ts") or 0.0)
            if last_ts > 0.0:
                elapsed = max(0.0, now - last_ts)
                auto_rem = max(0.0, self.min_auto_interval_sec - elapsed)
                manual_rem = max(0.0, self.min_manual_interval_sec - elapsed)
            else:
                auto_rem = 0.0
                manual_rem = 0.0

            return {
                "total_writes": int(self._stats["total_writes"]),
                "daily_date": str(self._stats["daily_date"]),
                "daily_writes": daily_writes,
                "last_write_ts": last_ts,
                "last_reason": str(self._stats["last_reason"]),
                "last_frames": int(self._stats["last_frames"]),
                "max_daily_writes": self.max_daily_writes,
                "daily_remaining": max(0, self.max_daily_writes - daily_writes),
                "auto_cooldown_rem": round(auto_rem, 3),
                "manual_cooldown_rem": round(manual_rem, 3),
            }
