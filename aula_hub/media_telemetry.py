"""Active Windows media session monitor (WinRT GSMTC) and PC telemetry sampler."""

from __future__ import annotations

import asyncio
import datetime
import io
import os
import subprocess
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, replace
from typing import Any

import psutil
from PIL import Image

try:
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as _SessionManager,
        GlobalSystemMediaTransportControlsSessionPlaybackStatus as _PlaybackStatus,
    )
    from winrt.windows.storage.streams import Buffer as _WinrtBuffer, InputStreamOptions as _InputStreamOptions

    _WINRT_AVAILABLE = True
except Exception:  # pragma: no cover - platform/package guard
    _SessionManager = None
    _PlaybackStatus = None
    _WinrtBuffer = None
    _InputStreamOptions = None
    _WINRT_AVAILABLE = False


_CREATE_NO_WINDOW = 0x08000000
_MAX_COVER_CACHE = 64
_MAX_THUMBNAIL_BYTES = 16 * 1024 * 1024

_APP_NAME_ALIASES = {
    "spotify": "Spotify",
    "chrome": "Chrome",
    "msedge": "Edge",
    "firefox": "Firefox",
    "opera": "Opera",
    "brave": "Brave",
    "vlc": "VLC",
    "foobar2000": "foobar2000",
    "aimp": "AIMP",
    "yandexmusic": "Yandex Music",
    "yandex music": "Yandex Music",
    "applemusic": "Apple Music",
    "itunes": "iTunes",
    "telegram": "Telegram",
    "discord": "Discord",
    "mpc-hc64": "MPC-HC",
    "potplayermini64": "PotPlayer",
}


def _format_app_name(raw_id: str | None) -> str:
    """Normalize a WinRT SourceAppUserModelId into a compact display name."""
    if not raw_id:
        return "Media"
    name = raw_id.strip()
    if "!" in name:
        name = name.split("!")[-1]
    if "_" in name and "." in name:
        # Handle UWP package family IDs like Microsoft.ZuneMusic_8wekyb3d8bbwe
        name = name.split("_", 1)[0]
    if "." in name and not name.lower().endswith(".exe"):
        name = name.split(".")[-1]
    if name.lower().endswith(".exe"):
        name = name[:-4]
    key = name.lower()
    if key in _APP_NAME_ALIASES:
        return _APP_NAME_ALIASES[key]
    return name or "Media"


@dataclass
class MediaState:
    """Snapshot of the active Windows media playback session."""

    has_session: bool = False
    app_name: str = ""
    title: str = ""
    artist: str = ""
    is_playing: bool = False
    position_sec: float = 0.0
    duration_sec: float = 0.0
    cover_img: Image.Image | None = None
    track_key: str = ""
    last_updated_ts: float = 0.0


