"""Win32 HID transport and protocol codecs for AULA S75 Pro (wired USB & 2.4G dongle)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import datetime
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

import hid

from .flash_guard import FlashWearGuard

USB_VID = 0x0C45
USB_PID = 0x800A
DONGLE_IDS: list[tuple[int, int]] = [(0x05AC, 0x024F), (0x0C45, 0xFEFE)]

SCREEN_WIDTH = 135
SCREEN_HEIGHT = 240
HEAD_LEN = 256
MAX_FRAMES = 141
CHUNK_SIZE = 4096

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_RW = FILE_SHARE_READ | FILE_SHARE_WRITE
OPEN_EXISTING = 3
FILE_FLAG_OVERLAPPED = 0x40000000

IOCTL_HID_GET_FEATURE = 0x000B0192
WAIT_OBJECT_0 = 0
ERROR_IO_PENDING = 997
_DISCONNECT_ERRORS = {2, 6, 21, 22, 31, 121, 433, 1167}
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_KNOB_EVENT_MAP: dict[int, str] = {
    0x08: "cw",
    0x09: "ccw",
    0x0C: "press",
    0x0D: "release",
}


def _precise_sleep(seconds: float) -> None:
    """High-precision wait that avoids Windows's 15.6 ms time.sleep() stall for short delays."""
    if seconds <= 0.0:
        return
    if seconds <= 0.004:
        deadline = time.perf_counter() + seconds
        while time.perf_counter() < deadline:
            pass
    else:
        time.sleep(seconds)


class HIDP_CAPS(ctypes.Structure):
    """Win32 HIDP_CAPS layout matching hidpi.h."""

    _fields_ = [
        ("Usage", wt.USHORT),
        ("UsagePage", wt.USHORT),
        ("InputReportByteLength", wt.USHORT),
        ("OutputReportByteLength", wt.USHORT),
        ("FeatureReportByteLength", wt.USHORT),
        ("Reserved", wt.USHORT * 17),
        ("NumberLinkCollectionNodes", wt.USHORT),
        ("NumberInputButtonCaps", wt.USHORT),
        ("NumberInputValueCaps", wt.USHORT),
        ("NumberInputDataIndices", wt.USHORT),
        ("NumberOutputButtonCaps", wt.USHORT),
        ("NumberOutputValueCaps", wt.USHORT),
        ("NumberOutputDataIndices", wt.USHORT),
        ("NumberFeatureButtonCaps", wt.USHORT),
        ("NumberFeatureValueCaps", wt.USHORT),
        ("NumberFeatureDataIndices", wt.USHORT),
    ]


class OVERLAPPED(ctypes.Structure):
    """Win32 OVERLAPPED layout safe for both 32-bit and 64-bit Windows."""

    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", wt.DWORD),
        ("OffsetHigh", wt.DWORD),
        ("hEvent", wt.HANDLE),
    ]


