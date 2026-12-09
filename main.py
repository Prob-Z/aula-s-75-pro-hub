"""CLI & GUI entrypoint for AULA S75 Pro Screen, Audio, Widgets, Games & Firmware Hub."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import time
from typing import Any

from aula_hub.branding import APP_WINDOW_TITLE
from aula_hub.direct_gram import DirectGramStreamer
from aula_hub.flash_guard import FlashWearGuard
from aula_hub.hid_transport import AulaS75Device
from aula_hub.media_telemetry import MediaMonitor, TelemetryMonitor
from aula_hub.renderer import ScreenRenderer

_SINGLE_INSTANCE_MUTEX_NAME = "Local\\AulaS75ProHub_SingleInstance_v1"
_SINGLE_INSTANCE_SHOW_EVENT = "Local\\AulaS75ProHub_ShowEvent_v1"
_GUI_WINDOW_TITLE = APP_WINDOW_TITLE
_ERROR_ALREADY_EXISTS = 183
_EVENT_MODIFY_STATE = 0x0002
_SW_RESTORE = 9


def _acquire_single_instance_mutex(minimized: bool = False) -> tuple[bool, int | None]:
    """Ensure only one GUI instance controls USB 0C45:800A on Windows.

    Returns ``(acquired, mutex_handle)``. When another GUI instance is already
    running and ``minimized`` is False, signals its named wakeup event (to
    restore a tray-hidden window natively on Tk's main thread) and falls back
    to FindWindowW/ShowWindow/SetForegroundWindow.
    """
    if sys.platform != "win32":
        return True, None
    try:
        import ctypes.wintypes as wt

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
        k32.CreateMutexW.restype = wt.HANDLE
        k32.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
        k32.OpenEventW.restype = wt.HANDLE
        k32.SetEvent.argtypes = [wt.HANDLE]
        k32.SetEvent.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL

        handle = k32.CreateMutexW(None, False, _SINGLE_INSTANCE_MUTEX_NAME)
        last_err = ctypes.get_last_error()
        if not handle:
            return True, None

        if last_err == _ERROR_ALREADY_EXISTS:
            try:
                k32.CloseHandle(handle)
            except Exception:
                pass
            if not minimized:
                woke_via_event = False
                try:
                    ev = k32.OpenEventW(_EVENT_MODIFY_STATE, False, _SINGLE_INSTANCE_SHOW_EVENT)
                    if ev:
                        try:
                            if k32.SetEvent(ev):
                                woke_via_event = True
                        finally:
                            k32.CloseHandle(ev)
                except Exception:
                    pass
                if not woke_via_event:
                    try:
                        u32 = ctypes.WinDLL("user32", use_last_error=True)
                        u32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
                        u32.FindWindowW.restype = wt.HWND
                        u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
                        u32.ShowWindow.restype = wt.BOOL
                        u32.SetForegroundWindow.argtypes = [wt.HWND]
                        u32.SetForegroundWindow.restype = wt.BOOL

                        hwnd = u32.FindWindowW(None, _GUI_WINDOW_TITLE)
                        if hwnd:
                            u32.ShowWindow(hwnd, _SW_RESTORE)
                            u32.SetForegroundWindow(hwnd)
                    except Exception:
                        pass
            return False, None

        return True, int(handle)
    except Exception:
        return True, None


def _release_single_instance_mutex(handle: int | None) -> None:
    if not handle or sys.platform != "win32":
        return
    try:
        import ctypes.wintypes as wt

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        k32.CloseHandle(wt.HANDLE(handle))
    except Exception:
        pass


def _print_progress(cur: int, total: int) -> None:
    if cur == total or cur % 8 == 0:
        pct = int((cur * 100) / max(1, total))
        print(f"  Upload progress: {cur}/{total} chunks ({pct}%)", flush=True)


def _json_safe(obj: Any) -> Any:
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return bytes(obj).hex()
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


def _wait_snapshot(monitor: Any, timeout_sec: float = 6.0) -> Any:
    """Trigger refresh_now() and wait briefly until snapshot reports ok or error."""
    if hasattr(monitor, "refresh_now"):
        try:
            monitor.refresh_now()
        except Exception:
            pass
    deadline = time.monotonic() + max(0.5, timeout_sec)
    snap = monitor.get_snapshot()
    while time.monotonic() < deadline:
        if getattr(snap, "ok", False) or getattr(snap, "error", ""):
            break
        time.sleep(0.2)
        snap = monitor.get_snapshot()
    return snap


def main(argv: list[str] | None = None) -> int:
    # PyInstaller --windowed builds set sys.stdout / sys.stderr to None; prevent argparse crashes on --help / bad flags.
    if getattr(sys, "frozen", False):
        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        if sys.stderr is None:
            sys.stderr = open(os.devnull, "w", encoding="utf-8")

    parser = argparse.ArgumentParser(
        description="AULA S75 Pro — Screen, Audio Player, Widgets, PC Telemetry, Games & Firmware Hub"
    )
    parser.add_argument("--status", action="store_true", help="Print keyboard/dongle status and exit")
    parser.add_argument("--sync-time", action="store_true", help="Sync keyboard clock via USB or 2.4G")
    parser.add_argument("--push-player", action="store_true", help="Render and upload current media player frame(s) over USB")
    parser.add_argument("--push-pc", action="store_true", help="Render and upload PC telemetry frame(s) over USB")
    parser.add_argument("--push-weather", action="store_true", help="Fetch weather and upload weather widget frame(s) over USB")
    parser.add_argument("--city", type=str, default="", help="City name for --push-weather (auto-detects by IP if empty)")
    parser.add_argument("--push-rates", action="store_true", help="Fetch FX/crypto rates and upload Clock & Rates frame(s) over USB")
    parser.add_argument("--probe-directgram", action="store_true", help="Probe Direct-GRAM firmware capabilities (04 93) and print JSON/summary")
    parser.add_argument("--release-screen", action="store_true", help="Send 04 92 00 to exit Direct-GRAM takeover and restore stock screen")
    parser.add_argument("--poll-knob", action="store_true", help="Poll hardware roller/knob events (04 95) and print JSON")
    parser.add_argument("--enable-autostart", action="store_true", help="Enable Windows autostart (launches minimized at logon)")
    parser.add_argument("--disable-autostart", action="store_true", help="Disable Windows autostart")
    parser.add_argument("--autostart-status", action="store_true", help="Print Windows autostart status as JSON")
    parser.add_argument("--minimized", action="store_true", help="Start GUI minimized (used for Windows autostart)")
    parser.add_argument("--frames", type=int, default=8, help="Frame count for CLI stock upload (1..141)")
    parser.add_argument("--swap-bytes", action="store_true", help="Swap RGB565 byte order (big-endian)")
    parser.add_argument("--gui", action="store_true", help="Force launch GUI")
    args = parser.parse_args(argv)

    autostart_actions = [
        args.enable_autostart,
        args.disable_autostart,
        args.autostart_status,
    ]
    hw_actions = [
        args.status,
        args.sync_time,
        args.push_player,
        args.push_pc,
        args.push_weather,
        args.push_rates,
        args.probe_directgram,
        args.release_screen,
        args.poll_knob,
    ]
    if args.gui or (not any(autostart_actions) and not any(hw_actions)):
        acquired, mutex_handle = _acquire_single_instance_mutex(minimized=bool(args.minimized))
        if not acquired:
            return 0
        try:
            from aula_hub.gui import run_gui

            return run_gui(start_minimized=bool(args.minimized))
        finally:
            _release_single_instance_mutex(mutex_handle)

    if any(autostart_actions):
        from aula_hub.autostart import (
            get_autostart_command,
            is_autostart_enabled,
            set_autostart,
        )

        if args.enable_autostart:
            ok, msg = set_autostart(True)
            print("AutostartEnable:", "OK -" if ok else "FAIL -", msg)
            if not ok and not any(hw_actions) and not args.disable_autostart and not args.autostart_status:
                return 1

        if args.disable_autostart:
            ok, msg = set_autostart(False)
            print("AutostartDisable:", "OK -" if ok else "FAIL -", msg)
            if not ok and not any(hw_actions) and not args.autostart_status:
                return 1

        if args.autostart_status:
            payload = {
                "enabled": bool(is_autostart_enabled()),
                "command": get_autostart_command(),
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))

        if not any(hw_actions):
            return 0

    dev = AulaS75Device()
    guard = FlashWearGuard()
    renderer = ScreenRenderer()
    try:
        st = dev.detect_status()
        has_followup = any(
            [
                args.push_player,
                args.push_pc,
                args.push_weather,
                args.push_rates,
                args.probe_directgram,
                args.release_screen,
                args.poll_knob,
            ]
        )

        if args.status:
            print("Status:", _json_safe(st))
            print("FlashGuard:", guard.get_stats())

        if args.probe_directgram:
            info = dev.get_direct_gram_info() if hasattr(dev, "get_direct_gram_info") else DirectGramStreamer(dev).probe_capabilities()
            payload = {
                "usb_present": bool(st.get("usb_present")),
                "dongle_present": bool(st.get("dongle_present")),
                "link": st.get("link", "none"),
                "battery": st.get("battery"),
                "direct_gram": _json_safe(info),
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            if not st.get("usb_present"):
                print("Summary: Wired USB keyboard (0C45:800A) not detected.")
            elif info.get("patched"):
                mode = "EP3 Bulk (high-FPS)" if info.get("supports_bulk") else "EP0 Feature"
                extras: list[str] = []
                if info.get("supports_rle"):
                    extras.append("RLE")
                if info.get("supports_batch_rects"):
                    extras.append("BatchRects")
                if info.get("supports_knob"):
                    extras.append("KnobMenu")
                extra_s = (" + " + " + ".join(extras)) if extras else ""
                print(
                    f"Summary: Direct-GRAM PATCHED v{info.get('version') or '?'} | "
                    f"Mode: {mode}{extra_s} | "
                    f"RLE: {bool(info.get('supports_rle'))} | "
                    f"BatchRects: {bool(info.get('supports_batch_rects'))} | "
                    f"Screen: {info.get('width', 135)}x{info.get('height', 240)} | "
                    f"Takeover: {bool(info.get('takeover'))}"
                )
            else:
                print("Summary: Stock firmware detected (Direct-GRAM not installed).")

        if args.poll_knob:
            if hasattr(dev, "poll_knob_events"):
                knob_res = dev.poll_knob_events()
            else:
                knob_res = DirectGramStreamer(dev).poll_knob()
            print(json.dumps(_json_safe(knob_res), indent=2, ensure_ascii=False))
            if (
                isinstance(knob_res, dict)
                and not knob_res.get("ok")
                and not any([args.push_player, args.push_pc, args.push_weather, args.push_rates])
            ):
                return 1

        if args.release_screen:
            streamer = DirectGramStreamer(dev)
            ok = streamer.release()
            print("ReleaseScreen:", "OK - Stock screen restored (04 92 00)" if ok else "FAIL - Could not send 04 92 00 over USB")
            if not ok and not any([args.push_player, args.push_pc, args.push_weather, args.push_rates]):
                return 1

        if args.sync_time:
            ok, msg = dev.sync_time()
            print("TimeSync:", "OK -" if ok else "FAIL -", msg)
            if not ok and not has_followup:
                return 1

        if args.push_player:
            mon = MediaMonitor(poll_interval=0.25, auto_start=True)
            time.sleep(0.6)
            media = mon.get_state()
            mon.stop()
            n = max(1, min(141, args.frames))
            frames = renderer.render_player_stock_loop(media, st, num_frames=n, delay_ms=80)
            ok, msg = dev.upload_screen_stock(
                frames,
                guard,
                manual=True,
                swap_bytes=args.swap_bytes,
                progress_cb=_print_progress,
                reason="cli_player",
            )
            print("PushPlayer:", "OK -" if ok else "FAIL -", msg)
            if not ok:
                return 1

        if args.push_pc:
            tel_mon = TelemetryMonitor()
            tel_mon.sample()
            time.sleep(0.35)
            tel = tel_mon.sample()
            tel_mon.stop()
            n = max(1, min(141, args.frames))
            frames = renderer.render_telemetry_stock_loop(tel, st, num_frames=n, delay_ms=120)
            ok, msg = dev.upload_screen_stock(
                frames,
                guard,
                manual=True,
                swap_bytes=args.swap_bytes,
                progress_cb=_print_progress,
                reason="cli_pc",
            )
            print("PushPC:", "OK -" if ok else "FAIL -", msg)
            if not ok:
                return 1

        weather_snap = None
        if args.push_weather:
            from aula_hub.widgets_data import WeatherMonitor

            wmon = WeatherMonitor(city=args.city, poll_interval=600.0)
            try:
                weather_snap = _wait_snapshot(wmon, timeout_sec=6.0)
            finally:
                if hasattr(wmon, "stop"):
                    wmon.stop()
            n = max(1, min(141, args.frames))
            frames = renderer.render_weather_loop_frames(weather_snap, frames=n)
            ok, msg = dev.upload_screen_stock(
                frames,
                guard,
                manual=True,
                swap_bytes=args.swap_bytes,
                progress_cb=_print_progress,
                reason="cli_weather",
            )
            print("PushWeather:", "OK -" if ok else "FAIL -", msg)
            if not ok:
                return 1

        if args.push_rates:
            from aula_hub.widgets_data import RatesMonitor

            rmon = RatesMonitor(poll_interval=300.0)
            try:
                rates_snap = _wait_snapshot(rmon, timeout_sec=6.0)
            finally:
                if hasattr(rmon, "stop"):
                    rmon.stop()
            n = max(1, min(141, args.frames))
            frames = renderer.render_clock_rates_loop_frames(
                rates_snap,
                battery=st.get("battery"),
                weather=weather_snap,
                frames=n,
            )
            ok, msg = dev.upload_screen_stock(
                frames,
                guard,
                manual=True,
                swap_bytes=args.swap_bytes,
                progress_cb=_print_progress,
                reason="cli_rates",
            )
            print("PushRates:", "OK -" if ok else "FAIL -", msg)
            if not ok:
                return 1

        return 0
    finally:
        dev.close()


if __name__ == "__main__":
    sys.exit(main())
