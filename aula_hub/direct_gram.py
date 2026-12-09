"""Zero-flash Direct-GRAM diffing, EP3 bulk streaming, and flash read for patched AULA S75 Pro firmware."""

from __future__ import annotations

import operator
import struct
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

from PIL import Image

try:
    import numpy as _np  # Optional accelerator for 30 FPS RGB888 -> BE RGB565 conversion
except Exception:  # pragma: no cover
    _np = None

if TYPE_CHECKING:
    from .hid_transport import AulaS75Device

SCREEN_W = 135
SCREEN_H = 240
BULK_CHUNK_SIZE = 4096
ROW_BYTES_RGB565 = SCREEN_W * 2  # 270 bytes/row
ROW_BYTES_RGB888 = SCREEN_W * 3  # 405 bytes/row
BULK_ROWS_PER_CHUNK = BULK_CHUNK_SIZE // ROW_BYTES_RGB565  # 15 rows = 4050 bytes (+46 pad)
_MAX_RUN_PIXELS = 28
_MAX_FLASH_READ_CHUNK = 56
_LARGE_RECT_AREA_THRESHOLD = 800
_MAX_BATCH_RECTS = 9
_MAX_BATCH_RECT_AREA = 1200


def _precise_wait(seconds: float) -> None:
    """High-precision wait that avoids Windows's 15.6 ms time.sleep() stall for short delays."""
    if seconds <= 0.0:
        return
    if seconds <= 0.004:
        deadline = time.perf_counter() + seconds
        while time.perf_counter() < deadline:
            pass
    else:
        time.sleep(seconds)


def _is_device_like(obj: Any) -> bool:
    """Detect whether an argument is an AulaS75Device / mock transport rather than an image."""
    if obj is None or isinstance(obj, (Image.Image, bytes, bytearray, memoryview, str, Path, list, tuple)):
        return False
    return any(
        hasattr(obj, attr)
        for attr in (
            "xfer_feature",
            "send_fast_feature_batch",
            "send_bulk_gram_band",
            "send_bulk_chunks",
            "get_direct_gram_info",
        )
    )


def _normalize_rgb_image(img: Any) -> Image.Image:
    """Normalize a PIL Image, file path, or raw 135x240 RGB888 buffer into a 135x240 RGB PIL Image."""
    if isinstance(img, (bytes, bytearray, memoryview)):
        expected = SCREEN_W * SCREEN_H * 3
        if len(img) != expected:
            raise ValueError(f"Expected {expected} RGB888 bytes, got {len(img)}")
        return Image.frombytes("RGB", (SCREEN_W, SCREEN_H), bytes(img))

    if isinstance(img, (str, Path)):
        with Image.open(img) as opened:
            return _normalize_rgb_image(opened)

    if not isinstance(img, Image.Image):
        raise TypeError(f"Unsupported image type: {type(img)!r}")

    rgb_img = img if img.mode == "RGB" else img.convert("RGB")
    if rgb_img.size != (SCREEN_W, SCREEN_H):
        resampling = getattr(Image, "Resampling", Image).LANCZOS
        rgb_img = rgb_img.resize((SCREEN_W, SCREEN_H), resampling)
    return rgb_img


def _rgb888_to_be565(rgb_bytes: bytes | bytearray | memoryview) -> bytes:
    """Convert tightly packed RGB888 bytes into Big-Endian RGB565 (``>H``) bytes."""
    if len(rgb_bytes) % 3 != 0:
        raise ValueError(f"RGB888 byte length must be a multiple of 3, got {len(rgb_bytes)}")

    if _np is not None:
        arr = _np.frombuffer(rgb_bytes, dtype=_np.uint8).reshape(-1, 3)
        r = arr[:, 0].astype(_np.uint16)
        g = arr[:, 1].astype(_np.uint16)
        b = arr[:, 2].astype(_np.uint16)
        px = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        return px.astype(">u2").tobytes()

    mv = memoryview(rgb_bytes)
    n_px = len(mv) // 3
    out = bytearray(n_px * 2)
    hi = bytearray(n_px)
    lo = bytearray(n_px)
    for idx, (r, g, b) in enumerate(zip(mv[0::3], mv[1::3], mv[2::3])):
        hi[idx] = (r & 0xF8) | (g >> 5)
        lo[idx] = ((g & 0x1C) << 3) | (b >> 3)
    out[0::2] = hi
    out[1::2] = lo
    return bytes(out)


def _rgb_bytes_to_grid(rgb_bytes: bytes | bytearray | memoryview) -> list[int]:
    """Convert 135x240 RGB888 bytes into a 32400-element uint16 RGB565 list (NumPy accelerated)."""
    expected = SCREEN_W * SCREEN_H * 3
    if len(rgb_bytes) != expected:
        raise ValueError(f"Expected {expected} RGB888 bytes, got {len(rgb_bytes)}")

    if _np is not None:
        arr = _np.frombuffer(rgb_bytes, dtype=_np.uint8).reshape(-1, 3)
        r = arr[:, 0].astype(_np.uint16)
        g = arr[:, 1].astype(_np.uint16)
        b = arr[:, 2].astype(_np.uint16)
        px = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        return px.tolist()

    mv = memoryview(rgb_bytes)
    return [
        ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        for r, g, b in zip(mv[0::3], mv[1::3], mv[2::3])
    ]


def encode_rle_rgb565(be565_bytes: bytes | bytearray | memoryview) -> bytes:
    """Encode Big-Endian RGB565 pixel bytes into v2.2 firmware RLE stream.

    Format (exact parity with ``s75_patch.c`` v2.2 decoder):
    - Run of ``count`` (2..127) identical pixels: ``[count, hi, lo]``
    - Literal run of ``n`` (1..127) pixels: ``[0x80 | n, p0_hi, p0_lo, ..., p_{n-1}_hi, p_{n-1}_lo]``
    - End-of-stream terminator: ``0x00``
    """
    mv = memoryview(be565_bytes)
    n_bytes = len(mv)
    if n_bytes % 2 != 0:
        raise ValueError(f"BE-RGB565 byte length must be even, got {n_bytes}")
    n_px = n_bytes // 2
    if n_px == 0:
        return b"\x00"

    out = bytearray()

    def _emit_literals(start_px: int, end_px: int) -> None:
        p = start_px
        while p < end_px:
            chunk_n = min(127, end_px - p)
            out.append(0x80 | chunk_n)
            out.extend(mv[p * 2 : (p + chunk_n) * 2])
            p += chunk_n

    if _np is not None:
        px = _np.frombuffer(mv, dtype=_np.uint16)
        changes = _np.flatnonzero(px[1:] != px[:-1]) + 1
        bounds = _np.empty(changes.size + 2, dtype=_np.int32)
        bounds[0] = 0
        bounds[1:-1] = changes
        bounds[-1] = n_px
        lengths = bounds[1:] - bounds[:-1]
        run_idx = _np.flatnonzero(lengths >= 2)

        cursor = 0
        if run_idx.size > 0:
            run_starts = bounds[run_idx].tolist()
            run_lens = lengths[run_idx].tolist()
            for r_start, r_len in zip(run_starts, run_lens):
                if r_start > cursor:
                    _emit_literals(cursor, r_start)
                b_off = r_start * 2
                p_hi = mv[b_off]
                p_lo = mv[b_off + 1]
                rem = r_len
                pos = r_start
                while rem >= 127:
                    out.append(127)
                    out.append(p_hi)
                    out.append(p_lo)
                    pos += 127
                    rem -= 127
                if rem >= 2:
                    out.append(rem)
                    out.append(p_hi)
                    out.append(p_lo)
                    cursor = r_start + r_len
                elif rem == 1:
                    # Leave 1 leftover pixel to coalesce with following literals (or emit as 0x81).
                    cursor = pos
                else:
                    cursor = r_start + r_len

        if cursor < n_px:
            _emit_literals(cursor, n_px)
        out.append(0x00)
        return bytes(out)

    # Pure-Python fallback (bit-exact parity with NumPy path)
    i = 0
    lit_start = 0
    while i < n_px:
        b_off = i * 2
        hi = mv[b_off]
        lo = mv[b_off + 1]
        j = i + 1
        while j < n_px and mv[j * 2] == hi and mv[j * 2 + 1] == lo:
            j += 1
        run_len = j - i
        if run_len >= 2:
            if i > lit_start:
                _emit_literals(lit_start, i)
            rem = run_len
            pos = i
            while rem >= 127:
                out.append(127)
                out.append(hi)
                out.append(lo)
                pos += 127
                rem -= 127
            if rem >= 2:
                out.append(rem)
                out.append(hi)
                out.append(lo)
                lit_start = j
            elif rem == 1:
                lit_start = pos
            else:
                lit_start = j
            i = j
        else:
            i += 1

    if lit_start < n_px:
        _emit_literals(lit_start, n_px)
    out.append(0x00)
    return bytes(out)


