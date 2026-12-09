"""Windows system tray integration for AULA S75 Pro Hub (with graceful fallback)."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw

from .branding import APP_NAME, resource_path

try:
    import pystray  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional dependency fallback
    pystray = None  # type: ignore[assignment]


_TRAY_ICON_SIZE = 64


def generate_fallback_tray_icon(size: int = _TRAY_ICON_SIZE) -> Image.Image:
    """Generate a crisp procedural 64x64 dark cyan/violet cyber-keyboard RGBA icon."""
    s = max(16, int(size))
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Outer dark obsidian cyber badge with cyan/violet neon frame
    draw.rounded_rectangle(
        [2, 2, s - 3, s - 3],
        radius=max(6, s // 5),
        fill=(10, 14, 28, 255),
        outline=(34, 211, 238, 255),
        width=max(2, s // 24),
    )
    draw.rounded_rectangle(
        [6, 6, s - 7, s - 7],
        radius=max(4, s // 6),
        fill=(14, 20, 38, 255),
        outline=(139, 92, 246, 220),
        width=1,
    )

    # Top row: cyber mini-TFT screen (left-mid) + rotary knob (right)
    # Mini TFT screen bezel
    tft_x0 = int(round(s * 0.16))
    tft_y0 = int(round(s * 0.17))
    tft_x1 = int(round(s * 0.56))
    tft_y1 = int(round(s * 0.43))
    draw.rounded_rectangle(
        [tft_x0, tft_y0, tft_x1, tft_y1],
        radius=3,
        fill=(8, 47, 73, 255),
        outline=(34, 211, 238, 255),
        width=1,
    )
    # Mini equalizer bars inside the TFT screen
    bar_w = max(2, (tft_x1 - tft_x0 - 8) // 5)
    bar_heights = (0.45, 0.85, 0.65, 0.95)
    bar_colors = (
        (34, 211, 238, 255),
        (56, 189, 248, 255),
        (168, 85, 247, 255),
        (232, 121, 249, 255),
    )
    inner_h = max(3, tft_y1 - tft_y0 - 4)
    for idx, (frac, col) in enumerate(zip(bar_heights, bar_colors)):
        bx0 = tft_x0 + 4 + idx * (bar_w + 2)
        bx1 = min(tft_x1 - 3, bx0 + bar_w - 1)
        bh = max(2, int(round(inner_h * frac)))
        by0 = tft_y1 - 2 - bh
        by1 = tft_y1 - 2
        if bx1 >= bx0:
            draw.rectangle([bx0, by0, bx1, by1], fill=col)

    # Rotary knob dial on top-right
    knob_x0 = int(round(s * 0.64))
    knob_y0 = int(round(s * 0.17))
    knob_x1 = int(round(s * 0.84))
    knob_y1 = int(round(s * 0.37))
    draw.ellipse(
        [knob_x0, knob_y0, knob_x1, knob_y1],
        fill=(30, 24, 58, 255),
        outline=(232, 121, 249, 255),
        width=2,
    )
    cx = (knob_x0 + knob_x1) // 2
    cy = (knob_y0 + knob_y1) // 2
    draw.ellipse([cx - 2, cy - 2, cx + 2, cy + 2], fill=(250, 204, 21, 255))

    # Keyboard body keycap matrix (2 crisp neon rows + glowing spacebar)
    kx0 = int(round(s * 0.16))
    kx1 = int(round(s * 0.84))
    row1_y0 = int(round(s * 0.50))
    row1_y1 = int(round(s * 0.61))
    row2_y0 = int(round(s * 0.65))
    row2_y1 = int(round(s * 0.76))
    space_y0 = int(round(s * 0.80))
    space_y1 = int(round(s * 0.86))

    key_cols = 5
    gap = max(2, s // 28)
    total_w = kx1 - kx0
    kw = max(3, (total_w - (key_cols - 1) * gap) // key_cols)
    for col_idx in range(key_cols):
        x0 = kx0 + col_idx * (kw + gap)
        x1 = min(kx1, x0 + kw - 1)
        c1 = (34, 211, 238, 255) if col_idx % 2 == 0 else (96, 165, 250, 255)
        c2 = (168, 85, 247, 255) if col_idx % 2 == 0 else (192, 132, 252, 255)
        draw.rectangle([x0, row1_y0, x1, row1_y1], fill=c1)
        draw.rectangle([x0, row2_y0, x1, row2_y1], fill=c2)

    # Spacebar glow accent
    sp_x0 = int(round(s * 0.28))
    sp_x1 = int(round(s * 0.72))
    draw.rectangle([sp_x0, space_y0, sp_x1, space_y1], fill=(34, 211, 238, 255))

    return img


class SystemTrayController:
    """Thread-safe Windows system tray icon and Russian context menu controller."""

    def __init__(
        self,
        *,
        on_show: Callable[[], Any] | None,
        on_toggle_stream: Callable[[], Any] | None,
        on_sync_time: Callable[[], Any] | None,
        on_release_screen: Callable[[], Any] | None,
        on_exit: Callable[[], Any] | None,
        get_stream_enabled: Callable[[], bool] | None = None,
        icon_path: str | os.PathLike[str] | None = None,
        tooltip: str | None = None,
    ) -> None:
        self._on_show = on_show
        self._on_toggle_stream = on_toggle_stream
        self._on_sync_time = on_sync_time
        self._on_release_screen = on_release_screen
        self._on_exit = on_exit
        self._get_stream_enabled = get_stream_enabled
        self._icon_path = Path(icon_path) if icon_path is not None else None
        self._tooltip = str(tooltip).strip() if tooltip else APP_NAME

        self._lock = threading.Lock()
        self._icon: Any = None
        self._thread: threading.Thread | None = None
        self._running: bool = False
        self._started_ok: bool = False
        self._stop_requested: bool = False
        self._ready_event = threading.Event()
        self._icon_image: Image.Image = self._load_icon_image()

    @property
    def available(self) -> bool:
        """Return True when system tray support is available on this platform."""
        return sys.platform == "win32" and pystray is not None

    @property
    def running(self) -> bool:
        """Return True while the tray icon event loop is active."""
        with self._lock:
            return bool(self._running and self._started_ok and self._icon is not None)

    @property
    def icon_image(self) -> Image.Image:
        """Return the loaded or procedurally generated 64x64 RGBA tray icon."""
        return self._icon_image

    def _load_icon_image(self) -> Image.Image:
        candidates: list[Path] = []
        if self._icon_path is not None:
            candidates.append(self._icon_path)
        candidates.append(resource_path("assets", "logo.png"))
        candidates.append(resource_path("assets", "logo.ico"))

        resampling = getattr(Image, "Resampling", Image).LANCZOS
        for path in candidates:
            try:
                if path.is_file():
                    with Image.open(path) as im:
                        rgba = im.convert("RGBA")
                        if rgba.size != (_TRAY_ICON_SIZE, _TRAY_ICON_SIZE):
                            rgba = rgba.resize((_TRAY_ICON_SIZE, _TRAY_ICON_SIZE), resampling)
                        return rgba.copy()
            except Exception:
                continue

        return generate_fallback_tray_icon(_TRAY_ICON_SIZE)

    @staticmethod
    def _wrap_callback(cb: Callable[[], Any] | None) -> Callable[[Any, Any], None]:
        def _handler(_icon: Any = None, _item: Any = None) -> None:
            if cb is None:
                return
            try:
                cb()
            except Exception:
                pass

        return _handler

    def _is_stream_checked(self, _item: Any = None) -> bool:
        getter = self._get_stream_enabled
        if getter is None:
            return False
        try:
            return bool(getter())
        except Exception:
            return False

    def build_menu(self) -> Any:
        """Construct the Russian ``pystray.Menu`` (or ``None`` if unavailable)."""
        if pystray is None:
            return None
        return pystray.Menu(
            pystray.MenuItem(
                "Открыть AULA S75 Pro Hub",
                self._wrap_callback(self._on_show),
                default=True,
            ),
            pystray.MenuItem(
                "Live-стрим Direct-GRAM",
                self._wrap_callback(self._on_toggle_stream),
                checked=self._is_stream_checked,
            ),
            pystray.MenuItem(
                "Синхронизировать время",
                self._wrap_callback(self._on_sync_time),
            ),
            pystray.MenuItem(
                "Вернуть стоковый экран",
                self._wrap_callback(self._on_release_screen),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Выход",
                self._wrap_callback(self._on_exit),
            ),
        )

    def _on_icon_setup(self, icon: Any) -> None:
        with self._lock:
            should_stop = self._stop_requested or self._icon is not icon
        if should_stop:
            self._ready_event.set()
            try:
                icon.stop()
            except Exception:
                pass
            return
        try:
            icon.visible = True
            with self._lock:
                if self._icon is icon and not self._stop_requested:
                    self._started_ok = True
        except Exception:
            pass
        finally:
            self._ready_event.set()

    def _run_loop(self, icon: Any) -> None:
        try:
            icon.run(setup=self._on_icon_setup)
        except Exception:
            pass
        finally:
            with self._lock:
                if self._icon is icon:
                    self._icon = None
                    self._running = False
                    self._started_ok = False
            self._ready_event.set()

    def start(self) -> bool:
        """Start the tray icon in a background daemon thread (idempotent, thread-safe)."""
        if not self.available:
            return False

        with self._lock:
            if self._running and self._started_ok and self._thread is not None and self._thread.is_alive():
                return True
            try:
                menu = self.build_menu()
                icon = pystray.Icon(
                    "AulaS75ProHub",
                    icon=self._icon_image,
                    title=self._tooltip,
                    menu=menu,
                )
            except Exception:
                return False

            self._stop_requested = False
            self._started_ok = False
            self._ready_event.clear()
            self._icon = icon
            self._running = True
            thread = threading.Thread(
                target=self._run_loop,
                args=(icon,),
                name="SystemTrayThread",
                daemon=True,
            )
            self._thread = thread
            thread.start()

        self._ready_event.wait(timeout=1.5)
        return self.running

    def stop(self) -> None:
        """Stop the tray icon safely, join its thread so NIM_DELETE completes, and clear references."""
        with self._lock:
            self._stop_requested = True
            icon = self._icon
            thread = self._thread
            self._icon = None
            self._thread = None
            self._running = False
            self._started_ok = False
        self._ready_event.set()
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
        if (
            thread is not None
            and thread is not threading.current_thread()
            and thread.is_alive()
        ):
            try:
                thread.join(timeout=1.5)
            except Exception:
                pass

    def update_menu(self) -> None:
        """Refresh dynamic menu checkmarks safely if the tray icon is running."""
        with self._lock:
            icon = self._icon if self._running else None
        if icon is not None:
            try:
                icon.update_menu()
            except Exception:
                pass


__all__ = [
    "SystemTrayController",
    "generate_fallback_tray_icon",
]
