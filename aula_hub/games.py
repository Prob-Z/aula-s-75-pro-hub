"""Six arcade + four casino playable 135x240 RGB mini-games for the AULA S75 Pro TFT screen (with roller & high-FPS rect rendering)."""

from __future__ import annotations

import math
import random
import sys
from collections import deque
from typing import Any

from PIL import Image, ImageDraw, ImageFont

WIDTH = 135
HEIGHT = 240

_FONT_BOLD_PATH = r"C:\Windows\Fonts\segoeuib.ttf"
_FONT_MONO_PATH = r"C:\Windows\Fonts\consolab.ttf"


def _load_font(path: str, size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for candidate in (path, path.rsplit("\\", 1)[-1]):
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


class BaseGame:
    """Common interface and drawing helpers for 135x240 TFT games."""

    WIDTH = WIDTH
    HEIGHT = HEIGHT
    name: str = "Game"
    controls_hint: str = "Arrows / Space / Z / R"
    supports_roller: bool = False

    def __init__(self) -> None:
        self.font_hud = _load_font(_FONT_BOLD_PATH, 10)
        self.font_lg = _load_font(_FONT_BOLD_PATH, 14)
        self.font_mono = _load_font(_FONT_MONO_PATH, 10)
        self.font_sm = _load_font(_FONT_MONO_PATH, 9)
        self.font_ru_sm = _load_font(_FONT_BOLD_PATH, 9)

        self.score: int = 0
        self.high_score: int = 0
        self.game_over: bool = False
        self.tick_count: int = 0
        self.reset()

    def reset(self) -> None:
        """Reset game state while preserving high_score."""
        self.score = 0
        self.game_over = False
        self.tick_count = 0

    def handle_key(self, key: str) -> None:
        """Handle normalized key input: left, right, up, down, space, z, r."""
        norm = str(key or "").strip().lower()
        if norm == "r":
            self.reset()
            return
        self._on_key(norm)

    def on_key(self, key: str) -> None:
        """Alias for handle_key()."""
        self.handle_key(key)

    def on_roller(self, delta: int) -> None:
        """Handle rotary knob rotation (delta > 0 = CW/right, delta < 0 = CCW/left)."""
        steps = int(delta)
        if steps == 0:
            return
        key = "right" if steps > 0 else "left"
        for _ in range(min(abs(steps), 8)):
            self.handle_key(key)

    def on_roller_click(self) -> None:
        """Handle rotary knob press (restarts on game over, else acts as space)."""
        if self.game_over:
            self.reset()
            return
        self.handle_key("space")

    def _on_key(self, key: str) -> None:
        raise NotImplementedError

    def update(self, dt: float = 1.0 / 30.0) -> None:
        """Advance simulation by dt seconds."""
        self.tick_count += 1
        if not self.game_over:
            clamped_dt = max(0.0, min(0.1, float(dt)))
            self._on_update(clamped_dt)
            if self.score > self.high_score:
                self.high_score = self.score

    def step(self, dt: float = 1.0 / 30.0) -> None:
        """Alias for update()."""
        self.update(dt)

    def _on_update(self, dt: float) -> None:
        raise NotImplementedError

    def render(self) -> Image.Image:
        """Render the current frame as a 135x240 RGB PIL Image."""
        raise NotImplementedError

    def _new_canvas(self, bg: tuple[int, int, int] = (10, 14, 24)) -> tuple[Image.Image, ImageDraw.ImageDraw]:
        img = Image.new("RGB", (WIDTH, HEIGHT), bg)
        return img, ImageDraw.Draw(img)

    def _text_w(self, draw: ImageDraw.ImageDraw, text: str, font: Any) -> int:
        try:
            return int(round(draw.textlength(text, font=font)))
        except Exception:
            box = draw.textbbox((0, 0), text, font=font)
            return int(box[2] - box[0])

    def _draw_centered(
        self,
        draw: ImageDraw.ImageDraw,
        y: int,
        text: str,
        font: Any,
        fill: tuple[int, int, int],
    ) -> None:
        w = self._text_w(draw, text, font)
        draw.text(((WIDTH - w) // 2, y), text, font=font, fill=fill)

    def _draw_game_over_overlay(
        self, draw: ImageDraw.ImageDraw, subtitle: str = "PRESS R TO RETRY"
    ) -> None:
        draw.rounded_rectangle(
            [11, 86, WIDTH - 12, 152],
            radius=8,
            fill=(15, 23, 42),
            outline=(248, 113, 113),
            width=2,
        )
        self._draw_centered(draw, 94, "GAME OVER", self.font_lg, (248, 113, 113))
        self._draw_centered(draw, 114, f"SCORE: {self.score}", self.font_mono, (248, 250, 252))
        self._draw_centered(draw, 130, subtitle, self.font_sm, (148, 163, 184))


class TetrisGame(BaseGame):
    """Classic 10x19 neon Tetris with 7-bag pieces, ghost preview, and wall kicks."""

    name = "Tetris"
    controls_hint = "Left/Right: Move | Up/Z: Rotate | Down: Soft | Space: Drop | R: Reset"

    COLS = 10
    ROWS = 19
    CELL = 10
    BOARD_X = 3
    BOARD_Y = 30

    SHAPES: dict[str, list[list[tuple[int, int]]]] = {
        "I": [
            [(0, 1), (1, 1), (2, 1), (3, 1)],
            [(2, 0), (2, 1), (2, 2), (2, 3)],
            [(0, 2), (1, 2), (2, 2), (3, 2)],
            [(1, 0), (1, 1), (1, 2), (1, 3)],
        ],
        "O": [
            [(1, 0), (2, 0), (1, 1), (2, 1)],
        ],
        "T": [
            [(1, 0), (0, 1), (1, 1), (2, 1)],
            [(1, 0), (1, 1), (2, 1), (1, 2)],
            [(0, 1), (1, 1), (2, 1), (1, 2)],
            [(1, 0), (0, 1), (1, 1), (1, 2)],
        ],
        "S": [
            [(1, 0), (2, 0), (0, 1), (1, 1)],
            [(1, 0), (1, 1), (2, 1), (2, 2)],
            [(1, 1), (2, 1), (0, 2), (1, 2)],
            [(0, 0), (0, 1), (1, 1), (1, 2)],
        ],
        "Z": [
            [(0, 0), (1, 0), (1, 1), (2, 1)],
            [(2, 0), (1, 1), (2, 1), (1, 2)],
            [(0, 1), (1, 1), (1, 2), (2, 2)],
            [(1, 0), (0, 1), (1, 1), (0, 2)],
        ],
        "J": [
            [(0, 0), (0, 1), (1, 1), (2, 1)],
            [(1, 0), (2, 0), (1, 1), (1, 2)],
            [(0, 1), (1, 1), (2, 1), (2, 2)],
            [(1, 0), (1, 1), (0, 2), (1, 2)],
        ],
        "L": [
            [(2, 0), (0, 1), (1, 1), (2, 1)],
            [(1, 0), (1, 1), (1, 2), (2, 2)],
            [(0, 1), (1, 1), (2, 1), (0, 2)],
            [(0, 0), (1, 0), (1, 1), (1, 2)],
        ],
    }

    COLORS: dict[str, tuple[int, int, int]] = {
        "I": (34, 211, 238),
        "O": (250, 204, 21),
        "T": (192, 132, 252),
        "S": (74, 222, 128),
        "Z": (248, 113, 113),
        "J": (96, 165, 250),
        "L": (251, 146, 60),
    }

    def reset(self) -> None:
        super().reset()
        self._rng = random.Random()
        self.grid: list[list[str | None]] = [[None] * self.COLS for _ in range(self.ROWS)]
        self.lines = 0
        self.level = 1
        self._drop_accum = 0.0
        self._bag: list[str] = []
        self.next_kind = self._draw_from_bag()
        self.cur_kind = ""
        self.cur_rot = 0
        self.cur_x = 3
        self.cur_y = 0
        self._spawn_piece()

    def _draw_from_bag(self) -> str:
        if not self._bag:
            self._bag = list(self.SHAPES.keys())
            self._rng.shuffle(self._bag)
        return self._bag.pop()

    def _cells_for(self, kind: str, rot: int, x: int, y: int) -> list[tuple[int, int]]:
        rots = self.SHAPES[kind]
        shape = rots[rot % len(rots)]
        return [(x + dx, y + dy) for dx, dy in shape]

    def _valid(self, kind: str, rot: int, x: int, y: int) -> bool:
        for cx, cy in self._cells_for(kind, rot, x, y):
            if cx < 0 or cx >= self.COLS or cy >= self.ROWS:
                return False
            if cy >= 0 and self.grid[cy][cx] is not None:
                return False
        return True

    def _spawn_piece(self) -> None:
        self.cur_kind = self.next_kind
        self.next_kind = self._draw_from_bag()
        self.cur_rot = 0
        self.cur_x = 3
        self.cur_y = 0
        if not self._valid(self.cur_kind, self.cur_rot, self.cur_x, self.cur_y):
            self.game_over = True

    def _lock_piece(self) -> None:
        for cx, cy in self._cells_for(self.cur_kind, self.cur_rot, self.cur_x, self.cur_y):
            if 0 <= cy < self.ROWS and 0 <= cx < self.COLS:
                self.grid[cy][cx] = self.cur_kind
        # Clear full rows
        kept = [row for row in self.grid if any(cell is None for cell in row)]
        cleared = self.ROWS - len(kept)
        if cleared > 0:
            self.grid = [[None] * self.COLS for _ in range(cleared)] + kept
            self.lines += cleared
            pts = (0, 100, 300, 500, 800)[min(4, cleared)]
            self.score += pts * self.level
            self.level = 1 + (self.lines // 10)
        if self.score > self.high_score:
            self.high_score = self.score
        self._spawn_piece()

    def _rotate(self, delta: int) -> None:
        rots = len(self.SHAPES[self.cur_kind])
        new_rot = (self.cur_rot + delta) % rots
        for kick_x in (0, -1, 1, -2, 2):
            if self._valid(self.cur_kind, new_rot, self.cur_x + kick_x, self.cur_y):
                self.cur_rot = new_rot
                self.cur_x += kick_x
                return

    def _on_key(self, key: str) -> None:
        if self.game_over:
            return
        if key == "left":
            if self._valid(self.cur_kind, self.cur_rot, self.cur_x - 1, self.cur_y):
                self.cur_x -= 1
        elif key == "right":
            if self._valid(self.cur_kind, self.cur_rot, self.cur_x + 1, self.cur_y):
                self.cur_x += 1
        elif key == "up":
            self._rotate(1)
        elif key == "z":
            self._rotate(-1)
        elif key == "down":
            if self._valid(self.cur_kind, self.cur_rot, self.cur_x, self.cur_y + 1):
                self.cur_y += 1
                self.score += 1
                self._drop_accum = 0.0
            else:
                self._lock_piece()
        elif key == "space":
            dropped = 0
            while self._valid(self.cur_kind, self.cur_rot, self.cur_x, self.cur_y + 1):
                self.cur_y += 1
                dropped += 1
            self.score += dropped * 2
            self._lock_piece()
            self._drop_accum = 0.0

    def _on_update(self, dt: float) -> None:
        interval = max(0.08, 0.55 - (self.level - 1) * 0.045)
        self._drop_accum += dt
        if self._drop_accum >= interval:
            self._drop_accum -= interval
            if self._valid(self.cur_kind, self.cur_rot, self.cur_x, self.cur_y + 1):
                self.cur_y += 1
            else:
                self._lock_piece()

    def _draw_block(
        self, draw: ImageDraw.ImageDraw, px: int, py: int, size: int, color: tuple[int, int, int]
    ) -> None:
        # Pure 1-rect crisp neon block with 1px dark seam (minimal diff rects -> 30 FPS)
        draw.rectangle([px + 1, py + 1, px + size - 1, py + size - 1], fill=color)

    def render(self) -> Image.Image:
        img, draw = self._new_canvas((9, 12, 22))
        # Header HUD
        draw.rectangle([0, 0, WIDTH - 1, 26], fill=(15, 21, 36))
        draw.text((4, 2), "TETRIS", font=self.font_hud, fill=(34, 211, 238))
        sc_txt = f"{self.score}"
        sw = self._text_w(draw, sc_txt, self.font_mono)
        draw.text((WIDTH - 5 - sw, 2), sc_txt, font=self.font_mono, fill=(248, 250, 252))
        draw.text((4, 14), f"HI:{self.high_score}", font=self.font_sm, fill=(148, 163, 184))
        draw.text((76, 14), f"LVL:{self.level}", font=self.font_sm, fill=(250, 204, 21))

        # Board frame (pure flat solid interior -> zero background noise on piece erase)
        bw = self.COLS * self.CELL
        bh = self.ROWS * self.CELL
        draw.rectangle(
            [self.BOARD_X - 1, self.BOARD_Y - 1, self.BOARD_X + bw, self.BOARD_Y + bh],
            fill=(12, 16, 28),
            outline=(46, 58, 86),
            width=1,
        )

        # Locked blocks
        for r in range(self.ROWS):
            for c in range(self.COLS):
                kind = self.grid[r][c]
                if kind is not None:
                    self._draw_block(
                        draw,
                        self.BOARD_X + c * self.CELL,
                        self.BOARD_Y + r * self.CELL,
                        self.CELL,
                        self.COLORS[kind],
                    )

        # Ghost piece (solid tinted inner rects -> 1 rect per cell)
        if not self.game_over:
            ghost_y = self.cur_y
            while self._valid(self.cur_kind, self.cur_rot, self.cur_x, ghost_y + 1):
                ghost_y += 1
            ghost_col = tuple(max(30, c // 4) for c in self.COLORS[self.cur_kind])
            for cx, cy in self._cells_for(self.cur_kind, self.cur_rot, self.cur_x, ghost_y):
                if 0 <= cy < self.ROWS:
                    px = self.BOARD_X + cx * self.CELL
                    py = self.BOARD_Y + cy * self.CELL
                    draw.rectangle([px + 2, py + 2, px + self.CELL - 2, py + self.CELL - 2], fill=ghost_col)

            # Active piece
            for cx, cy in self._cells_for(self.cur_kind, self.cur_rot, self.cur_x, self.cur_y):
                if 0 <= cy < self.ROWS:
                    self._draw_block(
                        draw,
                        self.BOARD_X + cx * self.CELL,
                        self.BOARD_Y + cy * self.CELL,
                        self.CELL,
                        self.COLORS[self.cur_kind],
                    )

        # Right sidebar (x = 106 .. 132)
        sx = 106
        draw.text((sx + 2, 31), "NEXT", font=self.font_sm, fill=(148, 163, 184))
        draw.rectangle([sx, 42, WIDTH - 3, 72], fill=(15, 21, 36), outline=(36, 48, 72), width=1)
        for cx, cy in self.SHAPES[self.next_kind][0]:
            px = sx + 3 + cx * 5
            py = 48 + cy * 5
            draw.rectangle([px, py, px + 4, py + 4], fill=self.COLORS[self.next_kind])

        draw.text((sx + 2, 82), "LNS", font=self.font_sm, fill=(148, 163, 184))
        draw.text((sx + 2, 93), f"{self.lines}", font=self.font_mono, fill=(248, 250, 252))

        # Bottom hint bar
        draw.rectangle([0, 223, WIDTH - 1, HEIGHT - 1], fill=(13, 18, 30))
        draw.text((4, 226), "ARW:MOV Z:ROT SPC:DRP", font=self.font_sm, fill=(120, 136, 160))

        if self.game_over:
            self._draw_game_over_overlay(draw)
        return img


class SnakeGame(BaseGame):
    """Neon grid Snake with roller 90-deg turning, turn buffer, and bonus golden fruit."""

    name = "Snake"
    controls_hint = "Роллер / Arrows: Поворот | Клик / Space: Ускорение | R: Reset"
    supports_roller = True

    COLS = 13
    ROWS = 19
    CELL = 10
    BOARD_X = 2
    BOARD_Y = 30

    DIRS = {
        "up": (0, -1),
        "down": (0, 1),
        "left": (-1, 0),
        "right": (1, 0),
    }

    def reset(self) -> None:
        super().reset()
        self._rng = random.Random()
        self.snake: deque[tuple[int, int]] = deque([(6, 9), (5, 9), (4, 9)])
        self.direction: tuple[int, int] = (1, 0)
        self._turn_queue: deque[tuple[int, int]] = deque(maxlen=2)
        self._move_accum = 0.0
        self._apples_eaten = 0
        self.food_is_bonus = False
        self.food: tuple[int, int] = (9, 9)
        self._spawn_food()

    def _spawn_food(self) -> None:
        occupied = set(self.snake)
        free = [
            (x, y)
            for y in range(self.ROWS)
            for x in range(self.COLS)
            if (x, y) not in occupied
        ]
        if not free:
            self.game_over = True
            return
        self.food = self._rng.choice(free)
        self.food_is_bonus = (self._apples_eaten > 0 and self._apples_eaten % 5 == 0)

    def _step_snake(self) -> None:
        if self.game_over:
            return
        if self._turn_queue:
            self.direction = self._turn_queue.popleft()
        hx, hy = self.snake[0]
        nx, ny = hx + self.direction[0], hy + self.direction[1]

        if nx < 0 or nx >= self.COLS or ny < 0 or ny >= self.ROWS:
            self.game_over = True
            return

        will_grow = (nx, ny) == self.food
        body_check = list(self.snake) if will_grow else list(self.snake)[:-1]
        if (nx, ny) in body_check:
            self.game_over = True
            return

        self.snake.appendleft((nx, ny))
        if will_grow:
            self._apples_eaten += 1
            self.score += 30 if self.food_is_bonus else 10
            if self.score > self.high_score:
                self.high_score = self.score
            self._spawn_food()
        else:
            self.snake.pop()

    def on_roller(self, delta: int) -> None:
        """Turn snake 90 deg CW (delta > 0) or CCW (delta < 0) relative to current heading."""
        if self.game_over or delta == 0:
            return
        steps = min(abs(int(delta)), 2)
        cw = delta > 0
        for _ in range(steps):
            dx, dy = self._turn_queue[-1] if self._turn_queue else self.direction
            nd = (-dy, dx) if cw else (dy, -dx)
            if (nd[0] + dx, nd[1] + dy) != (0, 0) and nd != (dx, dy):
                self._turn_queue.append(nd)

    def _on_key(self, key: str) -> None:
        if self.game_over:
            return
        if key in self.DIRS:
            nd = self.DIRS[key]
            last_dir = self._turn_queue[-1] if self._turn_queue else self.direction
            if (nd[0] + last_dir[0], nd[1] + last_dir[1]) != (0, 0) and nd != last_dir:
                self._turn_queue.append(nd)
        elif key in ("space", "z"):
            self._step_snake()
            self._move_accum = 0.0

    def _on_update(self, dt: float) -> None:
        interval = max(0.07, 0.17 - (len(self.snake) - 3) * 0.003)
        self._move_accum += dt
        if self._move_accum >= interval:
            self._move_accum -= interval
            self._step_snake()

    def render(self) -> Image.Image:
        img, draw = self._new_canvas((8, 13, 20))
        draw.rectangle([0, 0, WIDTH - 1, 26], fill=(14, 22, 34))
        draw.text((4, 2), "SNAKE", font=self.font_hud, fill=(74, 222, 128))
        sc_txt = f"{self.score}"
        sw = self._text_w(draw, sc_txt, self.font_mono)
        draw.text((WIDTH - 5 - sw, 2), sc_txt, font=self.font_mono, fill=(248, 250, 252))
        draw.text((4, 14), f"HI:{self.high_score}", font=self.font_sm, fill=(148, 163, 184))
        draw.text((76, 14), f"LEN:{len(self.snake)}", font=self.font_sm, fill=(52, 211, 153))

        bw = self.COLS * self.CELL
        bh = self.ROWS * self.CELL
        # Pure flat solid board background -> only head + tail diff per move!
        draw.rectangle(
            [self.BOARD_X - 1, self.BOARD_Y - 1, self.BOARD_X + bw, self.BOARD_Y + bh],
            fill=(10, 17, 26),
            outline=(38, 56, 78),
            width=1,
        )

        # Food (crisp solid square rect)
        fx = self.BOARD_X + self.food[0] * self.CELL
        fy = self.BOARD_Y + self.food[1] * self.CELL
        food_col = (250, 204, 21) if self.food_is_bonus else (244, 63, 94)
        draw.rectangle([fx + 1, fy + 1, fx + self.CELL - 2, fy + self.CELL - 2], fill=food_col)
        draw.rectangle([fx + 3, fy + 3, fx + 4, fy + 4], fill=(255, 255, 255))

        # Snake segments (constant solid color per body cell so moving only dirties head + tail!)
        for idx, (sx, sy) in enumerate(self.snake):
            px = self.BOARD_X + sx * self.CELL
            py = self.BOARD_Y + sy * self.CELL
            if idx == 0:
                draw.rectangle([px + 1, py + 1, px + self.CELL - 2, py + self.CELL - 2], fill=(74, 222, 128))
                dx, dy = self.direction
                if dx != 0:
                    ex = px + (6 if dx > 0 else 2)
                    draw.rectangle([ex, py + 2, ex + 1, py + 3], fill=(10, 15, 25))
                    draw.rectangle([ex, py + 6, ex + 1, py + 7], fill=(10, 15, 25))
                else:
                    ey = py + (6 if dy > 0 else 2)
                    draw.rectangle([px + 2, ey, px + 3, ey + 1], fill=(10, 15, 25))
                    draw.rectangle([px + 6, ey, px + 7, ey + 1], fill=(10, 15, 25))
            else:
                draw.rectangle([px + 1, py + 1, px + self.CELL - 2, py + self.CELL - 2], fill=(34, 197, 94))

        draw.rectangle([0, 223, WIDTH - 1, HEIGHT - 1], fill=(13, 18, 30))
        draw.text((4, 226), "KNOB/ARW:TURN SPC:GO", font=self.font_sm, fill=(120, 136, 160))

        if self.game_over:
            self._draw_game_over_overlay(draw)
        return img


class ArkanoidGame(BaseGame):
    """Neon brick-breaker Arkanoid with roller paddle control, multi-hit bricks, and power-ups."""

    name = "Arkanoid"
    controls_hint = "Роллер / Left-Right: Ракетка | Клик / Space: Старт | R: Reset"
    supports_roller = True

    AREA_X0 = 3
    AREA_X1 = WIDTH - 4
    AREA_Y0 = 28
    AREA_Y1 = 224
    PADDLE_Y = 212
    PADDLE_H = 6
    BALL_R = 3

    ROW_COLORS = [
        (248, 113, 113),
        (251, 146, 60),
        (250, 204, 21),
        (74, 222, 128),
        (56, 189, 248),
        (167, 139, 250),
    ]

    def reset(self) -> None:
        super().reset()
        self._rng = random.Random()
        self.lives = 3
        self.level = 1
        self.paddle_w = 30.0
        self.paddle_x = (self.AREA_X0 + self.AREA_X1 - self.paddle_w) / 2.0
        self._paddle_vx = 0.0
        self._wide_timer = 0.0
        self.bricks: list[dict[str, Any]] = []
        self.powerups: list[dict[str, Any]] = []
        self._build_bricks()
        self._attach_ball()

    def _build_bricks(self) -> None:
        self.bricks.clear()
        cols = 8
        rows = 6
        margin_x = 5
        gap = 2
        usable_w = (self.AREA_X1 - self.AREA_X0) - 2 * margin_x + 2
        bw = (usable_w - (cols - 1) * gap) // cols
        bh = 7
        for r in range(rows):
            for c in range(cols):
                bx = self.AREA_X0 + margin_x + c * (bw + gap)
                by = self.AREA_Y0 + 8 + r * (bh + 2)
                hp = 2 if r == 0 else 1
                self.bricks.append(
                    {
                        "x": bx,
                        "y": by,
                        "w": bw,
                        "h": bh,
                        "hp": hp,
                        "color": self.ROW_COLORS[r % len(self.ROW_COLORS)],
                    }
                )

    def _attach_ball(self) -> None:
        self.ball_attached = True
        self.ball_x = self.paddle_x + self.paddle_w / 2.0
        self.ball_y = float(self.PADDLE_Y - self.BALL_R - 1)
        self.ball_vx = 58.0
        self.ball_vy = -105.0

    def _launch_ball(self) -> None:
        if self.ball_attached:
            self.ball_attached = False
            speed = 118.0 + min(45.0, (self.level - 1) * 10.0)
            angle = self._rng.choice([-0.42, -0.25, 0.25, 0.42])
            self.ball_vx = speed * math.sin(angle)
            self.ball_vy = -speed * math.cos(angle)

    def on_roller(self, delta: int) -> None:
        """Slide Arkanoid paddle smoothly by +-14 px per knob detent."""
        if self.game_over or delta == 0:
            return
        self._paddle_vx = 0.0
        self.paddle_x = max(
            self.AREA_X0 + 1,
            min(self.AREA_X1 - self.paddle_w - 1, self.paddle_x + float(delta) * 14.0),
        )

    def on_roller_click(self) -> None:
        """Launch ball or restart on game over."""
        if self.game_over:
            self.reset()
            return
        self._launch_ball()

    def _on_key(self, key: str) -> None:
        if self.game_over:
            return
        if key == "left":
            self.paddle_x = max(self.AREA_X0 + 1, self.paddle_x - 10.0)
            self._paddle_vx = -95.0
        elif key == "right":
            self.paddle_x = min(self.AREA_X1 - self.paddle_w - 1, self.paddle_x + 10.0)
            self._paddle_vx = 95.0
        elif key == "down":
            self._paddle_vx = 0.0
        elif key in ("space", "up", "z"):
            self._launch_ball()

    def _on_update(self, dt: float) -> None:
        if self._wide_timer > 0.0:
            self._wide_timer = max(0.0, self._wide_timer - dt)
            if self._wide_timer == 0.0:
                self.paddle_w = 30.0

        # Smooth momentum decay from recent arrow tap
        if abs(self._paddle_vx) > 1.0:
            self.paddle_x += self._paddle_vx * dt
            self._paddle_vx *= 0.72
        else:
            self._paddle_vx = 0.0
        self.paddle_x = max(self.AREA_X0 + 1, min(self.AREA_X1 - self.paddle_w - 1, self.paddle_x))

        if self.ball_attached:
            self.ball_x = self.paddle_x + self.paddle_w / 2.0
            self.ball_y = float(self.PADDLE_Y - self.BALL_R - 1)
            return

        # Move ball
        self.ball_x += self.ball_vx * dt
        self.ball_y += self.ball_vy * dt

        # Wall bounces
        if self.ball_x - self.BALL_R <= self.AREA_X0 + 1:
            self.ball_x = self.AREA_X0 + 1 + self.BALL_R
            self.ball_vx = abs(self.ball_vx)
        elif self.ball_x + self.BALL_R >= self.AREA_X1 - 1:
            self.ball_x = self.AREA_X1 - 1 - self.BALL_R
            self.ball_vx = -abs(self.ball_vx)

        if self.ball_y - self.BALL_R <= self.AREA_Y0 + 1:
            self.ball_y = self.AREA_Y0 + 1 + self.BALL_R
            self.ball_vy = abs(self.ball_vy)

        # Paddle collision
        if (
            self.ball_vy > 0
            and self.PADDLE_Y - self.BALL_R <= self.ball_y <= self.PADDLE_Y + self.PADDLE_H
            and self.paddle_x - self.BALL_R <= self.ball_x <= self.paddle_x + self.paddle_w + self.BALL_R
        ):
            offset = (self.ball_x - (self.paddle_x + self.paddle_w / 2.0)) / (self.paddle_w / 2.0)
            offset = max(-1.0, min(1.0, offset))
            speed = math.hypot(self.ball_vx, self.ball_vy)
            angle = offset * 1.05  # up to ~60 deg
            self.ball_vx = speed * math.sin(angle)
            self.ball_vy = -max(35.0, abs(speed * math.cos(angle)))
            self.ball_y = self.PADDLE_Y - self.BALL_R - 0.5

        # Brick collisions
        for brick in list(self.bricks):
            bx, by, bw, bh = brick["x"], brick["y"], brick["w"], brick["h"]
            if (
                bx - self.BALL_R <= self.ball_x <= bx + bw + self.BALL_R
                and by - self.BALL_R <= self.ball_y <= by + bh + self.BALL_R
            ):
                overlap_l = (self.ball_x + self.BALL_R) - bx
                overlap_r = (bx + bw) - (self.ball_x - self.BALL_R)
                overlap_t = (self.ball_y + self.BALL_R) - by
                overlap_b = (by + bh) - (self.ball_y - self.BALL_R)
                if min(overlap_l, overlap_r) < min(overlap_t, overlap_b):
                    self.ball_vx = -self.ball_vx
                else:
                    self.ball_vy = -self.ball_vy

                brick["hp"] -= 1
                self.score += 10
                if brick["hp"] <= 0:
                    self.bricks.remove(brick)
                    self.score += 15
                    if self._rng.random() < 0.16:
                        kind = self._rng.choice(["wide", "bonus"])
                        self.powerups.append({"x": bx + bw / 2.0, "y": by + bh / 2.0, "kind": kind})
                break

        # Power-ups
        for p in list(self.powerups):
            p["y"] += 55.0 * dt
            if (
                self.PADDLE_Y - 4 <= p["y"] <= self.PADDLE_Y + self.PADDLE_H + 4
                and self.paddle_x - 4 <= p["x"] <= self.paddle_x + self.paddle_w + 4
            ):
                if p["kind"] == "wide":
                    self.paddle_w = 42.0
                    self._wide_timer = 8.0
                else:
                    self.score += 50
                self.powerups.remove(p)
            elif p["y"] > self.AREA_Y1:
                self.powerups.remove(p)

        if self.score > self.high_score:
            self.high_score = self.score

        # Level clear
        if not self.bricks:
            self.level += 1
            self.score += 100
            self._build_bricks()
            self._attach_ball()
            return

        # Bottom miss
        if self.ball_y - self.BALL_R > self.AREA_Y1:
            self.lives -= 1
            if self.lives <= 0:
                self.game_over = True
            else:
                self._attach_ball()

    def render(self) -> Image.Image:
        img, draw = self._new_canvas((9, 12, 22))
        draw.rectangle([0, 0, WIDTH - 1, 25], fill=(15, 21, 36))
        draw.text((4, 2), "ARKANOID", font=self.font_hud, fill=(251, 146, 60))
        sc_txt = f"{self.score}"
        sw = self._text_w(draw, sc_txt, self.font_mono)
        draw.text((WIDTH - 5 - sw, 2), sc_txt, font=self.font_mono, fill=(248, 250, 252))
        draw.text((4, 14), f"L{self.level}", font=self.font_sm, fill=(148, 163, 184))
        # Lives indicator blocks (crisp rects)
        for i in range(max(0, self.lives)):
            lx = WIDTH - 12 - i * 10
            draw.rectangle([lx, 15, lx + 5, 20], fill=(244, 63, 94))

        draw.rectangle(
            [self.AREA_X0, self.AREA_Y0, self.AREA_X1, self.AREA_Y1],
            fill=(11, 15, 27),
            outline=(45, 58, 86),
            width=1,
        )

        # Bricks (pure solid rects)
        for b in self.bricks:
            col = b["color"]
            draw.rectangle([b["x"], b["y"], b["x"] + b["w"], b["y"] + b["h"]], fill=col)
            if b["hp"] > 1:
                draw.rectangle([b["x"] + 2, b["y"] + 2, b["x"] + b["w"] - 2, b["y"] + 4], fill=(248, 250, 252))

        # Power-ups (solid rects)
        for p in self.powerups:
            px, py = int(round(p["x"])), int(round(p["y"]))
            col = (56, 189, 248) if p["kind"] == "wide" else (250, 204, 21)
            draw.rectangle([px - 5, py - 3, px + 5, py + 3], fill=col)

        # Paddle (pure solid axis-aligned rect)
        px0 = int(round(self.paddle_x))
        px1 = int(round(self.paddle_x + self.paddle_w))
        pcol = (56, 189, 248) if self._wide_timer > 0 else (226, 232, 240)
        draw.rectangle([px0, self.PADDLE_Y, px1, self.PADDLE_Y + self.PADDLE_H], fill=pcol)

        # Ball (crisp 6x6 solid rect -> diffs into 1 FillRect!)
        bx, by = int(round(self.ball_x)), int(round(self.ball_y))
        draw.rectangle([bx - self.BALL_R, by - self.BALL_R, bx + self.BALL_R - 1, by + self.BALL_R - 1], fill=(250, 204, 21))

        draw.rectangle([0, 226, WIDTH - 1, HEIGHT - 1], fill=(13, 18, 30))
        draw.text((4, 228), "KNOB/L-R:MOVE CLK:GO", font=self.font_sm, fill=(120, 136, 160))

        if self.game_over:
            self._draw_game_over_overlay(draw)
        return img


class Game2048(BaseGame):
    """Classic 4x4 2048 sliding-tile puzzle tuned for the 135x240 portrait TFT."""

    name = "2048"
    controls_hint = "Arrows: Slide | Space/Enter/R: Restart"

    GRID_N = 4
    BOARD_X = 4
    BOARD_Y = 50
    BOARD_PAD = 3
    TILE_GAP = 3
    TILE_SIZE = 28  # 3 + 4*28 + 3*3 + 3 = 127 px (x: 4..130)

    TILE_STYLE: dict[int, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
        0: ((24, 33, 52), (24, 33, 52)),
        2: ((226, 232, 240), (15, 23, 42)),
        4: ((254, 240, 138), (15, 23, 42)),
        8: ((251, 146, 60), (255, 255, 255)),
        16: ((249, 115, 22), (255, 255, 255)),
        32: ((248, 113, 113), (255, 255, 255)),
        64: ((220, 38, 38), (255, 255, 255)),
        128: ((250, 204, 21), (15, 23, 42)),
        256: ((234, 179, 8), (15, 23, 42)),
        512: ((56, 189, 248), (15, 23, 42)),
        1024: ((14, 165, 233), (255, 255, 255)),
        2048: ((168, 85, 247), (255, 255, 255)),
        4096: ((236, 72, 153), (255, 255, 255)),
    }

    def __init__(self) -> None:
        self.font_tile_md = _load_font(_FONT_BOLD_PATH, 11)
        super().__init__()

    def reset(self) -> None:
        super().reset()
        self._rng = random.Random()
        self.board: list[list[int]] = [[0] * self.GRID_N for _ in range(self.GRID_N)]
        self.best_tile: int = 0
        self.moves: int = 0
        self.won: bool = False
        self._last_spawn: tuple[int, int] | None = None
        self._spawn_flash: float = 0.0
        self._spawn_tile()
        self._spawn_tile()
        self._refresh_best_tile()

    def _refresh_best_tile(self) -> None:
        peak = max(max(row) for row in self.board)
        if peak > self.best_tile:
            self.best_tile = peak
        if peak >= 2048:
            self.won = True

    def _spawn_tile(self) -> bool:
        empties = [
            (r, c)
            for r in range(self.GRID_N)
            for c in range(self.GRID_N)
            if self.board[r][c] == 0
        ]
        if not empties:
            return False
        r, c = self._rng.choice(empties)
        self.board[r][c] = 4 if self._rng.random() < 0.1 else 2
        self._last_spawn = (r, c)
        self._spawn_flash = 0.28
        return True

    @staticmethod
    def _slide_line(line: list[int]) -> tuple[list[int], int]:
        """Slide a 4-element line left and merge adjacent equal tiles once each."""
        nz = [v for v in line if v != 0]
        merged: list[int] = []
        gained = 0
        i = 0
        while i < len(nz):
            if i + 1 < len(nz) and nz[i] == nz[i + 1]:
                val = nz[i] * 2
                merged.append(val)
                gained += val
                i += 2
            else:
                merged.append(nz[i])
                i += 1
        while len(merged) < len(line):
            merged.append(0)
        return merged, gained

    def _has_moves(self) -> bool:
        for r in range(self.GRID_N):
            for c in range(self.GRID_N):
                v = self.board[r][c]
                if v == 0:
                    return True
                if c + 1 < self.GRID_N and self.board[r][c + 1] == v:
                    return True
                if r + 1 < self.GRID_N and self.board[r + 1][c] == v:
                    return True
        return False

    def _move(self, direction: str) -> bool:
        changed = False
        gained_total = 0

        if direction == "left":
            for r in range(self.GRID_N):
                new_row, pts = self._slide_line(self.board[r])
                if new_row != self.board[r]:
                    self.board[r] = new_row
                    changed = True
                gained_total += pts
        elif direction == "right":
            for r in range(self.GRID_N):
                rev = list(reversed(self.board[r]))
                new_rev, pts = self._slide_line(rev)
                new_row = list(reversed(new_rev))
                if new_row != self.board[r]:
                    self.board[r] = new_row
                    changed = True
                gained_total += pts
        elif direction == "up":
            for c in range(self.GRID_N):
                col = [self.board[r][c] for r in range(self.GRID_N)]
                new_col, pts = self._slide_line(col)
                if new_col != col:
                    for r in range(self.GRID_N):
                        self.board[r][c] = new_col[r]
                    changed = True
                gained_total += pts
        elif direction == "down":
            for c in range(self.GRID_N):
                col = [self.board[r][c] for r in range(self.GRID_N - 1, -1, -1)]
                new_col, pts = self._slide_line(col)
                restored = list(reversed(new_col))
                orig = [self.board[r][c] for r in range(self.GRID_N)]
                if restored != orig:
                    for r in range(self.GRID_N):
                        self.board[r][c] = restored[r]
                    changed = True
                gained_total += pts

        if changed:
            self.moves += 1
            self.score += gained_total
            if self.score > self.high_score:
                self.high_score = self.score
            self._spawn_tile()
            self._refresh_best_tile()
            if not self._has_moves():
                self.game_over = True
        return changed

    def _on_key(self, key: str) -> None:
        if key in ("enter", "return", "space"):
            self.reset()
            return
        if self.game_over:
            return
        if key in ("left", "right", "up", "down"):
            self._move(key)

    def _on_update(self, dt: float) -> None:
        if self._spawn_flash > 0.0:
            self._spawn_flash = max(0.0, self._spawn_flash - dt)

    def render(self) -> Image.Image:
        img, draw = self._new_canvas((10, 14, 24))

        # Top header
        draw.rectangle([0, 0, WIDTH - 1, 45], fill=(15, 22, 38))
        draw.text((5, 2), "2048", font=self.font_lg, fill=(250, 204, 21))
        sc_txt = f"{self.score}"
        sw = self._text_w(draw, sc_txt, self.font_mono)
        draw.text((WIDTH - 5 - sw, 5), sc_txt, font=self.font_mono, fill=(248, 250, 252))

        # Compact metric badges: MAX TILE & HI SCORE
        draw.rounded_rectangle([4, 21, 65, 42], radius=4, fill=(22, 32, 54), outline=(45, 62, 92))
        draw.text((8, 23), "MAX", font=self.font_sm, fill=(148, 163, 184))
        max_txt = str(self.best_tile)
        mw = self._text_w(draw, max_txt, self.font_mono)
        draw.text((62 - mw, 29), max_txt, font=self.font_mono, fill=(250, 204, 21))

        draw.rounded_rectangle([69, 21, 130, 42], radius=4, fill=(22, 32, 54), outline=(45, 62, 92))
        draw.text((73, 23), "BEST", font=self.font_sm, fill=(148, 163, 184))
        hi_txt = str(self.high_score)
        hw = self._text_w(draw, hi_txt, self.font_mono)
        draw.text((127 - hw, 29), hi_txt, font=self.font_mono, fill=(56, 189, 248))

        # 4x4 Board container (crisp flat rectangle)
        board_span = (
            self.BOARD_PAD * 2
            + self.GRID_N * self.TILE_SIZE
            + (self.GRID_N - 1) * self.TILE_GAP
        )
        draw.rectangle(
            [self.BOARD_X, self.BOARD_Y, self.BOARD_X + board_span - 1, self.BOARD_Y + board_span - 1],
            fill=(16, 23, 38),
            outline=(45, 60, 88),
            width=1,
        )

        # Tiles (pure axis-aligned rectangles for zero rounded-corner pixel runs)
        for r in range(self.GRID_N):
            for c in range(self.GRID_N):
                val = self.board[r][c]
                bg_col, fg_col = self.TILE_STYLE.get(val, ((236, 72, 153), (255, 255, 255)))
                tx0 = self.BOARD_X + self.BOARD_PAD + c * (self.TILE_SIZE + self.TILE_GAP)
                ty0 = self.BOARD_Y + self.BOARD_PAD + r * (self.TILE_SIZE + self.TILE_GAP)
                tx1 = tx0 + self.TILE_SIZE - 1
                ty1 = ty0 + self.TILE_SIZE - 1

                is_new = self._last_spawn == (r, c) and self._spawn_flash > 0.0
                outline = (255, 255, 255) if is_new else None
                draw.rectangle([tx0, ty0, tx1, ty1], fill=bg_col, outline=outline, width=1)

                if val > 0:
                    label = str(val)
                    if len(label) <= 2:
                        fnt = self.font_lg
                    elif len(label) == 3:
                        fnt = self.font_tile_md
                    else:
                        fnt = self.font_sm
                    bbox = draw.textbbox((0, 0), label, font=fnt)
                    tw = bbox[2] - bbox[0]
                    th = bbox[3] - bbox[1]
                    lx = tx0 + (self.TILE_SIZE - tw) // 2 - bbox[0]
                    ly = ty0 + (self.TILE_SIZE - th) // 2 - bbox[1]
                    draw.text((lx, ly), label, font=fnt, fill=fg_col)

        # Lower info strip
        draw.rounded_rectangle([4, 183, WIDTH - 5, 218], radius=6, fill=(15, 22, 38), outline=(36, 49, 74))
        if self.won:
            self._draw_centered(draw, 188, "2048 REACHED!", self.font_hud, (168, 85, 247))
            self._draw_centered(draw, 203, f"MOVES: {self.moves}", self.font_sm, (148, 163, 184))
        else:
            filled = sum(1 for row in self.board for v in row if v > 0)
            draw.text((10, 188), f"MOVES: {self.moves}", font=self.font_mono, fill=(226, 232, 240))
            draw.text((10, 203), f"TILES: {filled}/16", font=self.font_sm, fill=(148, 163, 184))
            goal = 2048 if self.best_tile < 2048 else self.best_tile * 2
            g_txt = f"GOAL:{goal}"
            gw = self._text_w(draw, g_txt, self.font_sm)
            draw.text((WIDTH - 10 - gw, 203), g_txt, font=self.font_sm, fill=(250, 204, 21))

        # Footer hint
        draw.rectangle([0, 223, WIDTH - 1, HEIGHT - 1], fill=(13, 18, 30))
        draw.text((4, 226), "ARW:SLIDE  SPC/R:NEW", font=self.font_sm, fill=(120, 136, 160))

        if self.game_over:
            self._draw_game_over_overlay(draw, subtitle="SPC / R TO RETRY")
        return img


class SpaceInvadersGame(BaseGame):
    """Classic Space Invaders / Galaga portrait shooter with roller support, shields, UFO, and waves."""

    name = "Space Invaders"
    controls_hint = "Роллер / L-R: Корабль | Клик / Space: Огонь | R: Reset"
    supports_roller = True

    AREA_X0 = 2
    AREA_X1 = WIDTH - 3
    AREA_Y0 = 26
    AREA_Y1 = 223
    SHIP_Y = 207
    SHIP_W = 15
    SHIP_H = 9
    ALIEN_W = 12
    ALIEN_H = 8

    def reset(self) -> None:
        super().reset()
        self._rng = random.Random()
        self.wave = 1
        self.lives = 3
        self.ship_x = (WIDTH - self.SHIP_W) / 2.0
        self._ship_vx = 0.0
        self._fire_cd = 0.0
        self._autofire_accum = 0.0
        self._invuln_timer = 0.0

        self.player_bullets: list[dict[str, float]] = []
        self.alien_bullets: list[dict[str, float]] = []
        self.explosions: list[dict[str, Any]] = []
        self.aliens: list[dict[str, Any]] = []
        self.shields: list[dict[str, Any]] = []

        self._alien_dir = 1
        self._alien_anim = 0
        self._march_accum = 0.0
        self._alien_fire_accum = 0.0

        self.ufo: dict[str, Any] | None = None
        self._ufo_timer = 11.0

        self._build_shields()
        self._spawn_wave()

    def _build_shields(self) -> None:
        self.shields.clear()
        # 3 classic arched bunkers across the 135px width
        xs = (13, 57, 101)
        by = 183
        bw, bh = 4, 3
        for sx in xs:
            for r in range(3):
                for c in range(5):
                    # Carve out lower-center arch & upper corners
                    if r == 2 and c in (1, 2, 3):
                        continue
                    if r == 0 and c in (0, 4):
                        continue
                    self.shields.append(
                        {
                            "x": sx + c * bw,
                            "y": by + r * bh,
                            "w": bw,
                            "h": bh,
                            "hp": 2,
                        }
                    )

    def _spawn_wave(self) -> None:
        self.aliens.clear()
        self.player_bullets.clear()
        self.alien_bullets.clear()
        self._alien_dir = 1
        self._alien_anim = 0
        self._march_accum = 0.0
        self._alien_fire_accum = 0.6

        cols = 5
        rows = 4
        start_x = 18
        start_y = 42 + min(22, (self.wave - 1) * 4)
        for r in range(rows):
            if r == 0:
                kind, pts, col = "squid", 30, (232, 121, 249)
            elif r in (1, 2):
                kind, pts, col = "crab", 20, (56, 189, 248)
            else:
                kind, pts, col = "octo", 10, (74, 222, 128)
            for c in range(cols):
                self.aliens.append(
                    {
                        "x": float(start_x + c * 21),
                        "y": float(start_y + r * 15),
                        "kind": kind,
                        "pts": pts,
                        "color": col,
                        "col_idx": c,
                    }
                )

    def _fire_player_laser(self) -> None:
        if self._fire_cd > 0.0 or len(self.player_bullets) >= 3:
            return
        self.player_bullets.append(
            {
                "x": self.ship_x + self.SHIP_W / 2.0,
                "y": float(self.SHIP_Y - 3),
                "vy": -215.0,
            }
        )
        self._fire_cd = 0.18
        self._autofire_accum = 0.0

    def _spawn_explosion(self, x: float, y: float, color: tuple[int, int, int]) -> None:
        self.explosions.append({"x": x, "y": y, "color": color, "t": 0.22})

    def on_roller(self, delta: int) -> None:
        """Move fighter ship smoothly left/right via rotary knob."""
        if self.game_over or delta == 0:
            return
        self._ship_vx = 0.0
        self.ship_x = max(
            self.AREA_X0 + 2,
            min(self.AREA_X1 - self.SHIP_W - 2, self.ship_x + float(delta) * 10.0),
        )

    def on_roller_click(self) -> None:
        """Fire laser or restart on game over."""
        if self.game_over:
            self.reset()
            return
        self._fire_player_laser()

    def _on_key(self, key: str) -> None:
        if self.game_over:
            if key in ("enter", "return"):
                self.reset()
            return
        if key == "left":
            self.ship_x = max(self.AREA_X0 + 2, self.ship_x - 7.0)
            self._ship_vx = -110.0
        elif key == "right":
            self.ship_x = min(self.AREA_X1 - self.SHIP_W - 2, self.ship_x + 7.0)
            self._ship_vx = 110.0
        elif key == "down":
            self._ship_vx = 0.0
        elif key in ("space", "up", "z"):
            self._fire_player_laser()

    def _on_update(self, dt: float) -> None:
        # Cooldowns & ship inertia
        if self._fire_cd > 0.0:
            self._fire_cd = max(0.0, self._fire_cd - dt)
        if self._invuln_timer > 0.0:
            self._invuln_timer = max(0.0, self._invuln_timer - dt)

        if abs(self._ship_vx) > 1.0:
            self.ship_x += self._ship_vx * dt
            self._ship_vx *= 0.74
        else:
            self._ship_vx = 0.0
        self.ship_x = max(
            self.AREA_X0 + 2,
            min(self.AREA_X1 - self.SHIP_W - 2, self.ship_x),
        )

        # Gentle auto-fire so keyboard arrow play is effortless
        self._autofire_accum += dt
        if self._autofire_accum >= 0.45 and len(self.player_bullets) < 3 and self._fire_cd <= 0.0:
            self._fire_player_laser()

        # Explosions decay
        for ex in list(self.explosions):
            ex["t"] -= dt
            if ex["t"] <= 0.0:
                self.explosions.remove(ex)

        # Mystery UFO
        if self.ufo is None:
            self._ufo_timer -= dt
            if self._ufo_timer <= 0.0:
                from_left = self._rng.random() < 0.5
                self.ufo = {
                    "x": -18.0 if from_left else float(WIDTH + 2),
                    "y": 30.0,
                    "vx": 46.0 if from_left else -46.0,
                    "w": 16,
                    "h": 7,
                }
                self._ufo_timer = self._rng.uniform(13.0, 19.0)
        else:
            self.ufo["x"] += self.ufo["vx"] * dt
            if self.ufo["x"] < -24 or self.ufo["x"] > WIDTH + 24:
                self.ufo = None

        # Alien formation march (speeds up dynamically as aliens thin out)
        alive_count = len(self.aliens)
        if alive_count > 0:
            base_interval = max(0.20, 0.56 - (self.wave - 1) * 0.05)
            ratio = alive_count / 20.0
            march_interval = max(0.08, base_interval * (0.22 + 0.78 * ratio))
            self._march_accum += dt
            if self._march_accum >= march_interval:
                self._march_accum -= march_interval
                self._alien_anim ^= 1
                step_x = (4.5 + min(3.0, (self.wave - 1) * 0.5)) * self._alien_dir
                hit_edge = any(
                    (a["x"] + step_x < self.AREA_X0 + 2)
                    or (a["x"] + step_x + self.ALIEN_W > self.AREA_X1 - 2)
                    for a in self.aliens
                )
                if hit_edge:
                    self._alien_dir = -self._alien_dir
                    for a in self.aliens:
                        a["y"] += 6.0
                else:
                    for a in self.aliens:
                        a["x"] += step_x

                # Erode shields if aliens descend into them, or end game if aliens reach ship
                for a in self.aliens:
                    if a["y"] + self.ALIEN_H >= self.SHIP_Y - 2:
                        self.game_over = True
                        return
                    for sh in list(self.shields):
                        if (
                            a["x"] < sh["x"] + sh["w"]
                            and a["x"] + self.ALIEN_W > sh["x"]
                            and a["y"] < sh["y"] + sh["h"]
                            and a["y"] + self.ALIEN_H > sh["y"]
                        ):
                            self.shields.remove(sh)

        # Alien firing from bottom-most alien in random column
        fire_interval = max(0.42, 1.25 - (self.wave - 1) * 0.11)
        self._alien_fire_accum += dt
        if self._alien_fire_accum >= fire_interval and self.aliens and len(self.alien_bullets) < 4:
            self._alien_fire_accum = 0.0
            by_col: dict[int, dict[str, Any]] = {}
            for a in self.aliens:
                ci = a["col_idx"]
                if ci not in by_col or a["y"] > by_col[ci]["y"]:
                    by_col[ci] = a
            shooter = self._rng.choice(list(by_col.values()))
            self.alien_bullets.append(
                {
                    "x": shooter["x"] + self.ALIEN_W / 2.0,
                    "y": shooter["y"] + self.ALIEN_H + 1.0,
                    "vy": 92.0 + min(55.0, (self.wave - 1) * 10.0),
                }
            )

        # Move & collide player lasers
        for b in list(self.player_bullets):
            b["y"] += b["vy"] * dt
            if b["y"] < self.AREA_Y0:
                self.player_bullets.remove(b)
                continue

            # Hit shield
            hit = False
            for sh in list(self.shields):
                if sh["x"] - 1 <= b["x"] <= sh["x"] + sh["w"] + 1 and sh["y"] <= b["y"] <= sh["y"] + sh["h"] + 4:
                    sh["hp"] -= 1
                    if sh["hp"] <= 0:
                        self.shields.remove(sh)
                    self.player_bullets.remove(b)
                    hit = True
                    break
            if hit:
                continue

            # Hit UFO
            if self.ufo is not None:
                ux, uy, uw, uh = self.ufo["x"], self.ufo["y"], self.ufo["w"], self.ufo["h"]
                if ux - 1 <= b["x"] <= ux + uw + 1 and uy - 1 <= b["y"] <= uy + uh + 2:
                    self.score += 100
                    self._spawn_explosion(ux + uw / 2.0, uy + uh / 2.0, (244, 63, 94))
                    self.ufo = None
                    self.player_bullets.remove(b)
                    continue

            # Hit alien
            for a in list(self.aliens):
                if (
                    a["x"] - 1 <= b["x"] <= a["x"] + self.ALIEN_W + 1
                    and a["y"] - 1 <= b["y"] <= a["y"] + self.ALIEN_H + 2
                ):
                    self.score += int(a["pts"])
                    self._spawn_explosion(
                        a["x"] + self.ALIEN_W / 2.0,
                        a["y"] + self.ALIEN_H / 2.0,
                        a["color"],
                    )
                    self.aliens.remove(a)
                    self.player_bullets.remove(b)
                    break

        # Move & collide alien bolts
        for eb in list(self.alien_bullets):
            eb["y"] += eb["vy"] * dt
            if eb["y"] > self.AREA_Y1:
                self.alien_bullets.remove(eb)
                continue

            # Hit shield
            hit_sh = False
            for sh in list(self.shields):
                if sh["x"] - 1 <= eb["x"] <= sh["x"] + sh["w"] + 1 and sh["y"] - 3 <= eb["y"] <= sh["y"] + sh["h"]:
                    sh["hp"] -= 1
                    if sh["hp"] <= 0:
                        self.shields.remove(sh)
                    self.alien_bullets.remove(eb)
                    hit_sh = True
                    break
            if hit_sh:
                continue

            # Hit player ship
            if (
                self._invuln_timer <= 0.0
                and self.ship_x <= eb["x"] <= self.ship_x + self.SHIP_W
                and self.SHIP_Y <= eb["y"] <= self.SHIP_Y + self.SHIP_H
            ):
                self.alien_bullets.remove(eb)
                self.lives -= 1
                self._spawn_explosion(self.ship_x + self.SHIP_W / 2.0, self.SHIP_Y + 4.0, (251, 146, 60))
                if self.lives <= 0:
                    self.game_over = True
                    return
                self._invuln_timer = 1.6

        if self.score > self.high_score:
            self.high_score = self.score

        # Wave clear
        if not self.aliens:
            self.score += 150 * self.wave
            if self.score > self.high_score:
                self.high_score = self.score
            self.wave += 1
            if len(self.shields) < 12:
                self._build_shields()
            self._spawn_wave()

    def _draw_alien(self, draw: ImageDraw.ImageDraw, a: dict[str, Any]) -> None:
        x = int(round(a["x"]))
        y = int(round(a["y"]))
        col = a["color"]
        kind = a["kind"]
        f = self._alien_anim

        if kind == "squid":
            draw.rectangle([x + 4, y, x + 7, y + 1], fill=col)
            draw.rectangle([x + 2, y + 2, x + 9, y + 5], fill=col)
            draw.point([(x + 4, y + 3), (x + 7, y + 3)], fill=(10, 14, 24))
            if f == 0:
                draw.rectangle([x + 1, y + 6, x + 2, y + 7], fill=col)
                draw.rectangle([x + 5, y + 6, x + 6, y + 7], fill=col)
                draw.rectangle([x + 9, y + 6, x + 10, y + 7], fill=col)
            else:
                draw.rectangle([x + 2, y + 6, x + 3, y + 7], fill=col)
                draw.rectangle([x + 8, y + 6, x + 9, y + 7], fill=col)
        elif kind == "crab":
            draw.rectangle([x + 2, y + 1, x + 9, y + 5], fill=col)
            draw.point([(x + 3, y), (x + 8, y)], fill=col)
            draw.point([(x + 4, y + 3), (x + 7, y + 3)], fill=(10, 14, 24))
            if f == 0:
                draw.rectangle([x, y + 2, x + 1, y + 5], fill=col)
                draw.rectangle([x + 10, y + 2, x + 11, y + 5], fill=col)
                draw.rectangle([x + 3, y + 6, x + 4, y + 7], fill=col)
                draw.rectangle([x + 7, y + 6, x + 8, y + 7], fill=col)
            else:
                draw.rectangle([x, y + 1, x + 1, y + 3], fill=col)
                draw.rectangle([x + 10, y + 1, x + 11, y + 3], fill=col)
                draw.rectangle([x + 1, y + 6, x + 3, y + 7], fill=col)
                draw.rectangle([x + 8, y + 6, x + 10, y + 7], fill=col)
        else:  # octo (pure axis-aligned rects for fast 04 97 diffing)
            draw.rectangle([x + 1, y + 1, x + 10, y + 5], fill=col)
            draw.rectangle([x + 3, y + 2, x + 4, y + 3], fill=(7, 10, 20))
            draw.rectangle([x + 7, y + 2, x + 8, y + 3], fill=(7, 10, 20))
            if f == 0:
                draw.rectangle([x + 1, y + 6, x + 2, y + 7], fill=col)
                draw.rectangle([x + 5, y + 6, x + 6, y + 7], fill=col)
                draw.rectangle([x + 9, y + 6, x + 10, y + 7], fill=col)
            else:
                draw.rectangle([x + 3, y + 6, x + 4, y + 7], fill=col)
                draw.rectangle([x + 7, y + 6, x + 8, y + 7], fill=col)

    def render(self) -> Image.Image:
        # Pure flat deep-space background (zero scrolling stars -> 25-30 FPS!)
        img, draw = self._new_canvas((7, 10, 20))

        # Header HUD
        draw.rectangle([0, 0, WIDTH - 1, 25], fill=(13, 19, 34))
        draw.text((4, 2), "INVADERS", font=self.font_hud, fill=(74, 222, 128))
        sc_txt = f"{self.score}"
        sw = self._text_w(draw, sc_txt, self.font_mono)
        draw.text((WIDTH - 5 - sw, 2), sc_txt, font=self.font_mono, fill=(248, 250, 252))
        draw.text((4, 14), f"W{self.wave}", font=self.font_sm, fill=(250, 204, 21))
        draw.text((28, 14), f"HI:{self.high_score}", font=self.font_sm, fill=(148, 163, 184))
        for i in range(max(0, self.lives)):
            lx = WIDTH - 10 - i * 9
            draw.rectangle([lx + 2, 15, lx + 4, 17], fill=(56, 189, 248))
            draw.rectangle([lx, 18, lx + 6, 21], fill=(56, 189, 248))

        # Mystery UFO (pure rects)
        if self.ufo is not None:
            ux = int(round(self.ufo["x"]))
            uy = int(round(self.ufo["y"]))
            draw.rectangle([ux + 4, uy, ux + 12, uy + 2], fill=(244, 63, 94))
            draw.rectangle([ux, uy + 3, ux + 16, uy + 6], fill=(251, 113, 133))
            draw.rectangle([ux + 4, uy + 4, ux + 5, uy + 5], fill=(254, 240, 138))
            draw.rectangle([ux + 11, uy + 4, ux + 12, uy + 5], fill=(254, 240, 138))

        # Aliens
        for a in self.aliens:
            self._draw_alien(draw, a)

        # Destructible Shields
        for sh in self.shields:
            col = (34, 197, 94) if sh["hp"] >= 2 else (21, 128, 61)
            draw.rectangle([sh["x"], sh["y"], sh["x"] + sh["w"] - 1, sh["y"] + sh["h"] - 1], fill=col)

        # Player bullets (pure solid rects)
        for b in self.player_bullets:
            bx = int(round(b["x"]))
            by = int(round(b["y"]))
            draw.rectangle([bx - 1, by - 5, bx, by], fill=(125, 211, 252))

        # Alien bolts (pure solid rects)
        for eb in self.alien_bullets:
            bx = int(round(eb["x"]))
            by = int(round(eb["y"]))
            draw.rectangle([bx - 1, by, bx, by + 5], fill=(251, 146, 60))

        # Explosions
        for ex in self.explosions:
            exx = int(round(ex["x"]))
            exy = int(round(ex["y"]))
            r = int(round((0.24 - ex["t"]) * 32.0)) + 2
            col = ex["color"]
            for dx, dy in ((-r, 0), (r, 0), (0, -r), (0, r), (-r // 2, -r // 2), (r // 2, r // 2)):
                draw.rectangle([exx + dx - 1, exy + dy - 1, exx + dx, exy + dy], fill=col)

        # Player fighter ship (crisp pixel-art tiered rects -> diffs cleanly into 04 97 Batch-Rects!)
        if self._invuln_timer <= 0.0 or (self.tick_count // 3) % 2 == 0:
            sx = int(round(self.ship_x))
            sy = self.SHIP_Y
            cx = sx + self.SHIP_W // 2
            draw.rectangle([cx - 1, sy, cx + 1, sy + 2], fill=(250, 204, 21))
            draw.rectangle([cx - 3, sy + 3, cx + 3, sy + 5], fill=(56, 189, 248))
            draw.rectangle([sx, sy + 6, sx + self.SHIP_W - 1, sy + self.SHIP_H - 1], fill=(226, 232, 240))
            if not self.game_over:
                draw.rectangle([cx - 2, sy + self.SHIP_H, cx + 2, sy + self.SHIP_H + 1], fill=(251, 146, 60))

        # Footer hint
        draw.rectangle([0, 224, WIDTH - 1, HEIGHT - 1], fill=(13, 18, 30))
        draw.text((4, 227), "KNOB/L-R:MOV CLK:FIRE", font=self.font_sm, fill=(120, 136, 160))

        if self.game_over:
            self._draw_game_over_overlay(draw)
        return img


class RollerPongGame(BaseGame):
    """Cyber-neon portrait Pong built natively for the S75 Pro rotary roller (25-30+ FPS)."""

    name = "Роллер-Понг"
    controls_hint = "Роллер / ←→: Ракетка | Клик / Space: Подача / Буст | R: Сброс"
    supports_roller = True

    AREA_X0 = 3
    AREA_X1 = WIDTH - 4
    AREA_Y0 = 26
    AREA_Y1 = 224
    AI_Y = 32
    AI_W = 30.0
    PLAYER_Y = 216
    BASE_PLAYER_W = 34.0
    WIDE_PLAYER_W = 46.0
    PADDLE_H = 5
    BALL_R = 3
    WIN_POINTS = 7

    def reset(self) -> None:
        super().reset()
        self._rng = random.Random()
        self.player_pts: int = 0
        self.ai_pts: int = 0
        self.rally: int = 0
        self.best_rally: int = 0
        self.player_won: bool = False

        self.player_w: float = self.BASE_PLAYER_W
        self.player_x: float = (self.AREA_X0 + self.AREA_X1 - self.player_w) / 2.0
        self._player_vx: float = 0.0

        self.ai_x: float = (self.AREA_X0 + self.AREA_X1 - self.AI_W) / 2.0
        self._ai_bias: float = 0.0

        self._boost_timer: float = 0.0
        self._boost_cd: float = 0.0
        self._wide_timer: float = 0.0
        self._power_shot: bool = False

        self.orb: dict[str, Any] | None = None
        self._orb_cd: float = 5.5

        self.trail: deque[tuple[int, int]] = deque(maxlen=3)
        self._serve_ball()

    def _serve_ball(self) -> None:
        self.ball_serving = True
        self._power_shot = False
        self.rally = 0
        self.trail.clear()
        self.ball_x = self.player_x + self.player_w / 2.0
        self.ball_y = float(self.PLAYER_Y - self.BALL_R - 2)
        self.ball_vx = 0.0
        self.ball_vy = 0.0

    def _launch_ball(self) -> None:
        if not self.ball_serving:
            return
        self.ball_serving = False
        speed = 132.0 + min(42.0, (self.player_pts + self.ai_pts) * 5.0)
        angle = self._rng.choice([-0.46, -0.28, 0.28, 0.46])
        self.ball_vx = speed * math.sin(angle)
        self.ball_vy = -speed * math.cos(angle)
        self._ai_bias = self._rng.uniform(-6.0, 6.0)

    def _activate_boost(self) -> None:
        if self._boost_cd <= 0.0 and self._boost_timer <= 0.0:
            self._boost_timer = 1.6
            self._boost_cd = 4.2

    def on_roller(self, delta: int) -> None:
        """Move player paddle smoothly by +-12 px per rotary detent."""
        if self.game_over or delta == 0:
            return
        self._player_vx = 0.0
        self.player_x = max(
            self.AREA_X0 + 2,
            min(self.AREA_X1 - self.player_w - 2, self.player_x + float(delta) * 12.0),
        )

    def on_roller_click(self) -> None:
        """Launch ball, trigger Power Dash/Magnet boost, or restart on Game Over."""
        if self.game_over:
            self.reset()
            return
        if self.ball_serving:
            self._launch_ball()
        else:
            self._activate_boost()

    def _on_key(self, key: str) -> None:
        if self.game_over:
            if key in ("space", "enter", "return"):
                self.reset()
            return
        if key == "left":
            self.player_x = max(self.AREA_X0 + 2, self.player_x - 12.0)
            self._player_vx = -85.0
        elif key == "right":
            self.player_x = min(self.AREA_X1 - self.player_w - 2, self.player_x + 12.0)
            self._player_vx = 85.0
        elif key == "down":
            self._player_vx = 0.0
        elif key in ("space", "up", "z"):
            if self.ball_serving:
                self._launch_ball()
            else:
                self._activate_boost()

    def _on_update(self, dt: float) -> None:
        # Timers
        if self._boost_timer > 0.0:
            self._boost_timer = max(0.0, self._boost_timer - dt)
        if self._boost_cd > 0.0:
            self._boost_cd = max(0.0, self._boost_cd - dt)
        if self._wide_timer > 0.0:
            self._wide_timer = max(0.0, self._wide_timer - dt)
            if self._wide_timer == 0.0:
                center = self.player_x + self.player_w / 2.0
                self.player_w = self.BASE_PLAYER_W
                self.player_x = center - self.player_w / 2.0

        # Keyboard tap inertia (roller sets _player_vx = 0 for crisp 1:1 control)
        if abs(self._player_vx) > 1.0:
            self.player_x += self._player_vx * dt
            self._player_vx *= 0.70
        else:
            self._player_vx = 0.0
        self.player_x = max(
            self.AREA_X0 + 2,
            min(self.AREA_X1 - self.player_w - 2, self.player_x),
        )

        # AI paddle gently centers during serve, chases ball in play
        ai_center = self.ai_x + self.AI_W / 2.0
        if self.ball_serving or self.ball_vy > 0:
            target_x = (self.AREA_X0 + self.AREA_X1) / 2.0
            ai_speed = 56.0
        else:
            target_x = self.ball_x + self._ai_bias
            ai_speed = min(140.0, 82.0 + self.rally * 3.5 + self.player_pts * 5.0)
        diff = target_x - ai_center
        max_step = ai_speed * dt
        if abs(diff) <= max_step:
            ai_center = target_x
        else:
            ai_center += max_step if diff > 0 else -max_step
        self.ai_x = max(
            self.AREA_X0 + 2,
            min(self.AREA_X1 - self.AI_W - 2, ai_center - self.AI_W / 2.0),
        )

        if self.ball_serving:
            self.ball_x = self.player_x + self.player_w / 2.0
            self.ball_y = float(self.PLAYER_Y - self.BALL_R - 2)
            return

        # Floating bonus orb spawning (static position until collected -> zero extra dirty rects!)
        if self.orb is None:
            self._orb_cd -= dt
            if self._orb_cd <= 0.0:
                kind = self._rng.choice(["wide", "turbo"])
                self.orb = {
                    "x": float(self._rng.randint(self.AREA_X0 + 18, self.AREA_X1 - 18)),
                    "y": float(self._rng.randint(92, 158)),
                    "kind": kind,
                    "ttl": 10.0,
                }
                self._orb_cd = self._rng.uniform(6.5, 10.0)
        else:
            self.orb["ttl"] -= dt
            if self.orb["ttl"] <= 0.0:
                self.orb = None

        # Subtle Magnet pull toward player paddle when boost is active and ball descends
        if self._boost_timer > 0.0 and self.ball_vy > 0 and self.ball_y > 140.0:
            pc = self.player_x + self.player_w / 2.0
            dx_mag = pc - self.ball_x
            if abs(dx_mag) < 36.0:
                self.ball_vx += max(-180.0, min(180.0, dx_mag * 5.5)) * dt

        # Trail snapshot every 2 ticks to keep dirty rect count super low
        if self.tick_count % 2 == 0:
            self.trail.append((int(round(self.ball_x)), int(round(self.ball_y))))

        # Advance ball
        self.ball_x += self.ball_vx * dt
        prev_y = self.ball_y
        self.ball_y += self.ball_vy * dt

        # Left/right wall bounces
        if self.ball_x - self.BALL_R <= self.AREA_X0 + 1:
            self.ball_x = self.AREA_X0 + 1 + self.BALL_R
            self.ball_vx = abs(self.ball_vx)
        elif self.ball_x + self.BALL_R >= self.AREA_X1 - 1:
            self.ball_x = self.AREA_X1 - 1 - self.BALL_R
            self.ball_vx = -abs(self.ball_vx)

        # Bonus orb collection
        if self.orb is not None:
            if abs(self.ball_x - self.orb["x"]) <= 8.0 and abs(self.ball_y - self.orb["y"]) <= 8.0:
                if self.orb["kind"] == "wide":
                    center = self.player_x + self.player_w / 2.0
                    self.player_w = self.WIDE_PLAYER_W
                    self.player_x = max(
                        self.AREA_X0 + 2,
                        min(self.AREA_X1 - self.player_w - 2, center - self.player_w / 2.0),
                    )
                    self._wide_timer = 7.5
                    self.score += 30
                else:
                    self.score += 50
                    self.rally += 2
                    self.ball_vx *= 1.15
                    self.ball_vy *= 1.15
                    self._power_shot = True
                self.orb = None

        # Player paddle collision (bottom, swept to prevent tunneling on high speed)
        if (
            self.ball_vy > 0
            and prev_y + self.BALL_R <= self.PLAYER_Y + self.PADDLE_H + 1
            and self.ball_y + self.BALL_R >= self.PLAYER_Y
            and self.player_x - self.BALL_R - 1 <= self.ball_x <= self.player_x + self.player_w + self.BALL_R + 1
        ):
            offset = (self.ball_x - (self.player_x + self.player_w / 2.0)) / (self.player_w / 2.0)
            offset = max(-1.0, min(1.0, offset))
            base_speed = min(235.0, max(136.0, math.hypot(self.ball_vx, self.ball_vy) + 6.0))
            if self._boost_timer > 0.0:
                base_speed = min(265.0, base_speed * 1.24)
                self._power_shot = True
                self.score += 25
            else:
                self._power_shot = False
            angle = offset * 1.02
            self.ball_vx = base_speed * math.sin(angle)
            self.ball_vy = -max(55.0, abs(base_speed * math.cos(angle)))
            self.ball_y = float(self.PLAYER_Y - self.BALL_R - 1)
            self.rally += 1
            if self.rally > self.best_rally:
                self.best_rally = self.rally
            self.score += 5 * min(10, self.rally)
            self._ai_bias = self._rng.uniform(-7.0, 7.0)

        # AI paddle collision (top, swept to prevent power-shot tunneling)
        if (
            self.ball_vy < 0
            and prev_y - self.BALL_R >= self.AI_Y - 1
            and self.ball_y - self.BALL_R <= self.AI_Y + self.PADDLE_H
            and self.ai_x - self.BALL_R <= self.ball_x <= self.ai_x + self.AI_W + self.BALL_R
        ):
            offset = (self.ball_x - (self.ai_x + self.AI_W / 2.0)) / (self.AI_W / 2.0)
            offset = max(-1.0, min(1.0, offset))
            speed = min(230.0, max(132.0, math.hypot(self.ball_vx, self.ball_vy) + 3.0))
            angle = offset * 0.96
            self.ball_vx = speed * math.sin(angle)
            self.ball_vy = max(55.0, abs(speed * math.cos(angle)))
            self.ball_y = float(self.AI_Y + self.PADDLE_H + self.BALL_R + 1)
            self._power_shot = False

        # Goal checks
        if self.ball_y + self.BALL_R < self.AREA_Y0:
            self.player_pts += 1
            self.score += 100 + self.rally * 10
            if self.score > self.high_score:
                self.high_score = self.score
            if self.player_pts >= self.WIN_POINTS:
                self.player_won = True
                self.game_over = True
                return
            self._serve_ball()
        elif self.ball_y - self.BALL_R > self.AREA_Y1:
            self.ai_pts += 1
            if self.ai_pts >= self.WIN_POINTS:
                self.player_won = False
                self.game_over = True
                return
            self._serve_ball()

        if self.score > self.high_score:
            self.high_score = self.score

    def render(self) -> Image.Image:
        # Pure flat OLED dark arena (zero shimmering stars/gradients -> 25-30+ FPS!)
        img, draw = self._new_canvas((8, 12, 22))

        # Top scoreboard HUD (only changes when points/rally/boost change)
        draw.rectangle([0, 0, WIDTH - 1, 24], fill=(14, 20, 34))
        score_line = f"ВЫ {self.player_pts} : {self.ai_pts} ИИ"
        draw.text((5, 2), score_line, font=self.font_hud, fill=(248, 250, 252))
        if self.rally > 0:
            r_txt = f"x{self.rally}"
            rw = self._text_w(draw, r_txt, self.font_mono)
            draw.text((WIDTH - 5 - rw, 2), r_txt, font=self.font_mono, fill=(250, 204, 21))

        # Compact score & boost ready indicator on line 2 of header
        draw.text((5, 14), f"ОЧК:{self.score}", font=self.font_ru_sm, fill=(148, 163, 184))
        if self._boost_timer > 0.0:
            b_txt, b_col = "БУСТ!", (232, 121, 249)
        elif self._boost_cd <= 0.0:
            b_txt, b_col = "БУСТ ОК", (34, 211, 238)
        else:
            b_txt, b_col = "ЗАРЯД", (100, 116, 139)
        bw = self._text_w(draw, b_txt, self.font_ru_sm)
        draw.text((WIDTH - 5 - bw, 14), b_txt, font=self.font_ru_sm, fill=b_col)

        # Static court frame & dashed center line (pure flat interior)
        draw.rectangle([self.AREA_X0, self.AREA_Y0, self.AREA_X1, self.AREA_Y1], fill=(8, 12, 22), outline=(38, 56, 86), width=1)
        mid_y = (self.AREA_Y0 + self.AREA_Y1) // 2
        for dx in range(self.AREA_X0 + 6, self.AREA_X1 - 6, 12):
            draw.rectangle([dx, mid_y, dx + 5, mid_y + 1], fill=(24, 36, 58))

        # Bonus orb (crisp nested solid squares)
        if self.orb is not None:
            ox, oy = int(round(self.orb["x"])), int(round(self.orb["y"]))
            outer_col = (56, 189, 248) if self.orb["kind"] == "wide" else (250, 204, 21)
            draw.rectangle([ox - 4, oy - 4, ox + 4, oy + 4], fill=outer_col)
            draw.rectangle([ox - 2, oy - 2, ox + 2, oy + 2], fill=(255, 255, 255))

        # AI paddle (top, crisp solid rect)
        ax0 = int(round(self.ai_x))
        ax1 = int(round(self.ai_x + self.AI_W))
        draw.rectangle([ax0, self.AI_Y, ax1, self.AI_Y + self.PADDLE_H], fill=(248, 113, 113))

        # Player paddle (bottom, crisp solid rect)
        px0 = int(round(self.player_x))
        px1 = int(round(self.player_x + self.player_w))
        if self._boost_timer > 0.0:
            pcol = (232, 121, 249)
        elif self._wide_timer > 0.0:
            pcol = (56, 189, 248)
        else:
            pcol = (34, 211, 238)
        draw.rectangle([px0, self.PLAYER_Y, px1, self.PLAYER_Y + self.PADDLE_H], fill=pcol)

        # Ball trail (3 tiny crisp square rects)
        if not self.ball_serving:
            trail_colors = (
                [(96, 36, 124), (156, 58, 184), (216, 88, 238)]
                if self._power_shot
                else [(18, 66, 92), (24, 118, 152), (32, 168, 204)]
            )
            for idx, (tx, ty) in enumerate(self.trail):
                sz = 1 if idx == 0 else 2
                draw.rectangle([tx - sz, ty - sz, tx + sz - 1, ty + sz - 1], fill=trail_colors[idx])

        # Energy ball (crisp 6x6 square + 2x2 white core)
        bx, by = int(round(self.ball_x)), int(round(self.ball_y))
        ball_col = (244, 114, 182) if self._power_shot else (34, 211, 238)
        draw.rectangle([bx - self.BALL_R, by - self.BALL_R, bx + self.BALL_R - 1, by + self.BALL_R - 1], fill=ball_col)
        draw.rectangle([bx - 1, by - 1, bx, by], fill=(255, 255, 255))

        # Footer hint
        draw.rectangle([0, 226, WIDTH - 1, HEIGHT - 1], fill=(13, 18, 30))
        self._draw_centered(draw, 227, "КРУТИ: ХОД • КЛИК: БУСТ", self.font_ru_sm, (130, 148, 174))

        if self.game_over:
            title = "ПОБЕДА!" if self.player_won else "ПРОИГРЫШ"
            border = (74, 222, 128) if self.player_won else (248, 113, 113)
            draw.rectangle([11, 86, WIDTH - 12, 154], fill=(15, 23, 42), outline=border, width=2)
            self._draw_centered(draw, 93, title, self.font_lg, border)
            self._draw_centered(draw, 114, f"{self.player_pts} : {self.ai_pts}  ({self.score})", self.font_mono, (248, 250, 252))
            self._draw_centered(draw, 132, "КЛИК / R: ЗАНОВО", self.font_ru_sm, (148, 163, 184))
        return img


ARCADE_GAME_KEYS: tuple[str, ...] = (
    "roller_pong",
    "arkanoid",
    "tetris",
    "snake",
    "2048",
    "invaders",
)

CASINO_GAME_KEYS: tuple[str, ...] = (
    "casino_slots",
    "casino_roulette",
    "casino_dice",
    "casino_blackjack",
)

GAME_REGISTRY: dict[str, type[BaseGame]] = {
    "roller_pong": RollerPongGame,
    "arkanoid": ArkanoidGame,
    "tetris": TetrisGame,
    "snake": SnakeGame,
    "2048": Game2048,
    "invaders": SpaceInvadersGame,
}


def _register_casino_games(
    slots_cls: type[BaseGame],
    roulette_cls: type[BaseGame],
    dice_cls: type[BaseGame],
    blackjack_cls: type[BaseGame],
) -> None:
    """Bind the four casino games into ``GAME_REGISTRY`` and module globals safely."""
    globals()["CasinoSlotsGame"] = slots_cls
    globals()["CasinoRouletteGame"] = roulette_cls
    globals()["CasinoDiceGame"] = dice_cls
    globals()["CasinoBlackjackGame"] = blackjack_cls
    GAME_REGISTRY["casino_slots"] = slots_cls
    GAME_REGISTRY["casino_roulette"] = roulette_cls
    GAME_REGISTRY["casino_dice"] = dice_cls
    GAME_REGISTRY["casino_blackjack"] = blackjack_cls


_casino_mod_name = f"{__package__}.casino" if __package__ else "casino"
_casino_mod = sys.modules.get(_casino_mod_name)
if _casino_mod is None or hasattr(_casino_mod, "CasinoSlotsGame"):
    from .casino import (
        CasinoBlackjackGame,
        CasinoDiceGame,
        CasinoRouletteGame,
        CasinoSlotsGame,
    )

    _register_casino_games(
        CasinoSlotsGame,
        CasinoRouletteGame,
        CasinoDiceGame,
        CasinoBlackjackGame,
    )