def decode_rle_rgb565(
    rle_bytes: bytes | bytearray | memoryview,
    max_pixels: int = SCREEN_W * SCREEN_H,
) -> bytes:
    """Decode a v2.2 RLE RGB565 stream back into Big-Endian RGB565 bytes."""
    mv = memoryview(rle_bytes)
    n = len(mv)
    max_px = max(0, int(max_pixels))
    out = bytearray()
    decoded = 0
    i = 0

    while i < n and decoded < max_px:
        ctrl = int(mv[i])
        i += 1
        if ctrl == 0x00:
            break
        if (ctrl & 0x80) == 0:
            if i + 2 > n:
                raise ValueError("Truncated RLE run token")
            hi = int(mv[i])
            lo = int(mv[i + 1])
            i += 2
            cnt = min(ctrl, max_px - decoded)
            out.extend(bytes((hi, lo)) * cnt)
            decoded += cnt
        else:
            lit_cnt = ctrl & 0x7F
            if lit_cnt == 0:
                continue
            need_bytes = lit_cnt * 2
            if i + need_bytes > n:
                raise ValueError("Truncated RLE literal token")
            emit_px = min(lit_cnt, max_px - decoded)
            out.extend(mv[i : i + emit_px * 2])
            i += need_bytes
            decoded += emit_px

    return bytes(out)


