"""135x240 RGB TFT renderer for media player and PC telemetry views."""

from __future__ import annotations

import datetime
import math
from dataclasses import replace
from typing import Any, Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

from aula_hub.media_telemetry import MediaState


WIDTH = 135
HEIGHT = 240

_FONT_BOLD_PATH = r"C:\Windows\Fonts\segoeuib.ttf"
_FONT_REG_PATH = r"C:\Windows\Fonts\segoeui.ttf"
_FONT_MONO_PATH = r"C:\Windows\Fonts\consolab.ttf"

_RU_WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
_RU_WEEKDAYS_FULL = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)
_RU_MONTHS = (
    "",
    "янв",
    "фев",
    "мар",
    "апр",
    "май",
    "июн",
    "июл",
    "авг",
    "сен",
    "окт",
    "ноя",
    "дек",
)


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    """Safely read an attribute or dict key from any snapshot/dataclass/dict."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        val = obj.get(name, default)
        return default if val is None else val
    val = getattr(obj, name, default)
    return default if val is None else val


def _fmt_temp(val: Any) -> str:
    if val is None:
        return "--°"
    try:
        t = int(round(float(val)))
        return f"+{t}°" if t > 0 else f"{t}°"
    except Exception:
        return "--°"


def _fmt_fiat(val: Any) -> str:
    if val is None:
        return "—"
    try:
        v = float(val)
        if v <= 0:
            return "—"
        if v >= 1000:
            return f"{v:,.0f}".replace(",", " ")
        return f"{v:.2f}"
    except Exception:
        return "—"


def _fmt_crypto_usd(val: Any) -> str:
    if val is None:
        return "—"
    try:
        v = float(val)
        if v <= 0:
            return "—"
        if v >= 100000:
            return f"${v / 1000.0:.1f}K"
        if v >= 1000:
            return f"${v:,.0f}"
        if v >= 10:
            return f"${v:.1f}"
        return f"${v:.2f}"
    except Exception:
        return "—"


def _load_ttf(path: str, size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for candidate in (path, path.rsplit("\\", 1)[-1]):
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def image_to_rgb565(img: Image.Image) -> bytes:
    """Convert a 135x240 RGB PIL Image into little-endian RGB565 bytes (64800 bytes)."""
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    if rgb.size != (WIDTH, HEIGHT):
        rgb = rgb.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)
    arr = np.asarray(rgb, dtype=np.uint16)
    packed = ((arr[:, :, 0] & 0xF8) << 8) | ((arr[:, :, 1] & 0xFC) << 3) | (arr[:, :, 2] >> 3)
    return packed.astype("<u2").tobytes()


def _fmt_time(seconds: float) -> str:
    sec = max(0, int(seconds))
    mins, secs = divmod(sec, 60)
    if mins >= 100:
        hrs, mins = divmod(mins, 60)
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _fmt_rate(kbps: float) -> str:
    val = max(0.0, float(kbps))
    if val >= 1024.0:
        return f"{val / 1024.0:.1f}M/s"
    if val >= 100.0:
        return f"{val:.0f}K/s"
    return f"{val:.1f}K/s"


def _clamp_color(r: float, g: float, b: float) -> tuple[int, int, int]:
    return (max(0, min(255, int(r))), max(0, min(255, int(g))), max(0, min(255, int(b))))


def _blend(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return _clamp_color(
        c1[0] + (c2[0] - c1[0]) * t,
        c1[1] + (c2[1] - c1[1]) * t,
        c1[2] + (c2[2] - c1[2]) * t,
    )


def _sample_accent(cover: Image.Image | None) -> tuple[int, int, int]:
    """Extract a vivid but readable accent color from album art."""
    if cover is None:
        return (56, 189, 248)  # Cyan default
    try:
        tiny = cover.convert("RGB").resize((8, 8), Image.Resampling.BILINEAR)
        pixels = list(tiny.get_flattened_data() if hasattr(tiny, "get_flattened_data") else tiny.getdata())
        best = (56, 189, 248)
        best_score = -1.0
        for r, g, b in pixels:
            mx = max(r, g, b)
            mn = min(r, g, b)
            sat = (mx - mn) / 255.0
            bright = mx / 255.0
            score = sat * 2.0 + (0.4 if 0.25 <= bright <= 0.9 else 0.0)
            if score > best_score:
                best_score = score
                best = (r, g, b)
        # Ensure accent isn't too dark to read on dark backgrounds
        mx = max(best)
        if mx < 130 and mx > 0:
            scale = 160.0 / mx
            best = _clamp_color(best[0] * scale, best[1] * scale, best[2] * scale)
        elif mx == 0:
            return (99, 102, 241)
        return best
    except Exception:
        return (56, 189, 248)


class ScreenRenderer:
    """Renders 135x240 RGB frames and stock RGB565 animation loops for AULA S75 Pro."""

    WIDTH = WIDTH
    HEIGHT = HEIGHT

    def __init__(self) -> None:
        self.font_title = _load_ttf(_FONT_BOLD_PATH, 13)
        self.font_bold_sm = _load_ttf(_FONT_BOLD_PATH, 10)
        self.font_bold_md = _load_ttf(_FONT_BOLD_PATH, 12)
        self.font_bold_lg = _load_ttf(_FONT_BOLD_PATH, 15)
        self.font_bold_xl = _load_ttf(_FONT_BOLD_PATH, 24)
        self.font_bold_huge = _load_ttf(_FONT_BOLD_PATH, 30)
        self.font_artist = _load_ttf(_FONT_REG_PATH, 11)
        self.font_reg_sm = _load_ttf(_FONT_REG_PATH, 9)
        self.font_reg_xs = _load_ttf(_FONT_REG_PATH, 8)
        self.font_mono = _load_ttf(_FONT_MONO_PATH, 10)
        self.font_mono_sm = _load_ttf(_FONT_MONO_PATH, 9)
        self.font_mono_md = _load_ttf(_FONT_MONO_PATH, 12)
        self.font_mono_lg = _load_ttf(_FONT_MONO_PATH, 14)
        self.font_mono_xl = _load_ttf(_FONT_MONO_PATH, 22)
        self.font_mono_huge = _load_ttf(_FONT_MONO_PATH, 30)

        # Precompute rounded rectangle alpha masks for album art sizes
        self._cover_mask = self._make_round_mask(106, 12)
        self._mini_mask_36 = self._make_round_mask(36, 7)
        self._mini_mask_40 = self._make_round_mask(40, 8)

        self._grad_cache: dict[tuple[Any, ...], Image.Image] = {}
        self._vis_peaks: list[float] = []

        # Precompute base dark vertical gradient
        self._base_bg = self._make_gradient((10, 13, 22), (17, 22, 38))

    @staticmethod
    def _make_round_mask(size: int, radius: int) -> Image.Image:
        mask = Image.new("L", (size, size), 0)
        md = ImageDraw.Draw(mask)
        md.rounded_rectangle([0, 0, size - 1, size - 1], radius=radius, fill=255)
        return mask

    def _make_gradient(
        self, top_rgb: tuple[int, int, int], bottom_rgb: tuple[int, int, int]
    ) -> Image.Image:
        key = ("g2", top_rgb, bottom_rgb)
        cached = self._grad_cache.get(key)
        if cached is not None:
            return cached.copy()
        y = np.linspace(0.0, 1.0, HEIGHT, dtype=np.float32)[:, None, None]
        c1 = np.array(top_rgb, dtype=np.float32)[None, None, :]
        c2 = np.array(bottom_rgb, dtype=np.float32)[None, None, :]
        grad = np.clip(c1 + (c2 - c1) * y, 0, 255).astype(np.uint8)
        grad = np.broadcast_to(grad, (HEIGHT, WIDTH, 3)).copy()
        img = Image.fromarray(grad, mode="RGB")
        if len(self._grad_cache) < 64:
            self._grad_cache[key] = img
        return img.copy()

    def _make_gradient_3(
        self,
        top_rgb: tuple[int, int, int],
        mid_rgb: tuple[int, int, int],
        bottom_rgb: tuple[int, int, int],
        mid_pos: float = 0.55,
    ) -> Image.Image:
        key = ("g3", top_rgb, mid_rgb, bottom_rgb, round(mid_pos, 2))
        cached = self._grad_cache.get(key)
        if cached is not None:
            return cached.copy()
        mp = max(0.05, min(0.95, float(mid_pos)))
        y = np.linspace(0.0, 1.0, HEIGHT, dtype=np.float32)
        c1 = np.array(top_rgb, dtype=np.float32)
        c2 = np.array(mid_rgb, dtype=np.float32)
        c3 = np.array(bottom_rgb, dtype=np.float32)
        t_top = np.clip(y / mp, 0.0, 1.0)[:, None]
        t_bot = np.clip((y - mp) / (1.0 - mp), 0.0, 1.0)[:, None]
        upper = c1[None, :] + (c2 - c1)[None, :] * t_top
        lower = c2[None, :] + (c3 - c2)[None, :] * t_bot
        rows = np.where((y <= mp)[:, None], upper, lower)
        grad = np.clip(rows[:, None, :], 0, 255).astype(np.uint8)
        grad = np.broadcast_to(grad, (HEIGHT, WIDTH, 3)).copy()
        img = Image.fromarray(grad, mode="RGB")
        if len(self._grad_cache) < 64:
            self._grad_cache[key] = img
        return img.copy()

    def _text_width(self, draw: ImageDraw.ImageDraw, text: str, font: Any) -> float:
        try:
            return float(draw.textlength(text, font=font))
        except Exception:
            bbox = draw.textbbox((0, 0), text, font=font)
            return float(bbox[2] - bbox[0])

    def _truncate_text(
        self, draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: int
    ) -> str:
        if self._text_width(draw, text, font) <= max_width:
            return text
        ellipsis = "..."
        out = text
        while out and self._text_width(draw, out + ellipsis, font) > max_width:
            out = out[:-1]
        return (out + ellipsis) if out else ""

    def _draw_status_bar(
        self,
        img: Image.Image,
        draw: ImageDraw.ImageDraw,
        kb_status: dict[str, Any] | None,
    ) -> None:
        status = kb_status or {}
        draw.rectangle([0, 0, WIDTH - 1, 17], fill=(13, 17, 29))
        draw.line([(0, 17), (WIDTH - 1, 17)], fill=(36, 45, 68), width=1)

        time_str = str(
            status.get("time_str") or datetime.datetime.now().strftime("%H:%M")
        )[:5]
        draw.text((5, 3), time_str, font=self.font_mono, fill=(232, 238, 248))

        raw_mode = status.get("mode") or status.get("connection") or status.get("transport")
        if raw_mode is None:
            connected = status.get("connected")
            if connected is True:
                raw_mode = "USB"
            elif connected is False:
                raw_mode = "OFF"
            else:
                raw_mode = "USB"
        mode_str = str(raw_mode).upper()
        if "2.4" in mode_str:
            mode_label, mode_col = "2.4G", (52, 211, 153)
        elif "USB" in mode_str:
            mode_label, mode_col = "USB", (56, 189, 248)
        elif "BT" in mode_str:
            mode_label, mode_col = "BT", (167, 139, 250)
        elif mode_str in ("OFF", "OFFLINE", "DISCONNECTED", "NONE"):
            mode_label, mode_col = "OFF", (100, 116, 139)
        else:
            mode_label, mode_col = mode_str[:4], (56, 189, 248)

        # Connection badge in the middle
        badge_w = int(self._text_width(draw, mode_label, self.font_bold_sm)) + 8
        bx = 44
        draw.rounded_rectangle([bx, 2, bx + badge_w, 14], radius=3, fill=(23, 31, 50), outline=mode_col, width=1)
        draw.text((bx + 4, 2), mode_label, font=self.font_bold_sm, fill=mode_col)

        # Battery indicator on the right
        bat = status.get("battery")
        if bat is None:
            bat = status.get("battery_pct")
        if bat is None:
            bat = status.get("battery_level")
        charging = bool(status.get("charging", False))

        if bat is None:
            bat_pct = None
            bat_text = "--%"
            bat_col = (100, 116, 139)
        else:
            try:
                bat_pct = max(0, min(100, int(round(float(bat)))))
            except Exception:
                bat_pct = 100
            bat_text = f"{bat_pct}%"
            if charging:
                bat_col = (56, 189, 248)
            elif bat_pct >= 50:
                bat_col = (52, 211, 153)
            elif bat_pct >= 20:
                bat_col = (251, 191, 36)
            else:
                bat_col = (248, 113, 113)

        # Battery glyph (14x8) + text
        tw = int(self._text_width(draw, bat_text, self.font_mono_sm))
        tx = WIDTH - 4 - tw
        draw.text((tx, 4), bat_text, font=self.font_mono_sm, fill=(215, 224, 240))

        gx = tx - 17
        gy = 5
        if gx > bx + badge_w + 2:
            draw.rectangle([gx, gy, gx + 12, gy + 7], outline=(148, 163, 184), width=1)
            draw.rectangle([gx + 13, gy + 2, gx + 14, gy + 5], fill=(148, 163, 184))
            fill_ratio = 0.0 if bat_pct is None else (bat_pct / 100.0)
            fill_w = max(1, int(round(9 * fill_ratio))) if bat_pct and bat_pct > 0 else 0
            if fill_w > 0:
                draw.rectangle([gx + 2, gy + 2, gx + 1 + fill_w, gy + 5], fill=bat_col)

    def _draw_marquee_text(
        self,
        canvas: Image.Image,
        text: str,
        y: int,
        height: int,
        font: Any,
        fill: tuple[int, int, int],
        tick: int,
        margin_x: int = 6,
        speed_px: int = 3,
    ) -> None:
        box_w = WIDTH - margin_x * 2
        strip = Image.new("RGBA", (box_w, height), (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(strip)
        text_w = self._text_width(sdraw, text, font)

        if text_w <= box_w:
            x = int((box_w - text_w) // 2)
            sdraw.text((x, 0), text, font=font, fill=fill + (255,))
        else:
            sep = "   •   "
            unit = text + sep
            unit_w = int(math.ceil(self._text_width(sdraw, unit, font)))
            pause_ticks = 6
            phase = tick % max(1, (unit_w // max(1, speed_px)) + pause_ticks)
            offset = 0 if phase < pause_ticks else (phase - pause_ticks) * speed_px
            offset %= max(1, unit_w)
            sdraw.text((-offset, 0), unit, font=font, fill=fill + (255,))
            sdraw.text((-offset + unit_w, 0), unit, font=font, fill=fill + (255,))

        canvas.paste(strip, (margin_x, y), strip)

    def _draw_vinyl_disc(
        self,
        canvas: Image.Image,
        x: int,
        y: int,
        size: int,
        accent: tuple[int, int, int],
        is_playing: bool,
        has_session: bool,
        tick: int,
    ) -> None:
        disc = Image.new("RGB", (size, size), (14, 18, 30))
        ddraw = ImageDraw.Draw(disc)
        cx = size // 2
        cy = size // 2

        # Outer glowing ring
        pulse = 0.75 + 0.25 * math.sin(tick * 0.35) if is_playing else 0.45
        glow_col = _blend((24, 32, 54), accent, pulse if has_session else 0.3)
        ddraw.ellipse([4, 4, size - 5, size - 5], fill=(16, 20, 32), outline=glow_col, width=2)

        # Vinyl body + concentric grooves
        ddraw.ellipse([9, 9, size - 10, size - 10], fill=(18, 21, 30), outline=(40, 48, 68), width=1)
        for r in (40, 34, 28, 22):
            ddraw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(30, 36, 52), width=1)

        # Rotating specular light wedges on the vinyl surface
        angle = (tick * 14) % 360 if is_playing else 35
        ddraw.arc([14, 14, size - 15, size - 15], start=angle, end=angle + 48, fill=_blend((45, 55, 78), accent, 0.55), width=3)
        ddraw.arc([14, 14, size - 15, size - 15], start=(angle + 180) % 360, end=(angle + 228) % 360, fill=_blend((45, 55, 78), accent, 0.55), width=3)
        ddraw.arc([23, 23, size - 24, size - 24], start=(angle + 25) % 360, end=(angle + 65) % 360, fill=(72, 86, 118), width=2)

        # Center label
        label_col = accent if has_session else (62, 74, 98)
        ddraw.ellipse([cx - 15, cy - 15, cx + 15, cy + 15], fill=label_col, outline=(235, 242, 255), width=1)
        # Rotating label dot so spin is clearly visible
        rad = math.radians(angle)
        dot_x = int(round(cx + 8 * math.cos(rad)))
        dot_y = int(round(cy + 8 * math.sin(rad)))
        ddraw.ellipse([dot_x - 2, dot_y - 2, dot_x + 2, dot_y + 2], fill=(255, 255, 255))
        # Spindle hole
        ddraw.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], fill=(12, 15, 24), outline=(210, 220, 235), width=1)

        canvas.paste(disc, (x, y), self._cover_mask)
        # Crisp outer border frame
        cdraw = ImageDraw.Draw(canvas)
        cdraw.rounded_rectangle([x, y, x + size - 1, y + size - 1], radius=12, outline=_blend((48, 60, 88), accent, 0.6), width=1)

    def render_player(
        self,
        media: MediaState | None,
        kb_status: dict[str, Any] | None = None,
        tick: int = 0,
    ) -> Image.Image:
        """Render the 135x240 RGB active media player screen."""
        if media is None:
            media = MediaState()

        accent = _sample_accent(media.cover_img if media.has_session else None)
        top_bg = _blend((10, 13, 22), accent, 0.22 if media.has_session else 0.08)
        bot_bg = (9, 12, 20)
        canvas = self._make_gradient(top_bg, bot_bg)
        draw = ImageDraw.Draw(canvas)

        self._draw_status_bar(canvas, draw, kb_status)

        # 106x106 cover art or procedural glowing vinyl disc at (14, 21)
        art_x, art_y, art_sz = 14, 21, 106
        if media.has_session and media.cover_img is not None:
            try:
                fitted = ImageOps.fit(
                    media.cover_img.convert("RGB"),
                    (art_sz, art_sz),
                    method=Image.Resampling.LANCZOS,
                )
                if not media.is_playing:
                    fitted = Image.eval(fitted, lambda px: int(px * 0.78))
                # Soft glow halo behind cover
                draw.rounded_rectangle(
                    [art_x - 2, art_y - 2, art_x + art_sz + 1, art_y + art_sz + 1],
                    radius=14,
                    outline=_blend((20, 26, 40), accent, 0.55),
                    width=2,
                )
                canvas.paste(fitted, (art_x, art_y), self._cover_mask)
                draw.rounded_rectangle(
                    [art_x, art_y, art_x + art_sz - 1, art_y + art_sz - 1],
                    radius=12,
                    outline=_blend((60, 72, 96), accent, 0.65),
                    width=1,
                )
            except Exception:
                self._draw_vinyl_disc(
                    canvas, art_x, art_y, art_sz, accent, media.is_playing, media.has_session, tick
                )
        else:
            self._draw_vinyl_disc(
                canvas, art_x, art_y, art_sz, accent, media.is_playing, media.has_session, tick
            )

        # Animated equalizer bars (y = 131 .. 144)
        num_bars = 14
        bar_w = 5
        gap = 3
        total_eq_w = num_bars * bar_w + (num_bars - 1) * gap  # 109px
        eq_x0 = (WIDTH - total_eq_w) // 2
        eq_bottom = 144
        eq_max_h = 12
        secondary = _blend(accent, (236, 72, 153), 0.45)

        for i in range(num_bars):
            bx = eq_x0 + i * (bar_w + gap)
            if media.has_session and media.is_playing:
                wave = (
                    0.5
                    + 0.28 * math.sin(tick * 0.52 + i * 0.68)
                    + 0.22 * math.cos(tick * 0.87 - i * 1.13)
                )
                bh = max(3, min(eq_max_h, int(round(3 + wave * (eq_max_h - 3)))))
                col = _blend(accent, secondary, i / max(1, num_bars - 1))
            else:
                bh = 2
                col = (51, 65, 85)
            draw.rounded_rectangle(
                [bx, eq_bottom - bh, bx + bar_w - 1, eq_bottom],
                radius=1,
                fill=col,
            )

        # Scrolling marquee Title (y = 148 .. 166) and Artist (y = 166 .. 181)
        if media.has_session:
            title_text = media.title.strip() or media.app_name or "Unknown Track"
            artist_text = media.artist.strip() or media.app_name or "Active Session"
            title_col = (248, 250, 252)
            artist_col = (165, 180, 205)
        else:
            title_text = "Нет активного медиа"
            artist_text = "Запустите плеер на ПК"
            title_col = (203, 213, 225)
            artist_col = (100, 116, 139)

        self._draw_marquee_text(canvas, title_text, y=148, height=18, font=self.font_title, fill=title_col, tick=tick)
        self._draw_marquee_text(canvas, artist_text, y=166, height=16, font=self.font_artist, fill=artist_col, tick=tick)

        # Progress bar + MM:SS / MM:SS (y = 185 .. 203)
        bar_x0, bar_x1 = 8, WIDTH - 9
        bar_y0, bar_y1 = 186, 190
        draw.rounded_rectangle([bar_x0, bar_y0, bar_x1, bar_y1], radius=2, fill=(30, 41, 59))

        pos = max(0.0, float(media.position_sec)) if media.has_session else 0.0
        dur = max(0.0, float(media.duration_sec)) if media.has_session else 0.0
        ratio = min(1.0, pos / dur) if dur > 0.0 else 0.0
        if media.has_session and ratio > 0.0:
            fill_x = bar_x0 + max(3, int(round((bar_x1 - bar_x0) * ratio)))
            draw.rounded_rectangle([bar_x0, bar_y0, fill_x, bar_y1], radius=2, fill=accent)
            draw.ellipse([fill_x - 3, bar_y0 - 1, fill_x + 2, bar_y1 + 1], fill=(248, 250, 252))

        dur_str = _fmt_time(dur) if dur > 0.0 else "--:--"
        time_label = f"{_fmt_time(pos)} / {dur_str}"
        tw = self._text_width(draw, time_label, self.font_mono_sm)
        draw.text(((WIDTH - tw) // 2, 193), time_label, font=self.font_mono_sm, fill=(203, 213, 225))

        # Playback badge (y = 205 .. 220)
        badge_x0, badge_x1 = 10, WIDTH - 11
        badge_y0, badge_y1 = 205, 220
        if not media.has_session:
            badge_bg, badge_border, badge_fg = (24, 30, 46), (51, 65, 85), (148, 163, 184)
            badge_text = "IDLE"
        elif media.is_playing:
            badge_bg, badge_border, badge_fg = (16, 42, 46), (34, 211, 238), (165, 243, 252)
            badge_text = f"PLAY · {media.app_name or 'Media'}"
        else:
            badge_bg, badge_border, badge_fg = (42, 34, 20), (251, 191, 36), (253, 230, 138)
            badge_text = f"PAUSE · {media.app_name or 'Media'}"

        draw.rounded_rectangle(
            [badge_x0, badge_y0, badge_x1, badge_y1],
            radius=6,
            fill=badge_bg,
            outline=badge_border,
            width=1,
        )
        # Vector play / pause / stop glyph inside badge
        gx, gy = badge_x0 + 8, badge_y0 + 4
        if not media.has_session:
            draw.rectangle([gx, gy + 1, gx + 6, gy + 7], fill=badge_fg)
        elif media.is_playing:
            draw.polygon([(gx, gy), (gx, gy + 8), (gx + 7, gy + 4)], fill=badge_fg)
        else:
            draw.rectangle([gx, gy, gx + 2, gy + 8], fill=badge_fg)
            draw.rectangle([gx + 4, gy, gx + 6, gy + 8], fill=badge_fg)

        clipped_badge = self._truncate_text(draw, badge_text, self.font_bold_sm, (badge_x1 - badge_x0) - 24)
        draw.text((gx + 11, badge_y0 + 2), clipped_badge, font=self.font_bold_sm, fill=badge_fg)

        # Quick footer (y = 223 .. 239)
        draw.rectangle([0, 223, WIDTH - 1, HEIGHT - 1], fill=(12, 16, 28))
        draw.line([(0, 223), (WIDTH - 1, 223)], fill=(30, 41, 59), width=1)
        # Prev icon (x=28)
        draw.rectangle([22, 228, 23, 235], fill=(148, 163, 184))
        draw.polygon([(31, 228), (31, 235), (24, 231)], fill=(148, 163, 184))
        # Center Play/Pause icon (x=67)
        if media.is_playing:
            draw.rectangle([63, 227, 65, 236], fill=accent)
            draw.rectangle([68, 227, 70, 236], fill=accent)
        else:
            draw.polygon([(64, 227), (64, 236), (72, 231)], fill=accent)
        # Next icon (x=103)
        draw.polygon([(103, 228), (103, 235), (110, 231)], fill=(148, 163, 184))
        draw.rectangle([111, 228, 112, 235], fill=(148, 163, 184))

        return canvas

    def render_player_stock_loop(
        self,
        media: MediaState | None,
        kb_status: dict[str, Any] | None = None,
        num_frames: int = 32,
        delay_ms: int = 80,
    ) -> list[tuple[bytes, int]]:
        """Render a multi-frame RGB565 animation loop suitable for stock TFT flash upload."""
        base_media = media if media is not None else MediaState()
        frames: list[tuple[bytes, int]] = []
        dt_sec = max(0, int(delay_ms)) / 1000.0
        count = max(1, int(num_frames))

        for i in range(count):
            frame_media = base_media
            if base_media.has_session and base_media.is_playing and i > 0:
                new_pos = base_media.position_sec + i * dt_sec
                if base_media.duration_sec > 0.0:
                    new_pos = min(new_pos, base_media.duration_sec)
                frame_media = replace(base_media, position_sec=new_pos)
            img = self.render_player(frame_media, kb_status, tick=i)
            frames.append((image_to_rgb565(img), int(delay_ms)))
        return frames

    def _usage_color(self, pct: float, default_col: tuple[int, int, int]) -> tuple[int, int, int]:
        if pct >= 88.0:
            return (248, 113, 113)
        if pct >= 70.0:
            return (251, 191, 36)
        return default_col

    def _draw_metric_bar(
        self,
        draw: ImageDraw.ImageDraw,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        label: str,
        right_text: str,
        pct: float,
        fill_col: tuple[int, int, int],
    ) -> None:
        draw.rounded_rectangle([x0, y0, x1, y1], radius=6, fill=(17, 24, 39), outline=(30, 41, 59), width=1)
        draw.text((x0 + 6, y0 + 3), label, font=self.font_bold_sm, fill=(203, 213, 225))
        rw = self._text_width(draw, right_text, self.font_mono_sm)
        draw.text((x1 - 6 - rw, y0 + 4), right_text, font=self.font_mono_sm, fill=fill_col)

        bx0, bx1 = x0 + 6, x1 - 6
        by0, by1 = y1 - 7, y1 - 3
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=2, fill=(30, 41, 59))
        clamped = max(0.0, min(100.0, pct))
        if clamped > 0.0:
            fx = bx0 + max(3, int(round((bx1 - bx0) * (clamped / 100.0))))
            draw.rounded_rectangle([bx0, by0, fx, by1], radius=2, fill=fill_col)

    def render_telemetry(
        self,
        telemetry: dict[str, Any] | None,
        kb_status: dict[str, Any] | None = None,
        tick: int = 0,
    ) -> Image.Image:
        """Render the 135x240 RGB PC hardware telemetry screen."""
        tel = telemetry or {}
        canvas = self._base_bg.copy()
        draw = ImageDraw.Draw(canvas)

        self._draw_status_bar(canvas, draw, kb_status)

        # Header (y = 19 .. 31)
        draw.text((6, 20), "PC TELEMETRY", font=self.font_bold_sm, fill=(148, 163, 184))
        pulse_col = (34, 211, 238) if (tick % 2 == 0) else (16, 185, 129)
        draw.ellipse([WIDTH - 12, 23, WIDTH - 6, 29], fill=pulse_col)

        # CPU card with rolling 30-point sparkline (y = 33 .. 94)
        cpu_pct = float(tel.get("cpu_percent", 0.0) or 0.0)
        cpu_hist = list(tel.get("cpu_history") or [cpu_pct])[-30:]
        cpu_col = self._usage_color(cpu_pct, (56, 189, 248))

        draw.rounded_rectangle([5, 33, WIDTH - 6, 94], radius=7, fill=(17, 24, 39), outline=(32, 44, 68), width=1)
        draw.text((11, 36), "CPU", font=self.font_bold_sm, fill=(203, 213, 225))
        cpu_txt = f"{cpu_pct:.0f}%"
        cw = self._text_width(draw, cpu_txt, self.font_bold_lg)
        draw.text((WIDTH - 11 - cw, 33), cpu_txt, font=self.font_bold_lg, fill=cpu_col)

        # Sparkline plot area
        gx0, gy0, gx1, gy1 = 10, 54, WIDTH - 11, 89
        draw.rectangle([gx0, gy0, gx1, gy1], fill=(11, 16, 28), outline=(28, 38, 58), width=1)
        mid_y = (gy0 + gy1) // 2
        draw.line([(gx0 + 1, mid_y), (gx1 - 1, mid_y)], fill=(25, 34, 52), width=1)

        if len(cpu_hist) == 1:
            cpu_hist = [cpu_hist[0], cpu_hist[0]]
        n_pts = len(cpu_hist)
        pts: list[tuple[int, int]] = []
        span_x = max(1, (gx1 - 2) - (gx0 + 2))
        span_y = max(1, (gy1 - 2) - (gy0 + 2))
        for idx, val in enumerate(cpu_hist):
            px = gx0 + 2 + int(round((idx / max(1, n_pts - 1)) * span_x))
            v = max(0.0, min(100.0, float(val)))
            py = (gy1 - 2) - int(round((v / 100.0) * span_y))
            pts.append((px, py))

        if len(pts) >= 2:
            poly = [(pts[0][0], gy1 - 1)] + pts + [(pts[-1][0], gy1 - 1)]
            draw.polygon(poly, fill=_blend((11, 16, 28), cpu_col, 0.25))
            draw.line(pts, fill=cpu_col, width=2)
            lx, ly = pts[-1]
            draw.ellipse([lx - 2, ly - 2, lx + 2, ly + 2], fill=(248, 250, 252))

        # RAM bar (y = 97 .. 122)
        ram_pct = float(tel.get("ram_percent", 0.0) or 0.0)
        ram_used = float(tel.get("ram_used_gb", 0.0) or 0.0)
        ram_total = float(tel.get("ram_total_gb", 0.0) or 0.0)
        ram_txt = f"{ram_used:.1f}/{ram_total:.0f}G {ram_pct:.0f}%" if ram_total > 0 else f"{ram_pct:.0f}%"
        self._draw_metric_bar(
            draw, 5, 97, WIDTH - 6, 122,
            "RAM", ram_txt, ram_pct, self._usage_color(ram_pct, (167, 139, 250))
        )

        # DISK bar (y = 125 .. 150)
        disk_pct = float(tel.get("disk_percent", 0.0) or 0.0)
        disk_used = float(tel.get("disk_used_gb", 0.0) or 0.0)
        disk_total = float(tel.get("disk_total_gb", 0.0) or 0.0)
        disk_txt = f"{disk_used:.0f}/{disk_total:.0f}G {disk_pct:.0f}%" if disk_total > 0 else f"{disk_pct:.0f}%"
        self._draw_metric_bar(
            draw, 5, 125, WIDTH - 6, 150,
            "SSD", disk_txt, disk_pct, self._usage_color(disk_pct, (52, 211, 153))
        )

        # GPU card (y = 153 .. 188)
        gpu_ok = bool(tel.get("gpu_available", False)) and tel.get("gpu_percent") is not None
        draw.rounded_rectangle([5, 153, WIDTH - 6, 188], radius=6, fill=(17, 24, 39), outline=(30, 41, 59), width=1)
        draw.text((11, 156), "GPU", font=self.font_bold_sm, fill=(203, 213, 225))
        if gpu_ok:
            gpu_pct = float(tel.get("gpu_percent", 0.0) or 0.0)
            gpu_temp = tel.get("gpu_temp_c")
            gpu_col = self._usage_color(gpu_pct, (251, 191, 36))
            temp_part = f" {float(gpu_temp):.0f}C" if gpu_temp is not None else ""
            gpu_right = f"{gpu_pct:.0f}%{temp_part}"
            gw = self._text_width(draw, gpu_right, self.font_mono_sm)
            draw.text((WIDTH - 11 - gw, 157), gpu_right, font=self.font_mono_sm, fill=gpu_col)

            gpu_name = str(tel.get("gpu_name") or "").replace("NVIDIA ", "").replace("GeForce ", "")
            if gpu_name:
                short_name = self._truncate_text(draw, gpu_name, self.font_reg_sm, 110)
                draw.text((11, 168), short_name, font=self.font_reg_sm, fill=(148, 163, 184))

            bx0, bx1 = 11, WIDTH - 11
            by0, by1 = 180, 184
            draw.rounded_rectangle([bx0, by0, bx1, by1], radius=2, fill=(30, 41, 59))
            if gpu_pct > 0:
                fx = bx0 + max(3, int(round((bx1 - bx0) * (min(100.0, gpu_pct) / 100.0))))
                draw.rounded_rectangle([bx0, by0, fx, by1], radius=2, fill=gpu_col)
        else:
            na_w = self._text_width(draw, "N/A", self.font_mono_sm)
            draw.text((WIDTH - 11 - na_w, 157), "N/A", font=self.font_mono_sm, fill=(100, 116, 139))
            draw.text((11, 169), "No NVIDIA GPU", font=self.font_reg_sm, fill=(100, 116, 139))
            draw.rounded_rectangle([11, 180, WIDTH - 11, 184], radius=2, fill=(30, 41, 59))

        # NET Up / Down card (y = 191 .. 223)
        down_kbps = float(tel.get("net_down_kbps", 0.0) or 0.0)
        up_kbps = float(tel.get("net_up_kbps", 0.0) or 0.0)
        draw.rounded_rectangle([5, 191, WIDTH - 6, 223], radius=6, fill=(17, 24, 39), outline=(30, 41, 59), width=1)
        # Down triangle + text
        draw.polygon([(11, 197), (17, 197), (14, 203)], fill=(34, 211, 238))
        draw.text((21, 195), "DOWN", font=self.font_bold_sm, fill=(148, 163, 184))
        dn_str = _fmt_rate(down_kbps)
        dn_w = self._text_width(draw, dn_str, self.font_mono_sm)
        draw.text((WIDTH - 11 - dn_w, 196), dn_str, font=self.font_mono_sm, fill=(34, 211, 238))

        # Up triangle + text
        draw.polygon([(14, 210), (11, 216), (17, 216)], fill=(244, 114, 182))
        draw.text((21, 209), "UP", font=self.font_bold_sm, fill=(148, 163, 184))
        up_str = _fmt_rate(up_kbps)
        up_w = self._text_width(draw, up_str, self.font_mono_sm)
        draw.text((WIDTH - 11 - up_w, 210), up_str, font=self.font_mono_sm, fill=(244, 114, 182))

        # Footer (y = 226 .. 239)
        draw.rectangle([0, 226, WIDTH - 1, HEIGHT - 1], fill=(12, 16, 28))
        draw.line([(0, 226), (WIDTH - 1, 226)], fill=(30, 41, 59), width=1)
        draw.text((6, 228), "S75 PRO · LIVE", font=self.font_mono_sm, fill=(148, 163, 184))
        # Animated activity bar on right side of footer
        scan_x = 96 + ((tick * 4) % 28)
        draw.rectangle([96, 231, 128, 234], fill=(24, 34, 52))
        draw.rectangle([scan_x, 231, min(128, scan_x + 6), 234], fill=(56, 189, 248))

        return canvas

    def render_telemetry_stock_loop(
        self,
        telemetry: dict[str, Any] | None,
        kb_status: dict[str, Any] | None = None,
        num_frames: int = 16,
        delay_ms: int = 120,
    ) -> list[tuple[bytes, int]]:
        """Render a multi-frame RGB565 telemetry loop for stock TFT flash upload."""
        frames: list[tuple[bytes, int]] = []
        count = max(1, int(num_frames))
        for i in range(count):
            img = self.render_telemetry(telemetry, kb_status, tick=i)
            frames.append((image_to_rgb565(img), int(delay_ms)))
        return frames

    # Backward/alternate naming aliases
    def render_player_loop_frames(
        self,
        media: MediaState | None,
        kb_status: dict[str, Any] | None = None,
        frames: int = 16,
        delay_ms: int = 80,
    ) -> list[tuple[bytes, int]]:
        return self.render_player_stock_loop(media, kb_status, num_frames=frames, delay_ms=delay_ms)

    def render_telemetry_loop_frames(
        self,
        telemetry: dict[str, Any] | None,
        kb_status: dict[str, Any] | None = None,
        frames: int = 8,
        delay_ms: int = 120,
    ) -> list[tuple[bytes, int]]:
        return self.render_telemetry_stock_loop(telemetry, kb_status, num_frames=frames, delay_ms=delay_ms)

    # ------------------------------------------------------------------
    # Shared vector helpers for Weather, Clock/Rates, Visualizer, Pomodoro, Combo
    # ------------------------------------------------------------------

    def _draw_box_marquee(
        self,
        canvas: Image.Image,
        text: str,
        x0: int,
        y: int,
        box_w: int,
        height: int,
        font: Any,
        fill: tuple[int, int, int],
        phase_px: int,
        align: str = "left",
    ) -> None:
        if box_w <= 4 or height <= 2:
            return
        strip = Image.new("RGBA", (box_w, height), (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(strip)
        tw = self._text_width(sdraw, text, font)
        if tw <= box_w:
            tx = int((box_w - tw) // 2) if align == "center" else 0
            sdraw.text((tx, 0), text, font=font, fill=fill + (255,))
        else:
            sep = "   •   "
            unit = text + sep
            unit_w = max(1, int(math.ceil(self._text_width(sdraw, unit, font))))
            pause = 18
            cycle = unit_w + pause
            pos = int(phase_px) % max(1, cycle)
            offset = 0 if pos < pause else (pos - pause) % unit_w
            sdraw.text((-offset, 0), unit, font=font, fill=fill + (255,))
            sdraw.text((-offset + unit_w, 0), unit, font=font, fill=fill + (255,))
        canvas.paste(strip, (x0, y), strip)

    def _draw_mini_battery(
        self,
        draw: ImageDraw.ImageDraw,
        right_x: int,
        y: int,
        battery: int | None,
        charging: bool = False,
    ) -> None:
        if battery is None:
            bat_pct = None
            bat_text = "--%"
            bat_col = (100, 116, 139)
        else:
            try:
                bat_pct = max(0, min(100, int(round(float(battery)))))
            except Exception:
                bat_pct = 0
            bat_text = f"{bat_pct}%"
            if charging:
                bat_col = (56, 189, 248)
            elif bat_pct >= 50:
                bat_col = (52, 211, 153)
            elif bat_pct >= 20:
                bat_col = (251, 191, 36)
            else:
                bat_col = (248, 113, 113)

        tw = int(self._text_width(draw, bat_text, self.font_mono_sm))
        tx = right_x - tw
        draw.text((tx, y), bat_text, font=self.font_mono_sm, fill=(220, 230, 245))

        gx = tx - 17
        gy = y + 1
        draw.rectangle([gx, gy, gx + 12, gy + 7], outline=(148, 163, 184), width=1)
        draw.rectangle([gx + 13, gy + 2, gx + 14, gy + 5], fill=(148, 163, 184))
        if bat_pct and bat_pct > 0:
            fill_w = max(1, int(round(9 * (bat_pct / 100.0))))
            draw.rectangle([gx + 2, gy + 2, gx + 1 + fill_w, gy + 5], fill=bat_col)

    def _draw_mini_thumb(
        self,
        canvas: Image.Image,
        draw: ImageDraw.ImageDraw,
        x: int,
        y: int,
        size: int,
        cover_img: Image.Image | None,
        accent: tuple[int, int, int],
        is_playing: bool,
        phase: float,
    ) -> None:
        mask = self._mini_mask_36 if size == 36 else (
            self._mini_mask_40 if size == 40 else self._make_round_mask(size, 6)
        )
        radius = 7 if size <= 36 else 8
        if cover_img is not None:
            try:
                fitted = ImageOps.fit(
                    cover_img.convert("RGB"), (size, size), method=Image.Resampling.LANCZOS
                )
                if not is_playing:
                    fitted = Image.eval(fitted, lambda px: int(px * 0.78))
                canvas.paste(fitted, (x, y), mask)
                draw.rounded_rectangle(
                    [x, y, x + size - 1, y + size - 1],
                    radius=radius,
                    outline=_blend((55, 68, 95), accent, 0.7),
                    width=1,
                )
                return
            except Exception:
                pass

        # Crisp miniature vinyl emblem when cover art is unavailable
        tile = Image.new("RGB", (size, size), (15, 21, 36))
        td = ImageDraw.Draw(tile)
        cx, cy = size // 2, size // 2
        r_out = size // 2 - 3
        td.ellipse([cx - r_out, cy - r_out, cx + r_out, cy + r_out], fill=(22, 28, 44), outline=accent, width=2)
        angle = int(phase * 120) % 360 if is_playing else 40
        td.arc([4, 4, size - 5, size - 5], start=angle, end=angle + 65, fill=(226, 232, 240), width=2)
        r_in = max(4, size // 5)
        td.ellipse([cx - r_in, cy - r_in, cx + r_in, cy + r_in], fill=accent)
        td.ellipse([cx - 2, cy - 2, cx + 2, cy + 2], fill=(12, 16, 28))
        canvas.paste(tile, (x, y), mask)
        draw.rounded_rectangle(
            [x, y, x + size - 1, y + size - 1],
            radius=radius,
            outline=_blend((45, 58, 84), accent, 0.65),
            width=1,
        )

    def _draw_cloud_shape(
        self,
        draw: ImageDraw.ImageDraw,
        cx: float,
        cy: float,
        scale: float,
        body_col: tuple[int, int, int],
        shadow_col: tuple[int, int, int],
    ) -> None:
        s = scale
        # Back puff
        draw.ellipse(
            [cx - 8 * s, cy - 12 * s, cx + 12 * s, cy + 6 * s],
            fill=shadow_col,
        )
        # Main rounded cloud puffs
        draw.ellipse([cx - 17 * s, cy - 6 * s, cx - 1 * s, cy + 9 * s], fill=body_col)
        draw.ellipse([cx - 10 * s, cy - 14 * s, cx + 8 * s, cy + 4 * s], fill=body_col)
        draw.ellipse([cx + 1 * s, cy - 7 * s, cx + 17 * s, cy + 9 * s], fill=body_col)
        draw.rounded_rectangle(
            [cx - 16 * s, cy - 1 * s, cx + 16 * s, cy + 9 * s],
            radius=max(2, int(4 * s)),
            fill=body_col,
        )

    def _draw_weather_icon(
        self,
        draw: ImageDraw.ImageDraw,
        icon_key: str,
        cx: int,
        cy: int,
        size: int = 44,
    ) -> None:
        """Draw crisp vector weather icon centered at (cx, cy) with zero emoji glyphs."""
        key = (icon_key or "cloud").strip().lower()
        s = max(0.32, size / 44.0)

        if key == "sun":
            r_glow = 15 * s
            r_core = 10.5 * s
            draw.ellipse(
                [cx - r_glow, cy - r_glow, cx + r_glow, cy + r_glow],
                fill=(251, 191, 36),
            )
            # 8 radial sun rays
            for i in range(8):
                ang = math.radians(i * 45)
                x1 = cx + math.cos(ang) * (13.5 * s)
                y1 = cy + math.sin(ang) * (13.5 * s)
                x2 = cx + math.cos(ang) * (19.5 * s)
                y2 = cy + math.sin(ang) * (19.5 * s)
                draw.line([(x1, y1), (x2, y2)], fill=(254, 240, 138), width=max(1, int(round(2.4 * s))))
            draw.ellipse(
                [cx - r_core, cy - r_core, cx + r_core, cy + r_core],
                fill=(254, 240, 138),
            )
            return

        if key == "partly_cloudy":
            sx, sy = cx + 8 * s, cy - 8 * s
            r_sun = 8.5 * s
            for i in range(8):
                ang = math.radians(i * 45)
                draw.line(
                    [
                        (sx + math.cos(ang) * 10 * s, sy + math.sin(ang) * 10 * s),
                        (sx + math.cos(ang) * 13.5 * s, sy + math.sin(ang) * 13.5 * s),
                    ],
                    fill=(253, 224, 71),
                    width=max(1, int(round(1.8 * s))),
                )
            draw.ellipse([sx - r_sun, sy - r_sun, sx + r_sun, sy + r_sun], fill=(251, 191, 36))
            self._draw_cloud_shape(draw, cx - 2 * s, cy + 5 * s, s * 0.92, (236, 244, 255), (148, 163, 184))
            return

        if key == "cloud":
            self._draw_cloud_shape(draw, cx, cy + 2 * s, s * 1.02, (226, 236, 248), (132, 148, 174))
            return

        if key == "fog":
            self._draw_cloud_shape(draw, cx, cy - 4 * s, s * 0.82, (203, 213, 225), (120, 136, 160))
            lw = max(1, int(round(2.4 * s)))
            for idx, (dx, w_half, col) in enumerate(
                [(-3, 13, (186, 210, 232)), (3, 14, (148, 176, 204)), (-1, 11, (186, 210, 232))]
            ):
                ly = cy + (7 + idx * 5) * s
                draw.line(
                    [(cx + (dx - w_half) * s, ly), (cx + (dx + w_half) * s, ly)],
                    fill=col,
                    width=lw,
                )
            return

        if key == "rain":
            self._draw_cloud_shape(draw, cx, cy - 5 * s, s * 0.92, (196, 212, 234), (100, 118, 148))
            rw = max(1, int(round(2.2 * s)))
            for idx, ox in enumerate((-10, -3, 4, 11)):
                rx = cx + ox * s
                ry0 = cy + (6 + (idx % 2) * 3) * s
                ry1 = ry0 + 8 * s
                col = (56, 189, 248) if idx % 2 == 0 else (125, 211, 252)
                draw.line([(rx, ry0), (rx - 3 * s, ry1)], fill=col, width=rw)
            return

        if key == "snow":
            self._draw_cloud_shape(draw, cx, cy - 5 * s, s * 0.90, (219, 238, 255), (125, 155, 190))
            fl_r = max(1.5, 3.0 * s)
            for ox, oy in ((-10, 9), (0, 13), (10, 9), (-5, 16), (6, 16)):
                fx, fy = cx + ox * s, cy + oy * s
                if size >= 24:
                    draw.line([(fx - fl_r, fy), (fx + fl_r, fy)], fill=(224, 242, 254), width=1)
                    draw.line([(fx, fy - fl_r), (fx, fy + fl_r)], fill=(224, 242, 254), width=1)
                    d = fl_r * 0.7
                    draw.line([(fx - d, fy - d), (fx + d, fy + d)], fill=(186, 230, 253), width=1)
                    draw.line([(fx - d, fy + d), (fx + d, fy - d)], fill=(186, 230, 253), width=1)
                else:
                    draw.ellipse([fx - 1.5, fy - 1.5, fx + 1.5, fy + 1.5], fill=(224, 242, 254))
            return

        if key == "storm":
            self._draw_cloud_shape(draw, cx, cy - 6 * s, s * 0.92, (148, 163, 192), (76, 86, 118))
            bolt = [
                (cx + 1 * s, cy + 1 * s),
                (cx - 5 * s, cy + 10 * s),
                (cx + 0 * s, cy + 10 * s),
                (cx - 3 * s, cy + 19 * s),
                (cx + 7 * s, cy + 8 * s),
                (cx + 2 * s, cy + 8 * s),
            ]
            draw.polygon(bolt, fill=(250, 204, 21))
            if size >= 24:
                rw = max(1, int(round(1.8 * s)))
                draw.line([(cx - 11 * s, cy + 7 * s), (cx - 14 * s, cy + 15 * s)], fill=(56, 189, 248), width=rw)
                draw.line([(cx + 11 * s, cy + 7 * s), (cx + 8 * s, cy + 15 * s)], fill=(56, 189, 248), width=rw)
            return

        # Fallback cloud
        self._draw_cloud_shape(draw, cx, cy + 1 * s, s * 0.95, (215, 226, 242), (120, 136, 162))

    # ------------------------------------------------------------------
    # 1. Weather Renderer
    # ------------------------------------------------------------------

    def render_weather(
        self,
        weather: Any,
        now: datetime.datetime | None = None,
    ) -> Image.Image:
        """Render a rich 135x240 weather widget with custom icons and hourly forecast."""
        dt = now or datetime.datetime.now()
        icon_key = str(_get_field(weather, "icon_key", "partly_cloudy") or "partly_cloudy").lower()
        ok = bool(_get_field(weather, "ok", False))
        city = str(_get_field(weather, "city", "") or "Погода").strip()
        condition = str(_get_field(weather, "condition", "") or ("Обновление..." if not ok else "Ясно")).strip()
        err_msg = str(_get_field(weather, "error", "") or "").strip()

        skies: dict[str, tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = {
            "sun": ((24, 44, 108), (56, 86, 152), (128, 74, 30)),
            "partly_cloudy": ((20, 42, 88), (44, 74, 124), (24, 38, 68)),
            "cloud": ((26, 35, 54), (46, 58, 80), (18, 24, 38)),
            "fog": ((34, 46, 62), (56, 70, 88), (22, 30, 44)),
            "rain": ((13, 25, 50), (22, 46, 82), (9, 16, 32)),
            "snow": ((18, 48, 76), (36, 84, 118), (15, 30, 52)),
            "storm": ((24, 15, 48), (46, 24, 80), (13, 10, 26)),
        }
        top_c, mid_c, bot_c = skies.get(icon_key, skies["partly_cloudy"])
        canvas = self._make_gradient_3(top_c, mid_c, bot_c, mid_pos=0.52)
        draw = ImageDraw.Draw(canvas)

        # Header strip (y = 0..19)
        draw.rectangle([0, 0, WIDTH - 1, 18], fill=_blend(top_c, (8, 12, 22), 0.55))
        draw.line([(0, 18), (WIDTH - 1, 18)], fill=_blend(top_c, (255, 255, 255), 0.16), width=1)
        city_lbl = self._truncate_text(draw, city, self.font_bold_sm, 86)
        draw.text((6, 3), city_lbl, font=self.font_bold_sm, fill=(248, 250, 252))
        t_str = dt.strftime("%H:%M")
        tw = self._text_width(draw, t_str, self.font_mono)
        draw.text((WIDTH - 6 - tw, 4), t_str, font=self.font_mono, fill=(210, 226, 248))

        # Main hero section (y = 22..96)
        self._draw_weather_icon(draw, icon_key, cx=33, cy=50, size=44)

        if ok:
            temp_str = _fmt_temp(_get_field(weather, "temp_c", None))
            feels_str = f"Ощущ. {_fmt_temp(_get_field(weather, 'feels_like_c', None))}"
        else:
            temp_str = "--°"
            feels_str = "Нет данных"

        temp_font = self.font_bold_huge
        if self._text_width(draw, temp_str, temp_font) > 68:
            temp_font = self.font_bold_xl
        tx_w = self._text_width(draw, temp_str, temp_font)
        tx_x = max(62, int(WIDTH - 6 - tx_w))
        draw.text((tx_x + 1, 25), temp_str, font=temp_font, fill=(10, 15, 28))
        draw.text((tx_x, 24), temp_str, font=temp_font, fill=(255, 255, 255))

        fl_trunc = self._truncate_text(draw, feels_str, self.font_reg_sm, 68)
        fl_w = self._text_width(draw, fl_trunc, self.font_reg_sm)
        draw.text((WIDTH - 6 - fl_w, 60), fl_trunc, font=self.font_reg_sm, fill=(216, 232, 250))

        # Condition label centered with drop shadow (y = 78..95)
        cond_text = condition if ok else (err_msg or "Загрузка погоды...")
        cond_clip = self._truncate_text(draw, cond_text, self.font_bold_md, WIDTH - 12)
        cw = self._text_width(draw, cond_clip, self.font_bold_md)
        cx_lbl = int((WIDTH - cw) // 2)
        draw.text((cx_lbl + 1, 80), cond_clip, font=self.font_bold_md, fill=(10, 14, 24))
        draw.text((cx_lbl, 79), cond_clip, font=self.font_bold_md, fill=(248, 250, 252))

        card_bg = _blend(bot_c, (9, 14, 26), 0.68)
        card_bd = _blend(mid_c, (255, 255, 255), 0.18)

        # Min / Max pill (y = 99..120)
        draw.rounded_rectangle([6, 99, WIDTH - 7, 120], radius=6, fill=card_bg, outline=card_bd, width=1)
        tmin = _fmt_temp(_get_field(weather, "temp_min_c", None)) if ok else "--°"
        tmax = _fmt_temp(_get_field(weather, "temp_max_c", None)) if ok else "--°"
        # Down arrow + Min
        draw.polygon([(14, 107), (20, 107), (17, 113)], fill=(56, 189, 248))
        draw.text((24, 103), f"Мин {tmin}", font=self.font_bold_sm, fill=(186, 230, 253))
        # Up arrow + Max
        max_lbl = f"Макс {tmax}"
        mw = self._text_width(draw, max_lbl, self.font_bold_sm)
        mx = WIDTH - 12 - mw
        draw.polygon([(mx - 7, 107), (mx - 10, 113), (mx - 4, 113)], fill=(251, 191, 36))
        draw.text((mx, 103), max_lbl, font=self.font_bold_sm, fill=(254, 240, 138))

        # Humidity & Wind badges (y = 124..152)
        hum = _get_field(weather, "humidity", None)
        wind = _get_field(weather, "wind_kmh", None)
        hum_val = f"{int(round(float(hum)))}%" if (ok and hum is not None) else "--%"
        wind_val = f"{float(wind):.0f} км/ч" if (ok and wind is not None) else "--"

        # Left card: Humidity
        draw.rounded_rectangle([6, 124, 65, 152], radius=6, fill=card_bg, outline=card_bd, width=1)
        # Droplet icon
        draw.polygon([(14, 129), (11, 135), (17, 135)], fill=(56, 189, 248))
        draw.ellipse([11, 133, 17, 139], fill=(56, 189, 248))
        draw.text((21, 127), "ВЛАЖН", font=self.font_reg_xs, fill=(148, 176, 208))
        draw.text((21, 137), hum_val, font=self.font_bold_md, fill=(240, 249, 255))

        # Right card: Wind
        draw.rounded_rectangle([69, 124, WIDTH - 7, 152], radius=6, fill=card_bg, outline=card_bd, width=1)
        # Wind wave lines
        draw.line([(74, 131), (82, 131)], fill=(52, 211, 153), width=1)
        draw.line([(74, 134), (84, 134)], fill=(52, 211, 153), width=1)
        draw.line([(74, 137), (80, 137)], fill=(52, 211, 153), width=1)
        draw.text((87, 127), "ВЕТЕР", font=self.font_reg_xs, fill=(148, 176, 208))
        wv_clip = self._truncate_text(draw, wind_val, self.font_bold_sm, 44)
        draw.text((83, 138), wv_clip, font=self.font_bold_sm, fill=(236, 253, 245))

        # Hourly forecast strip (y = 157..235)
        draw.rounded_rectangle([5, 157, WIDTH - 6, 235], radius=7, fill=card_bg, outline=card_bd, width=1)
        draw.text((11, 160), "ПОЧАСОВОЙ ПРОГНОЗ", font=self.font_reg_xs, fill=(148, 186, 224))

        hourly_raw = _get_field(weather, "hourly", []) or []
        items = list(hourly_raw)[:4]
        if items:
            ncols = len(items)
            col_w = (WIDTH - 14) / ncols
            for idx, entry in enumerate(items):
                try:
                    h_lbl, h_temp, h_icon = entry[0], entry[1], entry[2]
                except Exception:
                    continue
                x_center = int(round(7 + (idx + 0.5) * col_w))
                if idx > 0:
                    sep_x = int(round(7 + idx * col_w))
                    draw.line([(sep_x, 174), (sep_x, 229)], fill=_blend(card_bg, (255, 255, 255), 0.10), width=1)
                hh_txt = str(h_lbl)[:5]
                hw = self._text_width(draw, hh_txt, self.font_mono_sm)
                draw.text((x_center - hw / 2, 174), hh_txt, font=self.font_mono_sm, fill=(186, 210, 236))

                self._draw_weather_icon(draw, str(h_icon), cx=x_center, cy=200, size=18)

                ht_txt = _fmt_temp(h_temp)
                htw = self._text_width(draw, ht_txt, self.font_bold_sm)
                draw.text((x_center - htw / 2, 216), ht_txt, font=self.font_bold_sm, fill=(248, 250, 252))
        else:
            msg = "Ожидание прогноза..." if not ok else "Нет почасовых данных"
            mw = self._text_width(draw, msg, self.font_reg_sm)
            draw.text(((WIDTH - mw) // 2, 195), msg, font=self.font_reg_sm, fill=(148, 163, 184))

        return canvas

    def render_weather_loop_frames(
        self,
        weather: Any,
        frames: int = 4,
        delay_ms: int = 250,
    ) -> list[tuple[bytes, int]]:
        """Render stock-flash RGB565 loop frames for the weather widget."""
        out: list[tuple[bytes, int]] = []
        base_now = datetime.datetime.now()
        for i in range(max(1, int(frames))):
            img = self.render_weather(weather, now=base_now)
            out.append((image_to_rgb565(img), int(delay_ms)))
        return out

    # ------------------------------------------------------------------
    # 2. Cyber Clock + FX / Crypto Rates Renderer
    # ------------------------------------------------------------------

    def render_clock_rates(
        self,
        rates: Any,
        battery: int | None = None,
        weather: Any = None,
        now: datetime.datetime | None = None,
    ) -> Image.Image:
        """Render a cyber-minimalist vertical clock + FX & Crypto ticker screen."""
        dt = now or datetime.datetime.now()
        canvas = self._make_gradient((8, 11, 20), (14, 21, 38))
        draw = ImageDraw.Draw(canvas)

        # Top status strip (y = 0..17)
        draw.rectangle([0, 0, WIDTH - 1, 17], fill=(11, 16, 28))
        draw.line([(0, 17), (WIDTH - 1, 17)], fill=(28, 42, 68), width=1)

        if weather is not None and bool(_get_field(weather, "ok", False)):
            ic = str(_get_field(weather, "icon_key", "cloud") or "cloud")
            self._draw_weather_icon(draw, ic, cx=12, cy=9, size=14)
            t_txt = _fmt_temp(_get_field(weather, "temp_c", None))
            draw.text((23, 3), t_txt, font=self.font_bold_sm, fill=(186, 230, 253))
        else:
            draw.text((6, 3), "S75 PRO", font=self.font_bold_sm, fill=(56, 189, 248))

        self._draw_mini_battery(draw, right_x=WIDTH - 5, y=4, battery=battery)

        # Giant Clock Card (y = 21..94)
        draw.rounded_rectangle([5, 21, WIDTH - 6, 94], radius=8, fill=(14, 20, 35), outline=(34, 52, 86), width=1)
        draw.line([(14, 21), (WIDTH - 15, 21)], fill=(56, 189, 248), width=2)

        hhmm = dt.strftime("%H:%M")
        ss = dt.strftime(":%S")
        w_hm = self._text_width(draw, hhmm, self.font_mono_huge)
        w_ss = self._text_width(draw, ss, self.font_mono_lg)
        total_tw = w_hm + w_ss + 1
        x_start = max(9, int((WIDTH - total_tw) // 2))
        # Subtle cyan shadow
        draw.text((x_start + 1, 28), hhmm, font=self.font_mono_huge, fill=(14, 64, 96))
        draw.text((x_start, 27), hhmm, font=self.font_mono_huge, fill=(248, 250, 252))
        draw.text((x_start + w_hm + 1, 41), ss, font=self.font_mono_lg, fill=(56, 189, 248))

        # Date + Russian weekday
        wd_name = _RU_WEEKDAYS_FULL[dt.weekday()]
        mon_name = _RU_MONTHS[dt.month]
        date_str = f"{wd_name}, {dt.day} {mon_name}"
        if self._text_width(draw, date_str, self.font_artist) > WIDTH - 20:
            date_str = f"{_RU_WEEKDAYS[dt.weekday()]}, {dt.day} {mon_name} {dt.year}"
        date_str = self._truncate_text(draw, date_str, self.font_artist, WIDTH - 20)
        dw = self._text_width(draw, date_str, self.font_artist)
        draw.text(((WIDTH - dw) // 2, 65), date_str, font=self.font_artist, fill=(148, 197, 255))

        # Minute progress hairline at bottom of clock card
        bar_x0, bar_x1 = 13, WIDTH - 14
        draw.rounded_rectangle([bar_x0, 86, bar_x1, 89], radius=1, fill=(24, 34, 56))
        sec_ratio = max(0.0, min(1.0, (dt.second + dt.microsecond / 1e6) / 60.0))
        if sec_ratio > 0:
            fx = bar_x0 + max(2, int(round((bar_x1 - bar_x0) * sec_ratio)))
            draw.rounded_rectangle([bar_x0, 86, fx, 89], radius=1, fill=(34, 211, 238))

        # FX & Crypto Ticker Cards (y = 99..232)
        rates_ok = bool(_get_field(rates, "ok", False))
        usd_rub = _get_field(rates, "usd_rub", None)
        eur_rub = _get_field(rates, "eur_rub", None)
        btc_usd = _get_field(rates, "btc_usd", None)
        eth_usd = _get_field(rates, "eth_usd", None)
        btc_chg = _get_field(rates, "btc_change_24h", None)
        eth_chg = _get_field(rates, "eth_change_24h", None)

        def _draw_fiat_card(y0: int, sym: str, sub: str, val: Any, stripe: tuple[int, int, int]) -> None:
            y1 = y0 + 30
            draw.rounded_rectangle([5, y0, WIDTH - 6, y1], radius=6, fill=(15, 22, 37), outline=(30, 44, 70), width=1)
            draw.rounded_rectangle([8, y0 + 5, 11, y1 - 5], radius=1, fill=stripe)
            draw.text((16, y0 + 4), sym, font=self.font_bold_md, fill=(241, 245, 249))
            draw.text((16, y0 + 17), sub, font=self.font_reg_xs, fill=(100, 116, 139))
            fv = _fmt_fiat(val)
            v_str = f"{fv} ₽" if fv != "—" else "—"
            vw = self._text_width(draw, v_str, self.font_mono_lg)
            draw.text((WIDTH - 11 - vw, y0 + 8), v_str, font=self.font_mono_lg, fill=(248, 250, 252))

        def _draw_crypto_card(
            y0: int,
            sym: str,
            val: Any,
            chg: Any,
            stripe: tuple[int, int, int],
        ) -> None:
            y1 = y0 + 31
            draw.rounded_rectangle([5, y0, WIDTH - 6, y1], radius=6, fill=(15, 22, 37), outline=(30, 44, 70), width=1)
            draw.rounded_rectangle([8, y0 + 5, 11, y1 - 5], radius=1, fill=stripe)
            draw.text((16, y0 + 3), sym, font=self.font_bold_md, fill=stripe)

            p_str = _fmt_crypto_usd(val)
            draw.text((16, y0 + 16), p_str, font=self.font_mono_sm, fill=(241, 245, 249))

            if chg is not None and p_str != "—":
                try:
                    c_val = float(chg)
                    up = c_val >= 0.0
                    sign = "+" if up else ""
                    chg_txt = f"{sign}{c_val:.1f}%"
                    bg_c = (14, 54, 40) if up else (64, 18, 28)
                    fg_c = (52, 211, 153) if up else (248, 113, 113)
                    bd_c = (16, 185, 129) if up else (239, 68, 68)
                except Exception:
                    chg_txt, bg_c, fg_c, bd_c = "0.0%", (30, 41, 59), (148, 163, 184), (51, 65, 85)
            else:
                chg_txt, bg_c, fg_c, bd_c = "—", (24, 32, 48), (100, 116, 139), (51, 65, 85)

            cw = int(self._text_width(draw, chg_txt, self.font_mono_sm)) + 10
            bx0 = WIDTH - 10 - cw
            draw.rounded_rectangle([bx0, y0 + 8, WIDTH - 10, y0 + 23], radius=4, fill=bg_c, outline=bd_c, width=1)
            draw.text((bx0 + 5, y0 + 11), chg_txt, font=self.font_mono_sm, fill=fg_c)

        _draw_fiat_card(99, "USD", "/ RUB", usd_rub, (56, 189, 248))
        _draw_fiat_card(132, "EUR", "/ RUB", eur_rub, (129, 140, 248))
        _draw_crypto_card(165, "BTC", btc_usd, btc_chg, (251, 191, 36))
        _draw_crypto_card(199, "ETH", eth_usd, eth_chg, (167, 139, 250))

        if not rates_ok:
            err = str(_get_field(rates, "error", "") or "Загрузка курсов...")
            foot = self._truncate_text(draw, err, self.font_reg_xs, WIDTH - 12)
            fw = self._text_width(draw, foot, self.font_reg_xs)
            draw.text(((WIDTH - fw) // 2, 231), foot, font=self.font_reg_xs, fill=(148, 163, 184))

        return canvas

    def render_clock_rates_loop_frames(
        self,
        rates: Any,
        battery: int | None = None,
        weather: Any = None,
        frames: int = 4,
        delay_ms: int = 250,
    ) -> list[tuple[bytes, int]]:
        """Render stock-flash RGB565 loop frames for the Clock & Market Rates widget."""
        out: list[tuple[bytes, int]] = []
        base_now = datetime.datetime.now()
        step_sec = max(0.0, int(delay_ms) / 1000.0)
        for i in range(max(1, int(frames))):
            dt = base_now + datetime.timedelta(seconds=i * step_sec)
            img = self.render_clock_rates(rates, battery=battery, weather=weather, now=dt)
            out.append((image_to_rgb565(img), int(delay_ms)))
        return out

    # ------------------------------------------------------------------
    # 3. Full-Screen Audio Spectrum Visualizer Renderer
    # ------------------------------------------------------------------

    def render_visualizer(
        self,
        media: Any,
        bars: Sequence[float] | None,
        theme: str = "cyber",
        phase: float = 0.0,
    ) -> Image.Image:
        """Render full-screen 135x240 audio spectrum with peak-hold caps and track header."""
        themes: dict[str, dict[str, tuple[int, int, int]]] = {
            "cyber": {
                "bg_top": (6, 10, 22),
                "bg_bot": (13, 22, 42),
                "c_lo": (14, 165, 233),
                "c_mid": (56, 189, 248),
                "c_hi": (236, 72, 153),
                "peak": (248, 250, 252),
                "grid": (22, 34, 58),
            },
            "fire": {
                "bg_top": (18, 7, 7),
                "bg_bot": (36, 13, 6),
                "c_lo": (185, 28, 28),
                "c_mid": (249, 115, 22),
                "c_hi": (253, 224, 71),
                "peak": (255, 251, 235),
                "grid": (46, 20, 14),
            },
            "matrix": {
                "bg_top": (4, 14, 8),
                "bg_bot": (8, 26, 15),
                "c_lo": (5, 150, 105),
                "c_mid": (34, 197, 94),
                "c_hi": (190, 242, 100),
                "peak": (236, 253, 245),
                "grid": (14, 42, 24),
            },
            "synthwave": {
                "bg_top": (18, 8, 34),
                "bg_bot": (34, 12, 54),
                "c_lo": (139, 92, 246),
                "c_mid": (236, 72, 153),
                "c_hi": (34, 211, 238),
                "peak": (253, 242, 248),
                "grid": (46, 22, 68),
            },
        }
        pal = themes.get((theme or "cyber").lower(), themes["cyber"])
        canvas = self._make_gradient(pal["bg_top"], pal["bg_bot"])
        draw = ImageDraw.Draw(canvas)

        has_session = bool(_get_field(media, "has_session", False))
        is_playing = bool(_get_field(media, "is_playing", False))
        title = str(_get_field(media, "title", "") or ("Нет трека" if not has_session else "Media")).strip()
        artist = str(_get_field(media, "artist", "") or ("Аудио-визуализатор" if not has_session else "")).strip()
        cover_img = _get_field(media, "cover_img", None) if has_session else None
        pos = float(_get_field(media, "position_sec", 0.0) or 0.0)
        dur = float(_get_field(media, "duration_sec", 0.0) or 0.0)

        # Header card (y = 4..48)
        hdr_bg = _blend(pal["bg_top"], (255, 255, 255), 0.06)
        hdr_bd = _blend(pal["c_mid"], (30, 41, 59), 0.55)
        draw.rounded_rectangle([4, 4, WIDTH - 5, 48], radius=8, fill=hdr_bg, outline=hdr_bd, width=1)

        self._draw_mini_thumb(canvas, draw, x=9, y=8, size=36, cover_img=cover_img, accent=pal["c_mid"], is_playing=is_playing, phase=phase)

        scroll_px = int(max(0.0, float(phase)) * 22.0)
        self._draw_box_marquee(
            canvas, title, x0=50, y=9, box_w=76, height=17, font=self.font_bold_md, fill=(248, 250, 252), phase_px=scroll_px
        )
        self._draw_box_marquee(
            canvas, artist or "Live Audio", x0=50, y=27, box_w=76, height=15, font=self.font_reg_sm, fill=_blend((180, 196, 220), pal["c_mid"], 0.35), phase_px=scroll_px
        )

        # Spectrum frame & subtle cyber grid (y = 54..214)
        spec_top = 56
        spec_bot = 214
        spec_h = spec_bot - spec_top
        for gy in range(spec_top + 12, spec_bot, 22):
            draw.line([(6, gy), (WIDTH - 7, gy)], fill=pal["grid"], width=1)
        draw.line([(6, spec_bot + 1), (WIDTH - 7, spec_bot + 1)], fill=_blend(pal["c_mid"], pal["bg_bot"], 0.45), width=1)

        raw_bars = [max(0.0, min(1.0, float(b))) for b in (bars or [0.08] * 16)]
        if not raw_bars:
            raw_bars = [0.06] * 16
        n_bars = len(raw_bars)

        # Update stateful smooth peak-hold caps
        if len(self._vis_peaks) != n_bars:
            self._vis_peaks = list(raw_bars)
        else:
            for i, v in enumerate(raw_bars):
                self._vis_peaks[i] = max(v, self._vis_peaks[i] - 0.032)

        margin_x = 6
        avail_w = WIDTH - margin_x * 2
        gap = 2 if n_bars <= 18 else 1
        bar_w = max(2, (avail_w - gap * (n_bars - 1)) // n_bars)
        used_w = n_bars * bar_w + (n_bars - 1) * gap
        x_start = (WIDTH - used_w) // 2

        seg_h = 4
        seg_gap = 2
        seg_step = seg_h + seg_gap
        max_segs = max(1, spec_h // seg_step)

        for i, val in enumerate(raw_bars):
            bx0 = x_start + i * (bar_w + gap)
            bx1 = bx0 + bar_w - 1
            lit_segs = int(round(val * max_segs))
            if is_playing and lit_segs < 1:
                lit_segs = 1

            for s_idx in range(lit_segs):
                frac = s_idx / max(1, max_segs - 1)
                if frac < 0.55:
                    col = _blend(pal["c_lo"], pal["c_mid"], frac / 0.55)
                else:
                    col = _blend(pal["c_mid"], pal["c_hi"], (frac - 0.55) / 0.45)
                sy1 = spec_bot - s_idx * seg_step
                sy0 = max(spec_top, sy1 - seg_h + 1)
                draw.rectangle([bx0, sy0, bx1, sy1], fill=col)

            # Floating peak-hold cap
            pk = self._vis_peaks[i]
            pk_seg = min(max_segs - 1, max(0, int(round(pk * (max_segs - 1)))))
            if pk > 0.03:
                py1 = spec_bot - pk_seg * seg_step
                py0 = max(spec_top, py1 - 2)
                draw.rectangle([bx0, py0, bx1, py1], fill=pal["peak"])

            # Soft mirrored reflection below baseline (y = 216..226)
            refl_h = max(1, min(10, int(round(val * 10))))
            refl_col = _blend(pal["bg_bot"], pal["c_lo"], 0.35)
            draw.rectangle([bx0, spec_bot + 3, bx1, spec_bot + 3 + refl_h], fill=refl_col)

        # Bottom mini track progress bar (y = 231..235)
        draw.rounded_rectangle([8, 231, WIDTH - 9, 235], radius=2, fill=pal["grid"])
        if has_session and dur > 0.0:
            ratio = max(0.0, min(1.0, pos / dur))
            if ratio > 0:
                fx = 8 + max(3, int(round((WIDTH - 17) * ratio)))
                draw.rounded_rectangle([8, 231, fx, 235], radius=2, fill=pal["c_mid"])
        else:
            # Subtle ambient pulse sweep when idle
            sweep_x = 8 + int((0.5 + 0.5 * math.sin(phase * 1.8)) * (WIDTH - 42))
            draw.rounded_rectangle([sweep_x, 231, sweep_x + 24, 235], radius=2, fill=_blend(pal["bg_bot"], pal["c_mid"], 0.6))

        return canvas

    # ------------------------------------------------------------------
    # 4. Pomodoro / Stopwatch Renderer
    # ------------------------------------------------------------------

    def render_pomodoro(
        self,
        snap: Any,
        now: datetime.datetime | None = None,
    ) -> Image.Image:
        """Render a 135x240 Pomodoro timer & stopwatch with circular progress ring."""
        dt = now or datetime.datetime.now()
        mode = str(_get_field(snap, "mode", "work") or "work").lower()
        running = bool(_get_field(snap, "running", False))
        rem_sec = max(0.0, float(_get_field(snap, "remaining_sec", 1500.0) or 0.0))
        tot_sec = max(1.0, float(_get_field(snap, "total_sec", 1500.0) or 1500.0))
        elap_sec = max(0.0, float(_get_field(snap, "elapsed_sec", 0.0) or 0.0))
        completed = max(0, int(_get_field(snap, "completed_sessions", 0) or 0))
        flash = bool(_get_field(snap, "finished_flash", False))

        mode_cfg: dict[str, tuple[str, tuple[int, int, int], tuple[int, int, int]]] = {
            "work": ("ФОКУС", (244, 63, 94), (62, 14, 28)),
            "focus": ("ФОКУС", (244, 63, 94), (62, 14, 28)),
            "short_break": ("ПЕРЕРЫВ", (52, 211, 153), (10, 48, 38)),
            "short": ("ПЕРЕРЫВ", (52, 211, 153), (10, 48, 38)),
            "long_break": ("ОТДЫХ", (56, 189, 248), (12, 38, 62)),
            "long": ("ОТДЫХ", (56, 189, 248), (12, 38, 62)),
            "stopwatch": ("СЕКУНДОМЕР", (167, 139, 250), (36, 20, 68)),
        }
        pill_label, accent, tint = mode_cfg.get(mode, mode_cfg["work"])

        top_bg = _blend((10, 13, 22), accent, 0.34 if flash else 0.14)
        bot_bg = _blend((9, 12, 20), tint, 0.55 if flash else 0.25)
        canvas = self._make_gradient(top_bg, bot_bg)
        draw = ImageDraw.Draw(canvas)

        if flash:
            draw.rounded_rectangle([1, 1, WIDTH - 2, HEIGHT - 2], radius=8, outline=accent, width=2)

        # Top mini bar (y = 3..18)
        draw.text((7, 4), dt.strftime("%H:%M"), font=self.font_mono, fill=(210, 224, 244))
        state_txt = "ГОТОВО!" if flash else ("ИДЁТ" if running else "ПАУЗА")
        st_col = accent if (running or flash) else (148, 163, 184)
        sw = self._text_width(draw, state_txt, self.font_bold_sm)
        draw.ellipse([WIDTH - 16 - sw, 7, WIDTH - 11 - sw, 12], fill=st_col)
        draw.text((WIDTH - 7 - sw, 4), state_txt, font=self.font_bold_sm, fill=st_col)

        # Phase pill (y = 22..42)
        pw = int(self._text_width(draw, pill_label, self.font_bold_sm)) + 20
        px0 = (WIDTH - pw) // 2
        draw.rounded_rectangle(
            [px0, 22, px0 + pw, 41],
            radius=9,
            fill=_blend((14, 18, 30), accent, 0.26),
            outline=accent,
            width=1,
        )
        draw.text((px0 + 10, 25), pill_label, font=self.font_bold_sm, fill=(248, 250, 252))

        # Large glowing circular progress ring (102x102 centered at 67, 102)
        cx, cy = WIDTH // 2, 102
        r = 50
        ring_box = [cx - r, cy - r, cx + r, cy + r]
        # Outer halo
        halo_col = _blend((16, 22, 36), accent, 0.50 if (running or flash) else 0.22)
        draw.ellipse([cx - r - 3, cy - r - 3, cx + r + 3, cy + r + 3], outline=halo_col, width=2)
        # Base dark track
        draw.ellipse(ring_box, fill=(14, 19, 32), outline=(30, 41, 59), width=7)

        if mode == "stopwatch":
            progress = (elap_sec % 60.0) / 60.0
            disp_sec = elap_sec
        else:
            progress = max(0.0, min(1.0, rem_sec / tot_sec))
            disp_sec = rem_sec

        sweep_deg = progress * 360.0
        if sweep_deg >= 1.0:
            draw.arc(ring_box, start=-90, end=-90 + sweep_deg, fill=accent, width=7)
            # Glowing tip indicator at end of progress arc
            ang = math.radians(-90.0 + sweep_deg)
            tip_r = r - 3.5
            tx = cx + math.cos(ang) * tip_r
            ty = cy + math.sin(ang) * tip_r
            draw.ellipse([tx - 3, ty - 3, tx + 3, ty + 3], fill=(255, 255, 255))

        # Centered MM:SS inside circle
        time_txt = _fmt_time(disp_sec)
        t_font = self.font_mono_xl if len(time_txt) <= 5 else self.font_mono_lg
        tw = self._text_width(draw, time_txt, t_font)
        draw.text((cx - tw / 2, cy - 15), time_txt, font=t_font, fill=(248, 250, 252))

        sub_txt = "ВРЕМЯ ВЫШЛО" if flash else ("АКТИВНО" if running else "ОЖИДАНИЕ")
        sub_w = self._text_width(draw, sub_txt, self.font_reg_xs)
        draw.text((cx - sub_w / 2, cy + 14), sub_txt, font=self.font_reg_xs, fill=accent if (running or flash) else (148, 163, 184))

        # Completed sessions card (y = 164..210)
        draw.rounded_rectangle([7, 164, WIDTH - 8, 210], radius=8, fill=(14, 20, 34), outline=(32, 44, 68), width=1)
        draw.text((14, 168), "СЕССИИ ФОКУСА", font=self.font_reg_xs, fill=(148, 163, 184))
        cnt_txt = f"×{completed}"
        cw = self._text_width(draw, cnt_txt, self.font_bold_sm)
        draw.text((WIDTH - 14 - cw, 167), cnt_txt, font=self.font_bold_sm, fill=accent)

        # Draw 4 cycle tomato/session dots
        cycle_done = completed % 4 if (completed == 0 or completed % 4 != 0) else 4
        dot_y = 193
        spacing = 24
        x0_dots = WIDTH // 2 - int(1.5 * spacing)
        for i in range(4):
            dx = x0_dots + i * spacing
            if i < cycle_done:
                draw.ellipse([dx - 7, dot_y - 7, dx + 7, dot_y + 7], fill=(244, 63, 94), outline=(253, 164, 175), width=1)
                # Little green tomato stem leaf
                draw.line([(dx - 2, dot_y - 8), (dx + 2, dot_y - 8)], fill=(52, 211, 153), width=2)
            else:
                draw.ellipse([dx - 6, dot_y - 6, dx + 6, dot_y + 6], fill=(22, 30, 48), outline=(56, 70, 96), width=1)

        # Footer info (y = 217..235)
        if mode == "stopwatch":
            foot_txt = "Прямой отсчёт"
        else:
            mins_total = max(1, int(round(tot_sec / 60.0)))
            foot_txt = f"Таймер: {mins_total} мин"
        fw = self._text_width(draw, foot_txt, self.font_reg_sm)
        draw.text(((WIDTH - fw) // 2, 220), foot_txt, font=self.font_reg_sm, fill=(148, 163, 184))

        return canvas

    # ------------------------------------------------------------------
    # 5. All-In-One Combo Dashboard Renderer
    # ------------------------------------------------------------------

    def render_combo_dashboard(
        self,
        media: Any,
        telemetry: Any,
        weather: Any,
        battery: int | None = None,
        phase: float = 0.0,
    ) -> Image.Image:
        """Render an all-in-one compact live cockpit: Clock + Weather + PC Stats + Now Playing."""
        dt = datetime.datetime.now()
        canvas = self._make_gradient((8, 12, 22), (14, 20, 36))
        draw = ImageDraw.Draw(canvas)

        # --- TOP SECTION: Time + Weather + Battery (y = 4..54) ---
        draw.rounded_rectangle([4, 4, WIDTH - 5, 54], radius=7, fill=(14, 20, 35), outline=(34, 52, 84), width=1)
        draw.line([(12, 4), (WIDTH - 13, 4)], fill=(56, 189, 248), width=2)

        hhmm = dt.strftime("%H:%M")
        draw.text((10, 8), hhmm, font=self.font_mono_xl, fill=(248, 250, 252))
        date_short = f"{_RU_WEEKDAYS[dt.weekday()]}, {dt.day:02d}.{dt.month:02d}"
        draw.text((11, 36), date_short, font=self.font_reg_sm, fill=(148, 186, 228))

        # Top-right battery
        self._draw_mini_battery(draw, right_x=WIDTH - 9, y=9, battery=battery)

        # Bottom-right mini weather
        if weather is not None and bool(_get_field(weather, "ok", False)):
            w_ic = str(_get_field(weather, "icon_key", "partly_cloudy") or "partly_cloudy")
            self._draw_weather_icon(draw, w_ic, cx=87, cy=38, size=16)
            wt_txt = _fmt_temp(_get_field(weather, "temp_c", None))
            draw.text((99, 31), wt_txt, font=self.font_bold_md, fill=(254, 240, 138))
        else:
            draw.text((86, 33), "--°", font=self.font_bold_sm, fill=(100, 116, 139))

        # --- MIDDLE SECTION: Compact CPU / GPU / RAM Live Bars (y = 59..164) ---
        draw.rounded_rectangle([4, 59, WIDTH - 5, 164], radius=7, fill=(14, 20, 35), outline=(30, 44, 70), width=1)
        draw.text((10, 62), "СИСТЕМА ПК", font=self.font_reg_xs, fill=(148, 163, 184))
        pulse_col = (34, 211, 238) if (int(phase * 2) % 2 == 0) else (16, 185, 129)
        draw.ellipse([WIDTH - 14, 64, WIDTH - 9, 69], fill=pulse_col)

        cpu_pct = float(_get_field(telemetry, "cpu_percent", 0.0) or 0.0)
        ram_pct = float(_get_field(telemetry, "ram_percent", 0.0) or 0.0)
        ram_used = float(_get_field(telemetry, "ram_used_gb", 0.0) or 0.0)
        ram_tot = float(_get_field(telemetry, "ram_total_gb", 0.0) or 0.0)
        gpu_ok = bool(_get_field(telemetry, "gpu_available", False)) and _get_field(telemetry, "gpu_percent", None) is not None
        gpu_pct = float(_get_field(telemetry, "gpu_percent", 0.0) or 0.0) if gpu_ok else 0.0
        gpu_temp = _get_field(telemetry, "gpu_temp_c", None) if gpu_ok else None
        down_kbps = float(_get_field(telemetry, "net_down_kbps", 0.0) or 0.0)
        up_kbps = float(_get_field(telemetry, "net_up_kbps", 0.0) or 0.0)

        def _draw_compact_bar(y0: int, label: str, val_txt: str, pct: float, col: tuple[int, int, int]) -> None:
            draw.text((10, y0), label, font=self.font_bold_sm, fill=(203, 213, 225))
            vw = self._text_width(draw, val_txt, self.font_mono_sm)
            draw.text((WIDTH - 10 - vw, y0 + 1), val_txt, font=self.font_mono_sm, fill=col)
            bx0, bx1 = 10, WIDTH - 10
            by0, by1 = y0 + 14, y0 + 19
            draw.rounded_rectangle([bx0, by0, bx1, by1], radius=2, fill=(26, 36, 56))
            clamped = max(0.0, min(100.0, pct))
            if clamped > 0.0:
                fx = bx0 + max(3, int(round((bx1 - bx0) * (clamped / 100.0))))
                draw.rounded_rectangle([bx0, by0, fx, by1], radius=2, fill=col)

        _draw_compact_bar(75, "CPU", f"{cpu_pct:.0f}%", cpu_pct, self._usage_color(cpu_pct, (56, 189, 248)))
        if gpu_ok:
            g_str = f"{gpu_pct:.0f}% {float(gpu_temp):.0f}°" if gpu_temp is not None else f"{gpu_pct:.0f}%"
            _draw_compact_bar(99, "GPU", g_str, gpu_pct, self._usage_color(gpu_pct, (251, 191, 36)))
        else:
            _draw_compact_bar(99, "GPU", "N/A", 0.0, (100, 116, 139))
        r_str = f"{ram_used:.0f}/{ram_tot:.0f}G {ram_pct:.0f}%" if ram_tot > 0 else f"{ram_pct:.0f}%"
        _draw_compact_bar(123, "RAM", r_str, ram_pct, self._usage_color(ram_pct, (167, 139, 250)))

        # Micro NET line (y = 148..161)
        draw.line([(10, 146), (WIDTH - 10, 146)], fill=(25, 36, 56), width=1)
        draw.text((10, 150), f"↓{_fmt_rate(down_kbps)}", font=self.font_mono_sm, fill=(34, 211, 238))
        up_s = f"↑{_fmt_rate(up_kbps)}"
        uw = self._text_width(draw, up_s, self.font_mono_sm)
        draw.text((WIDTH - 10 - uw, 150), up_s, font=self.font_mono_sm, fill=(244, 114, 182))

        # --- BOTTOM SECTION: Mini Now-Playing Bar (y = 169..236) ---
        has_session = bool(_get_field(media, "has_session", False))
        is_playing = bool(_get_field(media, "is_playing", False))
        cover_img = _get_field(media, "cover_img", None) if has_session else None
        accent = _sample_accent(cover_img) if has_session else (56, 189, 248)
        np_bg = _blend((14, 20, 35), accent, 0.14 if has_session else 0.04)
        np_bd = _blend((32, 46, 74), accent, 0.55 if has_session else 0.15)
        draw.rounded_rectangle([4, 169, WIDTH - 5, 236], radius=7, fill=np_bg, outline=np_bd, width=1)

        self._draw_mini_thumb(canvas, draw, x=9, y=176, size=40, cover_img=cover_img, accent=accent, is_playing=is_playing, phase=phase)

        app_name = str(_get_field(media, "app_name", "") or "Плеер")
        if has_session:
            state_lbl = f"{'PLAY' if is_playing else 'PAUSE'} · {app_name}"
            title = str(_get_field(media, "title", "") or app_name).strip()
            artist = str(_get_field(media, "artist", "") or app_name).strip()
        else:
            state_lbl = "IDLE"
            title = "Нет медиа"
            artist = "Запустите плеер"

        st_clip = self._truncate_text(draw, state_lbl, self.font_reg_xs, 72)
        draw.text((54, 174), st_clip, font=self.font_reg_xs, fill=accent if is_playing else (148, 163, 184))

        scroll_px = int(max(0.0, float(phase)) * 20.0)
        self._draw_box_marquee(
            canvas, title, x0=54, y=187, box_w=72, height=16, font=self.font_bold_sm, fill=(248, 250, 252), phase_px=scroll_px
        )
        self._draw_box_marquee(
            canvas, artist, x0=54, y=204, box_w=72, height=14, font=self.font_reg_sm, fill=(165, 184, 210), phase_px=scroll_px
        )

        # Slim playback progress bar (y = 225..229)
        pb_x0, pb_x1 = 9, WIDTH - 10
        draw.rounded_rectangle([pb_x0, 225, pb_x1, 229], radius=2, fill=(26, 36, 56))
        pos = float(_get_field(media, "position_sec", 0.0) or 0.0)
        dur = float(_get_field(media, "duration_sec", 0.0) or 0.0)
        if has_session and dur > 0.0:
            ratio = max(0.0, min(1.0, pos / dur))
            if ratio > 0.0:
                fx = pb_x0 + max(3, int(round((pb_x1 - pb_x0) * ratio)))
                draw.rounded_rectangle([pb_x0, 225, fx, 229], radius=2, fill=accent)

        return canvas
