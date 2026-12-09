"""Four roller-native Russian casino mini-games for the AULA S75 Pro 135x240 TFT screen.

All games share a persistent atomic chip bank (``data/casino_stats.json``), pure flat
dark casino-felt backgrounds, and solid-rectangle pixel-art graphics engineered for
25-45 FPS streaming via Direct-GRAM ``04 97`` Batch-Rects.
"""

from __future__ import annotations

import json
import math
import os
import random
import tempfile
import threading
from collections import deque
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from .branding import user_data_dir
from .games import (
    BaseGame,
    HEIGHT,
    WIDTH,
    _FONT_BOLD_PATH,
    _FONT_MONO_PATH,
    _load_font,
)


def get_default_casino_stats_path() -> Path:
    """Return the frozen-safe default path for the persistent casino chip bank."""
    return user_data_dir() / "casino_stats.json"


DEFAULT_CASINO_STATS_PATH = get_default_casino_stats_path()

_FONT_BOLD_ALT = r"C:\Windows\Fonts\arialbd.ttf"


def _load_cyrillic_font(size: int) -> Any:
    for path in (_FONT_BOLD_PATH, _FONT_BOLD_ALT):
        font = _load_font(path, size)
        if font is not None:
            return font
    return _load_font(_FONT_BOLD_PATH, size)


class CasinoBank:
    """Thread-safe persistent chip bank shared by all casino mini-games.

    Stored atomically in ``<user_data_dir>/casino_stats.json`` starting at
    ``1000`` chips. Tracks ``balance``, ``best_balance``, ``spins``, ``wins``,
    and ``jackpots``.
    """

    STARTING_BALANCE = 1000
    MIN_CHIPS_REFILL = 10
    BONUS_REFILL = 500

    def __init__(self, stats_path: str | os.PathLike[str] | None = None) -> None:
        self.stats_path = (
            Path(stats_path) if stats_path is not None else get_default_casino_stats_path()
        )
        self._lock = threading.RLock()
        self._stats = self._load_stats()

    @classmethod
    def _default_stats(cls) -> dict[str, int]:
        return {
            "balance": cls.STARTING_BALANCE,
            "best_balance": cls.STARTING_BALANCE,
            "spins": 0,
            "wins": 0,
            "jackpots": 0,
        }

    def _load_stats(self) -> dict[str, int]:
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
        for key in ("balance", "best_balance", "spins", "wins", "jackpots"):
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
        if stats["best_balance"] < stats["balance"]:
            stats["best_balance"] = stats["balance"]
        return stats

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
            os.replace(tmp_name, self.stats_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @property
    def balance(self) -> int:
        with self._lock:
            return int(self._stats["balance"])

    @property
    def best_balance(self) -> int:
        with self._lock:
            return int(self._stats["best_balance"])

    @property
    def spins(self) -> int:
        with self._lock:
            return int(self._stats["spins"])

    @property
    def wins(self) -> int:
        with self._lock:
            return int(self._stats["wins"])

    @property
    def jackpots(self) -> int:
        with self._lock:
            return int(self._stats["jackpots"])

    def get_stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._stats)

    def place_bet(self, amount: int, *, count_spin: bool = True) -> bool:
        """Deduct ``amount`` chips if available, optionally increment spin count, and persist."""
        amt = int(amount)
        if amt <= 0:
            return False
        with self._lock:
            if self._stats["balance"] < amt:
                return False
            self._stats["balance"] -= amt
            if count_spin:
                self._stats["spins"] += 1
            self._save_atomic_locked()
            return True

    def credit(
        self,
        amount: int,
        *,
        is_win: bool = True,
        is_jackpot: bool = False,
    ) -> int:
        """Add ``amount`` chips to the bank, update high-water stats, and persist."""
        amt = max(0, int(amount))
        with self._lock:
            self._stats["balance"] += amt
            if self._stats["balance"] > self._stats["best_balance"]:
                self._stats["best_balance"] = self._stats["balance"]
            if is_win and amt > 0:
                self._stats["wins"] += 1
            if is_jackpot:
                self._stats["jackpots"] += 1
            self._save_atomic_locked()
            return int(self._stats["balance"])

    def refund(self, amount: int) -> int:
        """Return ``amount`` chips (e.g. Blackjack push) without incrementing win count."""
        return self.credit(amount, is_win=False, is_jackpot=False)

    def ensure_min_balance(
        self,
        min_chips: int = MIN_CHIPS_REFILL,
        bonus: int = BONUS_REFILL,
    ) -> bool:
        """Grant a free bank bonus refill if balance is below ``min_chips``.

        Returns ``True`` when the free bonus was granted.
        """
        with self._lock:
            if self._stats["balance"] < int(min_chips):
                self._stats["balance"] += max(1, int(bonus))
                if self._stats["balance"] > self._stats["best_balance"]:
                    self._stats["best_balance"] = self._stats["balance"]
                self._save_atomic_locked()
                return True
            return False

    def reset_bank(self, starting_balance: int = STARTING_BALANCE) -> None:
        """Reset balance and counters back to initial defaults."""
        with self._lock:
            val = max(0, int(starting_balance))
            self._stats = {
                "balance": val,
                "best_balance": val,
                "spins": 0,
                "wins": 0,
                "jackpots": 0,
            }
            self._save_atomic_locked()


_SHARED_BANK_LOCK = threading.Lock()
_SHARED_BANK: CasinoBank | None = None


def get_casino_bank() -> CasinoBank:
    """Return the process-wide shared persistent ``CasinoBank`` instance."""
    global _SHARED_BANK
    if _SHARED_BANK is None:
        with _SHARED_BANK_LOCK:
            if _SHARED_BANK is None:
                _SHARED_BANK = CasinoBank()
    return _SHARED_BANK


class _CasinoBaseGame(BaseGame):
    """Shared Russian HUD, bank synchronization, and solid-rect drawing helpers."""

    key: str = "casino"
    supports_roller: bool = True

    def __init__(self, bank: CasinoBank | None = None) -> None:
        self.bank: CasinoBank = bank if bank is not None else get_casino_bank()
        self.font_title = _load_cyrillic_font(11)
        self.font_ru = _load_cyrillic_font(10)
        self.font_ru_xs = _load_cyrillic_font(8)
        self.font_big = _load_cyrillic_font(16)
        self.font_card = _load_cyrillic_font(10)
        self.font_mono_lg = _load_font(_FONT_MONO_PATH, 13)
        self._banner_text: str = ""
        self._banner_color: tuple[int, int, int] = (250, 204, 21)
        self._flash_timer: float = 0.0
        super().__init__()
        self._sync_bank_score()

    def _sync_bank_score(self) -> None:
        bal = self.bank.balance
        best = self.bank.best_balance
        self.score = bal
        if best > self.high_score:
            self.high_score = best

    def _try_bonus_refill(self) -> bool:
        if self.bank.ensure_min_balance(
            CasinoBank.MIN_CHIPS_REFILL, CasinoBank.BONUS_REFILL
        ):
            self._banner_text = "+500 БОНУС БАНКА!"
            self._banner_color = (74, 222, 128)
            self._flash_timer = 1.8
            self._sync_bank_score()
            return True
        return False

    def _effective_stake(self, nominal_bet: int) -> int:
        bal = self.bank.balance
        if bal <= 0:
            return 0
        return min(int(nominal_bet), bal)

    def _draw_banner_centered(
        self,
        draw: ImageDraw.ImageDraw,
        y: int,
        text: str,
        fill: tuple[int, int, int],
        max_w: int = WIDTH - 14,
    ) -> None:
        font = self.font_ru
        if self._text_w(draw, text, font) > max_w:
            font = self.font_ru_xs
            y += 1
        self._draw_centered(draw, y, text, font, fill)

    def _draw_header(
        self,
        draw: ImageDraw.ImageDraw,
        title: str,
        header_bg: tuple[int, int, int],
        accent: tuple[int, int, int],
        sub_left: str,
        sub_right: str,
        sub_right_col: tuple[int, int, int] = (250, 204, 21),
    ) -> None:
        draw.rectangle([0, 0, WIDTH - 1, 26], fill=header_bg)
        draw.rectangle([0, 27, WIDTH - 1, 27], fill=accent)

        bal_txt = f"{self.bank.balance} Ф"
        bw = self._text_w(draw, bal_txt, self.font_ru)
        title_font = self.font_title
        if 4 + self._text_w(draw, title, title_font) + 4 > WIDTH - 4 - bw:
            title_font = self.font_ru
        draw.text((4, 1 if title_font is self.font_title else 2), title, font=title_font, fill=accent)
        draw.text((WIDTH - 4 - bw, 2), bal_txt, font=self.font_ru, fill=(250, 204, 21))

        draw.text((4, 15), sub_left, font=self.font_ru_xs, fill=(176, 196, 214))
        rw = self._text_w(draw, sub_right, self.font_ru_xs)
        draw.text((WIDTH - 4 - rw, 15), sub_right, font=self.font_ru_xs, fill=sub_right_col)

    def _draw_footer(
        self,
        draw: ImageDraw.ImageDraw,
        hint: str,
        footer_bg: tuple[int, int, int],
    ) -> None:
        draw.rectangle([0, 224, WIDTH - 1, HEIGHT - 1], fill=footer_bg)
        self._draw_centered(draw, 227, hint, self.font_ru_xs, (154, 174, 192))