class _Win32HidApi:
    """Lazy wrapper around kernel32 and hid.dll Win32 functions."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32 HID transport is only supported on Windows")

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        hid_dll = ctypes.WinDLL("hid", use_last_error=True)

        k32.CreateFileW.restype = wt.HANDLE
        k32.CreateFileW.argtypes = [
            wt.LPCWSTR,
            wt.DWORD,
            wt.DWORD,
            ctypes.c_void_p,
            wt.DWORD,
            wt.DWORD,
            wt.HANDLE,
        ]
        k32.CloseHandle.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]

        k32.CreateEventW.restype = wt.HANDLE
        k32.CreateEventW.argtypes = [
            ctypes.c_void_p,
            wt.BOOL,
            wt.BOOL,
            wt.LPCWSTR,
        ]
        k32.WaitForSingleObject.restype = wt.DWORD
        k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]

        k32.GetOverlappedResult.restype = wt.BOOL
        k32.GetOverlappedResult.argtypes = [
            wt.HANDLE,
            ctypes.POINTER(OVERLAPPED),
            ctypes.POINTER(wt.DWORD),
            wt.BOOL,
        ]
        k32.CancelIo.restype = wt.BOOL
        k32.CancelIo.argtypes = [wt.HANDLE]

        k32.WriteFile.restype = wt.BOOL
        k32.WriteFile.argtypes = [
            wt.HANDLE,
            ctypes.c_void_p,
            wt.DWORD,
            ctypes.POINTER(wt.DWORD),
            ctypes.POINTER(OVERLAPPED),
        ]
        k32.ReadFile.restype = wt.BOOL
        k32.ReadFile.argtypes = [
            wt.HANDLE,
            ctypes.c_void_p,
            wt.DWORD,
            ctypes.POINTER(wt.DWORD),
            ctypes.POINTER(OVERLAPPED),
        ]
        k32.DeviceIoControl.restype = wt.BOOL
        k32.DeviceIoControl.argtypes = [
            wt.HANDLE,
            wt.DWORD,
            ctypes.c_void_p,
            wt.DWORD,
            ctypes.c_void_p,
            wt.DWORD,
            ctypes.POINTER(wt.DWORD),
            ctypes.POINTER(OVERLAPPED),
        ]

        hid_dll.HidD_GetPreparsedData.restype = wt.BOOL
        hid_dll.HidD_GetPreparsedData.argtypes = [
            wt.HANDLE,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        hid_dll.HidD_FreePreparsedData.restype = wt.BOOL
        hid_dll.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
        hid_dll.HidP_GetCaps.restype = ctypes.c_long
        hid_dll.HidP_GetCaps.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(HIDP_CAPS),
        ]
        hid_dll.HidD_SetFeature.restype = wt.BOOL
        hid_dll.HidD_SetFeature.argtypes = [
            wt.HANDLE,
            ctypes.c_void_p,
            wt.ULONG,
        ]

        self.k32 = k32
        self.hid_dll = hid_dll


_WIN32_API: _Win32HidApi | None = None
_WIN32_INIT_LOCK = threading.Lock()


def _get_win32() -> _Win32HidApi:
    global _WIN32_API
    if _WIN32_API is None:
        with _WIN32_INIT_LOCK:
            if _WIN32_API is None:
                _WIN32_API = _Win32HidApi()
    return _WIN32_API


@dataclass(frozen=True)
class _EndpointCaps:
    path: str
    vendor_id: int
    product_id: int
    interface_number: int
    usage_page: int
    input_len: int
    output_len: int
    feature_len: int
    product_name: str


def encode_rgb565(rgb_bytes: bytes, swap_bytes: bool = False) -> bytes:
    """Encode 135x240 RGB888 bytes into 64800-byte RGB565 frame data.

    Default ``swap_bytes=False`` emits little-endian ``[v & 0xFF, v >> 8]``
    matching stock flash storage; ``swap_bytes=True`` emits big-endian bytes.
    """
    expected = SCREEN_WIDTH * SCREEN_HEIGHT * 3
    if len(rgb_bytes) != expected:
        raise ValueError(
            f"Expected {expected} RGB888 bytes ({SCREEN_WIDTH}x{SCREEN_HEIGHT}x3), got {len(rgb_bytes)}"
        )

    mv = memoryview(rgb_bytes)
    n_px = SCREEN_WIDTH * SCREEN_HEIGHT
    lo = bytearray(n_px)
    hi = bytearray(n_px)
    for idx, (r, g, b) in enumerate(zip(mv[0::3], mv[1::3], mv[2::3])):
        v = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        lo[idx] = v & 0xFF
        hi[idx] = v >> 8

    out = bytearray(n_px * 2)
    if swap_bytes:
        out[0::2] = hi
        out[1::2] = lo
    else:
        out[0::2] = lo
        out[1::2] = hi
    return bytes(out)


def build_screen_blob(
    frames_rgb: list[tuple[bytes, int]],
    swap_bytes: bool = False,
) -> tuple[bytes, int]:
    """Build 0xFF-padded stock flash blob (256-byte header + RGB565 frames).

    Accepts either raw RGB888 frames (``135*240*3 = 97200`` bytes) or
    pre-encoded little-endian RGB565 frames (``135*240*2 = 64800`` bytes).
    Returns ``(blob_bytes, chunks_count)`` padded to a multiple of ``4096``.
    """
    n = len(frames_rgb)
    if not (1 <= n <= MAX_FRAMES):
        raise ValueError(f"Frame count must be between 1 and {MAX_FRAMES}, got {n}")

    rgb565_len = SCREEN_WIDTH * SCREEN_HEIGHT * 2
    hdr = bytearray(b"\xff" * HEAD_LEN)
    hdr[0] = n

    body = bytearray()
    for idx, (frame_bytes, delay_ms) in enumerate(frames_rgb):
        hdr[1 + idx] = max(1, min(255, round(max(30, delay_ms) / 2)))
        if len(frame_bytes) == rgb565_len:
            if swap_bytes:
                swapped = bytearray(rgb565_len)
                swapped[0::2] = frame_bytes[1::2]
                swapped[1::2] = frame_bytes[0::2]
                body.extend(swapped)
            else:
                body.extend(frame_bytes)
        else:
            body.extend(encode_rgb565(frame_bytes, swap_bytes=swap_bytes))

    blob = hdr + body
    rem = len(blob) % CHUNK_SIZE
    if rem:
        blob.extend(b"\xff" * (CHUNK_SIZE - rem))

    return bytes(blob), len(blob) // CHUNK_SIZE


def build_time_payload(
    dt: datetime.datetime | None = None,
    slot: int = 1,
) -> bytes:
    """Build the 64-byte clock payload terminated with ``0xAA 0x55``."""
    if dt is None:
        dt = datetime.datetime.now()

    buf = bytearray(64)
    buf[0] = 0x00
    buf[1] = slot & 0xFF
    buf[2] = 0x5A
    buf[3] = dt.year % 100
    buf[4] = dt.month
    buf[5] = dt.day
    buf[6] = dt.hour
    buf[7] = dt.minute
    buf[8] = dt.second
    buf[9] = 0x00
    buf[10] = dt.isoweekday() % 7
    buf[62] = 0xAA
    buf[63] = 0x55
    return bytes(buf)


def build_wired_time_packets(
    dt: datetime.datetime | None = None,
    slot: int = 1,
) -> list[bytes]:
    """Build the 4-packet wired USB time-sync sequence."""
    p_start = bytearray(64)
    p_start[0] = 0x04
    p_start[1] = 0x18

    p_prep = bytearray(64)
    p_prep[0] = 0x04
    p_prep[1] = 0x28
    p_prep[8] = 0x01

    p_time = build_time_payload(dt=dt, slot=slot)

    p_commit = bytearray(64)
    p_commit[0] = 0x04
    p_commit[1] = 0x02

    return [bytes(p_start), bytes(p_prep), p_time, bytes(p_commit)]


def dongle_frame(cmd: int, length: int, seq: int, data: bytes = b"") -> bytes:
    """Construct a 32-byte 2.4G dongle frame with additive 8-bit checksum."""
    buf = bytearray(32)
    buf[0] = cmd & 0xFF
    buf[1] = length & 0xFF
    buf[2] = seq & 0xFF
    chunk = bytes(data[:28])
    buf[3 : 3 + len(chunk)] = chunk
    buf[31] = sum(buf[:31]) & 0xFF
    return bytes(buf)


def dongle_short(cmd: int, payload64: bytes) -> bytes:
    """Wrap the first 14 bytes of a 64-byte payload + ``0xAA 0x55`` into a 32-byte dongle frame."""
    head14 = bytes(payload64[:14]).ljust(14, b"\x00")
    return dongle_frame(cmd, 0x10, 0, head14 + b"\xAA\x55")


def _normalize_hid_path(raw_path: Any) -> str:
    if isinstance(raw_path, (bytes, bytearray)):
        return raw_path.decode("utf-8", errors="ignore")
    return str(raw_path)


def _is_valid_handle(handle: Any) -> bool:
    return bool(handle) and handle != INVALID_HANDLE_VALUE


def _parse_version_major(version: str, default: int = 1) -> int:
    """Extract leading major version integer from a version string like '2.0' or 'v1.03'."""
    s = version.strip().lstrip("vV")
    digits = []
    for ch in s:
        if ch.isdigit():
            digits.append(ch)
        else:
            break
    if digits:
        return max(1, int("".join(digits)))
    return default


def _parse_direct_gram_info(raw: bytes, ok: bool = True) -> dict[str, Any]:
    """Parse 04 93 Direct-GRAM probe response (supports 65-byte report-ID & 64-byte formats)."""
    raw_bytes = bytes(raw or b"")
    info: dict[str, Any] = {
        "patched": False,
        "version": "",
        "width": SCREEN_WIDTH,
        "height": SCREEN_HEIGHT,
        "takeover": False,
        "supports_bulk": False,
        "supports_knob": False,
        "supports_batch_rects": False,
        "supports_rle": False,
        "raw": raw_bytes,
    }
    if not raw_bytes:
        return info

    # Detect 65-byte (leading 0x00 HID report ID) vs 64-byte payload layout.
    if len(raw_bytes) >= 9 and raw_bytes[5:9] == b"S75P":
        payload = raw_bytes[1:]
    elif len(raw_bytes) >= 8 and raw_bytes[4:8] == b"S75P":
        payload = raw_bytes
    elif len(raw_bytes) >= 12 and raw_bytes[9:12] == b"PAT":
        payload = raw_bytes[1:]
    elif len(raw_bytes) >= 11 and raw_bytes[8:11] == b"PAT":
        payload = raw_bytes
    elif len(raw_bytes) == 65 and raw_bytes[0] == 0x00:
        payload = raw_bytes[1:]
    else:
        payload = raw_bytes

    # Format 1: 'S75P' Direct-GRAM firmware (supports EP3 Bulk 04 94 + EP0 04 90/91 + v2.1 Knob/Batch + v2.2 RLE)
    if len(payload) >= 8 and payload[4:8] == b"S75P":
        info["patched"] = True
        supports_bulk = True
        supports_knob = False
        supports_batch_rects = False
        supports_rle = False
        if (
            len(payload) >= 14
            and payload[10] == SCREEN_WIDTH
            and payload[11] == SCREEN_HEIGHT
            and payload[13] != 0
        ):
            caps = int(payload[13])
            supports_bulk = bool(caps & 0x02)
            supports_knob = bool(caps & 0x04)
            supports_batch_rects = bool(caps & 0x08)
            supports_rle = bool(caps & 0x10)
        info["supports_bulk"] = supports_bulk
        info["supports_knob"] = supports_knob
        info["supports_batch_rects"] = supports_batch_rects
        info["supports_rle"] = supports_rle

        # Dimensions & takeover (check explicit u16le and u8 positions)
        width = SCREEN_WIDTH
        height = SCREEN_HEIGHT
        takeover = bool(payload[2]) if len(payload) > 2 and payload[2] in (0, 1) else False
        version = "2.0"

        if len(payload) >= 10 and payload[8] == SCREEN_WIDTH and payload[9] == SCREEN_HEIGHT:
            width = int(payload[8])
            height = int(payload[9])
            if len(payload) > 10:
                takeover = bool(payload[10])
            if len(payload) > 11 and payload[11] > 0:
                version = f"{payload[11]}.0"
        else:
            # Version at payload[8:12] (ASCII or major/minor binary bytes)
            ver_slice = payload[8:12]
            if (
                ver_slice
                and (chr(ver_slice[0]) in "vV0123456789")
                and all((0x20 <= b <= 0x7E) or b == 0 for b in ver_slice)
                and any(0x30 <= b <= 0x39 for b in ver_slice)
            ):
                decoded = ver_slice.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
                if decoded:
                    version = decoded
            elif len(payload) >= 10 and payload[8] > 0 and payload[8] < 100:
                version = f"{payload[8]}.{payload[9]}" if payload[9] < 100 else f"{payload[8]}.0"
            elif len(payload) >= 9 and payload[8] > 0 and payload[8] < 100:
                version = f"{payload[8]}.0"

            if len(payload) >= 16:
                w16 = int.from_bytes(payload[12:14], "little")
                h16 = int.from_bytes(payload[14:16], "little")
                if 32 <= w16 <= 480 and 32 <= h16 <= 480:
                    width, height = w16, h16
                    if len(payload) > 16:
                        takeover = bool(payload[16])
                else:
                    w16_alt = int.from_bytes(payload[10:12], "little")
                    h16_alt = int.from_bytes(payload[12:14], "little")
                    if 32 <= w16_alt <= 480 and 32 <= h16_alt <= 480:
                        width, height = w16_alt, h16_alt
                        if len(payload) > 14:
                            takeover = bool(payload[14])
                    elif payload[10] == SCREEN_WIDTH and payload[11] == SCREEN_HEIGHT:
                        width, height = SCREEN_WIDTH, SCREEN_HEIGHT
                        takeover = bool(payload[12])
                    elif payload[12] == SCREEN_WIDTH and payload[13] == SCREEN_HEIGHT:
                        width, height = SCREEN_WIDTH, SCREEN_HEIGHT
                        takeover = bool(payload[14])
            elif len(payload) >= 14:
                w16_alt = int.from_bytes(payload[10:12], "little")
                h16_alt = int.from_bytes(payload[12:14], "little")
                if 32 <= w16_alt <= 480 and 32 <= h16_alt <= 480:
                    width, height = w16_alt, h16_alt
                elif payload[10] == SCREEN_WIDTH and payload[11] == SCREEN_HEIGHT:
                    width, height = SCREEN_WIDTH, SCREEN_HEIGHT
                    takeover = bool(payload[12])
                elif payload[12] == SCREEN_WIDTH and payload[13] == SCREEN_HEIGHT:
                    width, height = SCREEN_WIDTH, SCREEN_HEIGHT
            elif len(payload) >= 12 and payload[10] == SCREEN_WIDTH and payload[11] == SCREEN_HEIGHT:
                width, height = SCREEN_WIDTH, SCREEN_HEIGHT

        info["version"] = version
        info["width"] = width
        info["height"] = height
        info["takeover"] = takeover
        return info

    # Format 2: Legacy 'PAT' + version byte at payload[8:12]
    if ok and len(payload) >= 12 and payload[3] == 0x01 and payload[8:11] == b"PAT":
        ver_num = int(payload[11])
        w16 = int.from_bytes(payload[12:14], "little") if len(payload) >= 14 else 0
        h16 = int.from_bytes(payload[14:16], "little") if len(payload) >= 16 else 0
        info["patched"] = True
        info["version"] = f"{ver_num}.0" if ver_num > 0 else "1.0"
        info["width"] = w16 if 32 <= w16 <= 480 else SCREEN_WIDTH
        info["height"] = h16 if 32 <= h16 <= 480 else SCREEN_HEIGHT
        info["takeover"] = bool(payload[16]) if len(payload) > 16 else False
        info["supports_bulk"] = ver_num >= 2
        return info

    # Format 3: Generic valid 0x01 ACK on 04 93
    if (
        ok
        and len(payload) >= 4
        and payload[0] == 0x04
        and payload[1] == 0x93
        and payload[3] == 0x01
    ):
        info["patched"] = True
        info["version"] = "1.0"
        info["takeover"] = bool(payload[2])
        info["supports_bulk"] = False
        return info

    return info


class AulaS75Device:
    """Thread-safe Win32 HID transport for AULA S75 Pro (wired USB and 2.4G dongle)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._ctrl_handle: Any = None
        self._ctrl_path: str | None = None
        self._bulk_handle: Any = None
        self._bulk_path: str | None = None
        self._dongle_handle: Any = None
        self._dongle_path: str | None = None

    def __enter__(self) -> "AulaS75Device":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    @staticmethod
    def _close_handle(handle: Any) -> None:
        if _is_valid_handle(handle):
            try:
                _get_win32().k32.CloseHandle(handle)
            except Exception:
                pass

    def close(self) -> None:
        """Close all cached Win32 HID handles."""
        with self._lock:
            self._close_handle(self._ctrl_handle)
            self._ctrl_handle = None
            self._ctrl_path = None

            self._close_handle(self._bulk_handle)
            self._bulk_handle = None
            self._bulk_path = None

            self._close_handle(self._dongle_handle)
            self._dongle_handle = None
            self._dongle_path = None

    def _query_caps(self, dev: dict[str, Any]) -> _EndpointCaps | None:
        api = _get_win32()
        path = _normalize_hid_path(dev.get("path", ""))
        if not path:
            return None

        h = api.k32.CreateFileW(path, 0, FILE_SHARE_RW, None, OPEN_EXISTING, 0, None)
        if not _is_valid_handle(h):
            return None

        try:
            pp_data = ctypes.c_void_p()
            if not api.hid_dll.HidD_GetPreparsedData(h, ctypes.byref(pp_data)):
                return None
            try:
                caps = HIDP_CAPS()
                status = api.hid_dll.HidP_GetCaps(pp_data, ctypes.byref(caps))
                if status < 0:
                    return None
                return _EndpointCaps(
                    path=path,
                    vendor_id=int(dev.get("vendor_id", 0)),
                    product_id=int(dev.get("product_id", 0)),
                    interface_number=int(dev.get("interface_number", -1)),
                    usage_page=int(caps.UsagePage),
                    input_len=int(caps.InputReportByteLength),
                    output_len=int(caps.OutputReportByteLength),
                    feature_len=int(caps.FeatureReportByteLength),
                    product_name=str(dev.get("product_string") or ""),
                )
            finally:
                api.hid_dll.HidD_FreePreparsedData(pp_data)
        finally:
            api.k32.CloseHandle(h)

    def _discover_endpoints(
        self,
    ) -> tuple[_EndpointCaps | None, _EndpointCaps | None, _EndpointCaps | None]:
        ctrl_ep: _EndpointCaps | None = None
        bulk_ep: _EndpointCaps | None = None
        dongle_ep: _EndpointCaps | None = None

        target_ids = {(USB_VID, USB_PID), *DONGLE_IDS}
        for dev in hid.enumerate():
            vid = int(dev.get("vendor_id", 0))
            pid = int(dev.get("product_id", 0))
            if (vid, pid) not in target_ids:
                continue

            usage_page = int(dev.get("usage_page", 0))
            if (vid, pid) in DONGLE_IDS and usage_page < 0xFF00:
                continue
            if (vid, pid) == (USB_VID, USB_PID) and usage_page in (1, 12):
                continue

            caps = self._query_caps(dev)
            if caps is None:
                continue

            if (vid, pid) == (USB_VID, USB_PID):
                if (
                    ctrl_ep is None
                    and caps.usage_page >= 0xFF00
                    and caps.feature_len == 65
                ):
                    ctrl_ep = caps
                elif bulk_ep is None and caps.output_len == 4097:
                    bulk_ep = caps
            elif (vid, pid) in DONGLE_IDS:
                if (
                    dongle_ep is None
                    and caps.usage_page >= 0xFF00
                    and caps.output_len == 33
                    and caps.input_len == 33
                ):
                    dongle_ep = caps

        return ctrl_ep, bulk_ep, dongle_ep

    def _ensure_ctrl_handle(self) -> Any:
        if _is_valid_handle(self._ctrl_handle):
            return self._ctrl_handle

        api = _get_win32()
        ctrl_ep, _, _ = self._discover_endpoints()
        if ctrl_ep is None:
            self._drop_ctrl_handle()
            return None

        h = api.k32.CreateFileW(
            ctrl_ep.path,
            GENERIC_WRITE,
            FILE_SHARE_RW,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if not _is_valid_handle(h):
            return None

        self._ctrl_handle = h
        self._ctrl_path = ctrl_ep.path
        return h

    def _ensure_bulk_handle(self) -> Any:
        if _is_valid_handle(self._bulk_handle):
            return self._bulk_handle

        api = _get_win32()
        _, bulk_ep, _ = self._discover_endpoints()
        if bulk_ep is None:
            self._drop_bulk_handle()
            return None

        h = api.k32.CreateFileW(
            bulk_ep.path,
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_RW,
            None,
            OPEN_EXISTING,
            FILE_FLAG_OVERLAPPED,
            None,
        )
        if not _is_valid_handle(h):
            return None

        self._bulk_handle = h
        self._bulk_path = bulk_ep.path
        return h

    def _ensure_dongle_handle(self) -> Any:
        if _is_valid_handle(self._dongle_handle):
            return self._dongle_handle

        api = _get_win32()
        _, _, dongle_ep = self._discover_endpoints()
        if dongle_ep is None:
            self._drop_dongle_handle()
            return None

        h = api.k32.CreateFileW(
            dongle_ep.path,
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_RW,
            None,
            OPEN_EXISTING,
            FILE_FLAG_OVERLAPPED,
            None,
        )
        if not _is_valid_handle(h):
            return None

        self._dongle_handle = h
        self._dongle_path = dongle_ep.path
        return h

    def _drop_ctrl_handle(self) -> None:
        self._close_handle(self._ctrl_handle)
        self._ctrl_handle = None
        self._ctrl_path = None

    def _drop_bulk_handle(self) -> None:
        self._close_handle(self._bulk_handle)
        self._bulk_handle = None
        self._bulk_path = None

    def _drop_dongle_handle(self) -> None:
        self._close_handle(self._dongle_handle)
        self._dongle_handle = None
        self._dongle_path = None

    @staticmethod
    def _overlapped_write(handle: Any, data: bytes, timeout_ms: int = 1000) -> bool:
        api = _get_win32()
        event = api.k32.CreateEventW(None, True, False, None)
        if not _is_valid_handle(event):
            return False

        pending = False
        ov = OVERLAPPED()
        ov.hEvent = event
        buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        written = wt.DWORD(0)

        try:
            ok = api.k32.WriteFile(
                handle,
                buf,
                len(data),
                ctypes.byref(written),
                ctypes.byref(ov),
            )
            if ok:
                return written.value == len(data)

            err = ctypes.get_last_error()
            if err != ERROR_IO_PENDING:
                return False

            pending = True
            wait_res = api.k32.WaitForSingleObject(event, timeout_ms)
            if wait_res != WAIT_OBJECT_0:
                return False

            res = api.k32.GetOverlappedResult(
                handle,
                ctypes.byref(ov),
                ctypes.byref(written),
                False,
            )
            pending = False
            return bool(res) and written.value == len(data)
        finally:
            if pending:
                api.k32.CancelIo(handle)
                dummy = wt.DWORD(0)
                api.k32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(dummy), True)
            api.k32.CloseHandle(event)

    @staticmethod
    def _overlapped_read(handle: Any, size: int, timeout_ms: int = 350) -> bytes | None:
        api = _get_win32()
        event = api.k32.CreateEventW(None, True, False, None)
        if not _is_valid_handle(event):
            return None

        pending = False
        ov = OVERLAPPED()
        ov.hEvent = event
        buf = (ctypes.c_ubyte * size)()
        nread = wt.DWORD(0)

        try:
            ok = api.k32.ReadFile(
                handle,
                buf,
                size,
                ctypes.byref(nread),
                ctypes.byref(ov),
            )
            if ok:
                return bytes(buf[: nread.value])

            err = ctypes.get_last_error()
            if err != ERROR_IO_PENDING:
                return None

            pending = True
            wait_res = api.k32.WaitForSingleObject(event, timeout_ms)
            if wait_res != WAIT_OBJECT_0:
                return None

            res = api.k32.GetOverlappedResult(
                handle,
                ctypes.byref(ov),
                ctypes.byref(nread),
                False,
            )
            pending = False
            if not res:
                return None
            return bytes(buf[: nread.value])
        finally:
            if pending:
                api.k32.CancelIo(handle)
                dummy = wt.DWORD(0)
                api.k32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(dummy), True)
            api.k32.CloseHandle(event)

    def xfer_feature(
        self,
        payload64: bytes,
        delay: float = 0.035,
        retries: int = 10,
    ) -> tuple[bool, bytes]:
        """Send a 64-byte HID feature report on wired IF=3 and read back 65-byte response."""
        with self._lock:
            api = _get_win32()
            p64 = bytes(payload64[:64]).ljust(64, b"\x00")
            in_buf = (ctypes.c_ubyte * 65)(0, *p64)
            last_raw = b""

            for attempt in range(max(1, retries)):
                handle = self._ensure_ctrl_handle()
                if not _is_valid_handle(handle):
                    return False, last_raw

                if not api.hid_dll.HidD_SetFeature(handle, in_buf, 65):
                    err = ctypes.get_last_error()
                    if err in _DISCONNECT_ERRORS or attempt >= 1:
                        self._drop_ctrl_handle()
                    if delay > 0:
                        _precise_sleep(delay)
                    continue

                if delay > 0:
                    _precise_sleep(delay)

                out_buf = (ctypes.c_ubyte * 65)()
                out_buf[0] = 0
                returned = wt.DWORD(0)
                ok_ioctl = api.k32.DeviceIoControl(
                    handle,
                    IOCTL_HID_GET_FEATURE,
                    in_buf,
                    65,
                    out_buf,
                    65,
                    ctypes.byref(returned),
                    None,
                )
                last_raw = bytes(out_buf)
                if not ok_ioctl:
                    err = ctypes.get_last_error()
                    if err in _DISCONNECT_ERRORS or attempt >= 1:
                        self._drop_ctrl_handle()
                    continue

                if p64[0] == 0x04 and p64[1] == 0x93:
                    # Patched 04 93 identity ping carrying 'S75P' / 'PAT' signature or 04 93 00 01 ACK.
                    if (
                        (len(last_raw) >= 9 and last_raw[5:9] == b"S75P")
                        or (len(last_raw) >= 8 and last_raw[4:8] == b"S75P")
                        or (len(last_raw) >= 12 and last_raw[9:12] == b"PAT")
                        or (len(last_raw) >= 11 and last_raw[8:11] == b"PAT")
                        or (len(last_raw) >= 5 and last_raw[1:5] == b"\x04\x93\x00\x01")
                    ):
                        return True, last_raw
                    if len(last_raw) >= 5 and last_raw[1:3] == b"\x04\x93" and last_raw[4] == 0xFF:
                        return False, last_raw
                elif p64[0] == 0x04 and p64[1] == 0x94:
                    # Patched 04 94 EP3 Bulk Direct-GRAM start:
                    # Response layout (buf[0..7] == last_raw[1..8]): 04 94 00 01 rpc chunks_lo chunks_hi 00.
                    if (
                        len(last_raw) >= 9
                        and last_raw[1:5] == b"\x04\x94\x00\x01"
                        and last_raw[5] > 0
                        and last_raw[6] == p64[6]
                        and last_raw[7] == p64[7]
                        and last_raw[8] == 0
                    ):
                        return True, last_raw
                    if len(last_raw) >= 5 and last_raw[1:3] == b"\x04\x94" and last_raw[4] == 0xFF:
                        return False, last_raw
                elif p64[0] == 0x04 and p64[1] == 0x90:
                    # Patched 04 90 FillRect: response buf[0..7] == 04 90 00 01 00 00 00 00.
                    if (
                        len(last_raw) >= 9
                        and last_raw[1:5] == b"\x04\x90\x00\x01"
                        and last_raw[5:9] == b"\x00\x00\x00\x00"
                    ):
                        return True, last_raw
                    if (
                        len(last_raw) >= 9
                        and last_raw[1:5] == b"\x04\x90\x00\xFF"
                        and last_raw[5:9] == b"\x00\x00\x00\x00"
                    ):
                        return False, last_raw
                elif p64[0] == 0x04 and p64[1] == 0x91:
                    # Patched 04 91 PixelRun28: response buf[0..4] == 04 91 00 01 00.
                    if len(last_raw) >= 6 and last_raw[1:5] == b"\x04\x91\x00\x01" and last_raw[5] == 0:
                        return True, last_raw
                    if len(last_raw) >= 6 and last_raw[1:5] == b"\x04\x91\x00\xFF" and last_raw[5] == 0:
                        return False, last_raw
                elif p64[0] == 0x04 and p64[1] == 0x92:
                    # Patched 04 92 Takeover control: response echoes mode in buf[2] and 0x01 in buf[3].
                    if len(last_raw) >= 5 and last_raw[1:3] == b"\x04\x92" and last_raw[3] == p64[2]:
                        if last_raw[4] == 0x01:
                            return True, last_raw
                        if last_raw[4] == 0xFF:
                            return False, last_raw
                elif p64[0] == 0x04 and p64[1] == 0x95:
                    # Patched 04 95 Knob event poll & menu-mode control:
                    # Response layout (buf[0..6] == last_raw[1..7]): 04 95 00 01 menu_mode takeover count (<= 32).
                    if (
                        len(last_raw) >= 8
                        and last_raw[1:5] == b"\x04\x95\x00\x01"
                        and last_raw[7] <= 32
                    ):
                        return True, last_raw
                    if len(last_raw) >= 5 and last_raw[1:3] == b"\x04\x95" and last_raw[4] == 0xFF:
                        return False, last_raw
                elif p64[0] == 0x04 and p64[1] == 0x96:
                    # Patched 04 96 flash_read returns status in last_raw[3] and actual_len in last_raw[4].
                    if len(last_raw) >= 5 and last_raw[1:3] == b"\x04\x96" and last_raw != bytes(in_buf):
                        if last_raw[3] == 0x00 and 1 <= last_raw[4] <= 56:
                            return True, last_raw
                        if last_raw[3] == 0xFF:
                            return False, last_raw
                elif p64[0] == 0x04 and p64[1] == 0x97:
                    # Patched 04 97 BatchRects: response buf[0..4] == 04 97 00 01 drawn (<= 9).
                    if (
                        len(last_raw) >= 6
                        and last_raw[1:5] == b"\x04\x97\x00\x01"
                        and last_raw[5] <= 9
                    ):
                        return True, last_raw
                    if len(last_raw) >= 5 and last_raw[1:3] == b"\x04\x97" and last_raw[4] == 0xFF:
                        return False, last_raw
                elif p64[0] == 0x04 and p64[1] == 0x98:
                    # Patched 04 98 EP3 RLE Bulk Direct-GRAM start:
                    # Response layout (buf[0..7] == last_raw[1..8]): 04 98 00 01 chunks_lo chunks_hi 00 00.
                    if (
                        len(last_raw) >= 9
                        and last_raw[1:5] == b"\x04\x98\x00\x01"
                        and last_raw[5] == p64[6]
                        and last_raw[6] == p64[7]
                        and last_raw[7] == 0
                        and last_raw[8] == 0
                    ):
                        return True, last_raw
                    if len(last_raw) >= 5 and last_raw[1:3] == b"\x04\x98" and last_raw[4] == 0xFF:
                        return False, last_raw
                else:
                    # Time-sync data packet (00 slot 5A ...) is echoed back verbatim on hardware.
                    if p64[2] == 0x5A and last_raw == bytes(in_buf):
                        return True, last_raw
                    # Generic stock HID feature ACK: matching command header and status byte == 1.
                    if (
                        len(last_raw) >= 5
                        and last_raw[1] == p64[0]
                        and last_raw[2] == p64[1]
                        and last_raw[4] == 1
                    ):
                        return True, last_raw

            return False, last_raw

    def get_direct_gram_info(self) -> dict[str, Any]:
        """Query Direct-GRAM firmware capabilities via ``04 93`` and return structured info."""
        with self._lock:
            payload = bytearray(64)
            payload[0] = 0x04
            payload[1] = 0x93
            ok, raw = self.xfer_feature(bytes(payload), delay=0.005, retries=3)
            return _parse_direct_gram_info(raw, ok=ok)

    def probe_patched_firmware(self) -> bool:
        """Probe wired keyboard for custom Direct-GRAM firmware (cmd ``04 93``).

        Returns ``True`` on valid ``'S75P'``, legacy ``'PAT'``, or ``0x01`` ACK response.
        """
        info = self.get_direct_gram_info()
        return bool(info["patched"])

    def ping_heartbeat_info(self) -> dict[str, bool]:
        """Send a Direct-GRAM heartbeat (``04 92 02 00``) and report transport ``ok`` and MCU ``takeover`` state."""
        with self._lock:
            pkt = bytearray(64)
            pkt[0] = 0x04
            pkt[1] = 0x92
            pkt[2] = 0x02
            pkt[3] = 0x00
            ok, raw = self.xfer_feature(bytes(pkt), delay=0.002, retries=2)
            if not ok or not raw:
                return {"ok": False, "takeover": False}
            if (
                (len(raw) >= 6 and raw[0] == 0x00 and raw[1] == 0x04 and raw[2] == 0x92)
                or (len(raw) == 65 and raw[0] == 0x00)
            ):
                tx = raw[1:]
            else:
                tx = raw
            if len(tx) < 5 or tx[0] != 0x04 or tx[1] != 0x92 or tx[2] != 0x02 or tx[3] != 0x01:
                return {"ok": False, "takeover": False}
            return {"ok": True, "takeover": bool(tx[4] == 1)}

    def ping_heartbeat(self) -> bool:
        """Send a lightweight Direct-GRAM heartbeat (``04 92 02 00``) and verify MCU takeover is still active."""
        info = self.ping_heartbeat_info()
        return bool(info["ok"] and info["takeover"])

    def poll_knob_events(self, set_mode: int | None = None) -> dict[str, Any]:
        """Poll queued rotary knob events (and optionally toggle firmware knob menu mode) via ``04 95``."""
        fail: dict[str, Any] = {
            "ok": False,
            "menu_mode": False,
            "takeover": False,
            "events": [],
        }
        with self._lock:
            pkt = bytearray(64)
            pkt[0] = 0x04
            pkt[1] = 0x95
            if set_mode is not None:
                pkt[2] = 0x01
                pkt[3] = 0x01 if int(set_mode) else 0x00
            else:
                pkt[2] = 0x00
                pkt[3] = 0x00

            ok, raw = self.xfer_feature(bytes(pkt), delay=0.0015, retries=2)
            if not ok or not raw:
                return fail

            tx = raw[1:] if len(raw) == 65 and raw[0] == 0x00 else raw
            if len(tx) < 7 or tx[0] != 0x04 or tx[1] != 0x95 or tx[3] != 0x01:
                return fail

            menu_mode = bool(tx[4])
            takeover = bool(tx[5])
            count = min(int(tx[6]), 32, max(0, len(tx) - 7))
            events: list[str] = []
            for raw_ev in tx[7 : 7 + count]:
                mapped = _KNOB_EVENT_MAP.get(int(raw_ev))
                if mapped is not None:
                    events.append(mapped)

            return {
                "ok": True,
                "menu_mode": menu_mode,
                "takeover": takeover,
                "events": events,
            }

    def _dongle_xfer(self, frame32: bytes) -> tuple[bool, bytes]:
        if len(frame32) != 32:
            raise ValueError(f"Expected 32-byte dongle frame, got {len(frame32)}")

        handle = self._ensure_dongle_handle()
        if not _is_valid_handle(handle):
            return False, b""

        # Drain stale queued input reports before issuing the new command.
        for _ in range(2):
            self._overlapped_read(handle, 33, timeout_ms=2)

        packet = b"\x00" + frame32
        wrote = self._overlapped_write(handle, packet, timeout_ms=500)
        if not wrote:
            time.sleep(0.010)
            wrote = self._overlapped_write(handle, packet, timeout_ms=500)
            if not wrote:
                self._drop_dongle_handle()
                return False, b""

        time.sleep(0.005)
        for _ in range(20):
            raw = self._overlapped_read(handle, 33, timeout_ms=10)
            if raw:
                resp32 = raw[1:33] if len(raw) == 33 and raw[0] == 0 else raw[:32]
                if (
                    len(resp32) >= 3
                    and resp32[0] == frame32[0]
                    and resp32[1] == frame32[1]
                    and resp32[2] == frame32[2]
                ):
                    return True, resp32
            time.sleep(0.010)

        return False, b""

    def read_battery_24g(self) -> int | None:
        """Query battery percentage (1..100) over the 2.4G dongle, or None if unavailable."""
        with self._lock:
            frame = dongle_frame(0x20, 0x01, 0x00)
            ok, resp = self._dongle_xfer(frame)
            if not ok or len(resp) < 4 or resp[0] != 0x20:
                return None
            level = int(resp[3])
            if level <= 0:
                return None
            return min(100, level)

    def sync_time(self, dt: datetime.datetime | None = None) -> tuple[bool, str]:
        """Synchronize keyboard RTC clock via wired USB (preferred) or 2.4G dongle."""
        if dt is None:
            dt = datetime.datetime.now()

        with self._lock:
            ctrl_ep, _, dongle_ep = self._discover_endpoints()
            if ctrl_ep is not None:
                packets = build_wired_time_packets(dt=dt)
                for idx, pkt in enumerate(packets):
                    ok, _ = self.xfer_feature(pkt)
                    if not ok:
                        return False, f"USB time sync failed at step {idx + 1}/4"
                return True, f"Time synced via USB ({dt:%Y-%m-%d %H:%M:%S})"

            if dongle_ep is not None:
                payload64 = build_time_payload(dt=dt)
                frame = dongle_short(0x0C, payload64)
                ok, _ = self._dongle_xfer(frame)
                if ok:
                    return True, f"Time synced via 2.4G ({dt:%Y-%m-%d %H:%M:%S})"
                return False, "2.4G time sync failed: no ACK from keyboard"

            return False, "No AULA S75 Pro device or 2.4G dongle connected"

    def upload_screen_stock(
        self,
        frames_rgb: list[tuple[bytes, int]],
        guard: FlashWearGuard,
        manual: bool = False,
        swap_bytes: bool = False,
        progress_cb: Callable[[int, int], Any] | None = None,
        reason: str = "upload",
    ) -> tuple[bool, str]:
        """Upload static/animated RGB565 frames to stock NOR flash with wear-guard."""
        if guard is None:
            guard = FlashWearGuard()

        with self._lock:
            allowed, guard_msg = guard.can_write(manual=manual)
            if not allowed:
                return False, f"Flash wear-guard blocked write: {guard_msg}"

            try:
                blob, chunks_count = build_screen_blob(frames_rgb, swap_bytes=swap_bytes)
            except ValueError as exc:
                return False, str(exc)

            ctrl_handle = self._ensure_ctrl_handle()
            bulk_handle = self._ensure_bulk_handle()
            if not _is_valid_handle(ctrl_handle) or not _is_valid_handle(bulk_handle):
                return (
                    False,
                    "Wired USB control and bulk screen interfaces are required for stock upload",
                )

            pkt_start = bytearray(64)
            pkt_start[0] = 0x04
            pkt_start[1] = 0x18
            ok, _ = self.xfer_feature(bytes(pkt_start))
            if not ok:
                return False, "Screen upload failed at start handshake (04 18)"

            pkt_prep = bytearray(64)
            pkt_prep[0] = 0x04
            pkt_prep[1] = 0x72
            pkt_prep[2] = 0x01
            pkt_prep[8] = chunks_count & 0xFF
            pkt_prep[9] = (chunks_count >> 8) & 0xFF
            ok, _ = self.xfer_feature(bytes(pkt_prep))
            if not ok:
                return False, "Screen upload failed at erase/prepare (04 72)"

            # Record NOR flash erase/write once 04 72 is accepted by the MCU.
            guard.record_write(len(frames_rgb), reason)

            for idx in range(chunks_count):
                chunk = blob[idx * CHUNK_SIZE : (idx + 1) * CHUNK_SIZE]
                bulk_handle = self._ensure_bulk_handle()
                if not _is_valid_handle(bulk_handle):
                    return False, f"Bulk handle lost at chunk {idx + 1}/{chunks_count}"

                if not self._overlapped_write(bulk_handle, b"\x00" + chunk, timeout_ms=1000):
                    self._drop_bulk_handle()
                    return False, f"Bulk write failed at chunk {idx + 1}/{chunks_count}"

                ack = self._overlapped_read(bulk_handle, 65, timeout_ms=450)
                if ack is None:
                    self._drop_bulk_handle()
                    return False, f"Bulk ACK timeout at chunk {idx + 1}/{chunks_count}"
                if progress_cb is not None:
                    progress_cb(idx + 1, chunks_count)

            pkt_commit = bytearray(64)
            pkt_commit[0] = 0x04
            pkt_commit[1] = 0x02
            # Official DeviceDriver.exe ignores 0xFF on 04 02 after chunk N/N completes.
            ok_end, raw_end = self.xfer_feature(bytes(pkt_commit), delay=0.035, retries=1)
            if not ok_end and not (len(raw_end) >= 5 and raw_end[4] == 0xFF):
                return False, "Screen upload failed at commit (04 02)"

            return True, f"Uploaded {len(frames_rgb)} frame(s) ({chunks_count} chunks)"

    def send_fast_feature_batch(
        self,
        packets64: list[bytes],
        delay: float = 0.00035,
    ) -> bool:
        """Stream 64-byte feature reports rapidly via HidD_SetFeature (no readback)."""
        if not packets64:
            return True

        with self._lock:
            api = _get_win32()
            handle = self._ensure_ctrl_handle()
            if not _is_valid_handle(handle):
                return False

            for pkt in packets64:
                p64 = bytes(pkt[:64]).ljust(64, b"\x00")
                buf = (ctypes.c_ubyte * 65)(0, *p64)
                if not api.hid_dll.HidD_SetFeature(handle, buf, 65):
                    err = ctypes.get_last_error()
                    if err in _DISCONNECT_ERRORS:
                        self._drop_ctrl_handle()
                        return False
                    if delay > 0:
                        _precise_sleep(delay)
                    if not api.hid_dll.HidD_SetFeature(handle, buf, 65):
                        self._drop_ctrl_handle()
                        return False
                if delay > 0:
                    _precise_sleep(delay)
            return True

    def send_bulk_chunks(
        self,
        chunks: list[bytes],
        ack_timeout_ms: int = 350,
    ) -> bool:
        """Send 4096-byte EP3 bulk chunks and read 65-byte EP4 ACK for each chunk."""
        if not chunks:
            return True

        with self._lock:
            bulk_handle = self._ensure_bulk_handle()
            if not _is_valid_handle(bulk_handle):
                return False

            for chunk in chunks:
                bulk_handle = self._ensure_bulk_handle()
                if not _is_valid_handle(bulk_handle):
                    return False

                chunk4096 = bytes(chunk[:CHUNK_SIZE]).ljust(CHUNK_SIZE, b"\x00")
                if not self._overlapped_write(bulk_handle, b"\x00" + chunk4096, timeout_ms=800):
                    self._drop_bulk_handle()
                    return False

                if ack_timeout_ms > 0:
                    ack = self._overlapped_read(bulk_handle, 65, timeout_ms=ack_timeout_ms)
                    if ack is None or b"\x01\x5A\x02" not in ack[:6]:
                        self._drop_bulk_handle()
                        return False

            return True

    def send_bulk_gram_band(
        self,
        start_pkt: bytes,
        chunks: list[bytes],
        ack_timeout_ms: int = 300,
    ) -> tuple[bool, bool]:
        """Atomically execute 04 94 (raw) or 04 98 (RLE) start + EP3 bulk chunk stream under one lock.

        Returns ``(ok, nacked)`` where ``nacked`` is ``True`` only when firmware explicitly
        returned a ``0xFF`` NACK on ``04 94`` or ``04 98``.
        """
        if not chunks:
            return True, False

        with self._lock:
            bulk_handle = self._ensure_bulk_handle()
            if not _is_valid_handle(bulk_handle):
                return False, False

            # Drain any queued stale EP4 HID input reports before arming 04 94 / 04 98 bulk transfer.
            for _ in range(8):
                if self._overlapped_read(bulk_handle, 65, timeout_ms=1) is None:
                    break

            ok_start, raw_start = self.xfer_feature(start_pkt, delay=0.003, retries=3)
            if not ok_start:
                nacked = (
                    len(raw_start) >= 5
                    and raw_start[1:3] in (b"\x04\x94", b"\x04\x98")
                    and raw_start[4] == 0xFF
                )
                return False, nacked

            eff_timeout = max(1, int(ack_timeout_ms))
            for chunk in chunks:
                bulk_handle = self._ensure_bulk_handle()
                if not _is_valid_handle(bulk_handle):
                    return False, False

                chunk4096 = bytes(chunk[:CHUNK_SIZE]).ljust(CHUNK_SIZE, b"\x00")
                if not self._overlapped_write(bulk_handle, b"\x00" + chunk4096, timeout_ms=800):
                    self._drop_bulk_handle()
                    return False, False

                ack = self._overlapped_read(bulk_handle, 65, timeout_ms=eff_timeout)
                if ack is None or b"\x01\x5A\x02" not in ack[:6]:
                    self._drop_bulk_handle()
                    return False, False

            return True, False

    def detect_status(self) -> dict[str, Any]:
        """Probe wired USB & 2.4G dongle interfaces, patched FW version, and battery."""
        with self._lock:
            status: dict[str, Any] = {
                "connected": False,
                "link": "none",
                "usb_present": False,
                "dongle_present": False,
                "patched": False,
                "patched_version": 0,
                "supports_bulk": False,
                "supports_knob": False,
                "supports_batch_rects": False,
                "supports_rle": False,
                "direct_gram_info": None,
                "battery": None,
                "product_name": "",
                "error": None,
            }
            try:
                ctrl_ep, bulk_ep, dongle_ep = self._discover_endpoints()
                usb_present = ctrl_ep is not None
                dongle_present = dongle_ep is not None

                if not usb_present:
                    self._drop_ctrl_handle()
                if bulk_ep is None:
                    self._drop_bulk_handle()
                if not dongle_present:
                    self._drop_dongle_handle()

                status["usb_present"] = usb_present
                status["dongle_present"] = dongle_present

                if usb_present and ctrl_ep is not None:
                    status["connected"] = True
                    status["link"] = "usb"
                    status["product_name"] = ctrl_ep.product_name or "AULA-S75Pro"
                    dg_info = self.get_direct_gram_info()
                    status["direct_gram_info"] = dg_info
                    if dg_info.get("patched"):
                        status["patched"] = True
                        status["patched_version"] = _parse_version_major(
                            str(dg_info.get("version", "")), default=1
                        )
                        status["supports_bulk"] = bool(
                            dg_info.get("supports_bulk") and bulk_ep is not None
                        )
                        status["supports_knob"] = bool(dg_info.get("supports_knob", False))
                        status["supports_batch_rects"] = bool(
                            dg_info.get("supports_batch_rects", False)
                        )
                        status["supports_rle"] = bool(
                            dg_info.get("supports_rle", False) and bulk_ep is not None
                        )
                elif dongle_present and dongle_ep is not None:
                    status["connected"] = True
                    status["link"] = "2.4g"
                    status["product_name"] = dongle_ep.product_name or "2.4G Dongle"

                if dongle_present:
                    status["battery"] = self.read_battery_24g()

            except Exception as exc:
                status["error"] = str(exc)

            return status

    def get_status(self) -> dict[str, Any]:
        """Alias for ``detect_status()`` for backward/forward compatibility."""
        return self.detect_status()