class DirectGramStreamer:
    """Streams live frame updates directly to ST7789 GRAM via Smart Hybrid EP0 (04 90/91/97) + EP3 Bulk (04 94/98)."""

    SCREEN_W = SCREEN_W
    SCREEN_H = SCREEN_H
    encode_rle_rgb565 = staticmethod(encode_rle_rgb565)
    decode_rle_rgb565 = staticmethod(decode_rle_rgb565)

    def __init__(self, device: "AulaS75Device | None" = None) -> None:
        self._lock = threading.RLock()
        self.device: "AulaS75Device | None" = device
        self._prev_grid: list[int] | None = None
        self._prev_rgb: bytes | None = None
        self._takeover_active: bool = False
        self._capabilities: dict[str, Any] | None = None
        self._supports_bulk: bool = False
        self._supports_knob: bool = False
        self._supports_batch_rects: bool = False
        self._supports_rle: bool = False
        self._bulk_nacked: bool = False
        self._rle_nacked: bool = False

    @property
    def supports_bulk(self) -> bool:
        with self._lock:
            return self._supports_bulk

    @supports_bulk.setter
    def supports_bulk(self, value: bool) -> None:
        with self._lock:
            self._supports_bulk = bool(value)

    @property
    def supports_knob(self) -> bool:
        with self._lock:
            return self._supports_knob

    @supports_knob.setter
    def supports_knob(self, value: bool) -> None:
        with self._lock:
            self._supports_knob = bool(value)

    @property
    def supports_batch_rects(self) -> bool:
        with self._lock:
            return self._supports_batch_rects

    @supports_batch_rects.setter
    def supports_batch_rects(self, value: bool) -> None:
        with self._lock:
            self._supports_batch_rects = bool(value)

    @property
    def supports_rle(self) -> bool:
        with self._lock:
            return self._supports_rle

    @supports_rle.setter
    def supports_rle(self, value: bool) -> None:
        with self._lock:
            self._supports_rle = bool(value)

    @property
    def bulk_nacked(self) -> bool:
        with self._lock:
            return self._bulk_nacked

    @property
    def rle_nacked(self) -> bool:
        with self._lock:
            return self._rle_nacked

    def clear_bulk_nack(self) -> None:
        with self._lock:
            self._bulk_nacked = False
            self._rle_nacked = False

    def reset(self) -> None:
        """Clear cached previous frames so the next frame sends a full update."""
        with self._lock:
            self._prev_grid = None
            self._prev_rgb = None

    def mark_disconnected(self) -> None:
        """Clear takeover state and frame caches so reconnect forces 04 92 01 + full frame."""
        with self._lock:
            self._takeover_active = False
            self._prev_rgb = None
            self._prev_grid = None

    def _resolve_device(self, device: "AulaS75Device | None" = None) -> "AulaS75Device | None":
        return device if device is not None else self.device

    @staticmethod
    def takeover_packet(enable: bool) -> bytes:
        """Build 64-byte Direct-GRAM takeover toggle packet (``04 92 01/00 00``)."""
        buf = bytearray(64)
        buf[0] = 0x04
        buf[1] = 0x92
        buf[2] = 0x01 if enable else 0x00
        buf[3] = 0x00
        return bytes(buf)

    @staticmethod
    def rect_packet(x0: int, y0: int, x1: int, y1: int, rgb565_be: int) -> bytes:
        """Build 64-byte solid-rectangle GRAM fill packet (``04 90 x0 y0 x1 y1 cH cL``)."""
        if not (0 <= x0 <= x1 < SCREEN_W):
            raise ValueError(f"Invalid rect X bounds ({x0}, {x1}) for width {SCREEN_W}")
        if not (0 <= y0 <= y1 < SCREEN_H):
            raise ValueError(f"Invalid rect Y bounds ({y0}, {y1}) for height {SCREEN_H}")

        c = int(rgb565_be) & 0xFFFF
        buf = bytearray(64)
        buf[0] = 0x04
        buf[1] = 0x90
        buf[2] = x0
        buf[3] = y0
        buf[4] = x1
        buf[5] = y1
        buf[6] = (c >> 8) & 0xFF
        buf[7] = c & 0xFF
        return bytes(buf)

    @staticmethod
    def run_packet(x: int, y: int, pixels_be: Sequence[int] | bytes | bytearray) -> bytes:
        """Build 64-byte horizontal pixel-run packet (``04 91 x y n p0H p0L ...``)."""
        if not (0 <= y < SCREEN_H):
            raise ValueError(f"Invalid row y={y} for height {SCREEN_H}")

        if isinstance(pixels_be, (bytes, bytearray, memoryview)):
            if len(pixels_be) % 2 != 0:
                raise ValueError("pixels_be byte buffer length must be even")
            n = len(pixels_be) // 2
            px_bytes = bytes(pixels_be)
        else:
            n = len(pixels_be)
            px_bytes = struct.pack(f">{n}H", *(int(p) & 0xFFFF for p in pixels_be))

        if not (1 <= n <= _MAX_RUN_PIXELS):
            raise ValueError(f"Run pixel count must be 1..{_MAX_RUN_PIXELS}, got {n}")
        if not (0 <= x and x + n <= SCREEN_W):
            raise ValueError(f"Run x={x}, n={n} exceeds width {SCREEN_W}")

        buf = bytearray(64)
        buf[0] = 0x04
        buf[1] = 0x91
        buf[2] = x
        buf[3] = y
        buf[4] = n
        buf[5 : 5 + len(px_bytes)] = px_bytes
        return bytes(buf)

    @staticmethod
    def batch_rects_packet(rects: Sequence[tuple[int, int, int, int, int]]) -> bytes:
        """Build 64-byte Batch Fill-Rects packet (``04 97 count [x0 y0 x1 y1 cH cL]*count``)."""
        n = len(rects)
        if not (1 <= n <= _MAX_BATCH_RECTS):
            raise ValueError(f"Batch rect count must be 1..{_MAX_BATCH_RECTS}, got {n}")

        buf = bytearray(64)
        buf[0] = 0x04
        buf[1] = 0x97
        buf[2] = n
        for idx, (x0, y0, x1, y1, rgb565_be) in enumerate(rects):
            if not (0 <= x0 <= x1 < SCREEN_W):
                raise ValueError(f"Invalid batch rect X bounds ({x0}, {x1}) for width {SCREEN_W}")
            if not (0 <= y0 <= y1 < SCREEN_H):
                raise ValueError(f"Invalid batch rect Y bounds ({y0}, {y1}) for height {SCREEN_H}")
            c = int(rgb565_be) & 0xFFFF
            off = 3 + idx * 6
            buf[off] = x0
            buf[off + 1] = y0
            buf[off + 2] = x1
            buf[off + 3] = y1
            buf[off + 4] = (c >> 8) & 0xFF
            buf[off + 5] = c & 0xFF
        return bytes(buf)

    @staticmethod
    def _coalesce_batch_rects(packets: list[bytes]) -> list[bytes]:
        """Coalesce consecutive small ``04 90`` rects into ``04 97`` Batch-Rect packets (up to 9 rects / <=1200 px)."""
        if len(packets) < 2:
            return packets

        out: list[bytes] = []
        pending_rects: list[tuple[int, int, int, int, int]] = []
        pending_raw: list[bytes] = []
        pending_area = 0

        def _flush() -> None:
            nonlocal pending_area
            if not pending_rects:
                return
            if len(pending_rects) >= 2:
                out.append(DirectGramStreamer.batch_rects_packet(pending_rects))
            else:
                out.append(pending_raw[0])
            pending_rects.clear()
            pending_raw.clear()
            pending_area = 0

        for pkt in packets:
            if len(pkt) >= 8 and pkt[0] == 0x04 and pkt[1] == 0x90:
                x0, y0, x1, y1 = pkt[2], pkt[3], pkt[4], pkt[5]
                area = (x1 - x0 + 1) * (y1 - y0 + 1)
                if area < _LARGE_RECT_AREA_THRESHOLD:
                    if pending_rects and (
                        len(pending_rects) >= _MAX_BATCH_RECTS
                        or pending_area + area > _MAX_BATCH_RECT_AREA
                    ):
                        _flush()
                    color = (pkt[6] << 8) | pkt[7]
                    pending_rects.append((x0, y0, x1, y1, color))
                    pending_raw.append(pkt)
                    pending_area += area
                    continue

            _flush()
            out.append(pkt)

        _flush()
        return out

    @staticmethod
    def bulk_start_packet(x0: int, y0: int, w: int, h: int, chunks: int) -> bytes:
        """Build 64-byte EP3 Bulk Direct-GRAM start packet (``04 94 x0 y0 w h chunks_lo chunks_hi``)."""
        if not (0 <= x0 < SCREEN_W) or not (1 <= w <= SCREEN_W - x0):
            raise ValueError(f"Invalid bulk X/W ({x0}, {w}) for width {SCREEN_W}")
        if not (0 <= y0 < SCREEN_H) or not (1 <= h <= SCREEN_H - y0):
            raise ValueError(f"Invalid bulk Y/H ({y0}, {h}) for height {SCREEN_H}")
        if not (1 <= chunks <= 0xFFFF):
            raise ValueError(f"Bulk chunk count must be 1..65535, got {chunks}")

        buf = bytearray(64)
        buf[0] = 0x04
        buf[1] = 0x94
        buf[2] = x0 & 0xFF
        buf[3] = y0 & 0xFF
        buf[4] = w & 0xFF
        buf[5] = h & 0xFF
        buf[6] = chunks & 0xFF
        buf[7] = (chunks >> 8) & 0xFF
        return bytes(buf)

    @staticmethod
    def encode_bulk_band_chunks(
        img: Image.Image | bytes | bytearray | str | Path,
        y0: int = 0,
        y1: int = SCREEN_H - 1,
    ) -> tuple[bytes, list[bytes]]:
        """Encode rows ``y0..y1`` (inclusive) as 15-row (4050B) zero-padded 4096B BE-RGB565 chunks."""
        y0_i = int(y0)
        y1_i = int(y1)
        if not (0 <= y0_i <= y1_i < SCREEN_H):
            raise ValueError(f"Invalid row band ({y0_i}, {y1_i}) for height {SCREEN_H}")

        rgb_img = _normalize_rgb_image(img)
        rgb_bytes = rgb_img.tobytes()

        band_rgb = memoryview(rgb_bytes)[y0_i * ROW_BYTES_RGB888 : (y1_i + 1) * ROW_BYTES_RGB888]
        band_be565 = _rgb888_to_be565(band_rgb)

        h = y1_i - y0_i + 1
        chunk_payload_len = BULK_ROWS_PER_CHUNK * ROW_BYTES_RGB565  # 15 * 270 = 4050 bytes
        chunks: list[bytes] = []
        for offset in range(0, len(band_be565), chunk_payload_len):
            part = band_be565[offset : offset + chunk_payload_len]
            chunks.append(part.ljust(BULK_CHUNK_SIZE, b"\x00"))

        start_pkt = DirectGramStreamer.bulk_start_packet(0, y0_i, SCREEN_W, h, len(chunks))
        return start_pkt, chunks

    @staticmethod
    def rle_start_packet(
        x0: int,
        y0: int,
        w: int,
        h: int,
        chunks: int,
        rle_bytes_len: int,
    ) -> bytes:
        """Build 64-byte EP3 RLE Bulk Direct-GRAM start packet (``04 98 x0 y0 w h chunks_lo chunks_hi rle_len_le32``)."""
        if not (0 <= x0 < SCREEN_W) or not (1 <= w <= SCREEN_W - x0):
            raise ValueError(f"Invalid RLE bulk X/W ({x0}, {w}) for width {SCREEN_W}")
        if not (0 <= y0 < SCREEN_H) or not (1 <= h <= SCREEN_H - y0):
            raise ValueError(f"Invalid RLE bulk Y/H ({y0}, {h}) for height {SCREEN_H}")
        if not (1 <= chunks <= 0xFFFF):
            raise ValueError(f"RLE chunk count must be 1..65535, got {chunks}")
        if not (1 <= rle_bytes_len <= 0xFFFFFFFF):
            raise ValueError(f"RLE byte length must be 1..4294967295, got {rle_bytes_len}")

        buf = bytearray(64)
        buf[0] = 0x04
        buf[1] = 0x98
        buf[2] = x0 & 0xFF
        buf[3] = y0 & 0xFF
        buf[4] = w & 0xFF
        buf[5] = h & 0xFF
        buf[6] = chunks & 0xFF
        buf[7] = (chunks >> 8) & 0xFF
        struct.pack_into("<I", buf, 8, int(rle_bytes_len))
        return bytes(buf)

    @staticmethod
    def encode_rle_band_chunks(
        img: Image.Image | bytes | bytearray | memoryview | str | Path,
        y0: int = 0,
        y1: int = SCREEN_H - 1,
    ) -> tuple[bytes, list[bytes], int]:
        """Encode rows ``y0..y1`` (inclusive) into v2.2 RLE 4096B zero-padded chunks.

        Returns ``(start_pkt_64, chunks_list, len(rle_bytes))``.
        """
        y0_i = int(y0)
        y1_i = int(y1)
        if not (0 <= y0_i <= y1_i < SCREEN_H):
            raise ValueError(f"Invalid row band ({y0_i}, {y1_i}) for height {SCREEN_H}")

        if isinstance(img, (bytes, bytearray, memoryview)) and len(img) == SCREEN_W * SCREEN_H * 3:
            rgb_view = memoryview(img)
        else:
            rgb_img = _normalize_rgb_image(img)
            rgb_view = memoryview(rgb_img.tobytes())

        band_rgb = rgb_view[y0_i * ROW_BYTES_RGB888 : (y1_i + 1) * ROW_BYTES_RGB888]
        band_be565 = _rgb888_to_be565(band_rgb)
        rle_bytes = encode_rle_rgb565(band_be565)

        chunks: list[bytes] = []
        for offset in range(0, len(rle_bytes), BULK_CHUNK_SIZE):
            part = rle_bytes[offset : offset + BULK_CHUNK_SIZE]
            chunks.append(part.ljust(BULK_CHUNK_SIZE, b"\x00"))

        h = y1_i - y0_i + 1
        start_pkt = DirectGramStreamer.rle_start_packet(
            0, y0_i, SCREEN_W, h, len(chunks), len(rle_bytes)
        )
        return start_pkt, chunks, len(rle_bytes)

    @staticmethod
    def image_to_be565_grid(img: Any) -> list[int]:
        """Convert a PIL image (or path / RGB888 bytes) to a 32400-element RGB565 grid."""
        if isinstance(img, (bytes, bytearray, memoryview)):
            return _rgb_bytes_to_grid(img)

        if isinstance(img, (str, Path)):
            with Image.open(img) as opened:
                return DirectGramStreamer.image_to_be565_grid(opened)

        if not isinstance(img, Image.Image):
            raise TypeError(f"Unsupported image type: {type(img)!r}")

        rgb_img = _normalize_rgb_image(img)
        return _rgb_bytes_to_grid(rgb_img.tobytes())

    @staticmethod
    def diff_packets(
        prev_grid: list[int] | None,
        curr_grid: list[int],
    ) -> list[bytes]:
        """Coalesce solid rects (04 90) and row runs (04 91) to transform prev_grid -> curr_grid."""
        total = SCREEN_W * SCREEN_H
        if len(curr_grid) != total:
            raise ValueError(f"curr_grid must have length {total}, got {len(curr_grid)}")

        if prev_grid is not None:
            if len(prev_grid) != total:
                raise ValueError(f"prev_grid must have length {total}, got {len(prev_grid)}")
            if prev_grid == curr_grid:
                return []
            need = bytearray(map(operator.ne, curr_grid, prev_grid))
        else:
            need = bytearray(b"\x01" * total)

        packets: list[bytes] = []

        # Pass 1: Extract solid-color rectangles that cover multiple dirty pixels or wide 1D bars.
        for y in range(SCREEN_H):
            row_off = y * SCREEN_W
            row_end = row_off + SCREEN_W
            x = 0
            while x < SCREEN_W:
                pos = need.find(1, row_off + x, row_end)
                if pos == -1:
                    break
                x = pos - row_off

                color = curr_grid[row_off + x]
                w_max = 1
                while x + w_max < SCREEN_W and curr_grid[row_off + x + w_max] == color:
                    w_max += 1

                if w_max == 1:
                    # Fast check for 1px-wide vertical solid strips.
                    y2 = y + 1
                    dirty_cnt = 1
                    best_y2 = y
                    while y2 < SCREEN_H and curr_grid[y2 * SCREEN_W + x] == color:
                        if need[y2 * SCREEN_W + x]:
                            dirty_cnt += 1
                            best_y2 = y2
                        y2 += 1
                    if best_y2 > y and dirty_cnt >= 2:
                        packets.append(
                            DirectGramStreamer.rect_packet(x, y, x, best_y2, color)
                        )
                        for yy in range(y, best_y2 + 1):
                            need[yy * SCREEN_W + x] = 0
                    x += 1
                    continue

                # Sweep downward tracking minimal matching width and maximal dirty gain.
                cur_w = w_max
                best_score = -1
                best_rect: tuple[int, int, int] | None = None  # (w, y2, dirty_cnt)
                running_dirty = 0

                for y2 in range(y, SCREEN_H):
                    r_off = y2 * SCREEN_W
                    if curr_grid[r_off + x] != color:
                        break

                    if y2 == y:
                        row_w = cur_w
                    else:
                        row_w = 1
                        while row_w < cur_w and curr_grid[r_off + x + row_w] == color:
                            row_w += 1

                    if row_w < cur_w:
                        cur_w = row_w
                        running_dirty = sum(
                            need[yy * SCREEN_W + x : yy * SCREEN_W + x + cur_w].count(1)
                            for yy in range(y, y2 + 1)
                        )
                        row_dirty = need[r_off + x : r_off + x + cur_w].count(1)
                    else:
                        row_dirty = need[r_off + x : r_off + x + cur_w].count(1)
                        running_dirty += row_dirty

                    if row_dirty == 0:
                        continue

                    h = y2 - y + 1
                    worth_rect = (h >= 2 and running_dirty >= 2) or (
                        h == 1 and cur_w > _MAX_RUN_PIXELS and running_dirty >= 2
                    )
                    if worth_rect and running_dirty > best_score:
                        best_score = running_dirty
                        best_rect = (cur_w, y2, running_dirty)

                if best_rect is not None:
                    rw, ry2, _ = best_rect
                    packets.append(
                        DirectGramStreamer.rect_packet(x, y, x + rw - 1, ry2, color)
                    )
                    zero_row = b"\x00" * rw
                    for yy in range(y, ry2 + 1):
                        start = yy * SCREEN_W + x
                        need[start : start + rw] = zero_row
                    x += rw
                else:
                    x += 1

        # Pass 2: Pack any remaining dirty pixels per row with optimal 28-px runs.
        for y in range(SCREEN_H):
            row_off = y * SCREEN_W
            row_need = need[row_off : row_off + SCREEN_W]
            x = 0
            while x < SCREEN_W:
                pos = row_need.find(1, x)
                if pos == -1:
                    break
                limit = min(SCREEN_W - 1, pos + _MAX_RUN_PIXELS - 1)
                last_dirty = row_need.rfind(1, pos, limit + 1)
                packets.append(
                    DirectGramStreamer.run_packet(
                        pos,
                        y,
                        curr_grid[row_off + pos : row_off + last_dirty + 1],
                    )
                )
                x = last_dirty + 1

        return packets

    def encode_diff_packets(
        self,
        img_or_prev: Any,
        curr_grid: list[int] | None = None,
        *,
        force_full: bool = False,
    ) -> list[bytes]:
        """Encode EP0 diff packets from an image (against cached frame) or two RGB565 grids."""
        if curr_grid is not None:
            return self.diff_packets(img_or_prev, curr_grid)
        with self._lock:
            grid = self.image_to_be565_grid(img_or_prev)
            prev = None if force_full else self._prev_grid
            return self.diff_packets(prev, grid)

    def probe_capabilities(
        self,
        device: "AulaS75Device | None" = None,
    ) -> dict[str, Any]:
        """Query firmware capabilities via ``04 93`` and cache bulk/knob/batch-rect/RLE flags."""
        with self._lock:
            dev = self._resolve_device(device)
            if dev is None:
                info: dict[str, Any] = {
                    "patched": False,
                    "version": "",
                    "width": SCREEN_W,
                    "height": SCREEN_H,
                    "takeover": False,
                    "supports_bulk": False,
                    "supports_knob": False,
                    "supports_batch_rects": False,
                    "supports_rle": False,
                    "raw": b"",
                }
                self._capabilities = info
                self._supports_bulk = False
                self._supports_knob = False
                self._supports_batch_rects = False
                self._supports_rle = False
                return dict(info)

            if hasattr(dev, "get_direct_gram_info"):
                info = dict(dev.get_direct_gram_info())
            else:
                patched = bool(dev.probe_patched_firmware()) if hasattr(dev, "probe_patched_firmware") else False
                info = {
                    "patched": patched,
                    "version": "1.0" if patched else "",
                    "width": SCREEN_W,
                    "height": SCREEN_H,
                    "takeover": False,
                    "supports_bulk": False,
                    "supports_knob": False,
                    "supports_batch_rects": False,
                    "supports_rle": False,
                    "raw": b"",
                }

            self._capabilities = info
            self._bulk_nacked = False
            self._rle_nacked = False
            self._supports_bulk = bool(info.get("supports_bulk", False))
            self._supports_knob = bool(info.get("supports_knob", False))
            self._supports_batch_rects = bool(info.get("supports_batch_rects", False))
            self._supports_rle = bool(info.get("supports_rle", False))
            if info.get("takeover"):
                self._takeover_active = True
            return dict(info)

    def poll_knob(
        self,
        set_mode: int | None = None,
        device: "AulaS75Device | None" = None,
    ) -> dict[str, Any]:
        """Poll queued rotary knob events (and optionally toggle firmware menu mode) via ``04 95``."""
        with self._lock:
            dev = self._resolve_device(device)
            if dev is None or not hasattr(dev, "poll_knob_events"):
                return {"ok": False, "menu_mode": False, "takeover": False, "events": []}
            return dev.poll_knob_events(set_mode=set_mode)

    def ensure_takeover(
        self,
        device: "AulaS75Device | None" = None,
        force: bool = False,
    ) -> bool:
        """Enable host Direct-GRAM takeover (``04 92 01``) if not already active."""
        with self._lock:
            if self._takeover_active and not force:
                return True
            dev = self._resolve_device(device)
            if dev is None:
                return False

            pkt = self.takeover_packet(True)
            if hasattr(dev, "xfer_feature"):
                ok, _ = dev.xfer_feature(pkt, delay=0.005, retries=3)
            else:
                ok = bool(dev.send_fast_feature_batch([pkt]))

            if ok:
                self._takeover_active = True
            return bool(ok)

    def release(self, device: "AulaS75Device | None" = None) -> bool:
        """Release host Direct-GRAM takeover (``04 92 00``) and reset frame diff caches."""
        with self._lock:
            self._prev_grid = None
            self._prev_rgb = None
            dev = self._resolve_device(device)
            if dev is None:
                self._takeover_active = False
                return False

            pkt = self.takeover_packet(False)
            if hasattr(dev, "xfer_feature"):
                ok, _ = dev.xfer_feature(pkt, delay=0.02, retries=4)
            else:
                ok = bool(dev.send_fast_feature_batch([pkt]))

            self._takeover_active = False
            return bool(ok)

    @staticmethod
    def _dirty_row_range(prev_rgb: bytes, curr_rgb: bytes) -> tuple[int, int] | None:
        """Return inclusive ``(y_min, y_max)`` of differing rows, or ``None`` if identical."""
        if prev_rgb == curr_rgb:
            return None

        prev_mv = memoryview(prev_rgb)
        curr_mv = memoryview(curr_rgb)

        y_min = 0
        while y_min < SCREEN_H:
            s = y_min * ROW_BYTES_RGB888
            e = s + ROW_BYTES_RGB888
            if prev_mv[s:e] != curr_mv[s:e]:
                break
            y_min += 1

        if y_min >= SCREEN_H:
            return None

        y_max = SCREEN_H - 1
        while y_max > y_min:
            s = y_max * ROW_BYTES_RGB888
            e = s + ROW_BYTES_RGB888
            if prev_mv[s:e] != curr_mv[s:e]:
                break
            y_max -= 1

        return y_min, y_max

    @staticmethod
    def _dirty_band_and_count(
        prev_rgb: bytes,
        curr_rgb: bytes,
    ) -> tuple[int, int, int] | None:
        """Return ``(y_min, y_max, dirty_pixel_count)`` or ``None`` if RGB888 frames match."""
        if prev_rgb == curr_rgb:
            return None

        if _np is not None:
            a = _np.frombuffer(prev_rgb, dtype=_np.uint8).reshape(SCREEN_H, SCREEN_W, 3)
            b = _np.frombuffer(curr_rgb, dtype=_np.uint8).reshape(SCREEN_H, SCREEN_W, 3)
            diff_px = _np.any(a != b, axis=2)
            dirty_rows = _np.flatnonzero(_np.any(diff_px, axis=1))
            if dirty_rows.size == 0:
                return None
            return int(dirty_rows[0]), int(dirty_rows[-1]), int(_np.count_nonzero(diff_px))

        band = DirectGramStreamer._dirty_row_range(prev_rgb, curr_rgb)
        if band is None:
            return None
        y_min, y_max = band
        prev_mv = memoryview(prev_rgb)
        curr_mv = memoryview(curr_rgb)
        dirty_cnt = 0
        for y in range(y_min, y_max + 1):
            row_s = y * ROW_BYTES_RGB888
            row_e = row_s + ROW_BYTES_RGB888
            if prev_mv[row_s:row_e] == curr_mv[row_s:row_e]:
                continue
            for off in range(row_s, row_e, 3):
                if (
                    prev_mv[off] != curr_mv[off]
                    or prev_mv[off + 1] != curr_mv[off + 1]
                    or prev_mv[off + 2] != curr_mv[off + 2]
                ):
                    dirty_cnt += 1
                    if dirty_cnt > 1801:
                        return y_min, y_max, dirty_cnt
        return y_min, y_max, dirty_cnt

    @staticmethod
    def _batch_rect_packet_area(pkt: bytes) -> int:
        if len(pkt) < 9 or pkt[0] != 0x04 or pkt[1] != 0x97:
            return 0
        cnt = min(int(pkt[2]), _MAX_BATCH_RECTS)
        total = 0
        for i in range(cnt):
            off = 3 + i * 6
            if off + 4 > len(pkt):
                break
            total += (pkt[off + 2] - pkt[off] + 1) * (pkt[off + 3] - pkt[off + 1] + 1)
        return total

    @staticmethod
    def _estimate_ep0_ms(packets: list[bytes]) -> float:
        """Estimate host+MCU wall-clock transmission time in ms for an EP0 packet sequence."""
        total_ms = 0.0
        for pkt in packets:
            if len(pkt) >= 6 and pkt[0] == 0x04 and pkt[1] == 0x90:
                area = (pkt[4] - pkt[2] + 1) * (pkt[5] - pkt[3] + 1)
                if area >= _LARGE_RECT_AREA_THRESHOLD:
                    total_ms += 4.0 + area * 0.0022
                else:
                    total_ms += 2.0
            elif len(pkt) >= 9 and pkt[0] == 0x04 and pkt[1] == 0x97:
                area = DirectGramStreamer._batch_rect_packet_area(pkt)
                total_ms += 1.2 + area * 0.0022
            else:
                total_ms += 1.2
        return total_ms

    def _stream_frame_bulk_locked(
        self,
        dev: "AulaS75Device",
        img: Any,
        force_full: bool = False,
        *,
        rgb_img: Image.Image | None = None,
        curr_rgb: bytes | None = None,
        curr_grid: list[int] | None = None,
        band: tuple[int, int] | None = None,
    ) -> tuple[bool, int]:
        if rgb_img is None:
            rgb_img = _normalize_rgb_image(img)
        if curr_rgb is None:
            curr_rgb = rgb_img.tobytes()

        if band is not None:
            y_min, y_max = band
        elif force_full or self._prev_rgb is None:
            y_min, y_max = 0, SCREEN_H - 1
        else:
            dirty = self._dirty_row_range(self._prev_rgb, curr_rgb)
            if dirty is None:
                return True, 0
            y_min, y_max = dirty

        start_pkt, chunks = self.encode_bulk_band_chunks(rgb_img, y_min, y_max)
        if hasattr(dev, "send_bulk_gram_band"):
            ok_band, nacked = dev.send_bulk_gram_band(start_pkt, chunks, ack_timeout_ms=300)
            if not ok_band:
                if nacked:
                    self._supports_bulk = False
                    self._bulk_nacked = True
                self._prev_rgb = None
                self._prev_grid = None
                return False, 0
        else:
            ok_start, raw_start = dev.xfer_feature(start_pkt, delay=0.002, retries=2)
            if not ok_start:
                # Explicit NACK (0xFF) means firmware does not support EP3 04 94 bulk mode.
                if len(raw_start) >= 5 and raw_start[4] == 0xFF:
                    self._supports_bulk = False
                    self._bulk_nacked = True
                self._prev_rgb = None
                self._prev_grid = None
                return False, 0

            ok_bulk = dev.send_bulk_chunks(chunks, ack_timeout_ms=300)
            if not ok_bulk:
                self._prev_rgb = None
                self._prev_grid = None
                return False, 0

        self._prev_rgb = curr_rgb
        self._prev_grid = curr_grid if curr_grid is not None else _rgb_bytes_to_grid(curr_rgb)
        return True, len(chunks)

    def stream_frame_bulk(
        self,
        img: Any,
        force_full: bool = False,
        device: "AulaS75Device | None" = None,
    ) -> tuple[bool, int]:
        """Stream dirty horizontal band via EP3 Bulk Direct-GRAM (``04 94`` + 4096B chunks)."""
        with self._lock:
            if _is_device_like(img) and device is None and not isinstance(force_full, bool):
                dev = img
                actual_img = force_full
                actual_force_full = False
            else:
                dev = self._resolve_device(device)
                actual_img = img
                actual_force_full = bool(force_full)

            if dev is None:
                return False, 0
            return self._stream_frame_bulk_locked(dev, actual_img, force_full=actual_force_full)

    def _stream_frame_rle_locked(
        self,
        dev: "AulaS75Device",
        img: Any,
        *,
        rgb_img: Image.Image | None = None,
        curr_rgb: bytes | None = None,
        curr_grid: list[int] | None = None,
        band: tuple[int, int] = (0, SCREEN_H - 1),
        preencoded: tuple[bytes, list[bytes]] | None = None,
        allow_raw_fallback: bool = True,
    ) -> tuple[bool, int]:
        if rgb_img is None:
            rgb_img = _normalize_rgb_image(img)
        if curr_rgb is None:
            curr_rgb = rgb_img.tobytes()

        y_min, y_max = int(band[0]), int(band[1])
        raw_bulk_chunks = ((y_max - y_min + 1) + 14) // 15

        if preencoded is not None:
            start_pkt, chunks = preencoded
        else:
            start_pkt, chunks, _ = self.encode_rle_band_chunks(curr_rgb, y_min, y_max)

        # Only use RLE when it actually reduces chunk count below raw 04 94 bulk.
        if len(chunks) >= raw_bulk_chunks or len(chunks) > 16:
            if allow_raw_fallback:
                return self._stream_frame_bulk_locked(
                    dev,
                    rgb_img,
                    force_full=False,
                    rgb_img=rgb_img,
                    curr_rgb=curr_rgb,
                    curr_grid=curr_grid,
                    band=(y_min, y_max),
                )
            return False, 0

        if hasattr(dev, "send_bulk_gram_band"):
            ok_band, nacked = dev.send_bulk_gram_band(start_pkt, chunks, ack_timeout_ms=300)
            if not ok_band:
                if nacked:
                    self._supports_rle = False
                    self._rle_nacked = True
                    if allow_raw_fallback:
                        return self._stream_frame_bulk_locked(
                            dev,
                            rgb_img,
                            force_full=False,
                            rgb_img=rgb_img,
                            curr_rgb=curr_rgb,
                            curr_grid=curr_grid,
                            band=(y_min, y_max),
                        )
                self._prev_rgb = None
                self._prev_grid = None
                return False, 0
        else:
            ok_start, raw_start = dev.xfer_feature(start_pkt, delay=0.002, retries=2)
            if not ok_start:
                if len(raw_start) >= 5 and raw_start[4] == 0xFF:
                    self._supports_rle = False
                    self._rle_nacked = True
                    if allow_raw_fallback:
                        return self._stream_frame_bulk_locked(
                            dev,
                            rgb_img,
                            force_full=False,
                            rgb_img=rgb_img,
                            curr_rgb=curr_rgb,
                            curr_grid=curr_grid,
                            band=(y_min, y_max),
                        )
                self._prev_rgb = None
                self._prev_grid = None
                return False, 0

            ok_bulk = dev.send_bulk_chunks(chunks, ack_timeout_ms=300)
            if not ok_bulk:
                self._prev_rgb = None
                self._prev_grid = None
                return False, 0

        self._prev_rgb = curr_rgb
        self._prev_grid = curr_grid if curr_grid is not None else _rgb_bytes_to_grid(curr_rgb)
        return True, len(chunks)

    def stream_frame_rle(
        self,
        img: Any,
        y0: int = 0,
        y1: int = SCREEN_H - 1,
        force_full: bool = False,
        device: "AulaS75Device | None" = None,
    ) -> tuple[bool, int]:
        """Stream a frame or horizontal band via EP3 RLE Bulk (``04 98``), falling back to raw ``04 94`` if needed."""
        with self._lock:
            dev = self._resolve_device(device)
            if dev is None:
                return False, 0

            rgb_img = _normalize_rgb_image(img)
            curr_rgb = rgb_img.tobytes()

            y0_i = int(y0)
            y1_i = int(y1)
            if not (0 <= y0_i <= y1_i < SCREEN_H):
                raise ValueError(f"Invalid row band ({y0_i}, {y1_i}) for height {SCREEN_H}")

            if (
                not force_full
                and y0_i == 0
                and y1_i == SCREEN_H - 1
                and self._prev_rgb is not None
            ):
                dirty = self._dirty_row_range(self._prev_rgb, curr_rgb)
                if dirty is None:
                    return True, 0
                band = dirty
            else:
                band = (y0_i, y1_i)

            return self._stream_frame_rle_locked(
                dev,
                rgb_img,
                rgb_img=rgb_img,
                curr_rgb=curr_rgb,
                band=band,
                allow_raw_fallback=True,
            )

    @staticmethod
    def _send_ep0_packets(dev: "AulaS75Device", packets: list[bytes]) -> bool:
        """Send EP0 packet batch with precise SPI0 settle handling for large 04 90 / 04 97 fills."""
        if not packets:
            return True

        needs_pacing = False
        for pkt in packets:
            if len(pkt) >= 6 and pkt[0] == 0x04 and pkt[1] == 0x90:
                area = (pkt[4] - pkt[2] + 1) * (pkt[5] - pkt[3] + 1)
                if area > 250:
                    needs_pacing = True
                    break
            elif len(pkt) >= 9 and pkt[0] == 0x04 and pkt[1] == 0x97:
                cnt = min(int(pkt[2]), _MAX_BATCH_RECTS)
                if DirectGramStreamer._batch_rect_packet_area(pkt) > 250 or cnt >= 5:
                    needs_pacing = True
                    break

        if not needs_pacing:
            return bool(dev.send_fast_feature_batch(packets))

        batch: list[bytes] = []
        for pkt in packets:
            is_large_rect = False
            is_medium_rect = False
            is_medium_batch = False
            area = 0
            cnt = 1
            if len(pkt) >= 6 and pkt[0] == 0x04 and pkt[1] == 0x90:
                area = (pkt[4] - pkt[2] + 1) * (pkt[5] - pkt[3] + 1)
                if area >= _LARGE_RECT_AREA_THRESHOLD:
                    is_large_rect = True
                elif area > 250:
                    is_medium_rect = True
            elif len(pkt) >= 9 and pkt[0] == 0x04 and pkt[1] == 0x97:
                cnt = min(int(pkt[2]), _MAX_BATCH_RECTS)
                area = DirectGramStreamer._batch_rect_packet_area(pkt)
                is_medium_batch = area > 250 or cnt >= 5

            if not is_large_rect and not is_medium_rect and not is_medium_batch:
                batch.append(pkt)
                continue

            if batch:
                if not dev.send_fast_feature_batch(batch):
                    return False
                batch.clear()

            if is_medium_rect:
                if not dev.send_fast_feature_batch([pkt]):
                    return False
                _precise_wait(0.0006 + area * 0.0000026)
                continue

            if is_medium_batch:
                if not dev.send_fast_feature_batch([pkt]):
                    return False
                _precise_wait(0.0006 + cnt * 0.00006 + area * 0.0000026)
                continue

            # Large 04 90 fills block MCU SPI0 (~75 ms full-screen); scale settle with area.
            settle = max(0.008, 0.004 + area * 0.0000022)
            if hasattr(dev, "xfer_feature"):
                ok, _ = dev.xfer_feature(pkt, delay=settle, retries=2)
                if not ok:
                    return False
            else:
                if not dev.send_fast_feature_batch([pkt]):
                    return False
                _precise_wait(settle)

        if batch:
            return bool(dev.send_fast_feature_batch(batch))
        return True

    def _stream_frame_ep0_locked(
        self,
        dev: "AulaS75Device",
        img: Any,
        force_full: bool = False,
        *,
        rgb_img: Image.Image | None = None,
        curr_rgb: bytes | None = None,
        curr_grid: list[int] | None = None,
        packets: list[bytes] | None = None,
    ) -> tuple[bool, int]:
        if rgb_img is None:
            rgb_img = _normalize_rgb_image(img)
        if curr_rgb is None:
            curr_rgb = rgb_img.tobytes()
        if curr_grid is None:
            curr_grid = _rgb_bytes_to_grid(curr_rgb)

        if packets is None:
            prev = None if force_full else self._prev_grid
            raw_pkts = self.diff_packets(prev, curr_grid)
            packets = (
                self._coalesce_batch_rects(raw_pkts)
                if self._supports_batch_rects
                else raw_pkts
            )

        if not packets:
            self._prev_grid = curr_grid
            self._prev_rgb = curr_rgb
            return True, 0

        ok = self._send_ep0_packets(dev, packets)
        if ok:
            self._prev_grid = curr_grid
            self._prev_rgb = curr_rgb
            return True, len(packets)

        self._prev_grid = None
        self._prev_rgb = None
        return False, 0

    def stream_frame(
        self,
        img: Any,
        force_full: Any = False,
        prefer_ep0: bool = False,
        *,
        device: "AulaS75Device | None" = None,
    ) -> Any:
        """Stream a frame via Smart Hybrid Auto-FPS (EP0 04 90/91/97 vs EP3 RLE 04 98 vs EP3 Raw 04 94).

        Supports both ``stream_frame(img, force_full=False, prefer_ep0=False) -> (ok, count)``
        and legacy ``stream_frame(device, img) -> count``.
        """
        with self._lock:
            legacy_call = False
            if _is_device_like(img) and device is None and not isinstance(force_full, bool):
                dev = img
                actual_img = force_full
                actual_force_full = False
                legacy_call = True
            else:
                dev = self._resolve_device(device)
                actual_img = img
                actual_force_full = bool(force_full)

            if dev is None:
                return 0 if legacy_call else (False, 0)

            rgb_img = _normalize_rgb_image(actual_img)
            curr_rgb = rgb_img.tobytes()

            can_bulk = (
                (self._supports_bulk or self._supports_rle)
                and not prefer_ep0
                and (hasattr(dev, "send_bulk_gram_band") or hasattr(dev, "send_bulk_chunks"))
            )

            if can_bulk:
                # 1. Full initial or forced frame -> prefer 04 98 RLE (<16 chunks) else 04 94 raw, syncing BOTH caches
                if actual_force_full or self._prev_rgb is None:
                    if self._supports_rle:
                        rle_start, rle_chunks, _ = self.encode_rle_band_chunks(
                            curr_rgb, 0, SCREEN_H - 1
                        )
                        if len(rle_chunks) < 16:
                            ok, count = self._stream_frame_rle_locked(
                                dev,
                                actual_img,
                                rgb_img=rgb_img,
                                curr_rgb=curr_rgb,
                                band=(0, SCREEN_H - 1),
                                preencoded=(rle_start, rle_chunks),
                                allow_raw_fallback=self._supports_bulk,
                            )
                            if ok:
                                return count if legacy_call else (True, count)
                            if not self._supports_bulk and not self._supports_rle:
                                ok_ep0, cnt_ep0 = self._stream_frame_ep0_locked(
                                    dev,
                                    actual_img,
                                    force_full=True,
                                    rgb_img=rgb_img,
                                    curr_rgb=curr_rgb,
                                )
                                return (cnt_ep0 if ok_ep0 else 0) if legacy_call else (ok_ep0, cnt_ep0)
                            return 0 if legacy_call else (False, 0)

                    if self._supports_bulk:
                        ok, count = self._stream_frame_bulk_locked(
                            dev,
                            actual_img,
                            force_full=True,
                            rgb_img=rgb_img,
                            curr_rgb=curr_rgb,
                        )
                        if ok:
                            return count if legacy_call else (True, count)
                        if not self._supports_bulk:
                            ok_ep0, cnt_ep0 = self._stream_frame_ep0_locked(
                                dev,
                                actual_img,
                                force_full=True,
                                rgb_img=rgb_img,
                                curr_rgb=curr_rgb,
                            )
                            return (cnt_ep0 if ok_ep0 else 0) if legacy_call else (ok_ep0, cnt_ep0)
                        return 0 if legacy_call else (False, 0)
                else:
                    # 2. Incremental update: compute dirty row band and dirty pixel count
                    dirty_info = self._dirty_band_and_count(self._prev_rgb, curr_rgb)
                    if dirty_info is None:
                        return 0 if legacy_call else (True, 0)
                    y_min, y_max, dirty_px = dirty_info

                    # 3. Evaluate raw 04 94 vs RLE 04 98 bulk chunks for dirty band
                    raw_bulk_chunks = ((y_max - y_min + 1) + 14) // 15
                    rle_start: bytes | None = None
                    rle_chunks: list[bytes] | None = None
                    use_rle_bulk = False
                    best_bulk_chunks = raw_bulk_chunks

                    if self._supports_rle and raw_bulk_chunks >= 2:
                        rle_start, rle_chunks, _ = self.encode_rle_band_chunks(
                            curr_rgb, y_min, y_max
                        )
                        if len(rle_chunks) < raw_bulk_chunks:
                            use_rle_bulk = True
                            best_bulk_chunks = len(rle_chunks)

                    est_bulk_ms = best_bulk_chunks * 72.0 + 10.0
                    curr_grid: list[int] | None = None

                    # 4. Anti-stutter hybrid decision: pick lowest latency across EP0 (04 97/90/91), RLE (04 98), Raw (04 94)
                    if (
                        hasattr(dev, "send_fast_feature_batch")
                        and (dirty_px <= 2400 or raw_bulk_chunks >= 2)
                    ):
                        prev_grid = (
                            self._prev_grid
                            if self._prev_grid is not None
                            else _rgb_bytes_to_grid(self._prev_rgb)
                        )
                        curr_grid = _rgb_bytes_to_grid(curr_rgb)
                        raw_ep0_pkts = self.diff_packets(prev_grid, curr_grid)
                        if not raw_ep0_pkts:
                            self._prev_rgb = curr_rgb
                            self._prev_grid = curr_grid
                            return 0 if legacy_call else (True, 0)

                        ep0_pkts = (
                            self._coalesce_batch_rects(raw_ep0_pkts)
                            if self._supports_batch_rects
                            else raw_ep0_pkts
                        )
                        est_ep0_ms = self._estimate_ep0_ms(ep0_pkts)

                        if ep0_pkts and len(ep0_pkts) <= 140 and est_ep0_ms < est_bulk_ms:
                            ok_ep0, cnt_ep0 = self._stream_frame_ep0_locked(
                                dev,
                                actual_img,
                                force_full=False,
                                rgb_img=rgb_img,
                                curr_rgb=curr_rgb,
                                curr_grid=curr_grid,
                                packets=ep0_pkts,
                            )
                            return (cnt_ep0 if ok_ep0 else 0) if legacy_call else (ok_ep0, cnt_ep0)

                    # 5. Stream dirty band via winning bulk transport (RLE 04 98 or Raw 04 94), keeping caches synced
                    if use_rle_bulk and rle_start is not None and rle_chunks is not None:
                        ok, count = self._stream_frame_rle_locked(
                            dev,
                            actual_img,
                            rgb_img=rgb_img,
                            curr_rgb=curr_rgb,
                            curr_grid=curr_grid,
                            band=(y_min, y_max),
                            preencoded=(rle_start, rle_chunks),
                            allow_raw_fallback=self._supports_bulk,
                        )
                        if ok:
                            return count if legacy_call else (True, count)
                        if not self._supports_bulk and not self._supports_rle:
                            ok_ep0, cnt_ep0 = self._stream_frame_ep0_locked(
                                dev,
                                actual_img,
                                force_full=actual_force_full,
                                rgb_img=rgb_img,
                                curr_rgb=curr_rgb,
                                curr_grid=curr_grid,
                            )
                            return (cnt_ep0 if ok_ep0 else 0) if legacy_call else (ok_ep0, cnt_ep0)
                        return 0 if legacy_call else (False, 0)

                    if self._supports_bulk:
                        ok, count = self._stream_frame_bulk_locked(
                            dev,
                            actual_img,
                            force_full=False,
                            rgb_img=rgb_img,
                            curr_rgb=curr_rgb,
                            curr_grid=curr_grid,
                            band=(y_min, y_max),
                        )
                        if ok:
                            return count if legacy_call else (True, count)
                        if not self._supports_bulk:
                            ok_ep0, cnt_ep0 = self._stream_frame_ep0_locked(
                                dev,
                                actual_img,
                                force_full=actual_force_full,
                                rgb_img=rgb_img,
                                curr_rgb=curr_rgb,
                                curr_grid=curr_grid,
                            )
                            return (cnt_ep0 if ok_ep0 else 0) if legacy_call else (ok_ep0, cnt_ep0)
                        return 0 if legacy_call else (False, 0)

            ok_ep0, cnt_ep0 = self._stream_frame_ep0_locked(
                dev,
                actual_img,
                force_full=actual_force_full,
                rgb_img=rgb_img,
                curr_rgb=curr_rgb,
            )
            return (cnt_ep0 if ok_ep0 else 0) if legacy_call else (ok_ep0, cnt_ep0)

    def flash_read(
        self,
        addr: int,
        length: int = _MAX_FLASH_READ_CHUNK,
        device: "AulaS75Device | None" = None,
    ) -> bytes | None:
        """Read internal MCU flash bytes via patched command ``04 96`` (up to 56B per report)."""
        addr_i = int(addr)
        len_i = int(length)
        if addr_i < 0 or len_i <= 0:
            return None

        with self._lock:
            dev = self._resolve_device(device)
            if dev is None or not hasattr(dev, "xfer_feature"):
                return None

            out = bytearray()
            remaining = len_i
            cursor = addr_i

            while remaining > 0:
                req = min(_MAX_FLASH_READ_CHUNK, remaining)
                pkt = bytearray(64)
                pkt[0] = 0x04
                pkt[1] = 0x96
                struct.pack_into("<I", pkt, 2, cursor)
                pkt[6] = req

                ok, raw = dev.xfer_feature(bytes(pkt), delay=0.005, retries=3)
                if not ok or not raw:
                    return None

                tx = raw[1:] if len(raw) == 65 and raw[0] == 0x00 else raw
                if len(tx) < 8 or tx[0] != 0x04 or tx[1] != 0x96 or tx[2] == 0xFF:
                    return None

                actual_len = int(tx[3])
                if actual_len <= 0 or 8 + actual_len > len(tx):
                    return None

                out.extend(tx[8 : 8 + actual_len])
                cursor += actual_len
                remaining -= actual_len
                if actual_len < req:
                    break

            return bytes(out)