# ---------------------------------------------------------------------------
# 1. SLOTS 777
# ---------------------------------------------------------------------------


class CasinoSlotsGame(_CasinoBaseGame):
    """3-reel roller-native neon slot machine with crisp pixel-art symbols & jackpots."""

    key = "casino_slots"
    name = "Слоты 777"
    controls_hint = "Роллер / ←→: Ставка | Клик / Space: Крутить | R: Сброс"

    BG_COLOR = (18, 12, 28)
    HEADER_BG = (28, 18, 44)
    FOOTER_BG = (24, 15, 38)

    BETS: tuple[int, ...] = (10, 25, 50, 100, 250)
    SYMBOLS: tuple[str, ...] = ("7", "diamond", "bell", "star", "cherry", "lemon")
    SYMBOL_WEIGHTS: tuple[int, ...] = (2, 3, 4, 5, 6, 7)

    def reset(self) -> None:
        super().reset()
        self._rng = random.Random()
        self.bet_idx: int = 1  # 25 chips default
        self.reels: list[str] = ["7", "diamond", "cherry"]
        self._target_reels: list[str] = list(self.reels)
        self._reel_spinning: list[bool] = [False, False, False]
        self._reel_stop_at: list[float] = [0.0, 0.0, 0.0]
        self._reel_phase: list[int] = [0, 0, 0]
        self.spinning: bool = False
        self._spin_elapsed: float = 0.0
        self._spin_step_accum: float = 0.0
        self._active_stake: int = 0
        self.last_win: int = 0
        self._win_reels: set[int] = set()
        self._banner_text = "КЛИК — КРУТИТЬ!"
        self._banner_color = (226, 232, 240)
        self._flash_timer = 0.0
        self._sync_bank_score()

    @property
    def bet(self) -> int:
        return self.BETS[self.bet_idx]

    def _pick_symbol(self) -> str:
        return self._rng.choices(self.SYMBOLS, weights=self.SYMBOL_WEIGHTS, k=1)[0]

    def _change_bet(self, delta: int) -> None:
        if self.spinning or delta == 0:
            return
        self.bet_idx = (self.bet_idx + (1 if delta > 0 else -1)) % len(self.BETS)

    def _finish_spin(self) -> None:
        self.reels = list(self._target_reels)
        self._reel_spinning = [False, False, False]
        self.spinning = False
        r0, r1, r2 = self.reels
        stake = self._active_stake
        self._win_reels.clear()

        mult = 0
        is_jackpot = False
        label = "МИМО • ЕЩЁ РАЗ!"
        color = (160, 174, 192)

        if r0 == r1 == r2:
            self._win_reels = {0, 1, 2}
            if r0 == "7":
                mult = 50
                is_jackpot = True
                label = "ДЖЕКПОТ 777!"
                color = (250, 204, 21)
            elif r0 == "diamond":
                mult = 20
                is_jackpot = True
                label = "АЛМАЗЫ x20!"
                color = (56, 189, 248)
            else:
                mult = 10
                label = "ТРИ В РЯД x10!"
                color = (74, 222, 128)
        elif r0 == r1 or r1 == r2 or r0 == r2:
            mult = 2
            if r0 == r1:
                self._win_reels = {0, 1}
            elif r1 == r2:
                self._win_reels = {1, 2}
            else:
                self._win_reels = {0, 2}
            label = "ПАРА x2!"
            color = (74, 222, 128)

        win_amount = stake * mult
        self.last_win = win_amount
        if win_amount > 0:
            self.bank.credit(win_amount, is_win=True, is_jackpot=is_jackpot)
            self._banner_text = f"{label} +{win_amount}"
            self._banner_color = color
            self._flash_timer = 2.0 if is_jackpot else 1.2
        else:
            self._banner_text = label
            self._banner_color = color
            self._flash_timer = 0.0
        self._sync_bank_score()

    def _start_or_slam_spin(self) -> None:
        if self.spinning:
            if self._spin_elapsed >= 0.25:
                self._finish_spin()
            return

        if self._try_bonus_refill():
            return

        stake = self._effective_stake(self.bet)
        if stake <= 0 or not self.bank.place_bet(stake):
            self._try_bonus_refill()
            return

        self._active_stake = stake
        self.last_win = 0
        self._win_reels.clear()
        self._target_reels = [self._pick_symbol(), self._pick_symbol(), self._pick_symbol()]
        self._reel_spinning = [True, True, True]
        self._reel_stop_at = [0.65, 1.10, 1.55]
        self._reel_phase = [0, 1, 2]
        self._spin_elapsed = 0.0
        self._spin_step_accum = 0.0
        self.spinning = True
        self._banner_text = "КРУТИМ..."
        self._banner_color = (192, 132, 252)
        self._flash_timer = 0.0
        self._sync_bank_score()

    def on_roller(self, delta: int) -> None:
        if delta != 0:
            self._change_bet(delta)

    def on_roller_click(self) -> None:
        self._start_or_slam_spin()

    def _on_key(self, key: str) -> None:
        if key in ("left", "down"):
            self._change_bet(-1)
        elif key in ("right", "up"):
            self._change_bet(+1)
        elif key in ("space", "enter", "return", "z"):
            self._start_or_slam_spin()

    def _on_update(self, dt: float) -> None:
        if self._flash_timer > 0.0:
            self._flash_timer = max(0.0, self._flash_timer - dt)

        if not self.spinning:
            return

        self._spin_elapsed += dt
        self._spin_step_accum += dt

        if self._spin_step_accum >= 0.065:
            self._spin_step_accum = 0.0
            for idx in range(3):
                if self._reel_spinning[idx]:
                    self._reel_phase[idx] = (self._reel_phase[idx] + 1) % len(self.SYMBOLS)
                    self.reels[idx] = self.SYMBOLS[
                        (self._reel_phase[idx] + idx * 2) % len(self.SYMBOLS)
                    ]

        all_stopped = True
        for idx in range(3):
            if self._reel_spinning[idx]:
                if self._spin_elapsed >= self._reel_stop_at[idx]:
                    self._reel_spinning[idx] = False
                    self.reels[idx] = self._target_reels[idx]
                else:
                    all_stopped = False

        if all_stopped:
            self._finish_spin()

    @staticmethod
    def _draw_pixel_symbol(
        draw: ImageDraw.ImageDraw,
        sym: str,
        cx: int,
        cy: int,
        *,
        dim: bool = False,
        mini: bool = False,
    ) -> None:
        """Draw crisp solid-rectangle pixel art for each slot symbol (zero emojis)."""
        s = 1 if mini else 2  # pixel block scale

        def px_rect(dx0: int, dy0: int, dx1: int, dy1: int, col: tuple[int, int, int]) -> None:
            if dim:
                col = (col[0] // 3, col[1] // 3, col[2] // 3)
            draw.rectangle(
                [cx + dx0 * s, cy + dy0 * s, cx + dx1 * s + s - 1, cy + dy1 * s + s - 1],
                fill=col,
            )

        if sym == "7":
            gold = (250, 204, 21)
            red = (244, 63, 94)
            px_rect(-5, -6, 5, -4, red)
            px_rect(-4, -5, 4, -5, gold)
            px_rect(2, -3, 4, -2, red)
            px_rect(1, -1, 3, 0, red)
            px_rect(0, 1, 2, 2, red)
            px_rect(-1, 3, 1, 4, red)
            px_rect(-2, 5, 0, 6, gold)
            px_rect(2, -3, 3, -2, gold)
            px_rect(1, -1, 2, 0, gold)
            px_rect(0, 1, 1, 2, gold)
            px_rect(-1, 3, 0, 4, gold)
        elif sym == "diamond":
            cyan = (34, 211, 238)
            sky = (125, 211, 252)
            deep = (2, 132, 199)
            px_rect(-3, -5, 3, -4, sky)
            px_rect(-5, -3, 5, -1, cyan)
            px_rect(-3, -3, 1, -2, (224, 242, 254))
            px_rect(-4, 0, 4, 1, cyan)
            px_rect(-2, 2, 2, 3, deep)
            px_rect(-1, 4, 1, 5, deep)
        elif sym == "cherry":
            stem = (74, 222, 128)
            leaf = (34, 197, 94)
            red = (239, 68, 68)
            hi = (254, 202, 202)
            px_rect(0, -6, 1, -5, stem)
            px_rect(2, -6, 4, -5, leaf)
            px_rect(-2, -4, -1, -2, stem)
            px_rect(1, -4, 2, -2, stem)
            px_rect(-3, -1, -2, 0, stem)
            px_rect(2, -1, 3, 0, stem)
            # Left cherry
            px_rect(-5, 1, -1, 5, red)
            px_rect(-4, 2, -4, 2, hi)
            # Right cherry
            px_rect(1, 1, 5, 5, red)
            px_rect(2, 2, 2, 2, hi)
        elif sym == "lemon":
            yel = (250, 204, 21)
            bright = (254, 240, 138)
            leaf = (34, 197, 94)
            px_rect(-3, -4, 3, 4, yel)
            px_rect(-5, -2, 5, 2, yel)
            px_rect(-6, -1, 6, 1, yel)
            px_rect(-2, -3, 1, -2, bright)
            px_rect(2, -6, 5, -5, leaf)
        elif sym == "star":
            yel = (250, 204, 21)
            hi = (254, 249, 195)
            px_rect(-1, -6, 1, -4, yel)
            px_rect(-2, -3, 2, -2, yel)
            px_rect(-6, -1, 6, 0, yel)
            px_rect(-4, 1, 4, 2, yel)
            px_rect(-3, 3, -1, 4, yel)
            px_rect(1, 3, 3, 4, yel)
            px_rect(-4, 5, -2, 5, yel)
            px_rect(2, 5, 4, 5, yel)
            px_rect(-1, -2, 1, 0, hi)
        else:  # bell
            gold = (245, 158, 11)
            bright = (253, 224, 71)
            dark = (146, 64, 14)
            px_rect(-1, -6, 1, -5, gold)
            px_rect(-3, -4, 3, -2, gold)
            px_rect(-4, -1, 4, 2, gold)
            px_rect(-2, -3, 0, 1, bright)
            px_rect(-5, 3, 5, 4, bright)
            px_rect(-4, 5, 4, 5, dark)
            px_rect(-1, 5, 1, 6, bright)

    def render(self) -> Image.Image:
        img, draw = self._new_canvas(self.BG_COLOR)

        eff_bet = self._effective_stake(self.bet) if self.bank.balance >= 10 else self.bet
        self._draw_header(
            draw,
            "СЛОТЫ 777",
            self.HEADER_BG,
            (250, 204, 21),
            f"РЕК: {self.bank.best_balance}",
            f"СТАВКА: {eff_bet}",
            (34, 211, 238),
        )

        # Cabinet outer frame
        win_flash = self._flash_timer > 0.0 and (self.tick_count // 3) % 2 == 0
        cab_outline = (250, 204, 21) if win_flash else (126, 58, 180)
        draw.rectangle([4, 33, WIDTH - 5, 125], fill=(28, 18, 44), outline=cab_outline, width=2)

        # 3 Reel windows (36x80 each)
        reel_xs = (9, 49, 89)
        for idx, rx in enumerate(reel_xs):
            is_win_reel = idx in self._win_reels and not self.spinning
            r_out = (250, 204, 21) if is_win_reel else (64, 42, 96)
            draw.rectangle([rx, 39, rx + 36, 119], fill=(10, 8, 18), outline=r_out, width=1)

            sym = self.reels[idx]
            sym_idx = self.SYMBOLS.index(sym)
            prev_sym = self.SYMBOLS[(sym_idx - 1) % len(self.SYMBOLS)]
            next_sym = self.SYMBOLS[(sym_idx + 1) % len(self.SYMBOLS)]

            # Subtle vertical snap during spin
            y_off = 3 if (self._reel_spinning[idx] and (self._reel_phase[idx] % 2 == 1)) else 0

            # Dimmed neighbor symbols top & bottom (mini)
            self._draw_pixel_symbol(draw, prev_sym, rx + 18, 50 + y_off, dim=True, mini=True)
            self._draw_pixel_symbol(draw, next_sym, rx + 18, 108 + y_off, dim=True, mini=True)
            # Active center symbol (large crisp pixel art)
            self._draw_pixel_symbol(draw, sym, rx + 18, 79 + y_off, dim=False, mini=False)

        # Center payline markers on cabinet edges
        line_col = (250, 204, 21) if (self.last_win > 0 and not self.spinning) else (244, 63, 94)
        draw.rectangle([2, 77, 7, 81], fill=line_col)
        draw.rectangle([WIDTH - 8, 77, WIDTH - 3, 81], fill=line_col)

        # Status / win banner
        b_out = self._banner_color if self._flash_timer > 0.0 else (58, 38, 86)
        draw.rectangle([5, 130, WIDTH - 6, 156], fill=(26, 16, 40), outline=b_out, width=1)
        self._draw_banner_centered(draw, 136, self._banner_text, self._banner_color)

        # Payout table (2x2 clean grid with mini icons)
        draw.rectangle([5, 162, WIDTH - 6, 219], fill=(24, 15, 36), outline=(52, 34, 78), width=1)
        self._draw_centered(draw, 164, "ВЫПЛАТЫ", self.font_ru_xs, (192, 132, 252))

        # Row 1: 777 x50 | Diamond x20
        self._draw_pixel_symbol(draw, "7", 17, 185, mini=True)
        draw.text((28, 178), "777 x50", font=self.font_ru_xs, fill=(250, 204, 21))
        self._draw_pixel_symbol(draw, "diamond", 79, 185, mini=True)
        draw.text((90, 178), "3x  x20", font=self.font_ru_xs, fill=(56, 189, 248))

        # Row 2: 3 same x10 | Any pair x2
        self._draw_pixel_symbol(draw, "cherry", 17, 205, mini=True)
        draw.text((28, 198), "3ШТ x10", font=self.font_ru_xs, fill=(74, 222, 128))
        self._draw_pixel_symbol(draw, "star", 79, 205, mini=True)
        draw.text((90, 198), "ПАРА x2", font=self.font_ru_xs, fill=(226, 232, 240))

        self._draw_footer(draw, "КРУТИ:СТАВКА • КЛИК:ПУСК", self.FOOTER_BG)
        return img


# ---------------------------------------------------------------------------
# 2. EUROPEAN ROULETTE
# ---------------------------------------------------------------------------


class CasinoRouletteGame(_CasinoBaseGame):
    """European 0..36 roulette strip with physical deceleration, history pills & roller bets."""

    key = "casino_roulette"
    name = "Рулетка"
    controls_hint = "Роллер / ←→: Выбор | ↑↓: Ставка | Клик: Крутить | R: Сброс"

    BG_COLOR = (10, 26, 20)
    HEADER_BG = (14, 36, 28)
    FOOTER_BG = (12, 32, 24)

    WHEEL_ORDER: tuple[int, ...] = (
        0, 32, 15, 19, 4, 21, 2, 25, 17, 34, 6, 27, 13, 36, 11, 30, 8, 23, 10,
        5, 24, 16, 33, 1, 20, 14, 31, 9, 22, 18, 29, 7, 28, 12, 35, 3, 26,
    )
    RED_NUMBERS: frozenset[int] = frozenset(
        {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}
    )

    # (key, short_btn, full_label, multiplier, color)
    BET_TYPES: tuple[tuple[str, str, str, int, tuple[int, int, int]], ...] = (
        ("red", "КРАСН", "КРАСН x2", 2, (185, 28, 28)),
        ("black", "ЧЁРН", "ЧЁРН x2", 2, (30, 41, 59)),
        ("zero", "0 x14", "ЗЕРО 0 x14", 14, (22, 163, 74)),
        ("even", "ЧЁТ x2", "ЧЁТ x2", 2, (29, 78, 216)),
        ("odd", "НЕЧЁТ x2", "НЕЧЁТ x2", 2, (126, 34, 206)),
    )
    STAKES: tuple[int, ...] = (20, 50, 100, 250)

    TILE_W = 26
    STRIP_X0 = 4
    STRIP_X1 = WIDTH - 5
    STRIP_Y0 = 42
    STRIP_Y1 = 80

    def reset(self) -> None:
        super().reset()
        self._rng = random.Random()
        self.bet_type_idx: int = 0
        self.stake_idx: int = 1  # 50 chips default
        self.wheel_pos: float = 0.0  # in pocket indices (mod 37)
        self.wheel_vel: float = 0.0
        self.spinning: bool = False
        self._spin_time: float = 0.0
        self._spin_start_pos: float = 0.0
        self._spin_target_pos: float = 0.0
        self._spin_duration: float = 2.1
        self._target_idx: int = 0
        self._active_stake: int = 0
        self._active_bet_key: str = "red"
        self.last_number: int | None = None
        self.last_win: int = 0
        self.history: deque[int] = deque(maxlen=5)
        self._banner_text = "КЛИК — КРУТИТЬ!"
        self._banner_color = (226, 232, 240)
        self._flash_timer = 0.0
        self._sync_bank_score()

    @property
    def stake(self) -> int:
        return self.STAKES[self.stake_idx]

    @classmethod
    def _pocket_color(cls, number: int) -> tuple[int, int, int]:
        if number == 0:
            return (22, 163, 74)
        if number in cls.RED_NUMBERS:
            return (205, 32, 32)
        return (26, 32, 44)

    @classmethod
    def _pocket_color_name_ru(cls, number: int) -> str:
        if number == 0:
            return "ЗЕРО!"
        return "КРАСНОЕ" if number in cls.RED_NUMBERS else "ЧЁРНОЕ"

    def _current_pocket_number(self) -> int:
        idx = int(round(self.wheel_pos)) % len(self.WHEEL_ORDER)
        return self.WHEEL_ORDER[idx]

    def _settle_spin(self) -> None:
        self.wheel_pos = float(int(round(self.wheel_pos)) % len(self.WHEEL_ORDER))
        self.wheel_vel = 0.0
        self.spinning = False
        num = self._current_pocket_number()
        self.last_number = num
        self.history.appendleft(num)

        bet_key = self._active_bet_key
        won = False
        mult = 2
        is_jackpot = False

        if bet_key == "red":
            won = num in self.RED_NUMBERS
            mult = 2
        elif bet_key == "black":
            won = num != 0 and num not in self.RED_NUMBERS
            mult = 2
        elif bet_key == "zero":
            won = num == 0
            mult = 14
            is_jackpot = won
        elif bet_key == "even":
            won = num != 0 and (num % 2 == 0)
            mult = 2
        elif bet_key == "odd":
            won = num != 0 and (num % 2 == 1)
            mult = 2

        if won:
            payout = self._active_stake * mult
            self.last_win = payout
            self.bank.credit(payout, is_win=True, is_jackpot=is_jackpot)
            self._banner_text = (
                f"ЗЕРО! +{payout}!" if is_jackpot else f"ПОБЕДА! +{payout}"
            )
            self._banner_color = (250, 204, 21) if is_jackpot else (74, 222, 128)
            self._flash_timer = 1.8
        else:
            self.last_win = 0
            self._banner_text = f"ВЫПАЛО {num} • МИМО"
            self._banner_color = (248, 113, 113)
            self._flash_timer = 0.7
        self._sync_bank_score()

    def _start_spin(self) -> None:
        if self.spinning:
            if self._spin_time >= 0.45:
                self.wheel_pos = float(self._target_idx)
                self._settle_spin()
            return

        if self._try_bonus_refill():
            return

        stake = self._effective_stake(self.stake)
        if stake <= 0 or not self.bank.place_bet(stake):
            self._try_bonus_refill()
            return

        n_pockets = len(self.WHEEL_ORDER)
        cur_pos = float(self.wheel_pos) % n_pockets
        cur_idx = int(round(cur_pos)) % n_pockets
        target_idx = self._rng.randrange(n_pockets)
        full_turns = self._rng.randint(1, 2)
        pocket_offset = self._rng.uniform(-0.32, 0.32)

        self._active_stake = stake
        self._active_bet_key = self.BET_TYPES[self.bet_type_idx][0]
        self._target_idx = target_idx
        self._spin_start_pos = cur_pos
        self._spin_target_pos = (
            float(cur_idx)
            + float(n_pockets * full_turns + ((target_idx - cur_idx) % n_pockets))
            + pocket_offset
        )
        self._spin_duration = self._rng.uniform(1.95, 2.25)
        self._spin_time = 0.0
        self.wheel_vel = (
            3.0 * (self._spin_target_pos - self._spin_start_pos) / self._spin_duration
        )
        self.spinning = True
        self._banner_text = "ШАРИК КРУТИТСЯ..."
        self._banner_color = (250, 204, 21)
        self._flash_timer = 0.0
        self._sync_bank_score()

    def on_roller(self, delta: int) -> None:
        if self.spinning or delta == 0:
            return
        self.bet_type_idx = (self.bet_type_idx + (1 if delta > 0 else -1)) % len(
            self.BET_TYPES
        )

    def on_roller_click(self) -> None:
        self._start_spin()

    def _on_key(self, key: str) -> None:
        if self.spinning:
            if key in ("space", "enter", "return"):
                self._start_spin()
            return
        if key == "left":
            self.bet_type_idx = (self.bet_type_idx - 1) % len(self.BET_TYPES)
        elif key == "right":
            self.bet_type_idx = (self.bet_type_idx + 1) % len(self.BET_TYPES)
        elif key == "up":
            self.stake_idx = (self.stake_idx + 1) % len(self.STAKES)
        elif key == "down":
            self.stake_idx = (self.stake_idx - 1) % len(self.STAKES)
        elif key == "z":
            self.stake_idx = (self.stake_idx + 1) % len(self.STAKES)
        elif key in ("space", "enter", "return"):
            self._start_spin()

    def _on_update(self, dt: float) -> None:
        if self._flash_timer > 0.0:
            self._flash_timer = max(0.0, self._flash_timer - dt)

        if not self.spinning:
            return

        self._spin_time += dt
        duration = max(0.2, self._spin_duration)
        t = min(1.0, self._spin_time / duration)
        # Smooth cubic ease-out onto the uniformly selected pocket
        rem = 1.0 - t
        ease = 1.0 - (rem * rem * rem)
        span = self._spin_target_pos - self._spin_start_pos
        self.wheel_pos = (self._spin_start_pos + span * ease) % len(self.WHEEL_ORDER)
        self.wheel_vel = (3.0 * span * rem * rem) / duration
        if t >= 1.0:
            self.wheel_pos = float(self._target_idx)
            self._settle_spin()

    def render(self) -> Image.Image:
        img, draw = self._new_canvas(self.BG_COLOR)

        eff_stake = (
            self._effective_stake(self.stake) if self.bank.balance >= 10 else self.stake
        )
        self._draw_header(
            draw,
            "РУЛЕТКА",
            self.HEADER_BG,
            (250, 204, 21),
            f"СТАВКА: {eff_stake}",
            "↑↓ СУММА",
            (134, 239, 172),
        )

        # Roulette wheel strip container
        draw.rectangle(
            [self.STRIP_X0 - 1, self.STRIP_Y0 - 2, self.STRIP_X1 + 1, self.STRIP_Y1 + 2],
            fill=(6, 16, 12),
            outline=(212, 175, 55),
            width=1,
        )

        center_x = WIDTH // 2
        n_pockets = len(self.WHEEL_ORDER)
        base_idx = int(math.floor(self.wheel_pos))
        frac = self.wheel_pos - base_idx

        for rel in range(-3, 4):
            p_idx = (base_idx + rel) % n_pockets
            num = self.WHEEL_ORDER[p_idx]
            tile_cx = center_x + int(round((rel - frac) * self.TILE_W))
            tx0 = tile_cx - self.TILE_W // 2 + 1
            tx1 = tile_cx + self.TILE_W // 2 - 1

            # Clip tightly inside strip frame
            cx0 = max(self.STRIP_X0, tx0)
            cx1 = min(self.STRIP_X1, tx1)
            if cx0 > cx1:
                continue

            col = self._pocket_color(num)
            draw.rectangle([cx0, self.STRIP_Y0, cx1, self.STRIP_Y1], fill=col)
            # Draw number only when tile center is safely inside frame
            if self.STRIP_X0 + 7 <= tile_cx <= self.STRIP_X1 - 7:
                n_txt = str(num)
                nw = self._text_w(draw, n_txt, self.font_ru)
                draw.text(
                    (tile_cx - nw // 2, self.STRIP_Y0 + 11),
                    n_txt,
                    font=self.font_ru,
                    fill=(248, 250, 252),
                )

        # Golden center pointers (crisp stepped rects)
        draw.rectangle([center_x - 4, 34, center_x + 4, 36], fill=(250, 204, 21))
        draw.rectangle([center_x - 2, 37, center_x + 2, 39], fill=(250, 204, 21))
        draw.rectangle([center_x - 1, 40, center_x + 1, 42], fill=(254, 240, 138))
        draw.rectangle([center_x - 1, 80, center_x + 1, 82], fill=(254, 240, 138))
        draw.rectangle([center_x - 3, 83, center_x + 3, 85], fill=(250, 204, 21))

        # Winning number flash & result card
        shown_num = (
            self._current_pocket_number()
            if self.spinning or self.last_number is None
            else self.last_number
        )
        badge_col = self._pocket_color(shown_num)
        res_out = (
            self._banner_color
            if (self._flash_timer > 0.0 and (self.tick_count // 3) % 2 == 0)
            else (34, 72, 54)
        )
        draw.rectangle([5, 90, WIDTH - 6, 130], fill=(14, 36, 26), outline=res_out, width=1)
        draw.rectangle([10, 96, 40, 124], fill=badge_col, outline=(250, 204, 21), width=1)
        num_s = str(shown_num)
        nw = self._text_w(draw, num_s, self.font_big)
        draw.text((25 - nw // 2, 100), num_s, font=self.font_big, fill=(255, 255, 255))

        draw.text(
            (46, 95),
            self._pocket_color_name_ru(shown_num),
            font=self.font_ru_xs,
            fill=(186, 214, 198),
        )
        draw.text((46, 108), self._banner_text[:15], font=self.font_ru_xs, fill=self._banner_color)

        # Last 5 winning numbers history row
        draw.text((6, 138), "ИСТ:", font=self.font_ru_xs, fill=(148, 184, 166))
        for i in range(5):
            px0 = 33 + i * 20
            if i < len(self.history):
                hn = self.history[i]
                hcol = self._pocket_color(hn)
                draw.rectangle([px0, 136, px0 + 17, 151], fill=hcol, outline=(200, 220, 210), width=1)
                ht = str(hn)
                hw = self._text_w(draw, ht, self.font_ru_xs)
                draw.text((px0 + 9 - hw // 2, 138), ht, font=self.font_ru_xs, fill=(255, 255, 255))
            else:
                draw.rectangle([px0, 136, px0 + 17, 151], fill=(14, 34, 26), outline=(30, 62, 48), width=1)

        # Bet selector panel (2 clean rows of crisp rect buttons)
        sel_full = self.BET_TYPES[self.bet_type_idx][2]
        self._draw_centered(draw, 156, f"СТАВКА: {sel_full}", self.font_ru_xs, (250, 204, 21))

        # Row 1: indices 0, 1, 2 (41px wide each)
        for col_i in range(3):
            _, short_lbl, _, _, btn_col = self.BET_TYPES[col_i]
            bx0 = 5 + col_i * 42
            bx1 = bx0 + 39
            is_sel = col_i == self.bet_type_idx
            out_col = (250, 204, 21) if is_sel else (46, 86, 68)
            fill_col = btn_col if is_sel else (btn_col[0] // 2, btn_col[1] // 2, btn_col[2] // 2)
            draw.rectangle([bx0, 171, bx1, 192], fill=fill_col, outline=out_col, width=2 if is_sel else 1)
            lw = self._text_w(draw, short_lbl, self.font_ru_xs)
            draw.text((bx0 + (bx1 - bx0 - lw) // 2, 176), short_lbl, font=self.font_ru_xs, fill=(255, 255, 255))

        # Row 2: indices 3, 4 (61px wide each)
        for col_i in range(2):
            idx = 3 + col_i
            _, short_lbl, _, _, btn_col = self.BET_TYPES[idx]
            bx0 = 5 + col_i * 64
            bx1 = bx0 + 60
            is_sel = idx == self.bet_type_idx
            out_col = (250, 204, 21) if is_sel else (46, 86, 68)
            fill_col = btn_col if is_sel else (btn_col[0] // 2, btn_col[1] // 2, btn_col[2] // 2)
            draw.rectangle([bx0, 196, bx1, 218], fill=fill_col, outline=out_col, width=2 if is_sel else 1)
            lw = self._text_w(draw, short_lbl, self.font_ru_xs)
            draw.text((bx0 + (bx1 - bx0 - lw) // 2, 202), short_lbl, font=self.font_ru_xs, fill=(255, 255, 255))

        self._draw_footer(draw, "КРУТИ:ВЫБОР • КЛИК:ПУСК", self.FOOTER_BG)
        return img


# ---------------------------------------------------------------------------
# 3. DICE 2D6
# ---------------------------------------------------------------------------


class CasinoDiceGame(_CasinoBaseGame):
    """Two 42x42 crisp pixel-art dice tumbling on casino felt with streak tracking."""

    key = "casino_dice"
    name = "Кости 2D6"
    controls_hint = "Роллер / ←→: Выбор | ↑↓: Ставка | Клик: Бросить | R: Сброс"

    BG_COLOR = (10, 26, 20)
    HEADER_BG = (14, 36, 28)
    FOOTER_BG = (12, 32, 24)

    BET_TYPES: tuple[tuple[str, str, int], ...] = (
        ("low", "< 7 (x2)", 2),
        ("seven", "= 7 (x5)", 5),
        ("high", "> 7 (x2)", 2),
        ("double", "ДУБЛЬ x5", 5),
    )
    STAKES: tuple[int, ...] = (20, 50, 100, 250)

    # Standard 3x3 pip offsets inside a 42x42 die
    PIP_LAYOUTS: dict[int, tuple[tuple[int, int], ...]] = {
        1: ((21, 21),),
        2: ((11, 11), (31, 31)),
        3: ((11, 11), (21, 21), (31, 31)),
        4: ((11, 11), (31, 11), (11, 31), (31, 31)),
        5: ((11, 11), (31, 11), (21, 21), (11, 31), (31, 31)),
        6: ((11, 11), (31, 11), (11, 21), (31, 21), (11, 31), (31, 31)),
    }

    def reset(self) -> None:
        super().reset()
        self._rng = random.Random()
        self.bet_idx: int = 0
        self.stake_idx: int = 1  # 50 chips
        self.die1: int = 4
        self.die2: int = 3
        self._target_dice: tuple[int, int] = (4, 3)
        self.rolling: bool = False
        self._roll_elapsed: float = 0.0
        self._roll_step_accum: float = 0.0
        self._active_stake: int = 0
        self._active_bet_key: str = "low"
        self.streak: int = 0
        self.last_win: int = 0
        self._banner_text = "КЛИК — БРОСИТЬ!"
        self._banner_color = (226, 232, 240)
        self._flash_timer = 0.0
        self._sync_bank_score()

    @property
    def stake(self) -> int:
        return self.STAKES[self.stake_idx]

    def _finish_roll(self) -> None:
        self.die1, self.die2 = self._target_dice
        self.rolling = False
        total = self.die1 + self.die2
        is_double = self.die1 == self.die2
        bet_key = self._active_bet_key

        won = False
        mult = 2
        is_jackpot = False

        if bet_key == "low":
            won = total < 7
            mult = 2
        elif bet_key == "seven":
            won = total == 7
            mult = 5
        elif bet_key == "high":
            won = total > 7
            mult = 2
        elif bet_key == "double":
            won = is_double
            mult = 5
            is_jackpot = is_double and self.die1 == 6

        if won:
            payout = self._active_stake * mult
            self.streak += 1
            self.last_win = payout
            self.bank.credit(payout, is_win=True, is_jackpot=is_jackpot)
            if is_jackpot:
                self._banner_text = f"ДУБЛЬ 6! +{payout}"
                self._banner_color = (250, 204, 21)
            else:
                self._banner_text = f"ПОБЕДА! +{payout}"
                self._banner_color = (74, 222, 128)
            self._flash_timer = 1.6
        else:
            self.streak = 0
            self.last_win = 0
            self._banner_text = f"СУММА {total} • МИМО"
            self._banner_color = (248, 113, 113)
            self._flash_timer = 0.7
        self._sync_bank_score()

    def _start_roll(self) -> None:
        if self.rolling:
            if self._roll_elapsed >= 0.25:
                self._finish_roll()
            return

        if self._try_bonus_refill():
            return

        stake = self._effective_stake(self.stake)
        if stake <= 0 or not self.bank.place_bet(stake):
            self._try_bonus_refill()
            return

        self._active_stake = stake
        self._active_bet_key = self.BET_TYPES[self.bet_idx][0]
        self._target_dice = (self._rng.randint(1, 6), self._rng.randint(1, 6))
        self.rolling = True
        self._roll_elapsed = 0.0
        self._roll_step_accum = 0.0
        self._banner_text = "КОСТИ ЛЕТЯТ..."
        self._banner_color = (250, 204, 21)
        self._flash_timer = 0.0
        self._sync_bank_score()

    def on_roller(self, delta: int) -> None:
        if self.rolling or delta == 0:
            return
        self.bet_idx = (self.bet_idx + (1 if delta > 0 else -1)) % len(self.BET_TYPES)

    def on_roller_click(self) -> None:
        self._start_roll()

    def _on_key(self, key: str) -> None:
        if self.rolling:
            if key in ("space", "enter", "return"):
                self._start_roll()
            return
        if key == "left":
            self.bet_idx = (self.bet_idx - 1) % len(self.BET_TYPES)
        elif key == "right":
            self.bet_idx = (self.bet_idx + 1) % len(self.BET_TYPES)
        elif key == "up":
            self.stake_idx = (self.stake_idx + 1) % len(self.STAKES)
        elif key == "down":
            self.stake_idx = (self.stake_idx - 1) % len(self.STAKES)
        elif key == "z":
            self.stake_idx = (self.stake_idx + 1) % len(self.STAKES)
        elif key in ("space", "enter", "return"):
            self._start_roll()

    def _on_update(self, dt: float) -> None:
        if self._flash_timer > 0.0:
            self._flash_timer = max(0.0, self._flash_timer - dt)

        if not self.rolling:
            return

        self._roll_elapsed += dt
        self._roll_step_accum += dt
        interval = 0.06 if self._roll_elapsed < 0.55 else 0.11
        if self._roll_step_accum >= interval:
            self._roll_step_accum = 0.0
            self.die1 = self._rng.randint(1, 6)
            self.die2 = self._rng.randint(1, 6)

        if self._roll_elapsed >= 0.85:
            self._finish_roll()

    @classmethod
    def _draw_die(
        cls,
        draw: ImageDraw.ImageDraw,
        x0: int,
        y0: int,
        value: int,
        *,
        highlight: bool = False,
    ) -> None:
        """Draw a crisp 42x42 pixel-art white die using pure solid rectangles."""
        size = 42
        # Subtle drop shadow
        draw.rectangle([x0 + 2, y0 + 2, x0 + size + 1, y0 + size + 1], fill=(5, 14, 10))
        border = (250, 204, 21) if highlight else (186, 198, 212)
        draw.rectangle([x0, y0, x0 + size - 1, y0 + size - 1], fill=(246, 248, 252), outline=border, width=2)
        # Inner bevel corner accent
        draw.rectangle([x0 + 2, y0 + 2, x0 + size - 3, y0 + 3], fill=(255, 255, 255))

        pip_col = (215, 32, 32) if value in (1, 4) else (18, 24, 38)
        r = 4 if value == 1 else 3
        for ox, oy in cls.PIP_LAYOUTS.get(value, ()):
            draw.rectangle(
                [x0 + ox - r, y0 + oy - r, x0 + ox + r - 1, y0 + oy + r - 1],
                fill=pip_col,
            )

    def render(self) -> Image.Image:
        img, draw = self._new_canvas(self.BG_COLOR)

        eff_stake = (
            self._effective_stake(self.stake) if self.bank.balance >= 10 else self.stake
        )
        streak_col = (250, 204, 21) if self.streak > 0 else (148, 174, 162)
        self._draw_header(
            draw,
            "КОСТИ 2D6",
            self.HEADER_BG,
            (250, 204, 21),
            f"СТАВКА: {eff_stake}",
            f"СЕРИЯ: {self.streak}",
            streak_col,
        )

        # Dice arena with tumbling bounce offsets
        if self.rolling:
            phase = int(self._roll_elapsed * 16.0)
            dy1 = (-6, -3, 0, 3, -4, 2)[phase % 6]
            dy2 = (3, -5, 1, -4, 3, -2)[phase % 6]
        else:
            dy1 = 0
            dy2 = 0

        hl = (not self.rolling) and self.last_win > 0 and self._flash_timer > 0.0
        self._draw_die(draw, 18, 43 + dy1, self.die1, highlight=hl)
        self._draw_die(draw, 75, 43 + dy2, self.die2, highlight=hl)

        # Sum indicator
        total = self.die1 + self.die2
        if self.rolling:
            sum_txt = "СУММА: ?"
            sum_col = (148, 184, 168)
        elif self.die1 == self.die2:
            sum_txt = f"ДУБЛЬ! СУММА: {total}"
            sum_col = (250, 204, 21)
        else:
            sum_txt = f"СУММА: {total}"
            sum_col = (248, 250, 252)
        self._draw_centered(draw, 95, sum_txt, self.font_ru, sum_col)

        # Result flash banner
        b_out = (
            self._banner_color
            if (self._flash_timer > 0.0 and (self.tick_count // 3) % 2 == 0)
            else (34, 72, 54)
        )
        draw.rectangle([6, 113, WIDTH - 7, 139], fill=(14, 36, 26), outline=b_out, width=1)
        self._draw_banner_centered(draw, 119, self._banner_text, self._banner_color)

        # 2x2 Bet selection grid
        self._draw_centered(draw, 145, "СТАВКА • ↑↓ СУММА", self.font_ru_xs, (156, 192, 174))
        for idx, (_, label, _) in enumerate(self.BET_TYPES):
            row = idx // 2
            col = idx % 2
            bx0 = 6 + col * 63
            by0 = 159 + row * 31
            bx1 = bx0 + 59
            by1 = by0 + 26
            is_sel = idx == self.bet_idx
            fill = (22, 92, 62) if is_sel else (15, 40, 30)
            outline = (250, 204, 21) if is_sel else (38, 78, 60)
            draw.rectangle([bx0, by0, bx1, by1], fill=fill, outline=outline, width=2 if is_sel else 1)
            lw = self._text_w(draw, label, self.font_ru_xs)
            draw.text(
                (bx0 + (bx1 - bx0 - lw) // 2, by0 + 8),
                label,
                font=self.font_ru_xs,
                fill=(255, 255, 255) if is_sel else (186, 208, 198),
            )

        self._draw_footer(draw, "КРУТИ:ТИП • КЛИК:БРОСОК", self.FOOTER_BG)
        return img


# ---------------------------------------------------------------------------
# 4. BLACKJACK 21
# ---------------------------------------------------------------------------


class CasinoBlackjackGame(_CasinoBaseGame):
    """Roller-native Blackjack 21 with crisp pixel-art cards, dealer animation & 3:2 payout."""

    key = "casino_blackjack"
    name = "Блэкджек 21"
    controls_hint = "Роллер / ←→: Выбор | Клик / Space: ОК | R: Сброс"

    BG_COLOR = (10, 26, 20)
    HEADER_BG = (14, 36, 28)
    FOOTER_BG = (12, 32, 24)

    STAKES: tuple[int, ...] = (20, 50, 100, 250)
    RANKS: tuple[str, ...] = ("A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K")
    SUITS: tuple[str, ...] = ("H", "D", "S", "C")
    ACTIONS: tuple[str, ...] = ("ЕЩЁ", "ХВАТИТ", "УДВОИТЬ")

    def reset(self) -> None:
        super().reset()
        self._rng = random.Random()
        self.stake_idx: int = 1  # 50 chips
        self.current_stake: int = 0
        self.phase: str = "betting"  # "betting", "player", "dealer", "result"
        self.action_idx: int = 0  # 0=ЕЩЁ, 1=ХВАТИТ, 2=УДВОИТЬ
        self.dealer_hand: list[tuple[str, str]] = []
        self.player_hand: list[tuple[str, str]] = []
        self.dealer_hidden: bool = True
        self._dealer_timer: float = 0.0
        self._deck: list[tuple[str, str]] = []
        self._reshuffle_deck()
        self._banner_text = "КЛИК — РАЗДАТЬ!"
        self._banner_color = (250, 204, 21)
        self._flash_timer = 0.0
        self._sync_bank_score()

    @property
    def stake(self) -> int:
        return self.STAKES[self.stake_idx]

    def _reshuffle_deck(self) -> None:
        # Two-deck shoe for authentic blackjack flow
        self._deck = [(r, s) for _ in range(2) for s in self.SUITS for r in self.RANKS]
        self._rng.shuffle(self._deck)

    def _draw_card(self) -> tuple[str, str]:
        if len(self._deck) < 20:
            self._reshuffle_deck()
        return self._deck.pop()

    @staticmethod
    def _hand_value(hand: list[tuple[str, str]]) -> tuple[int, bool]:
        total = 0
        aces = 0
        for rank, _ in hand:
            if rank == "A":
                total += 11
                aces += 1
            elif rank in ("K", "Q", "J"):
                total += 10
            else:
                total += int(rank)
        while total > 21 and aces > 0:
            total -= 10
            aces -= 1
        return total, (aces > 0)

    def _can_double(self) -> bool:
        return (
            self.phase == "player"
            and len(self.player_hand) == 2
            and self.bank.balance >= self.current_stake
            and self.current_stake > 0
        )

    def _deal_new_hand(self) -> None:
        if self._try_bonus_refill():
            self.phase = "betting"
            return

        stake = self._effective_stake(self.stake)
        if stake <= 0 or not self.bank.place_bet(stake):
            self._try_bonus_refill()
            self.phase = "betting"
            return

        self.current_stake = stake
        self.player_hand = [self._draw_card(), self._draw_card()]
        self.dealer_hand = [self._draw_card(), self._draw_card()]
        self.dealer_hidden = True
        self.action_idx = 0
        self._dealer_timer = 0.0
        self._flash_timer = 0.0

        p_val, _ = self._hand_value(self.player_hand)
        d_val, _ = self._hand_value(self.dealer_hand)

        if p_val == 21:
            self.dealer_hidden = False
            if d_val == 21:
                self.bank.refund(self.current_stake)
                self._banner_text = "ОБА 21 • НИЧЬЯ!"
                self._banner_color = (56, 189, 248)
                self._flash_timer = 1.4
            else:
                # 3:2 Blackjack payout (total return = stake + 1.5*stake)
                payout = self.current_stake + (self.current_stake * 3) // 2
                self.bank.credit(payout, is_win=True, is_jackpot=True)
                self._banner_text = f"БЛЭКДЖЕК! +{payout}"
                self._banner_color = (250, 204, 21)
                self._flash_timer = 2.0
            self.phase = "result"
        else:
            self.phase = "player"
            self._banner_text = "ВАШ ХОД"
            self._banner_color = (134, 239, 172)

        self._sync_bank_score()

    def _start_dealer_turn(self) -> None:
        self.phase = "dealer"
        self._dealer_timer = 0.35
        self._banner_text = "ХОД ДИЛЕРА..."
        self._banner_color = (250, 204, 21)

    def _settle_hand(self) -> None:
        p_val, _ = self._hand_value(self.player_hand)
        d_val, _ = self._hand_value(self.dealer_hand)
        dealer_natural_bj = len(self.dealer_hand) == 2 and d_val == 21
        player_natural_bj = len(self.player_hand) == 2 and p_val == 21

        if p_val > 21:
            self._banner_text = f"ПЕРЕБОР ({p_val})!"
            self._banner_color = (248, 113, 113)
            self._flash_timer = 1.2
        elif d_val > 21 or p_val > d_val:
            payout = self.current_stake * 2
            self.bank.credit(payout, is_win=True, is_jackpot=False)
            self._banner_text = (
                f"ДИЛЕР ПЕРЕБОР! +{payout}" if d_val > 21 else f"ПОБЕДА! +{payout}"
            )
            self._banner_color = (74, 222, 128)
            self._flash_timer = 1.6
        elif p_val == d_val:
            if dealer_natural_bj and not player_natural_bj:
                self._banner_text = "ПРОИГРЫШ: БЛЭКДЖЕК ДИЛЕРА"
                self._banner_color = (248, 113, 113)
                self._flash_timer = 1.2
            else:
                self.bank.refund(self.current_stake)
                self._banner_text = "НИЧЬЯ • ВОЗВРАТ"
                self._banner_color = (56, 189, 248)
                self._flash_timer = 1.2
        else:
            self._banner_text = f"ДИЛЕР {d_val} ПОБЕДИЛ"
            self._banner_color = (248, 113, 113)
            self._flash_timer = 1.0

        self.phase = "result"
        self._sync_bank_score()

    def _do_hit(self) -> None:
        if self.phase != "player":
            return
        self.player_hand.append(self._draw_card())
        p_val, _ = self._hand_value(self.player_hand)
        if p_val > 21:
            self.dealer_hidden = False
            self._settle_hand()
        elif p_val == 21:
            self._start_dealer_turn()
        elif self.action_idx == 2:
            # Double no longer available after 3rd card
            self.action_idx = 0

    def _do_stand(self) -> None:
        if self.phase != "player":
            return
        self._start_dealer_turn()

    def _do_double(self) -> None:
        if self.phase != "player":
            return
        if not self._can_double():
            self._banner_text = "НЕЛЬЗЯ УДВОИТЬ"
            self._banner_color = (251, 146, 60)
            return
        if not self.bank.place_bet(self.current_stake, count_spin=False):
            return
        self.current_stake *= 2
        self._sync_bank_score()
        self.player_hand.append(self._draw_card())
        p_val, _ = self._hand_value(self.player_hand)
        if p_val > 21:
            self.dealer_hidden = False
            self._settle_hand()
        else:
            self._start_dealer_turn()

    def _execute_selected_action(self) -> None:
        if self.phase in ("betting", "result"):
            self._deal_new_hand()
            return
        if self.phase == "dealer":
            # Speed up remaining dealer cards on click
            self._dealer_timer = 0.0
            return
        if self.action_idx == 0:
            self._do_hit()
        elif self.action_idx == 1:
            self._do_stand()
        else:
            self._do_double()

    def on_roller(self, delta: int) -> None:
        if delta == 0:
            return
        step = 1 if delta > 0 else -1
        if self.phase in ("betting", "result"):
            self.stake_idx = (self.stake_idx + step) % len(self.STAKES)
        elif self.phase == "player":
            count = 3 if self._can_double() else 2
            self.action_idx = (self.action_idx + step) % count

    def on_roller_click(self) -> None:
        self._execute_selected_action()

    def _on_key(self, key: str) -> None:
        if self.phase in ("betting", "result"):
            if key in ("left", "down"):
                self.stake_idx = (self.stake_idx - 1) % len(self.STAKES)
            elif key in ("right", "up"):
                self.stake_idx = (self.stake_idx + 1) % len(self.STAKES)
            elif key in ("space", "enter", "return", "z"):
                self._deal_new_hand()
            return

        if self.phase == "player":
            if key == "left":
                self.on_roller(-1)
            elif key == "right":
                self.on_roller(+1)
            elif key == "up":
                self._do_hit()
            elif key == "down":
                self._do_stand()
            elif key == "z":
                self._do_double()
            elif key in ("space", "enter", "return"):
                self._execute_selected_action()
        elif self.phase == "dealer":
            if key in ("space", "enter", "return"):
                self._dealer_timer = 0.0

    def _on_update(self, dt: float) -> None:
        if self._flash_timer > 0.0:
            self._flash_timer = max(0.0, self._flash_timer - dt)

        if self.phase != "dealer":
            return

        self._dealer_timer -= dt
        if self._dealer_timer > 0.0:
            return

        if self.dealer_hidden:
            self.dealer_hidden = False
            self._dealer_timer = 0.42
            return

        d_val, _ = self._hand_value(self.dealer_hand)
        if d_val < 17:
            self.dealer_hand.append(self._draw_card())
            self._dealer_timer = 0.42
        else:
            self._settle_hand()

    @staticmethod
    def _draw_suit_icon(
        draw: ImageDraw.ImageDraw,
        suit: str,
        cx: int,
        cy: int,
        color: tuple[int, int, int],
    ) -> None:
        """Draw crisp 7x7 pixel-art suit icon using solid rectangles (zero missing glyphs)."""
        if suit == "H":  # Heart
            draw.rectangle([cx - 3, cy - 2, cx - 1, cy], fill=color)
            draw.rectangle([cx + 1, cy - 2, cx + 3, cy], fill=color)
            draw.rectangle([cx - 2, cy - 1, cx + 2, cy + 1], fill=color)
            draw.rectangle([cx - 1, cy + 2, cx + 1, cy + 2], fill=color)
            draw.rectangle([cx, cy + 3, cx, cy + 3], fill=color)
        elif suit == "D":  # Diamond
            draw.rectangle([cx, cy - 3, cx, cy + 3], fill=color)
            draw.rectangle([cx - 1, cy - 2, cx + 1, cy + 2], fill=color)
            draw.rectangle([cx - 2, cy - 1, cx + 2, cy + 1], fill=color)
            draw.rectangle([cx - 3, cy, cx + 3, cy], fill=color)
        elif suit == "S":  # Spade
            draw.rectangle([cx, cy - 3, cx, cy - 3], fill=color)
            draw.rectangle([cx - 1, cy - 2, cx + 1, cy - 2], fill=color)
            draw.rectangle([cx - 2, cy - 1, cx + 2, cy + 1], fill=color)
            draw.rectangle([cx - 3, cy, cx + 3, cy + 1], fill=color)
            draw.rectangle([cx, cy + 2, cx, cy + 2], fill=color)
            draw.rectangle([cx - 2, cy + 3, cx + 2, cy + 3], fill=color)
        else:  # Club
            draw.rectangle([cx - 1, cy - 3, cx + 1, cy - 1], fill=color)
            draw.rectangle([cx - 3, cy - 1, cx - 1, cy + 1], fill=color)
            draw.rectangle([cx + 1, cy - 1, cx + 3, cy + 1], fill=color)
            draw.rectangle([cx - 1, cy, cx + 1, cy + 1], fill=color)
            draw.rectangle([cx, cy + 2, cx, cy + 2], fill=color)
            draw.rectangle([cx - 2, cy + 3, cx + 2, cy + 3], fill=color)

    def _draw_playing_card(
        self,
        draw: ImageDraw.ImageDraw,
        x0: int,
        y0: int,
        card: tuple[str, str],
        *,
        face_down: bool = False,
    ) -> None:
        cw, ch = 26, 36
        # Drop shadow
        draw.rectangle([x0 + 2, y0 + 2, x0 + cw + 1, y0 + ch + 1], fill=(5, 14, 10))
        if face_down:
            draw.rectangle([x0, y0, x0 + cw - 1, y0 + ch - 1], fill=(29, 78, 216), outline=(226, 232, 240), width=1)
            draw.rectangle([x0 + 3, y0 + 3, x0 + cw - 4, y0 + ch - 4], fill=(30, 64, 175), outline=(96, 165, 250), width=1)
            # Crisp pixel diamond in card back center
            mx, my = x0 + cw // 2, y0 + ch // 2
            draw.rectangle([mx - 1, my - 4, mx + 1, my + 4], fill=(147, 197, 253))
            draw.rectangle([mx - 3, my - 2, mx + 3, my + 2], fill=(147, 197, 253))
            draw.rectangle([mx - 1, my - 1, mx + 1, my + 1], fill=(29, 78, 216))
            return

        rank, suit = card
        col = (215, 32, 32) if suit in ("H", "D") else (15, 23, 42)
        draw.rectangle([x0, y0, x0 + cw - 1, y0 + ch - 1], fill=(248, 250, 252), outline=(42, 54, 72), width=1)
        draw.text((x0 + 3, y0 + 1), rank, font=self.font_card, fill=col)
        self._draw_suit_icon(draw, suit, x0 + cw // 2, y0 + 24, col)

    def _draw_hand(
        self,
        draw: ImageDraw.ImageDraw,
        hand: list[tuple[str, str]],
        y0: int,
        *,
        hide_second: bool = False,
    ) -> None:
        if not hand:
            # Subtle empty felt slot outline
            draw.rectangle([40, y0, 65, y0 + 35], fill=(12, 32, 24), outline=(30, 66, 50), width=1)
            draw.rectangle([70, y0, 95, y0 + 35], fill=(12, 32, 24), outline=(30, 66, 50), width=1)
            return

        cw = 26
        n = len(hand)
        step = 28 if n <= 4 else max(15, (WIDTH - 12 - cw) // max(1, n - 1))
        total_w = cw + step * (n - 1)
        start_x = max(5, (WIDTH - total_w) // 2)

        for idx, card in enumerate(hand):
            self._draw_playing_card(
                draw,
                start_x + idx * step,
                y0,
                card,
                face_down=(hide_second and idx == 1),
            )

    def render(self) -> Image.Image:
        img, draw = self._new_canvas(self.BG_COLOR)

        shown_stake = (
            self.current_stake
            if self.phase in ("player", "dealer")
            else (
                self._effective_stake(self.stake)
                if self.bank.balance >= 10
                else self.stake
            )
        )
        self._draw_header(
            draw,
            "БЛЭКДЖЕК 21",
            self.HEADER_BG,
            (250, 204, 21),
            f"СТАВКА: {shown_stake}",
            "3:2 БЛЭКДЖЕК",
            (134, 239, 172),
        )

        # Dealer section (y: 31..83)
        if not self.dealer_hand:
            d_txt = "ДИЛЕР: —"
        elif self.dealer_hidden:
            v0, _ = self._hand_value([self.dealer_hand[0]])
            d_txt = f"ДИЛЕР: {v0}+?"
        else:
            dv, _ = self._hand_value(self.dealer_hand)
            d_txt = f"ДИЛЕР: {dv}"
        draw.text((7, 31), d_txt, font=self.font_ru_xs, fill=(248, 180, 180))
        self._draw_hand(draw, self.dealer_hand, 43, hide_second=self.dealer_hidden)

        # Center status / result bar (y: 85..107)
        b_out = (
            self._banner_color
            if (self._flash_timer > 0.0 and (self.tick_count // 3) % 2 == 0)
            else (34, 72, 54)
        )
        draw.rectangle([5, 85, WIDTH - 6, 107], fill=(14, 36, 26), outline=b_out, width=1)
        self._draw_centered(draw, 90, self._banner_text, self.font_ru_xs, self._banner_color)

        # Player section (y: 111..164)
        if not self.player_hand:
            p_txt = "ВЫ: —"
            p_col = (148, 196, 178)
        else:
            pv, _ = self._hand_value(self.player_hand)
            p_txt = f"ВЫ: {pv}"
            p_col = (250, 204, 21) if pv == 21 else ((248, 113, 113) if pv > 21 else (74, 222, 128))
        draw.text((7, 111), p_txt, font=self.font_ru_xs, fill=p_col)
        self._draw_hand(draw, self.player_hand, 123, hide_second=False)

        # Bottom controls (y: 168..220)
        if self.phase in ("betting", "result"):
            draw.rectangle([6, 169, WIDTH - 7, 189], fill=(15, 42, 30), outline=(48, 92, 72), width=1)
            self._draw_centered(
                draw,
                173,
                f"◄  СТАВКА: {shown_stake} Ф  ►",
                self.font_ru_xs,
                (250, 204, 21),
            )
            draw.rectangle([6, 194, WIDTH - 7, 218], fill=(22, 128, 72), outline=(250, 204, 21), width=2)
            self._draw_centered(draw, 199, "РАЗДАТЬ", self.font_ru, (255, 255, 255))
        elif self.phase == "player":
            # Row 1: ЕЩЁ | ХВАТИТ
            can_dbl = self._can_double()
            for idx, label, bx0, bx1 in (
                (0, "ЕЩЁ", 6, 65),
                (1, "ХВАТИТ", 69, WIDTH - 7),
            ):
                is_sel = self.action_idx == idx
                fill = (22, 128, 72) if is_sel else (15, 42, 30)
                out = (250, 204, 21) if is_sel else (42, 82, 64)
                draw.rectangle([bx0, 170, bx1, 193], fill=fill, outline=out, width=2 if is_sel else 1)
                lw = self._text_w(draw, label, self.font_ru_xs)
                draw.text(
                    (bx0 + (bx1 - bx0 - lw) // 2, 176),
                    label,
                    font=self.font_ru_xs,
                    fill=(255, 255, 255) if is_sel else (196, 216, 206),
                )

            # Row 2: УДВОИТЬ
            is_dbl_sel = self.action_idx == 2 and can_dbl
            if can_dbl:
                fill = (161, 98, 7) if is_dbl_sel else (32, 42, 26)
                out = (250, 204, 21) if is_dbl_sel else (92, 86, 46)
                txt_col = (255, 255, 255) if is_dbl_sel else (228, 212, 152)
            else:
                fill = (14, 30, 24)
                out = (30, 52, 42)
                txt_col = (84, 108, 96)
            draw.rectangle([6, 197, WIDTH - 7, 218], fill=fill, outline=out, width=2 if is_dbl_sel else 1)
            self._draw_centered(draw, 202, "УДВОИТЬ (x2)", self.font_ru_xs, txt_col)
        else:
            # Dealer turn box
            draw.rectangle([6, 182, WIDTH - 7, 208], fill=(15, 40, 30), outline=(52, 92, 72), width=1)
            self._draw_centered(draw, 190, "ДИЛЕР ДОБИРАЕТ ДО 17", self.font_ru_xs, (250, 204, 21))

        self._draw_footer(draw, "КРУТИ:ВЫБОР • КЛИК:ОК", self.FOOTER_BG)
        return img


# Register into aula_hub.games even when aula_hub.casino is imported before aula_hub.games.
from . import games as _games_mod

if hasattr(_games_mod, "_register_casino_games"):
    _games_mod._register_casino_games(
        CasinoSlotsGame,
        CasinoRouletteGame,
        CasinoDiceGame,
        CasinoBlackjackGame,
    )