class MediaMonitor:
    """Monitors Windows GSMTC active media sessions on a background asyncio thread."""

    def __init__(self, poll_interval: float = 0.4, auto_start: bool = True) -> None:
        self._poll_interval = max(0.1, float(poll_interval))
        self._lock = threading.Lock()
        self._state = MediaState(last_updated_ts=time.time())
        self._anchor_mono: float = time.monotonic()
        self._anchor_pos_sec: float = 0.0
        self._last_raw_timeline_sig: tuple[str, float, bool] | None = None

        self._cover_cache: OrderedDict[tuple[str, str, str], Image.Image] = OrderedDict()

        self._loop: asyncio.AbstractEventLoop | None = None
        self._refresh_event: asyncio.Event | None = None
        self._stop_requested = False
        self._thread: threading.Thread | None = None
        self._started_event = threading.Event()

        if auto_start:
            self.start()

    def start(self) -> None:
        """Start the background WinRT monitoring thread (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_requested = False
        self._started_event.clear()
        self._thread = threading.Thread(
            target=self._run_thread,
            name="MediaMonitorThread",
            daemon=True,
        )
        self._thread.start()
        self._started_event.wait(timeout=2.0)

    def stop(self) -> None:
        """Stop the background thread and release WinRT resources."""
        self._stop_requested = True
        loop = self._loop
        ev = self._refresh_event
        if loop is not None and not loop.is_closed():
            try:
                if ev is not None:
                    loop.call_soon_threadsafe(ev.set)
                else:
                    loop.call_soon_threadsafe(lambda: None)
            except RuntimeError:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.5)
        self._thread = None

    def get_state(self) -> MediaState:
        """Return a snapshot of the current media state with smooth position extrapolation."""
        with self._lock:
            state = replace(self._state)
            if state.has_session and state.is_playing:
                elapsed = max(0.0, time.monotonic() - self._anchor_mono)
                pos = self._anchor_pos_sec + elapsed
                if state.duration_sec > 0.0:
                    pos = min(pos, state.duration_sec)
                state.position_sec = max(0.0, pos)
            return state

    def play_pause(self) -> bool:
        """Toggle play/pause on the active media session."""
        return self._invoke_session_action("try_toggle_play_pause_async")

    def next_track(self) -> bool:
        """Skip to the next track on the active media session."""
        return self._invoke_session_action("try_skip_next_async")

    def prev_track(self) -> bool:
        """Skip to the previous track on the active media session."""
        return self._invoke_session_action("try_skip_previous_async")

    def _invoke_session_action(self, method_name: str) -> bool:
        loop = self._loop
        if loop is None or loop.is_closed() or not _WINRT_AVAILABLE:
            return False
        fut = asyncio.run_coroutine_threadsafe(self._async_session_action(method_name), loop)
        try:
            return bool(fut.result(timeout=1.0))
        except Exception:
            return False

    async def _async_session_action(self, method_name: str) -> bool:
        mgr = getattr(self, "_manager", None)
        if mgr is None:
            return False
        session = mgr.get_current_session()
        if session is None:
            return False
        action = getattr(session, method_name, None)
        if action is None:
            return False
        res = bool(await action())
        if self._refresh_event is not None:
            self._refresh_event.set()
        return res

    def _trigger_refresh_threadsafe(self) -> None:
        loop = self._loop
        ev = self._refresh_event
        if loop is not None and ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._monitor_loop())
        except Exception:
            pass
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()
            self._loop = None
            self._refresh_event = None
            self._started_event.set()

    async def _monitor_loop(self) -> None:
        self._refresh_event = asyncio.Event()
        if not _WINRT_AVAILABLE:
            self._started_event.set()
            while not self._stop_requested:
                await asyncio.sleep(0.5)
            return

        self._manager = None
        mgr_tokens: list[tuple[str, Any]] = []
        bound_session: Any = None
        session_tokens: list[tuple[str, Any]] = []

        def _unbind_session() -> None:
            nonlocal bound_session, session_tokens
            if bound_session is not None:
                for rem_name, tok in session_tokens:
                    try:
                        getattr(bound_session, rem_name)(tok)
                    except Exception:
                        pass
            bound_session = None
            session_tokens = []

        def _bind_session(session: Any) -> None:
            nonlocal bound_session, session_tokens
            if session is bound_session:
                return
            _unbind_session()
            if session is None:
                return
            bound_session = session
            for add_name, rem_name in (
                ("add_media_properties_changed", "remove_media_properties_changed"),
                ("add_playback_info_changed", "remove_playback_info_changed"),
                ("add_timeline_properties_changed", "remove_timeline_properties_changed"),
            ):
                try:
                    tok = getattr(session, add_name)(lambda _s, _e: self._trigger_refresh_threadsafe())
                    session_tokens.append((rem_name, tok))
                except Exception:
                    pass

        try:
            mgr = await _SessionManager.request_async()
            self._manager = mgr
            for add_name, rem_name in (
                ("add_current_session_changed", "remove_current_session_changed"),
                ("add_sessions_changed", "remove_sessions_changed"),
            ):
                try:
                    tok = getattr(mgr, add_name)(lambda _m, _e: self._trigger_refresh_threadsafe())
                    mgr_tokens.append((rem_name, tok))
                except Exception:
                    pass
        except Exception:
            self._started_event.set()
            return

        self._started_event.set()

        try:
            while not self._stop_requested:
                self._refresh_event.clear()
                try:
                    session = mgr.get_current_session()
                    if session is None:
                        sessions = mgr.get_sessions()
                        if sessions and len(sessions) > 0:
                            session = sessions[0]
                    _bind_session(session)
                    await self._poll_session(session)
                except Exception:
                    pass

                if self._stop_requested:
                    break
                try:
                    await asyncio.wait_for(self._refresh_event.wait(), timeout=self._poll_interval)
                except asyncio.TimeoutError:
                    pass
        finally:
            _unbind_session()
            for rem_name, tok in mgr_tokens:
                try:
                    getattr(mgr, rem_name)(tok)
                except Exception:
                    pass
            self._manager = None

    async def _poll_session(self, session: Any) -> None:
        if session is None:
            with self._lock:
                self._state = MediaState(last_updated_ts=time.time())
                self._anchor_pos_sec = 0.0
                self._anchor_mono = time.monotonic()
                self._last_raw_timeline_sig = None
            return

        app_name = _format_app_name(getattr(session, "source_app_user_model_id", ""))
        pb = session.get_playback_info()
        is_playing = bool(pb is not None and pb.playback_status == _PlaybackStatus.PLAYING)

        tl = session.get_timeline_properties()
        raw_pos = 0.0
        duration = 0.0
        last_upd_dt: datetime.datetime | None = None
        if tl is not None:
            try:
                start_sec = tl.start_time.total_seconds() if tl.start_time is not None else 0.0
                end_sec = tl.end_time.total_seconds() if tl.end_time is not None else 0.0
                pos_sec = tl.position.total_seconds() if tl.position is not None else 0.0
                duration = max(0.0, end_sec - start_sec) if end_sec > start_sec else max(0.0, end_sec)
                raw_pos = max(0.0, pos_sec - start_sec) if start_sec > 0 else max(0.0, pos_sec)
                last_upd_dt = getattr(tl, "last_updated_time", None)
            except Exception:
                pass

        props = await session.try_get_media_properties_async()
        title = (getattr(props, "title", "") or "").strip() if props is not None else ""
        artist = (getattr(props, "artist", "") or "").strip() if props is not None else ""
        track_key = f"{app_name}::{title}::{artist}"

        cover_img = await self._get_or_load_cover(props, title, artist, app_name)

        now_mono = time.monotonic()
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        now_wall = time.time()

        computed_pos = raw_pos
        used_winrt_ts = False
        if is_playing and last_upd_dt is not None:
            try:
                if last_upd_dt.tzinfo is None:
                    last_upd_dt = last_upd_dt.replace(tzinfo=datetime.timezone.utc)
                if last_upd_dt.year >= 2020:
                    delta = (now_utc - last_upd_dt).total_seconds()
                    limit = max(duration + 5.0, 3600.0)
                    if 0.0 <= delta <= limit:
                        computed_pos = raw_pos + delta
                        used_winrt_ts = True
            except Exception:
                pass

        if duration > 0.0:
            computed_pos = min(max(0.0, computed_pos), duration)
        else:
            computed_pos = max(0.0, computed_pos)

        raw_sig = (track_key, round(raw_pos, 3), is_playing)

        with self._lock:
            if used_winrt_ts or not is_playing or raw_sig != self._last_raw_timeline_sig:
                self._anchor_pos_sec = computed_pos
                self._anchor_mono = now_mono
                self._last_raw_timeline_sig = raw_sig
            # If a player does not emit valid last_updated_time and raw_pos stays static while playing,
            # preserve the existing monotonic anchor so progress continues smoothly without snapping back.

            current_extrapolated = self._anchor_pos_sec
            if is_playing:
                current_extrapolated += max(0.0, now_mono - self._anchor_mono)
                if duration > 0.0:
                    current_extrapolated = min(current_extrapolated, duration)

            self._state = MediaState(
                has_session=True,
                app_name=app_name,
                title=title or app_name,
                artist=artist,
                is_playing=is_playing,
                position_sec=max(0.0, current_extrapolated),
                duration_sec=duration,
                cover_img=cover_img,
                track_key=track_key,
                last_updated_ts=now_wall,
            )

    async def _get_or_load_cover(
        self,
        props: Any,
        title: str,
        artist: str,
        app_name: str,
    ) -> Image.Image | None:
        cache_key = (title, artist, app_name)
        with self._lock:
            cached = self._cover_cache.get(cache_key)
            if cached is not None:
                self._cover_cache.move_to_end(cache_key)
                return cached

        if props is None or getattr(props, "thumbnail", None) is None:
            return None

        raw_bytes = await self._read_thumbnail_bytes(props.thumbnail)
        if not raw_bytes:
            return None

        try:
            with Image.open(io.BytesIO(raw_bytes)) as opened:
                img = opened.convert("RGB")
                img.load()
        except Exception:
            return None

        with self._lock:
            self._cover_cache[cache_key] = img
            self._cover_cache.move_to_end(cache_key)
            while len(self._cover_cache) > _MAX_COVER_CACHE:
                self._cover_cache.popitem(last=False)
        return img

    async def _read_thumbnail_bytes(self, thumbnail_ref: Any) -> bytes | None:
        stream = None
        try:
            stream = await thumbnail_ref.open_read_async()
            size = int(getattr(stream, "size", 0) or 0)
            if size <= 0 or size > _MAX_THUMBNAIL_BYTES:
                return None

            chunks: list[bytes] = []
            remaining = size
            while remaining > 0:
                buf = _WinrtBuffer(remaining)
                read_buf = await stream.read_async(buf, remaining, _InputStreamOptions.READ_AHEAD)
                data = bytes(read_buf)
                if not data:
                    break
                chunks.append(data)
                remaining -= len(data)
            return b"".join(chunks) if chunks else None
        except Exception:
            return None
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass


class TelemetryMonitor:
    """Samples CPU, RAM, Disk, Network throughput, and non-blocking NVIDIA GPU metrics."""

    def __init__(self, gpu_poll_interval: float = 2.0) -> None:
        self._lock = threading.Lock()
        self._gpu_poll_interval = max(0.5, float(gpu_poll_interval))
        self._cpu_history: deque[float] = deque(maxlen=30)
        self._disk_path = (
            os.environ.get("SystemDrive", "C:") + "\\" if os.name == "nt" else "/"
        )

        # Prime psutil CPU baseline and network counters.
        try:
            psutil.cpu_percent(interval=None)
        except Exception:
            pass
        try:
            self._prev_net = psutil.net_io_counters()
        except Exception:
            self._prev_net = None
        self._prev_net_ts = time.monotonic()
        self._last_up_kbps = 0.0
        self._last_down_kbps = 0.0

        self._gpu_supported = True
        self._gpu_in_flight = False
        self._last_gpu_probe_ts = 0.0
        self._gpu_data: dict[str, Any] = {
            "gpu_available": False,
            "gpu_percent": None,
            "gpu_temp_c": None,
            "gpu_name": "",
        }
        self._latest: dict[str, Any] | None = None
        self._stop_event = threading.Event()

        # Kick off an initial non-blocking GPU check right away.
        self._maybe_start_gpu_probe(force=True)

    def _maybe_start_gpu_probe(self, force: bool = False) -> None:
        if self._stop_event.is_set():
            return
        now = time.monotonic()
        with self._lock:
            if not self._gpu_supported or self._gpu_in_flight:
                return
            if not force and (now - self._last_gpu_probe_ts) < self._gpu_poll_interval:
                return
            self._gpu_in_flight = True
            self._last_gpu_probe_ts = now

        thread = threading.Thread(
            target=self._probe_nvidia_smi,
            name="NvidiaSmiProbe",
            daemon=True,
        )
        thread.start()

    def _probe_nvidia_smi(self) -> None:
        try:
            proc = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=utilization.gpu,temperature.gpu,name",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=3.0,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                first_line = proc.stdout.strip().splitlines()[0]
                parts = [p.strip() for p in first_line.split(",")]
                if len(parts) >= 2:
                    gpu_pct = float(parts[0])
                    gpu_temp = float(parts[1])
                    gpu_name = parts[2] if len(parts) >= 3 else "NVIDIA GPU"
                    with self._lock:
                        self._gpu_data = {
                            "gpu_available": True,
                            "gpu_percent": max(0.0, min(100.0, gpu_pct)),
                            "gpu_temp_c": gpu_temp,
                            "gpu_name": gpu_name,
                        }
                    return
        except FileNotFoundError:
            with self._lock:
                self._gpu_supported = False
                self._gpu_data = {
                    "gpu_available": False,
                    "gpu_percent": None,
                    "gpu_temp_c": None,
                    "gpu_name": "",
                }
            return
        except Exception:
            pass
        finally:
            with self._lock:
                self._gpu_in_flight = False

    def sample(self) -> dict[str, Any]:
        """Sample current PC telemetry without blocking on GPU subprocess calls."""
        self._maybe_start_gpu_probe()

        try:
            cpu_pct = float(psutil.cpu_percent(interval=None))
        except Exception:
            cpu_pct = 0.0
        cpu_pct = max(0.0, min(100.0, cpu_pct))

        try:
            vm = psutil.virtual_memory()
            ram_pct = float(vm.percent)
            ram_used_gb = float(vm.used) / (1024.0 ** 3)
            ram_total_gb = float(vm.total) / (1024.0 ** 3)
        except Exception:
            ram_pct, ram_used_gb, ram_total_gb = 0.0, 0.0, 0.0

        try:
            du = psutil.disk_usage(self._disk_path)
            disk_pct = float(du.percent)
            disk_used_gb = float(du.used) / (1024.0 ** 3)
            disk_total_gb = float(du.total) / (1024.0 ** 3)
        except Exception:
            disk_pct, disk_used_gb, disk_total_gb = 0.0, 0.0, 0.0

        now_mono = time.monotonic()
        try:
            cur_net = psutil.net_io_counters()
        except Exception:
            cur_net = None

        with self._lock:
            self._cpu_history.append(cpu_pct)
            history = list(self._cpu_history)

            if cur_net is not None and self._prev_net is not None:
                dt = now_mono - self._prev_net_ts
                if dt >= 0.1:
                    sent_delta = max(0, cur_net.bytes_sent - self._prev_net.bytes_sent)
                    recv_delta = max(0, cur_net.bytes_recv - self._prev_net.bytes_recv)
                    self._last_up_kbps = (sent_delta / dt) / 1024.0
                    self._last_down_kbps = (recv_delta / dt) / 1024.0
                    self._prev_net = cur_net
                    self._prev_net_ts = now_mono
            elif cur_net is not None:
                self._prev_net = cur_net
                self._prev_net_ts = now_mono

            snapshot = {
                "cpu_percent": cpu_pct,
                "cpu_history": history,
                "ram_percent": ram_pct,
                "ram_used_gb": ram_used_gb,
                "ram_total_gb": ram_total_gb,
                "disk_percent": disk_pct,
                "disk_used_gb": disk_used_gb,
                "disk_total_gb": disk_total_gb,
                "net_up_kbps": self._last_up_kbps,
                "net_down_kbps": self._last_down_kbps,
                "gpu_available": self._gpu_data["gpu_available"],
                "gpu_percent": self._gpu_data["gpu_percent"],
                "gpu_temp_c": self._gpu_data["gpu_temp_c"],
                "gpu_name": self._gpu_data["gpu_name"],
                "timestamp": time.time(),
            }
            self._latest = snapshot
            return dict(snapshot)

    def get_telemetry(self) -> dict[str, Any]:
        """Return the latest sampled telemetry dict, sampling immediately if none yet."""
        with self._lock:
            if self._latest is not None:
                return dict(self._latest)
        return self.sample()

    def get_state(self) -> dict[str, Any]:
        """Alias for get_telemetry()."""
        return self.get_telemetry()

    def stop(self) -> None:
        """Signal any future GPU probes to stop."""
        self._stop_event.set()
