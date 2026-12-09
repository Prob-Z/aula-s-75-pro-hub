"""100% Russian interactive on-screen menu controlled by the AULA S75 Pro rotary knob."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw, ImageFont

WIDTH = 135
HEIGHT = 240

_FONT_BOLD_CANDIDATES = (
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    "segoeuib.ttf",
    "arialbd.ttf",
)
_FONT_REG_CANDIDATES = (
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    "segoeui.ttf",
    "arial.ttf",
)

_VISIBLE_ROWS = 6
_ROW_H = 29
_LIST_Y0 = 36

_MODE_LABELS_RU: dict[str, str] = {
    "player": "Плеер",
    "visualizer": "Эквалайзер",
    "weather": "Погода",
    "rates": "Часы/курсы",
    "telemetry": "ПК монитор",
    "combo": "Комбо",
    "pomodoro": "Помодоро",
    "gif": "Свои GIF",
    "mirror": "Экран ПК",
    "game": "Игра",
}


def _load_font(candidates: tuple[str, ...], size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for path in candidates:
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


@dataclass
class MenuAction:
    """Action returned by ``KnobMenuController.on_event()``."""

    kind: str = "none"
    value: str = ""


@dataclass(frozen=True)
class _MenuItem:
    label: str
    item_kind: str  # "set_mode", "start_game", "submenu", "back", "toggle_carousel", "sync_time", "release_stock", "exit_menu"
    value: str
    icon: str


class KnobMenuController:
    """State machine and 135x240 dark OLED Cyrillic renderer for the keyboard knob menu."""

    def __init__(self) -> None:
        self.active: bool = False
        self.submenu: str = "main"
        self.selected_idx: int = 0
        self.in_knob_game: bool = False

        self._scroll_top: int = 0
        self._main_return_idx: int = 0

        self._font_title = _load_font(_FONT_BOLD_CANDIDATES, 12)
        self._font_item_sel = _load_font(_FONT_BOLD_CANDIDATES, 11)
        self._font_item = _load_font(_FONT_REG_CANDIDATES, 11)
        self._font_pill = _load_font(_FONT_BOLD_CANDIDATES, 9)
        self._font_hint = _load_font(_FONT_REG_CANDIDATES, 9)
        self._font_hint_sm = _load_font(_FONT_REG_CANDIDATES, 8)

    def _get_items(self, *, carousel_on: bool = False) -> list[_MenuItem]:
        if self.submenu == "games":
            return [
                _MenuItem("Роллер-Понг *", "start_game", "roller_pong", "pong"),
                _MenuItem("Арканоид *", "start_game", "arkanoid", "bricks"),
                _MenuItem("Тетрис", "start_game", "tetris", "tetris"),
                _MenuItem("Змейка *", "start_game", "snake", "snake"),
                _MenuItem("2048", "start_game", "2048", "num"),
                _MenuItem("Космос *", "start_game", "invaders", "invader"),
                _MenuItem("< Назад", "back", "main", "back"),
            ]
        if self.submenu == "casino":
            return [
                _MenuItem("Слоты 777 *", "start_game", "casino_slots", "slots"),
                _MenuItem("Рулетка *", "start_game", "casino_roulette", "roulette"),
                _MenuItem("Кости 2D6 *", "start_game", "casino_dice", "dice"),
                _MenuItem("Блэкджек 21 *", "start_game", "casino_blackjack", "cards"),
                _MenuItem("< Назад", "back", "main", "back"),
            ]
        if self.submenu == "settings":
            car_label = f"Карусель: {'ВКЛ' if carousel_on else 'ВЫКЛ'}"
            return [
                _MenuItem(car_label, "toggle_carousel", "", "loop"),
                _MenuItem("Синхр. время", "sync_time", "", "sync"),
                _MenuItem("Сток экран", "release_stock", "", "stock"),
                _MenuItem("< Назад", "back", "main", "back"),
            ]
        return [
            _MenuItem("Плеер", "set_mode", "player", "play"),
            _MenuItem("Эквалайзер", "set_mode", "visualizer", "bars"),
            _MenuItem("Игры  >", "submenu", "games", "game"),
            _MenuItem("Казино  >", "submenu", "casino", "dice"),
            _MenuItem("Погода", "set_mode", "weather", "sun"),
            _MenuItem("Часы и курсы", "set_mode", "rates", "clock"),
            _MenuItem("Комбо экран", "set_mode", "combo", "grid"),
            _MenuItem("ПК монитор", "set_mode", "telemetry", "cpu"),
            _MenuItem("Помодоро", "set_mode", "pomodoro", "timer"),
            _MenuItem("Свои GIF", "set_mode", "gif", "film"),
            _MenuItem("Экран ПК", "set_mode", "mirror", "screen"),
            _MenuItem("Настройки  >", "submenu", "settings", "gear"),
            _MenuItem("Закрыть меню", "exit_menu", "", "close"),
        ]

    def _sync_scroll(self, total_items: int) -> None:
        if total_items <= 0:
            self.selected_idx = 0
            self._scroll_top = 0
            return
        self.selected_idx = max(0, min(self.selected_idx, total_items - 1))
        if total_items <= _VISIBLE_ROWS:
            self._scroll_top = 0
            return
        if self.selected_idx < self._scroll_top:
            self._scroll_top = self.selected_idx
        elif self.selected_idx >= self._scroll_top + _VISIBLE_ROWS:
            self._scroll_top = self.selected_idx - _VISIBLE_ROWS + 1
        max_scroll = max(0, total_items - _VISIBLE_ROWS)
        self._scroll_top = max(0, min(self._scroll_top, max_scroll))

    def open(self, submenu: str = "main") -> None:
        """Open the on-screen menu at the requested submenu."""
        if submenu not in ("main", "games", "casino", "settings"):
            submenu = "main"
        self.active = True
        self.submenu = submenu
        self.selected_idx = 0
        self._scroll_top = 0
        self.in_knob_game = False

    def close(self) -> None:
        """Close the on-screen menu overlay."""
        self.active = False
        self.in_knob_game = False

    def on_event(self, ev: str, *, carousel_on: bool = False) -> MenuAction:
        """Process a knob event ('cw', 'ccw', 'press', 'release') and return a MenuAction."""
        event = str(ev or "").strip().lower()
        if not self.active or event in ("", "release"):
            return MenuAction("none")

        items = self._get_items(carousel_on=carousel_on)
        n = len(items)
        if n == 0:
            return MenuAction("none")

        if event == "cw":
            self.selected_idx = (self.selected_idx + 1) % n
            self._sync_scroll(n)
            return MenuAction("none")

        if event == "ccw":
            self.selected_idx = (self.selected_idx - 1) % n
            self._sync_scroll(n)
            return MenuAction("none")

        if event == "press":
            self._sync_scroll(n)
            item = items[self.selected_idx]

            if item.item_kind == "submenu":
                self._main_return_idx = self.selected_idx
                self.submenu = item.value
                self.selected_idx = 0
                self._scroll_top = 0
                return MenuAction("none")

            if item.item_kind == "back":
                self.submenu = item.value if item.value in ("main", "games", "casino", "settings") else "main"
                back_items = self._get_items(carousel_on=carousel_on)
                self.selected_idx = min(self._main_return_idx, max(0, len(back_items) - 1))
                self._sync_scroll(len(back_items))
                return MenuAction("none")

            if item.item_kind == "set_mode":
                self.active = False
                self.in_knob_game = False
                return MenuAction("set_mode", item.value)

            if item.item_kind == "start_game":
                self.active = False
                self.in_knob_game = True
                return MenuAction("start_game", item.value)

            if item.item_kind == "toggle_carousel":
                return MenuAction("toggle_carousel")

            if item.item_kind == "sync_time":
                return MenuAction("sync_time")

            if item.item_kind == "release_stock":
                self.active = False
                self.in_knob_game = False
                return MenuAction("release_stock")

            if item.item_kind == "exit_menu":
                self.active = False
                self.in_knob_game = False
                return MenuAction("exit_menu")

        return MenuAction("none")

    @staticmethod
    def _text_w(draw: ImageDraw.ImageDraw, text: str, font: Any) -> int:
        try:
            return int(round(draw.textlength(text, font=font)))
        except Exception:
            box = draw.textbbox((0, 0), text, font=font)
            return int(box[2] - box[0])

    @staticmethod
    def _draw_icon(
        draw: ImageDraw.ImageDraw,
        icon: str,
        x: int,
        y: int,
        color: tuple[int, int, int],
    ) -> None:
        """Draw a crisp 11x11 vector icon (zero emoji fonts, zero missing glyph boxes)."""
        if icon == "play":
            draw.polygon([(x + 2, y + 1), (x + 10, y + 5), (x + 2, y + 9)], fill=color)
        elif icon == "bars":
            draw.rectangle([x + 1, y + 5, x + 3, y + 10], fill=color)
            draw.rectangle([x + 5, y + 2, x + 7, y + 10], fill=color)
            draw.rectangle([x + 9, y + 4, x + 11, y + 10], fill=color)
        elif icon == "sun":
            draw.ellipse([x + 3, y + 3, x + 8, y + 8], fill=color)
            draw.line([(x + 5, y), (x + 5, y + 1)], fill=color)
            draw.line([(x + 5, y + 10), (x + 5, y + 11)], fill=color)
            draw.line([(x, y + 5), (x + 1, y + 5)], fill=color)
            draw.line([(x + 10, y + 5), (x + 11, y + 5)], fill=color)
        elif icon == "clock":
            draw.ellipse([x + 1, y + 1, x + 10, y + 10], outline=color, width=1)
            draw.line([(x + 5, y + 5), (x + 5, y + 3)], fill=color, width=1)
            draw.line([(x + 5, y + 5), (x + 8, y + 6)], fill=color, width=1)
        elif icon == "grid":
            draw.rectangle([x + 1, y + 1, x + 4, y + 4], fill=color)
            draw.rectangle([x + 6, y + 1, x + 10, y + 4], fill=color)
            draw.rectangle([x + 1, y + 6, x + 4, y + 10], fill=color)
            draw.rectangle([x + 6, y + 6, x + 10, y + 10], fill=color)
        elif icon == "cpu":
            draw.rectangle([x + 2, y + 2, x + 8, y + 8], outline=color, width=1)
            draw.rectangle([x + 4, y + 4, x + 6, y + 6], fill=color)
            draw.point(
                [(x + 3, y), (x + 7, y), (x + 3, y + 10), (x + 7, y + 10), (x, y + 3), (x, y + 7), (x + 10, y + 3), (x + 10, y + 7)],
                fill=color,
            )
        elif icon == "timer":
            draw.line([(x + 4, y), (x + 7, y)], fill=color)
            draw.ellipse([x + 1, y + 2, x + 10, y + 11], outline=color, width=1)
            draw.line([(x + 5, y + 6), (x + 8, y + 4)], fill=color)
        elif icon == "film":
            draw.rectangle([x + 1, y + 2, x + 10, y + 9], outline=color, width=1)
            draw.polygon([(x + 4, y + 4), (x + 8, y + 5), (x + 4, y + 7)], fill=color)
        elif icon == "screen":
            draw.rectangle([x + 1, y + 1, x + 10, y + 7], outline=color, width=1)
            draw.line([(x + 5, y + 8), (x + 5, y + 10)], fill=color)
            draw.line([(x + 3, y + 10), (x + 8, y + 10)], fill=color)
        elif icon == "game":
            draw.rounded_rectangle([x, y + 2, x + 11, y + 9], radius=2, outline=color, width=1)
            draw.line([(x + 2, y + 5), (x + 4, y + 5)], fill=color)
            draw.line([(x + 3, y + 4), (x + 3, y + 6)], fill=color)
            draw.point([(x + 8, y + 4), (x + 9, y + 6)], fill=color)
        elif icon == "gear":
            draw.ellipse([x + 3, y + 3, x + 8, y + 8], outline=color, width=1)
            for px, py in ((5, 1), (5, 10), (1, 5), (10, 5), (2, 2), (9, 2), (2, 9), (9, 9)):
                draw.point((x + px, y + py), fill=color)
        elif icon == "close":
            draw.line([(x + 2, y + 2), (x + 9, y + 9)], fill=color, width=2)
            draw.line([(x + 9, y + 2), (x + 2, y + 9)], fill=color, width=2)
        elif icon == "pong":
            draw.rectangle([x + 2, y + 1, x + 9, y + 2], fill=color)
            draw.rectangle([x + 2, y + 9, x + 9, y + 10], fill=color)
            draw.ellipse([x + 4, y + 4, x + 7, y + 7], fill=(244, 114, 182))
        elif icon == "bricks":
            draw.rectangle([x + 1, y + 1, x + 4, y + 3], fill=color)
            draw.rectangle([x + 6, y + 1, x + 10, y + 3], fill=color)
            draw.rectangle([x + 3, y + 5, x + 8, y + 7], fill=color)
            draw.rectangle([x + 2, y + 9, x + 9, y + 10], fill=(250, 204, 21))
        elif icon == "tetris":
            draw.rectangle([x + 4, y + 1, x + 7, y + 4], fill=color)
            draw.rectangle([x + 1, y + 5, x + 4, y + 8], fill=color)
            draw.rectangle([x + 4, y + 5, x + 7, y + 8], fill=color)
            draw.rectangle([x + 7, y + 5, x + 10, y + 8], fill=color)
        elif icon == "snake":
            draw.line([(x + 1, y + 8), (x + 6, y + 8), (x + 6, y + 3), (x + 10, y + 3)], fill=color, width=2)
            draw.point((x + 10, y + 8), fill=(244, 63, 94))
        elif icon == "num":
            draw.rectangle([x + 1, y + 1, x + 10, y + 10], outline=color, width=1)
            draw.line([(x + 5, y + 1), (x + 5, y + 10)], fill=color)
            draw.line([(x + 1, y + 5), (x + 10, y + 5)], fill=color)
        elif icon == "invader":
            draw.rectangle([x + 3, y + 2, x + 8, y + 6], fill=color)
            draw.rectangle([x + 1, y + 4, x + 10, y + 6], fill=color)
            draw.point([(x + 4, y + 4), (x + 7, y + 4)], fill=(8, 12, 22))
            draw.point([(x + 2, y + 8), (x + 5, y + 8), (x + 9, y + 8)], fill=color)
        elif icon == "dice":
            draw.rectangle([x + 1, y + 1, x + 9, y + 9], outline=color, width=1)
            draw.point(
                [(x + 3, y + 3), (x + 7, y + 3), (x + 5, y + 5), (x + 3, y + 7), (x + 7, y + 7)],
                fill=color,
            )
        elif icon == "slots":
            draw.rectangle([x, y + 2, x + 9, y + 9], outline=color, width=1)
            draw.line([(x + 3, y + 3), (x + 3, y + 8)], fill=color)
            draw.line([(x + 6, y + 3), (x + 6, y + 8)], fill=color)
            draw.point(
                [(x + 1, y + 5), (x + 2, y + 5), (x + 4, y + 5), (x + 5, y + 5), (x + 7, y + 5), (x + 8, y + 5)],
                fill=(248, 113, 113),
            )
            draw.line([(x + 10, y + 3), (x + 10, y + 7)], fill=color)
            draw.point((x + 10, y + 2), fill=(248, 113, 113))
        elif icon == "roulette":
            draw.ellipse([x + 1, y + 1, x + 10, y + 10], outline=color, width=1)
            draw.line([(x + 5, y + 2), (x + 5, y + 9)], fill=color)
            draw.line([(x + 2, y + 5), (x + 9, y + 5)], fill=color)
            draw.point([(x + 3, y + 3), (x + 8, y + 8)], fill=(248, 113, 113))
            draw.point((x + 8, y + 3), fill=(74, 222, 128))
            draw.rectangle([x + 4, y + 4, x + 6, y + 6], fill=color)
            draw.point((x + 5, y + 2), fill=(248, 250, 252))
        elif icon == "cards":
            draw.rectangle([x + 4, y + 1, x + 10, y + 8], outline=(248, 113, 113), width=1)
            draw.rectangle([x + 1, y + 3, x + 7, y + 10], fill=(8, 12, 22), outline=color, width=1)
            draw.point(
                [(x + 4, y + 5), (x + 3, y + 6), (x + 4, y + 6), (x + 5, y + 6), (x + 4, y + 7)],
                fill=(248, 113, 113),
            )
        elif icon == "back":
            draw.line([(x + 8, y + 2), (x + 3, y + 5), (x + 8, y + 9)], fill=color, width=2)
        elif icon == "loop":
            draw.arc([x + 1, y + 1, x + 10, y + 10], start=30, end=310, fill=color, width=1)
            draw.polygon([(x + 8, y + 1), (x + 11, y + 4), (x + 7, y + 4)], fill=color)
        elif icon == "sync":
            draw.ellipse([x + 1, y + 1, x + 10, y + 10], outline=color, width=1)
            draw.line([(x + 5, y + 5), (x + 5, y + 2)], fill=color)
            draw.line([(x + 5, y + 5), (x + 8, y + 5)], fill=color)
        elif icon == "stock":
            draw.polygon([(x + 5, y + 1), (x + 1, y + 5), (x + 10, y + 5)], fill=color)
            draw.rectangle([x + 2, y + 5, x + 9, y + 10], fill=color)
        else:
            draw.ellipse([x + 3, y + 3, x + 8, y + 8], fill=color)

    def render(
        self,
        *,
        active_mode: str = "",
        carousel_on: bool = False,
        battery: int | None = None,
    ) -> Image.Image:
        """Render the 135x240 dark OLED Russian menu image."""
        img = Image.new("RGB", (WIDTH, HEIGHT), (8, 12, 22))
        draw = ImageDraw.Draw(img)

        items = self._get_items(carousel_on=carousel_on)
        self._sync_scroll(len(items))

        # Submenu theme colors & titles
        if self.submenu == "games":
            title = "ИГРЫ (РОЛЛЕР)"
            accent = (192, 132, 252)
            sel_bg = (36, 22, 58)
            sel_outline = (192, 132, 252)
            footer_hint = "* управление роллером"
        elif self.submenu == "casino":
            title = "КАЗИНО (РОЛЛЕР)"
            accent = (250, 204, 21)
            sel_bg = (48, 38, 12)
            sel_outline = (250, 204, 21)
            footer_hint = "Крути: ставка • Клик: игра"
        elif self.submenu == "settings":
            title = "НАСТРОЙКИ"
            accent = (251, 146, 60)
            sel_bg = (46, 30, 18)
            sel_outline = (251, 146, 60)
            footer_hint = "Крути: выбор • Клик: ОК"
        else:
            title = "МЕНЮ S75 PRO"
            accent = (34, 211, 238)
            sel_bg = (18, 36, 58)
            sel_outline = (56, 189, 248)
            footer_hint = "Крути: выбор • Клик: ОК"

        # Header bar (y: 0..32)
        draw.rectangle([0, 0, WIDTH - 1, 31], fill=(14, 21, 36))
        draw.line([(0, 32), (WIDTH - 1, 32)], fill=accent, width=1)
        draw.text((6, 2), title, font=self._font_title, fill=accent)

        # Mode indicator pill (left of sub-header row)
        mode_key = str(active_mode or "").strip().lower()
        mode_text = _MODE_LABELS_RU.get(mode_key, mode_key[:10] if mode_key else "Выбор")
        mw = self._text_w(draw, mode_text, self._font_pill)
        pill_x1 = min(84, 6 + mw + 10)
        draw.rounded_rectangle([6, 17, pill_x1, 29], radius=4, fill=(24, 36, 58), outline=(42, 62, 92))
        draw.text((11, 17), mode_text, font=self._font_pill, fill=(226, 232, 240))

        # Right side of sub-header: battery badge if available, else item position counter
        if battery is not None:
            bat = max(0, min(100, int(battery)))
            bat_col = (74, 222, 128) if bat >= 40 else ((250, 204, 21) if bat >= 20 else (248, 113, 113))
            bat_txt = f"{bat}%"
            bw = self._text_w(draw, bat_txt, self._font_pill)
            draw.text((WIDTH - 6 - bw, 17), bat_txt, font=self._font_pill, fill=bat_col)
        else:
            pos_txt = f"{self.selected_idx + 1}/{len(items)}"
            pw = self._text_w(draw, pos_txt, self._font_pill)
            draw.text((WIDTH - 6 - pw, 17), pos_txt, font=self._font_pill, fill=(148, 163, 184))

        # Scrollable rows (up to 6 visible)
        has_scroll = len(items) > _VISIBLE_ROWS
        row_x1 = 125 if has_scroll else WIDTH - 5
        visible_slice = items[self._scroll_top : self._scroll_top + _VISIBLE_ROWS]

        for slot, item in enumerate(visible_slice):
            actual_idx = self._scroll_top + slot
            is_sel = actual_idx == self.selected_idx
            ry = _LIST_Y0 + slot * _ROW_H

            # Keep row interior & text color constant so selection changes diff into
            # a handful of tiny solid border rects (~30-80 FPS via 04 97 Batch-Rects!).
            if is_sel:
                draw.rectangle(
                    [4, ry + 1, row_x1, ry + _ROW_H - 2],
                    outline=sel_outline,
                    width=1,
                )
                # Left neon accent bar on selected row
                draw.rectangle(
                    [5, ry + 3, 8, ry + _ROW_H - 4],
                    fill=accent,
                )

            if item.item_kind == "exit_menu":
                icon_col = (248, 113, 113)
                text_col = (240, 195, 202)
            elif item.item_kind == "back":
                icon_col = (148, 163, 184)
                text_col = (196, 208, 224)
            else:
                icon_col = accent
                text_col = (232, 240, 250)
            font = self._font_item_sel

            self._draw_icon(draw, item.icon, 12, ry + 9, icon_col)
            draw.text((28, ry + 7), item.label, font=font, fill=text_col)

            # Active mode dot indicator
            if item.item_kind == "set_mode" and item.value == mode_key:
                dot_x = row_x1 - 9
                dot_y = ry + _ROW_H // 2
                draw.rectangle([dot_x - 2, dot_y - 2, dot_x + 2, dot_y + 2], fill=(74, 222, 128))

        # Right-edge scroll indicator bar
        if has_scroll:
            track_x0, track_x1 = 129, 132
            track_y0 = _LIST_Y0 + 3
            track_y1 = _LIST_Y0 + _VISIBLE_ROWS * _ROW_H - 4
            track_h = track_y1 - track_y0
            draw.rectangle([track_x0, track_y0, track_x1, track_y1], fill=(20, 30, 48))

            thumb_h = max(18, int(round(track_h * (_VISIBLE_ROWS / len(items)))))
            max_scroll = max(1, len(items) - _VISIBLE_ROWS)
            thumb_y0 = track_y0 + int(round((track_h - thumb_h) * (self._scroll_top / max_scroll)))
            draw.rectangle(
                [track_x0, thumb_y0, track_x1, thumb_y0 + thumb_h],
                fill=accent,
            )

        # Footer hint bar (y: 217..239)
        draw.rectangle([0, 217, WIDTH - 1, HEIGHT - 1], fill=(13, 19, 34))
        draw.line([(0, 217), (WIDTH - 1, 217)], fill=(30, 44, 68), width=1)

        hint_font = self._font_hint
        hw = self._text_w(draw, footer_hint, hint_font)
        if hw > WIDTH - 6:
            hint_font = self._font_hint_sm
            hw = self._text_w(draw, footer_hint, hint_font)
        draw.text(((WIDTH - hw) // 2, 222), footer_hint, font=hint_font, fill=(148, 163, 184))

        return img
