"""Dark CustomTkinter desktop hub for AULA S75 Pro (screen, player, widgets, PC, games, FW)."""

from __future__ import annotations

import collections
import ctypes
import datetime
import hashlib
import inspect
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import zipfile
from pathlib import Path
from tkinter import filedialog
from typing import Any, Callable

import customtkinter as ctk
from PIL import Image

from aula_hub.autostart import is_autostart_enabled, set_autostart
from aula_hub.branding import (
    APP_NAME,
    APP_USER_MODEL_ID,
    APP_VERSION,
    APP_WINDOW_TITLE,
    AUTHOR_NAME,
    AUTHOR_TAG,
    GITHUB_REPO_URL,
    SUPPORT_HINT,
    SUPPORT_TON_ADDRESS,
    SUPPORT_URL,
    app_dir,
    is_frozen,
    resource_path,
    user_data_dir,
)
from aula_hub.direct_gram import DirectGramStreamer
from aula_hub.flash_guard import FlashWearGuard
from aula_hub.games import ARCADE_GAME_KEYS, CASINO_GAME_KEYS, GAME_REGISTRY, BaseGame
from aula_hub.hid_transport import AulaS75Device, SCREEN_HEIGHT, SCREEN_WIDTH
from aula_hub.input_hook import GlobalGameKeyCapture
from aula_hub.knob_menu import KnobMenuController, MenuAction
from aula_hub.media_telemetry import MediaMonitor, MediaState, TelemetryMonitor
from aula_hub.renderer import ScreenRenderer, image_to_rgb565
from aula_hub.tray import SystemTrayController
from aula_hub.widgets_data import (
    AudioVisualizerSource,
    CustomGifPlayer,
    MarketRatesInfo,
    PomodoroSnapshot,
    PomodoroTimer,
    RatesMonitor,
    ScreenMirrorCapture,
    WeatherInfo,
    WeatherMonitor,
)
from firmware_patcher.s75_build_flasher import (
    VERIFIED_V103_SHA256,
    analyze_and_build_flasher,
)
from firmware_patcher.s75_fw_analyzer import extract_rcdata_4000

PROJECT_ROOT = app_dir()
PORTABLE_DRIVER_EXE = app_dir() / "vendor_driver_24g_fixed" / "DeviceDriver.exe"
PROGRAM_FILES_CFG = Path(r"C:\Program Files (x86)\S75Pro\config.xml")
FIX_BAT_PATH = app_dir() / "apply_24g_fix_program_files.bat"
PATCHED_OUT_DIR = (user_data_dir() / "firmware_out") if is_frozen() else (app_dir() / "firmware_out")
VENDOR_FW_DIR = app_dir() / "data" / "vendor_firmware"

_SINGLE_INSTANCE_SHOW_EVENT = "Local\\AulaS75ProHub_ShowEvent_v1"

TAB_PLAYER = "🎵 Плеер"
TAB_WIDGETS = "🌤 Виджеты"
TAB_PC = "💻 ПК & Монитор"
TAB_GAMES = "🎮 Игры"
TAB_FW = "⚡ Прошивка & Утилиты"
TAB_GUIDE = "📖 Как начать"

ARCADE_GAME_ORDER = ARCADE_GAME_KEYS
CASINO_GAME_ORDER = CASINO_GAME_KEYS
GAME_ORDER = ARCADE_GAME_ORDER + CASINO_GAME_ORDER
GAME_LABELS = {
    "roller_pong": "⚡ Роллер-Понг",
    "arkanoid": "Арканоид",
    "tetris": "Тетрис",
    "snake": "Змейка",
    "2048": "2048",
    "invaders": "Space Invaders",
    "casino_slots": "🎰 Слоты 777",
    "casino_roulette": "🎡 Рулетка",
    "casino_dice": "🎲 Кости 2D6",
    "casino_blackjack": "🃏 Блэкджек 21",
}

VIS_THEMES = ("cyber", "fire", "matrix", "synthwave")
VIS_THEME_LABELS = {
    "cyber": "Cyber (Неон)",
    "fire": "Fire (Огонь)",
    "matrix": "Matrix (Зелёный)",
    "synthwave": "Synthwave (Ретро)",
}

MIRROR_MODES = {
    "Центр (center)": "center",
    "Весь экран (fit)": "fit",
    "Вокруг курсора (cursor)": "cursor",
}

WIDGET_LABELS = {
    "weather": "Погода",
    "clock_rates": "Часы & Курсы",
    "combo": "Комбо-дашборд",
    "pomodoro": "Помодоро",
}

PC_SUBMODES = {
    "telemetry": "Телеметрия ПК",
    "media": "Свой GIF / Фото",
    "mirror": "Мини-экран ПК",
}

CAROUSEL_SLIDES = ("combo", "weather", "clock_rates", "telemetry")


def _create_streamer(device: AulaS75Device) -> DirectGramStreamer:
    """Instantiate DirectGramStreamer whether __init__ accepts (device) or no args."""
    try:
        sig = inspect.signature(DirectGramStreamer.__init__)
        params = [p for p in sig.parameters.values() if p.name != "self"]
        if params and params[0].name in ("device", "dev", "transport"):
            return DirectGramStreamer(device)
    except Exception:
        pass
    streamer = DirectGramStreamer()
    if hasattr(streamer, "device") and getattr(streamer, "device", None) is None:
        try:
            setattr(streamer, "device", device)
        except Exception:
            pass
    return streamer


def _call_streamer_method(
    streamer: Any,
    method_name: str,
    device: AulaS75Device,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Invoke a DirectGramStreamer method whether it expects `device` as arg 0 or bound on self."""
    fn = getattr(streamer, method_name, None)
    if fn is None:
        raise AttributeError(f"DirectGramStreamer has no method {method_name!r}")
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    call_kw = kwargs if has_varkw else {k: v for k, v in kwargs.items() if k in sig.parameters}
    if params and params[0].name in ("device", "dev", "transport"):
        return fn(device, *args, **call_kw)
    return fn(*args, **call_kw)


def _find_existing_path(*candidates: Path) -> Path | None:
    for p in candidates:
        try:
            if p.exists():
                return p
        except OSError:
            continue
    return None


def _find_newest_glob(base_dir: Path, pattern: str) -> Path | None:
    try:
        if not base_dir.is_dir():
            return None
        matches = [p for p in base_dir.glob(pattern) if p.is_file()]
        if not matches:
            return None
        matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return matches[0]
    except OSError:
        return None


def _inspect_firmware_sha256(pkg_path: str) -> str | None:
    """Extract RCDATA 4000 firmware from an updater .exe or .zip and return its lowercase SHA-256."""
    src = Path(pkg_path)
    try:
        with src.open("rb") as fh:
            magic2 = fh.read(2)
        if magic2 == b"MZ":
            fw_bytes, _, _, _ = extract_rcdata_4000(str(src))
            return hashlib.sha256(fw_bytes).hexdigest().lower()
        if src.suffix.lower() == ".zip" or zipfile.is_zipfile(src):
            with zipfile.ZipFile(src, "r") as zf:
                exe_members = [
                    n for n in zf.namelist()
                    if not n.endswith("/") and n.lower().endswith(".exe")
                ]
                if len(exe_members) == 1:
                    with tempfile.TemporaryDirectory() as td:
                        tmp_exe = Path(td) / Path(exe_members[0]).name
                        tmp_exe.write_bytes(zf.read(exe_members[0]))
                        fw_bytes, _, _, _ = extract_rcdata_4000(str(tmp_exe))
                        return hashlib.sha256(fw_bytes).hexdigest().lower()
    except Exception:
        return None
    return None


def _set_windows_app_user_model_id() -> None:
    """Assign Windows AppUserModelID so the taskbar uses our custom app icon."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


class AulaS75HubApp(ctk.CTk):
    """Main CustomTkinter application window for AULA S75 Pro control."""

    def __init__(self, start_minimized: bool = False) -> None:
        _set_windows_app_user_model_id()
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self._start_minimized = bool(start_minimized)
        self._winmm_timer_active = False
        if sys.platform == "win32":
            try:
                ctypes.windll.winmm.timeBeginPeriod(1)
                self._winmm_timer_active = True
            except Exception:
                pass

        self.title(APP_WINDOW_TITLE)
        self.geometry("1140x760")
        self.minsize(1020, 740)

        # Core hardware & rendering services
        self.device = AulaS75Device()
        self.guard = FlashWearGuard()
        self.streamer = _create_streamer(self.device)
        self.renderer = ScreenRenderer()
        self.knob_menu = KnobMenuController()

        # Live data monitors & interactive sources
        self.media_mon = MediaMonitor(poll_interval=0.4, auto_start=True)
        self.tel_mon = TelemetryMonitor(gpu_poll_interval=2.5)
        self.weather_mon = WeatherMonitor(city="", poll_interval=600.0)
        self.rates_mon = RatesMonitor(poll_interval=300.0)
        self.pomodoro = PomodoroTimer(work_min=25, short_break_min=5, long_break_min=15)
        self.gif_player = CustomGifPlayer()
        self.mirror_cap = ScreenMirrorCapture()
        self.vis_source = AudioVisualizerSource()

        self.kb_status: dict[str, Any] = {
            "connected": False,
            "link": "none",
            "usb_present": False,
            "dongle_present": False,
            "patched_version": 0,
            "supports_bulk": False,
            "supports_knob": False,
            "supports_batch_rects": False,
            "supports_rle": False,
            "dg_version": "",
            "battery": None,
            "product_name": "",
        }
        self._dg_caps: dict[str, Any] = {}
        self._stream_hw_lock = threading.Lock()
        self._pending_knob_set_mode_retries = 0

        self._tick = 0
        self._start_mono = time.monotonic()
        self._last_tel_sample = 0.0
        self._last_frame_ts = time.monotonic()
        self._last_auto_track_key = ""
        self._upload_busy = False
        self._closing = False
        self._is_hidden_in_tray = False
        self._stop_event = threading.Event()
        self._ui_queue: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._wakeup_event_handle: int | None = None
        self._wakeup_thread: threading.Thread | None = None

        # Auto-start & Russian roller menu state
        self._direct_gram_auto_started = False
        self._live_stream_user_disabled = False
        self._last_knob_menu_mode: bool = False
        self._knob_launched_game: bool = False
        self._knob_game_return_submenu: str = "games"
        self._gui_knob_game_mode: bool = False
        self._suppress_knob_menu_open: bool = False
        self._suppress_knob_menu_until: float = 0.0
        self._saved_mode_before_knob_game: dict[str, Any] | None = None
        self._pending_knob_set_mode: int | None = None
        self._knob_fast_poll_hint: bool = False
        self._stream_in_game: bool = False

        # Carousel state
        self._carousel_index = 0
        self._carousel_last_switch = time.monotonic()

        # Background screen mirror capture state (keeps Tkinter UI 100% responsive)
        self._mirror_lock = threading.Lock()
        self._mirror_active = False
        self._mirror_mode = "fit"
        self._mirror_rotate: int = 90
        self._mirror_rotate_dir: int = 90
        self._mirror_latest_img: Image.Image | None = None

        # Non-blocking Direct-GRAM streaming state
        self._stream_lock = threading.Lock()
        self._stream_wakeup = threading.Event()
        self._live_stream_ui_enabled = True
        self._stream_want_active = False
        self._stream_force_full = False
        self._stream_pending_img: Image.Image | None = None
        self._direct_gram_active = False
        self._worker_last_menu_mode = False
        self._stream_fail_streak = 0
        self._stream_frame_times: collections.deque[float] = collections.deque(maxlen=60)

        self._preview_ctk_img: ctk.CTkImage | None = None
        self._cover_ctk_img: ctk.CTkImage | None = None
        self._topbar_logo_ctk_img: ctk.CTkImage | None = None
        self._github_icon_ctk_img: ctk.CTkImage | None = None
        self._support_dialog: ctk.CTkToplevel | None = None
        self._last_cover_id: int | None = None

        # Games registry (10 games: 6 arcade + 4 roller casino)
        ordered_keys = [k for k in GAME_ORDER if k in GAME_REGISTRY]
        for k in GAME_REGISTRY:
            if k not in ordered_keys:
                ordered_keys.append(k)
        self._game_keys: list[str] = ordered_keys
        self._games: dict[str, BaseGame] = {k: GAME_REGISTRY[k]() for k in ordered_keys}
        self._active_game_key = ordered_keys[0] if ordered_keys else "roller_pong"

        self.key_hook = GlobalGameKeyCapture(
            on_key_cb=self._on_global_game_key,
            on_escape_cb=self._on_global_escape,
            auto_start=False,
        )

        self._apply_window_icon()
        self._build_ui()
        self._bind_local_keys()
        self.protocol("WM_DELETE_WINDOW", self._on_window_close_requested)
        # Re-apply icon after ~250ms because CustomTkinter overrides Tk's default icon on Windows
        self.after(250, self._apply_window_icon)

        # Windows System Tray integration (right corner notification area)
        tray_icon_file = resource_path("assets", "logo.png")
        if not tray_icon_file.is_file():
            tray_icon_file = resource_path("assets", "logo.ico")
        self.tray = SystemTrayController(
            on_show=lambda: self._post_ui(self._show_window_from_tray),
            on_toggle_stream=lambda: self._post_ui(self._tray_toggle_live_stream),
            on_sync_time=lambda: self._post_ui(self._on_sync_time),
            on_release_screen=lambda: self._post_ui(self._on_release_screen),
            on_exit=lambda: self._post_ui(self._quit_app),
            get_stream_enabled=self._get_tray_stream_enabled,
            icon_path=tray_icon_file,
            tooltip=APP_NAME,
        )
        self.tray.start()
        self._start_single_instance_wakeup_listener()

        if self._start_minimized:
            self.var_live_stream.set(True)
            self._live_stream_user_disabled = False
            with self._stream_lock:
                self._live_stream_ui_enabled = True
            try:
                self.update_idletasks()
                if self.tray.running:
                    self._is_hidden_in_tray = True
                    self.withdraw()
                else:
                    self.iconify()
            except Exception:
                pass

        # Background workers
        self._status_thread = threading.Thread(
            target=self._device_poll_loop,
            name="DevicePollThread",
            daemon=True,
        )
        self._status_thread.start()

        self._stream_thread = threading.Thread(
            target=self._stream_loop,
            name="DirectGramStreamThread",
            daemon=True,
        )
        self._stream_thread.start()

        self._mirror_thread = threading.Thread(
            target=self._mirror_capture_loop,
            name="ScreenMirrorThread",
            daemon=True,
        )
        self._mirror_thread.start()

        self.after(33, self._ui_tick)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=0)
        self.grid_rowconfigure(1, weight=1)

        # ---- Top Status & Mode Bar ----
        topbar = ctk.CTkFrame(self, height=48, corner_radius=10, fg_color="#0f172a")
        topbar.grid(row=0, column=0, columnspan=2, padx=14, pady=(12, 4), sticky="ew")

        logo_loaded = False
        try:
            logo_png = resource_path("assets", "logo.png")
            if logo_png.is_file():
                with Image.open(logo_png) as raw_logo:
                    logo_rgba = raw_logo.convert("RGBA").resize((28, 28), Image.Resampling.LANCZOS)
                    self._topbar_logo_ctk_img = ctk.CTkImage(
                        light_image=logo_rgba, dark_image=logo_rgba, size=(28, 28)
                    )
                ctk.CTkLabel(
                    topbar,
                    text="",
                    image=self._topbar_logo_ctk_img,
                ).pack(side="left", padx=(12, 6), pady=8)
                logo_loaded = True
        except Exception:
            logo_loaded = False

        ctk.CTkLabel(
            topbar,
            text="AULA S75 PRO HUB",
            font=ctk.CTkFont(size=15, weight="bold"),
            text_color="#f8fafc",
        ).pack(side="left", padx=(0 if logo_loaded else 14, 10), pady=8)

        self.badge_link = ctk.CTkLabel(
            topbar,
            text="LINK: ПОИСК...",
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="#1e293b",
            text_color="#94a3b8",
            corner_radius=6,
            padx=10,
            pady=4,
        )
        self.badge_link.pack(side="left", padx=4, pady=8)

        self.badge_bat = ctk.CTkLabel(
            topbar,
            text="🔋 —",
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="#1e293b",
            text_color="#cbd5e1",
            corner_radius=6,
            padx=10,
            pady=4,
        )
        self.badge_bat.pack(side="left", padx=4, pady=8)

        self.badge_dg = ctk.CTkLabel(
            topbar,
            text="Stock Flash",
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="#451a03",
            text_color="#fbbf24",
            corner_radius=6,
            padx=10,
            pady=4,
        )
        self.badge_dg.pack(side="left", padx=4, pady=8)

        self.badge_fps = ctk.CTkLabel(
            topbar,
            text="FPS: —",
            font=ctk.CTkFont(family="Consolas", size=12, weight="bold"),
            fg_color="#1e293b",
            text_color="#38bdf8",
            corner_radius=6,
            padx=10,
            pady=4,
        )
        self.badge_fps.pack(side="left", padx=4, pady=8)

        self.btn_install_dg = ctk.CTkButton(
            topbar,
            text="⚡ Прошивка Direct-GRAM",
            height=30,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="#0284c7",
            hover_color="#0369a1",
            command=self._jump_to_fw_tab,
        )
        self.btn_install_dg.pack(side="right", padx=(6, 12), pady=8)

        # ---- Left Column: Live Preview + Quick Controls + Branding Footer ----
        left = ctk.CTkFrame(self, width=304, corner_radius=12)
        left.grid(row=1, column=0, padx=(14, 8), pady=(6, 12), sticky="nsew")
        left.grid_propagate(False)

        # Pack subtle gray-on-gray footer FIRST with side="bottom" so ProZ & Support never clip at minsize
        try:
            gh_png = resource_path("assets", "github_icon.png")
            if gh_png.is_file():
                with Image.open(gh_png) as raw_gh:
                    gh_rgba = raw_gh.convert("RGBA").resize((28, 28), Image.Resampling.LANCZOS)
                    self._github_icon_ctk_img = ctk.CTkImage(
                        light_image=gh_rgba, dark_image=gh_rgba, size=(14, 14)
                    )
        except Exception:
            self._github_icon_ctk_img = None

        brand_row = ctk.CTkFrame(left, fg_color="#262626", corner_radius=6)
        brand_row.pack(side="bottom", fill="x", padx=12, pady=(2, 6))

        self.btn_author_link = ctk.CTkButton(
            brand_row,
            text=AUTHOR_NAME,
            image=self._github_icon_ctk_img,
            compound="left",
            width=74,
            height=24,
            font=ctk.CTkFont(size=11),
            text_color="#4c5058",
            fg_color="#262626",
            hover_color="#303236",
            border_width=0,
            cursor="hand2",
            command=self._open_github_repo,
        )
        self.btn_author_link.pack(side="left", padx=(4, 4), pady=3)

        self.btn_support = ctk.CTkButton(
            brand_row,
            text="Support",
            width=66,
            height=24,
            font=ctk.CTkFont(size=11),
            text_color="#4c5058",
            fg_color="#262626",
            hover_color="#303236",
            border_width=0,
            cursor="hand2",
            command=self._open_support_url,
        )
        self.btn_support.pack(side="right", padx=(4, 4), pady=3)

        self.lbl_preview_title = ctk.CTkLabel(
            left,
            text="Экран 135×240 · Плеер",
            font=ctk.CTkFont(size=14, weight="bold"),
        )
        self.lbl_preview_title.pack(pady=(6, 2))

        preview_holder = ctk.CTkFrame(
            left,
            width=264,
            height=460,
            fg_color="#090d16",
            corner_radius=10,
            border_width=2,
            border_color="#1e293b",
        )
        preview_holder.pack(padx=12, pady=2)
        preview_holder.pack_propagate(False)

        self.preview_label = ctk.CTkLabel(preview_holder, text="")
        self.preview_label.pack(expand=True)

        # Direct-GRAM live stream master switch + status summary
        stream_card = ctk.CTkFrame(left, corner_radius=10, fg_color="#111827")
        stream_card.pack(fill="x", padx=12, pady=(4, 3))

        self.var_live_stream = ctk.BooleanVar(value=True)
        self.sw_live_stream = ctk.CTkSwitch(
            stream_card,
            text="Live-стрим (Direct-GRAM)",
            variable=self.var_live_stream,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_live_stream_toggled,
        )
        self.sw_live_stream.pack(anchor="w", padx=10, pady=(5, 2))

        self.lbl_flash = ctk.CTkLabel(
            stream_card,
            text="NOR-флеш: 0 / 300 сегодня",
            font=ctk.CTkFont(size=11),
            text_color="#38bdf8",
            anchor="w",
        )
        self.lbl_flash.pack(fill="x", padx=10, pady=(0, 5))

        btn_row = ctk.CTkFrame(left, fg_color="transparent")
        btn_row.pack(fill="x", padx=12, pady=(2, 3))
        btn_row.grid_columnconfigure(0, weight=1)
        btn_row.grid_columnconfigure(1, weight=1)

        ctk.CTkButton(
            btn_row,
            text="🕒 Время",
            height=30,
            command=self._on_sync_time,
        ).grid(row=0, column=0, padx=(0, 4), sticky="ew")

        ctk.CTkButton(
            btn_row,
            text="↩ Сток экран",
            height=30,
            fg_color="#334155",
            hover_color="#475569",
            command=self._on_release_screen,
        ).grid(row=0, column=1, padx=(4, 0), sticky="ew")

        # ---- Right Column: 6-Tab Workspace + Footer ----
        right = ctk.CTkFrame(self, corner_radius=12)
        right.grid(row=1, column=1, padx=(8, 14), pady=(6, 14), sticky="nsew")
        right.grid_rowconfigure(0, weight=1)
        right.grid_rowconfigure(1, weight=0)
        right.grid_columnconfigure(0, weight=1)

        self.tabs = ctk.CTkTabview(right, command=self._on_tab_changed)
        self.tabs.grid(row=0, column=0, padx=10, pady=(8, 4), sticky="nsew")

        tab_player = self.tabs.add(TAB_PLAYER)
        tab_widgets = self.tabs.add(TAB_WIDGETS)
        tab_pc = self.tabs.add(TAB_PC)
        tab_games = self.tabs.add(TAB_GAMES)
        tab_fw = self.tabs.add(TAB_FW)
        tab_guide = self.tabs.add(TAB_GUIDE)

        self._build_player_tab(tab_player)
        self._build_widgets_tab(tab_widgets)
        self._build_pc_tab(tab_pc)
        self._build_games_tab(tab_games)
        self._build_fw_tab(tab_fw)
        self._build_guide_tab(tab_guide)

        # Bottom status & progress bar
        footer = ctk.CTkFrame(right, fg_color="#0f172a", corner_radius=8)
        footer.grid(row=1, column=0, padx=10, pady=(0, 10), sticky="ew")
        footer.grid_columnconfigure(0, weight=1)
        footer.grid_columnconfigure(1, weight=0)

        self.lbl_log = ctk.CTkLabel(
            footer,
            text="Готов к работе.",
            font=ctk.CTkFont(size=12),
            anchor="w",
        )
        self.lbl_log.grid(row=0, column=0, padx=(10, 6), pady=(6, 2), sticky="ew")

        self.btn_exit_app = ctk.CTkButton(
            footer,
            text="✕ Выход",
            width=76,
            height=24,
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color="#3f1d24",
            hover_color="#7f1d1d",
            text_color="#fca5a5",
            command=self._quit_app,
        )
        self.btn_exit_app.grid(row=0, column=1, padx=(4, 10), pady=(6, 2), sticky="e")

        self.progress = ctk.CTkProgressBar(footer, height=8)
        self.progress.set(0.0)
        self.progress.grid(row=1, column=0, columnspan=2, padx=10, pady=(2, 8), sticky="ew")

    # ------------------------------------------------------------------
    # Tab 1: Player & Live Audio Visualizer
    # ------------------------------------------------------------------

    def _build_player_tab(self, parent: ctk.CTkFrame) -> None:
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        top = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        top.pack(fill="x", padx=6, pady=(6, 10))

        self.cover_label = ctk.CTkLabel(
            top,
            text="Нет\nобложки",
            width=106,
            height=106,
            fg_color="#1e293b",
            corner_radius=8,
        )
        self.cover_label.pack(side="left", padx=12, pady=12)

        meta = ctk.CTkFrame(top, fg_color="transparent")
        meta.pack(side="left", fill="both", expand=True, padx=(0, 12), pady=12)

        self.lbl_media_app = ctk.CTkLabel(
            meta, text="Источник: —", font=ctk.CTkFont(size=12), text_color="#38bdf8", anchor="w"
        )
        self.lbl_media_app.pack(fill="x")

        self.lbl_media_title = ctk.CTkLabel(
            meta, text="Нет активного трека", font=ctk.CTkFont(size=15, weight="bold"), anchor="w"
        )
        self.lbl_media_title.pack(fill="x", pady=(3, 2))

        self.lbl_media_artist = ctk.CTkLabel(
            meta,
            text="Запустите Spotify, Яндекс Музыку, браузер или плеер",
            font=ctk.CTkFont(size=12),
            text_color="#cbd5e1",
            anchor="w",
        )
        self.lbl_media_artist.pack(fill="x", pady=(0, 4))

        self.lbl_media_time = ctk.CTkLabel(
            meta, text="00:00 / 00:00", font=ctk.CTkFont(size=12), text_color="#94a3b8", anchor="w"
        )
        self.lbl_media_time.pack(fill="x")

        ctrl = ctk.CTkFrame(meta, fg_color="transparent")
        ctrl.pack(fill="x", pady=(8, 0))
        ctk.CTkButton(ctrl, text="⏮ Пред.", width=86, command=lambda: self._run_media_action(self.media_mon.prev_track)).pack(side="left", padx=(0, 6))
        ctk.CTkButton(ctrl, text="⏯ Пауза/Пуск", width=116, command=lambda: self._run_media_action(self.media_mon.play_pause)).pack(side="left", padx=(0, 6))
        ctk.CTkButton(ctrl, text="⏭ След.", width=86, command=lambda: self._run_media_action(self.media_mon.next_track)).pack(side="left")

        # Live Audio Visualizer Card
        vis_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        vis_card.pack(fill="x", padx=6, pady=(0, 10))

        vis_row = ctk.CTkFrame(vis_card, fg_color="transparent")
        vis_row.pack(fill="x", padx=12, pady=12)

        self.var_visualizer_mode = ctk.BooleanVar(value=False)
        ctk.CTkSwitch(
            vis_row,
            text="Живой аудио-визуализатор (спектр на весь экран)",
            variable=self.var_visualizer_mode,
            font=ctk.CTkFont(size=13, weight="bold"),
        ).pack(side="left")

        theme_row = ctk.CTkFrame(vis_card, fg_color="transparent")
        theme_row.pack(fill="x", padx=12, pady=(0, 12))
        ctk.CTkLabel(theme_row, text="Цветовая тема спектра:", font=ctk.CTkFont(size=12)).pack(side="left", padx=(0, 8))
        self.var_vis_theme = ctk.StringVar(value=VIS_THEME_LABELS["cyber"])
        ctk.CTkOptionMenu(
            theme_row,
            variable=self.var_vis_theme,
            values=list(VIS_THEME_LABELS.values()),
            width=200,
        ).pack(side="left")

        # Stock Flash Upload Options Card
        opts = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        opts.pack(fill="x", padx=6, pady=(0, 10))

        self.var_auto_player = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            opts,
            text="Авто-загрузка при смене трека в Stock-режиме (USB, защита NOR-флеш ≥ 45с)",
            variable=self.var_auto_player,
        ).pack(anchor="w", padx=12, pady=(12, 8))

        mode_row = ctk.CTkFrame(opts, fg_color="transparent")
        mode_row.pack(fill="x", padx=12, pady=(0, 12))
        ctk.CTkLabel(mode_row, text="Режим Stock-загрузки:", font=ctk.CTkFont(size=12)).pack(side="left", padx=(0, 8))
        self.var_player_mode = ctk.StringVar(value="Анимация 12 кадров (~25с, бегущая строка + эквалайзер)")
        ctk.CTkOptionMenu(
            mode_row,
            variable=self.var_player_mode,
            values=[
                "Анимация 12 кадров (~25с, бегущая строка + эквалайзер)",
                "Статичная карточка (1 кадр, ~2.5с)",
            ],
            width=360,
        ).pack(side="left")

        ctk.CTkButton(
            scroll,
            text="⬆ Загрузить обложку и трек на экран (Stock Flash, USB)",
            height=40,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=lambda: self._push_player_async(manual=True),
        ).pack(fill="x", padx=6, pady=(0, 8))

        ctk.CTkLabel(
            scroll,
            text="• С прошивкой Direct-GRAM Bulk плеер и аудио-спектр стримятся в реальном времени (20–25 FPS) без износа флеша!\n"
                 "• На стоковой прошивке используйте кнопку выше — Flash Wear Guard бережёт NOR-флеш.",
            text_color="#94a3b8",
            wraplength=540,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=10, pady=4)

    # ------------------------------------------------------------------
    # Tab 2: Widgets (Weather, Clock/Rates, Combo, Pomodoro, Auto-Carousel)
    # ------------------------------------------------------------------

    def _build_widgets_tab(self, parent: ctk.CTkFrame) -> None:
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        # Active Widget Selector
        sel_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        sel_card.pack(fill="x", padx=6, pady=(6, 8))

        ctk.CTkLabel(
            sel_card, text="Активный виджет на экране:", font=ctk.CTkFont(size=13, weight="bold"), anchor="w"
        ).pack(fill="x", padx=12, pady=(10, 6))

        self.var_widget_mode = ctk.StringVar(value=WIDGET_LABELS["combo"])
        self.seg_widget = ctk.CTkSegmentedButton(
            sel_card,
            values=list(WIDGET_LABELS.values()),
            variable=self.var_widget_mode,
            command=self._on_widget_selected,
        )
        self.seg_widget.pack(fill="x", padx=12, pady=(0, 12))

        # --- Weather Card ---
        w_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        w_card.pack(fill="x", padx=6, pady=(0, 8))

        w_hdr = ctk.CTkFrame(w_card, fg_color="transparent")
        w_hdr.pack(fill="x", padx=12, pady=(10, 4))
        ctk.CTkLabel(w_hdr, text="🌤 Погода", font=ctk.CTkFont(size=14, weight="bold")).pack(side="left")
        self.lbl_weather_summary = ctk.CTkLabel(
            w_hdr, text="Ожидание данных...", font=ctk.CTkFont(size=12), text_color="#38bdf8"
        )
        self.lbl_weather_summary.pack(side="right")

        w_ctrl = ctk.CTkFrame(w_card, fg_color="transparent")
        w_ctrl.pack(fill="x", padx=12, pady=(4, 10))
        self.entry_city = ctk.CTkEntry(
            w_ctrl, placeholder_text="Город (например, Москва — или пусто для авто по IP)", width=280
        )
        self.entry_city.pack(side="left", padx=(0, 6), fill="x", expand=True)
        self.entry_city.bind("<Return>", lambda _e: self._on_apply_city())

        ctk.CTkButton(w_ctrl, text="Применить", width=92, command=self._on_apply_city).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            w_ctrl, text="🔄", width=40, fg_color="#334155", hover_color="#475569", command=self._on_refresh_weather
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            w_ctrl,
            text="⬆ Stock",
            width=82,
            fg_color="#0f766e",
            hover_color="#115e59",
            command=lambda: self._push_weather_async(manual=True),
        ).pack(side="left")

        # --- Clock & Rates Card ---
        r_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        r_card.pack(fill="x", padx=6, pady=(0, 8))

        r_hdr = ctk.CTkFrame(r_card, fg_color="transparent")
        r_hdr.pack(fill="x", padx=12, pady=(10, 4))
        ctk.CTkLabel(r_hdr, text="💱 Часы & Курсы (USD / EUR / BTC / ETH)", font=ctk.CTkFont(size=14, weight="bold")).pack(side="left")

        self.lbl_rates_summary = ctk.CTkLabel(
            r_card,
            text="USD: — | EUR: — | BTC: — | ETH: —",
            font=ctk.CTkFont(family="Consolas", size=12),
            text_color="#cbd5e1",
            anchor="w",
        )
        self.lbl_rates_summary.pack(fill="x", padx=12, pady=4)

        r_btns = ctk.CTkFrame(r_card, fg_color="transparent")
        r_btns.pack(fill="x", padx=12, pady=(2, 10))
        ctk.CTkButton(
            r_btns, text="🔄 Обновить курсы", width=150, fg_color="#334155", hover_color="#475569", command=self._on_refresh_rates
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            r_btns,
            text="⬆ Загрузить Часы & Курсы (Stock)",
            fg_color="#0f766e",
            hover_color="#115e59",
            command=lambda: self._push_rates_async(manual=True),
        ).pack(side="left")

        # --- Pomodoro / Stopwatch Card ---
        p_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        p_card.pack(fill="x", padx=6, pady=(0, 8))

        p_hdr = ctk.CTkFrame(p_card, fg_color="transparent")
        p_hdr.pack(fill="x", padx=12, pady=(10, 4))
        ctk.CTkLabel(p_hdr, text="🍅 Помодоро & Секундомер", font=ctk.CTkFont(size=14, weight="bold")).pack(side="left")
        self.lbl_pomo_status = ctk.CTkLabel(
            p_hdr, text="ФОКУС · 25:00 · Сессий: 0", font=ctk.CTkFont(family="Consolas", size=12, weight="bold"), text_color="#fb7185"
        )
        self.lbl_pomo_status.pack(side="right")

        p_modes = ctk.CTkFrame(p_card, fg_color="transparent")
        p_modes.pack(fill="x", padx=12, pady=4)
        ctk.CTkButton(p_modes, text="Фокус 25м", width=98, command=lambda: self._on_pomo_mode("work")).pack(side="left", padx=(0, 6))
        ctk.CTkButton(p_modes, text="Перерыв 5м", width=102, fg_color="#059669", hover_color="#047857", command=lambda: self._on_pomo_mode("short_break")).pack(side="left", padx=(0, 6))
        ctk.CTkButton(p_modes, text="Отдых 15м", width=98, fg_color="#0284c7", hover_color="#0369a1", command=lambda: self._on_pomo_mode("long_break")).pack(side="left", padx=(0, 6))
        ctk.CTkButton(p_modes, text="Секундомер", width=104, fg_color="#7c3aed", hover_color="#6d28d9", command=lambda: self._on_pomo_mode("stopwatch")).pack(side="left")

        p_ctrl = ctk.CTkFrame(p_card, fg_color="transparent")
        p_ctrl.pack(fill="x", padx=12, pady=(4, 10))
        self.btn_pomo_toggle = ctk.CTkButton(
            p_ctrl, text="▶ Старт / Пауза", width=150, font=ctk.CTkFont(weight="bold"), command=self._on_pomo_toggle
        )
        self.btn_pomo_toggle.pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            p_ctrl, text="↺ Сброс", width=100, fg_color="#475569", hover_color="#64748b", command=self._on_pomo_reset
        ).pack(side="left")

        # --- Auto-Carousel Card ---
        c_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        c_card.pack(fill="x", padx=6, pady=(0, 8))

        ctk.CTkLabel(
            c_card, text="🔁 Авто-карусель виджетов", font=ctk.CTkFont(size=14, weight="bold"), anchor="w"
        ).pack(fill="x", padx=12, pady=(10, 6))

        c_row1 = ctk.CTkFrame(c_card, fg_color="transparent")
        c_row1.pack(fill="x", padx=12, pady=(0, 6))

        self.var_carousel_enabled = ctk.BooleanVar(value=False)
        ctk.CTkSwitch(
            c_row1,
            text="Листать Комбо → Погода → Часы/Курсы → ПК",
            variable=self.var_carousel_enabled,
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(side="left")

        ctk.CTkLabel(c_row1, text="Интервал (с):", font=ctk.CTkFont(size=12)).pack(side="right", padx=(0, 4))
        self.var_carousel_sec = ctk.StringVar(value="12")
        ctk.CTkOptionMenu(
            c_row1,
            variable=self.var_carousel_sec,
            values=["5", "10", "12", "20", "30", "60"],
            width=74,
        ).pack(side="right", padx=(6, 0))

        self.var_auto_music_switch = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            c_card,
            text="Авто-переключение на Плеер / Визуализатор, когда играет музыка",
            variable=self.var_auto_music_switch,
        ).pack(anchor="w", padx=12, pady=(2, 12))

    # ------------------------------------------------------------------
    # Tab 3: PC Telemetry, Custom GIF/Photo & Screen Mirror
    # ------------------------------------------------------------------

    def _build_pc_tab(self, parent: ctk.CTkFrame) -> None:
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        # Submode selector
        sub_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        sub_card.pack(fill="x", padx=6, pady=(6, 8))
        ctk.CTkLabel(
            sub_card, text="Режим вкладки «ПК & Монитор»:", font=ctk.CTkFont(size=13, weight="bold"), anchor="w"
        ).pack(fill="x", padx=12, pady=(10, 6))
        self.var_pc_submode = ctk.StringVar(value=PC_SUBMODES["telemetry"])
        ctk.CTkSegmentedButton(
            sub_card,
            values=list(PC_SUBMODES.values()),
            variable=self.var_pc_submode,
            command=self._on_pc_submode_changed,
        ).pack(fill="x", padx=12, pady=(0, 12))

        # --- PC Telemetry Card ---
        tel_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        tel_card.pack(fill="x", padx=6, pady=(0, 8))

        self.lbl_pc_cpu = ctk.CTkLabel(tel_card, text="CPU: —", font=ctk.CTkFont(size=14, weight="bold"), anchor="w")
        self.lbl_pc_cpu.pack(fill="x", padx=14, pady=(10, 3))
        self.lbl_pc_ram = ctk.CTkLabel(tel_card, text="RAM: —", font=ctk.CTkFont(size=13), anchor="w")
        self.lbl_pc_ram.pack(fill="x", padx=14, pady=3)
        self.lbl_pc_disk = ctk.CTkLabel(tel_card, text="SSD / Диск: —", font=ctk.CTkFont(size=13), anchor="w")
        self.lbl_pc_disk.pack(fill="x", padx=14, pady=3)
        self.lbl_pc_gpu = ctk.CTkLabel(tel_card, text="GPU: —", font=ctk.CTkFont(size=13), anchor="w")
        self.lbl_pc_gpu.pack(fill="x", padx=14, pady=3)
        self.lbl_pc_net = ctk.CTkLabel(tel_card, text="Сеть: —", font=ctk.CTkFont(size=13), anchor="w")
        self.lbl_pc_net.pack(fill="x", padx=14, pady=(3, 8))

        ctk.CTkButton(
            tel_card,
            text="⬆ Загрузить телеметрию ПК на экран (Stock Flash, USB)",
            height=36,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=lambda: self._push_telemetry_async(manual=True),
        ).pack(fill="x", padx=12, pady=(0, 12))

        # --- Custom GIF / Photo Card ---
        gif_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        gif_card.pack(fill="x", padx=6, pady=(0, 8))

        ctk.CTkLabel(
            gif_card, text="🎞 Медиа / Свои GIF и Фото (135×240)", font=ctk.CTkFont(size=14, weight="bold"), anchor="w"
        ).pack(fill="x", padx=12, pady=(10, 4))

        self.lbl_gif_status = ctk.CTkLabel(
            gif_card, text="Файл не выбран (поддерживаются GIF, PNG, JPG, WEBP, BMP)", font=ctk.CTkFont(size=12), text_color="#94a3b8", anchor="w"
        )
        self.lbl_gif_status.pack(fill="x", padx=12, pady=(0, 6))

        gif_btns = ctk.CTkFrame(gif_card, fg_color="transparent")
        gif_btns.pack(fill="x", padx=12, pady=(0, 12))
        ctk.CTkButton(
            gif_btns, text="📂 Выбрать GIF / Фото...", width=190, command=self._on_pick_custom_media
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            gif_btns,
            text="⬆ На экран (Stock Flash)",
            fg_color="#0f766e",
            hover_color="#115e59",
            command=lambda: self._push_custom_media_async(manual=True),
        ).pack(side="left")

        # --- Screen Mirror Card ---
        mir_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        mir_card.pack(fill="x", padx=6, pady=(0, 8))

        ctk.CTkLabel(
            mir_card, text="🖥 Мини-экран ПК (Live Screen Mirror)", font=ctk.CTkFont(size=14, weight="bold"), anchor="w"
        ).pack(fill="x", padx=12, pady=(10, 6))

        mir_row = ctk.CTkFrame(mir_card, fg_color="transparent")
        mir_row.pack(fill="x", padx=12, pady=(0, 8))

        self.var_mirror_enabled = ctk.BooleanVar(value=False)
        ctk.CTkSwitch(
            mir_row,
            text="Захват экрана ПК",
            variable=self.var_mirror_enabled,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._on_mirror_toggled,
        ).pack(side="left", padx=(0, 14))

        ctk.CTkLabel(mir_row, text="Область:", font=ctk.CTkFont(size=12)).pack(side="left", padx=(0, 6))
        self.var_mirror_mode = ctk.StringVar(value="Весь экран (fit)")
        ctk.CTkOptionMenu(
            mir_row,
            variable=self.var_mirror_mode,
            values=list(MIRROR_MODES.keys()),
            command=self._on_mirror_mode_changed,
            width=200,
        ).pack(side="left")

        rot_row = ctk.CTkFrame(mir_card, fg_color="#0f172a", corner_radius=8)
        rot_row.pack(fill="x", padx=12, pady=(0, 6))

        self.var_mirror_rotate = ctk.BooleanVar(value=True)
        ctk.CTkSwitch(
            rot_row,
            text="🔄 Развернуть на 90° (Весь экран ПК 16:9 целиком)",
            variable=self.var_mirror_rotate,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_mirror_rotate_toggled,
        ).pack(side="left", padx=10, pady=8)

        self.btn_mirror_flip_dir = ctk.CTkButton(
            rot_row,
            text="↻ По часовой",
            width=136,
            height=28,
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color="#1e293b",
            hover_color="#334155",
            command=self._on_mirror_flip_dir,
        )
        self.btn_mirror_flip_dir.pack(side="right", padx=10, pady=6)

        ctk.CTkLabel(
            mir_card,
            text="При развороте 90° широкий монитор 16:9 полностью помещается на экран клавиатуры без обрезки.",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=12, pady=(0, 10))

    # ------------------------------------------------------------------
    # Tab 4: Games (6 arcade + 4 roller casino = 10 games + Keyboard Roller Menu!)
    # ------------------------------------------------------------------

    def _build_games_tab(self, parent: ctk.CTkFrame) -> None:
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        sel = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        sel.pack(fill="x", padx=6, pady=(6, 6))

        ctk.CTkLabel(sel, text="Игра (135×240):", font=ctk.CTkFont(size=13, weight="bold")).pack(side="left", padx=12, pady=10)
        game_menu_values = [GAME_LABELS.get(k, k) for k in self._game_keys]
        self.var_game = ctk.StringVar(value=GAME_LABELS.get(self._active_game_key, self._active_game_key))
        ctk.CTkOptionMenu(
            sel,
            variable=self.var_game,
            values=game_menu_values,
            command=self._on_game_selected,
            width=210,
        ).pack(side="left", padx=8, pady=10)

        self.lbl_game_score = ctk.CTkLabel(
            sel, text="Счёт: 0 | Рекорд: 0", font=ctk.CTkFont(size=13, weight="bold"), text_color="#38bdf8"
        )
        self.lbl_game_score.pack(side="right", padx=14)

        arcade_keys = [k for k in ARCADE_GAME_ORDER if k in self._games]
        casino_keys = [k for k in CASINO_GAME_ORDER if k in self._games]
        for k in self._game_keys:
            if k not in arcade_keys and k not in casino_keys:
                if k.startswith("casino_"):
                    casino_keys.append(k)
                else:
                    arcade_keys.append(k)

        # Group 1: Arcade games (6 games)
        arcade_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        arcade_card.pack(fill="x", padx=6, pady=(0, 6))
        ctk.CTkLabel(
            arcade_card,
            text="🎮 Аркады (6 игр)",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color="#e2e8f0",
            anchor="w",
        ).pack(fill="x", padx=10, pady=(7, 2))

        arcade_grid = ctk.CTkFrame(arcade_card, fg_color="transparent")
        arcade_grid.pack(fill="x", padx=7, pady=(0, 7))
        cols = 3
        for c in range(cols):
            arcade_grid.grid_columnconfigure(c, weight=1)
        for idx, gk in enumerate(arcade_keys):
            row, col = divmod(idx, cols)
            lbl = GAME_LABELS.get(gk, gk)
            ctk.CTkButton(
                arcade_grid,
                text=lbl,
                height=30,
                font=ctk.CTkFont(size=12, weight="bold" if gk == "roller_pong" else "normal"),
                fg_color="#0f3d56" if gk == "roller_pong" else "#1e293b",
                hover_color="#0e5273" if gk == "roller_pong" else "#334155",
                command=lambda k=gk, l=lbl: self._select_game_direct(k, l),
            ).grid(row=row, column=col, padx=3, pady=3, sticky="ew")

        # Group 2: Casino mini-games (4 roller-controlled casino games)
        if casino_keys:
            casino_card = ctk.CTkFrame(
                scroll,
                fg_color="#111827",
                corner_radius=10,
                border_width=1,
                border_color="#422006",
            )
            casino_card.pack(fill="x", padx=6, pady=(0, 6))
            ctk.CTkLabel(
                casino_card,
                text="🎰 Казино (4 игры, на роллере)",
                font=ctk.CTkFont(size=13, weight="bold"),
                text_color="#facc15",
                anchor="w",
            ).pack(fill="x", padx=10, pady=(7, 2))

            casino_grid = ctk.CTkFrame(casino_card, fg_color="transparent")
            casino_grid.pack(fill="x", padx=7, pady=(0, 7))
            c_cols = min(4, max(1, len(casino_keys)))
            for c in range(c_cols):
                casino_grid.grid_columnconfigure(c, weight=1)
            for idx, gk in enumerate(casino_keys):
                row, col = divmod(idx, c_cols)
                lbl = GAME_LABELS.get(gk, gk)
                ctk.CTkButton(
                    casino_grid,
                    text=lbl,
                    height=30,
                    font=ctk.CTkFont(size=12, weight="bold"),
                    fg_color="#3b2f0b",
                    hover_color="#5c4810",
                    border_width=1,
                    border_color="#854d0e",
                    text_color="#fef08a",
                    command=lambda k=gk, l=lbl: self._select_game_direct(k, l),
                ).grid(row=row, column=col, padx=3, pady=3, sticky="ew")

        # Russian roller menu & hardware roller controls hint card
        knob_hint = ctk.CTkFrame(scroll, fg_color="#0f172a", corner_radius=8, border_width=1, border_color="#1e3a5f")
        knob_hint.pack(fill="x", padx=6, pady=(2, 6))
        ctk.CTkLabel(
            knob_hint,
            text="🎛 Fn + Нажатие роллера на клавиатуре → открыть русское меню (Игры и Казино) прямо с клавиатуры!\n"
                 "В Роллер-Понге, Арканоиде, Змейке, Космосе и во всех 4 играх Казино можно играть одним роллером.",
            font=ctk.CTkFont(size=12),
            text_color="#7dd3fc",
            wraplength=540,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=10, pady=7)

        self.btn_capture = ctk.CTkButton(
            scroll,
            text="▶ Играть (глобальный перехват стрелок, Esc — выход)",
            height=40,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#0284c7",
            hover_color="#0369a1",
            command=self._toggle_game_capture,
        )
        self.btn_capture.pack(fill="x", padx=6, pady=4)

        self.lbl_game_stream_info = ctk.CTkLabel(
            scroll,
            text="Режим Stock / 2.4G: игра работает в превью слева (Flash-Guard защищает NOR-флеш от износа).",
            text_color="#fbbf24",
            wraplength=540,
            justify="left",
            anchor="w",
        )
        self.lbl_game_stream_info.pack(fill="x", padx=8, pady=(2, 6))

        # On-screen clickable D-pad & action buttons
        pad = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        pad.pack(fill="x", padx=6, pady=4)
        pad.grid_columnconfigure((0, 1, 2, 3, 4), weight=1)

        ctk.CTkButton(pad, text="◀", width=64, height=38, command=lambda: self._send_game_key("left")).grid(row=1, column=0, padx=6, pady=5)
        ctk.CTkButton(pad, text="▲", width=64, height=38, command=lambda: self._send_game_key("up")).grid(row=0, column=1, padx=6, pady=5)
        ctk.CTkButton(pad, text="▼", width=64, height=38, command=lambda: self._send_game_key("down")).grid(row=1, column=1, padx=6, pady=5)
        ctk.CTkButton(pad, text="▶", width=64, height=38, command=lambda: self._send_game_key("right")).grid(row=1, column=2, padx=6, pady=5)
        ctk.CTkButton(pad, text="SPACE (Поворот/Огонь/Спин)", height=38, command=lambda: self._send_game_key("space")).grid(row=0, column=3, columnspan=2, padx=6, pady=5, sticky="ew")
        ctk.CTkButton(pad, text="Z (Действие)", height=38, command=lambda: self._send_game_key("z")).grid(row=1, column=3, padx=6, pady=5, sticky="ew")
        ctk.CTkButton(pad, text="R (Рестарт)", height=38, fg_color="#475569", command=lambda: self._send_game_key("r")).grid(row=1, column=4, padx=6, pady=5, sticky="ew")

        ctk.CTkLabel(
            scroll,
            text="Управление: Роллер (крутить / нажать), Стрелки, Space, Z, R. Клавиша Esc мгновенно отключает перехват!\n"
                 "Доступны все 10 игр: 6 аркад + 4 казино на виртуальные фишки (Слоты 777, Рулетка, Кости 2D6, Блэкджек 21).",
            text_color="#94a3b8",
            wraplength=540,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=8, pady=4)

    # ------------------------------------------------------------------
    # Tab 5: Firmware, Direct-GRAM Probe, Flash Guard & Utilities
    # ------------------------------------------------------------------

    def _build_fw_tab(self, parent: ctk.CTkFrame) -> None:
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        # --- 1. Direct-GRAM Control & Utilities Card ---
        dg_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        dg_card.pack(fill="x", padx=6, pady=(6, 8))

        ctk.CTkLabel(
            dg_card,
            text="1. Direct-GRAM & Утилиты экрана",
            font=ctk.CTkFont(size=14, weight="bold"),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 4))

        self.lbl_dg_probe = ctk.CTkLabel(
            dg_card,
            text="Нажмите «Проверить Direct-GRAM» для диагностики прошивки клавиатуры по USB.",
            font=ctk.CTkFont(size=12),
            text_color="#cbd5e1",
            wraplength=540,
            justify="left",
            anchor="w",
        )
        self.lbl_dg_probe.pack(fill="x", padx=12, pady=(0, 6))

        dg_btns = ctk.CTkFrame(dg_card, fg_color="transparent")
        dg_btns.pack(fill="x", padx=12, pady=(0, 8))
        ctk.CTkButton(dg_btns, text="🔍 Проверить Direct-GRAM", command=self._on_probe_directgram).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            dg_btns,
            text="↩ Стоковый экран (04 92)",
            fg_color="#475569",
            hover_color="#64748b",
            command=self._on_release_screen,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(dg_btns, text="🕒 Время", width=110, command=self._on_sync_time).pack(side="left")

        self.var_swap_bytes = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            dg_card,
            text="RGB565 Big-Endian (включите только если цвета на стоковом экране инвертированы)",
            variable=self.var_swap_bytes,
        ).pack(anchor="w", padx=12, pady=(2, 8))

        # Windows Autostart toggle (starts minimized with live Direct-GRAM + Russian roller menu)
        autostart_row = ctk.CTkFrame(dg_card, fg_color="#0f172a", corner_radius=8)
        autostart_row.pack(fill="x", padx=12, pady=(2, 6))

        autostart_on = self._safe_is_autostart_enabled()
        self.var_autostart = ctk.BooleanVar(value=autostart_on)
        self.sw_autostart = ctk.CTkSwitch(
            autostart_row,
            text="Запускать вместе с Windows (Автозагрузка)",
            variable=self.var_autostart,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_autostart_toggled,
        )
        self.sw_autostart.pack(side="left", padx=10, pady=8)

        self.lbl_autostart_status = ctk.CTkLabel(
            autostart_row,
            text="Включено (в трей)" if autostart_on else "Выключено",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color="#22c55e" if autostart_on else "#94a3b8",
            anchor="e",
        )
        self.lbl_autostart_status.pack(side="right", padx=10, pady=8)

        # Close-to-tray switch right next to Windows Autostart
        tray_row = ctk.CTkFrame(dg_card, fg_color="#0f172a", corner_radius=8)
        tray_row.pack(fill="x", padx=12, pady=(0, 10))

        self.var_close_to_tray = ctk.BooleanVar(value=True)
        self.sw_close_to_tray = ctk.CTkSwitch(
            tray_row,
            text="Сворачивать в системный трей при закрытии окна",
            variable=self.var_close_to_tray,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self.sw_close_to_tray.pack(side="left", padx=10, pady=8)

        ctk.CTkLabel(
            tray_row,
            text="Справа внизу Windows (ПКМ → Выход)",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
            anchor="e",
        ).pack(side="right", padx=10, pady=8)

        # --- 2. Flash Wear Guard Card ---
        guard_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        guard_card.pack(fill="x", padx=6, pady=(0, 8))
        ctk.CTkLabel(
            guard_card, text="2. Защита NOR-флеш (Flash Wear Guard)", font=ctk.CTkFont(size=14, weight="bold"), anchor="w"
        ).pack(fill="x", padx=12, pady=(10, 4))
        self.lbl_guard_detail = ctk.CTkLabel(
            guard_card,
            text="Статистика загружается...",
            font=ctk.CTkFont(size=12),
            text_color="#94a3b8",
            wraplength=540,
            justify="left",
            anchor="w",
        )
        self.lbl_guard_detail.pack(fill="x", padx=12, pady=(0, 10))

        # --- 3. Patched Direct-GRAM Flasher & Stock Rollback Card ---
        fw_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        fw_card.pack(fill="x", padx=6, pady=(0, 8))

        ctk.CTkLabel(
            fw_card,
            text="3. Прошивка Direct-GRAM (25–30 FPS) и откат на Сток",
            font=ctk.CTkFont(size=14, weight="bold"),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 4))

        self.lbl_fw_files = ctk.CTkLabel(
            fw_card,
            text=self._get_firmware_files_summary(),
            font=ctk.CTkFont(size=12),
            text_color="#cbd5e1",
            wraplength=540,
            justify="left",
            anchor="w",
        )
        self.lbl_fw_files.pack(fill="x", padx=12, pady=(0, 6))

        fw_row = ctk.CTkFrame(fw_card, fg_color="transparent")
        fw_row.pack(fill="x", padx=12, pady=(0, 6))
        ctk.CTkButton(
            fw_row,
            text="⚡ Папка патч-прошивки",
            fg_color="#059669",
            hover_color="#047857",
            command=self._open_patched_fw_folder,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            fw_row,
            text="🛡 Папка стокового отката",
            fg_color="#334155",
            hover_color="#475569",
            command=self._open_stock_fw_folder,
        ).pack(side="left")

        ctk.CTkButton(
            fw_card,
            text="📂 Выбрать официальный S75 Pro Firmware (.exe / .zip) → Собрать патч",
            height=36,
            command=self._on_pick_firmware_exe,
        ).pack(fill="x", padx=12, pady=(4, 6))

        self.txt_fw_log = ctk.CTkTextbox(fw_card, height=130, font=ctk.CTkFont(family="Consolas", size=11))
        self.txt_fw_log.pack(fill="x", padx=12, pady=(2, 10))
        self.txt_fw_log.insert(
            "end",
            "Прошивка Direct-GRAM v2.2 (собирается локально из официального флешера):\n"
            "• Нажмите кнопку выше и выберите официальный S75 Pro Firmware.exe (v1.03) — соберётся *_patched_directgram.exe.\n"
            "• При сборке автоматически сохраняется оригинальный бэкап + SHA-256 (откат на сток за 20с) и блокируется F108 Pro.\n"
            "• Внимание: в публичном релизе проприетарные бинарники AULA не поставляются — только открытый патчер.\n",
        )

        # --- 4. 2.4G Dongle Fix Card ---
        fix_card = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        fix_card.pack(fill="x", padx=6, pady=(0, 8))

        ctk.CTkLabel(
            fix_card,
            text="4. Фикс 2.4G ресивера (VID_05AC & PID_024F)",
            font=ctk.CTkFont(size=14, weight="bold"),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 4))

        self.lbl_cfg_status = ctk.CTkLabel(
            fix_card,
            text=self._get_config_fix_summary(),
            text_color="#cbd5e1",
            wraplength=540,
            justify="left",
            anchor="w",
        )
        self.lbl_cfg_status.pack(fill="x", padx=12, pady=4)

        b_row = ctk.CTkFrame(fix_card, fg_color="transparent")
        b_row.pack(fill="x", padx=12, pady=(4, 10))
        ctk.CTkButton(
            b_row,
            text="▶ Фикшенный Driver (без UAC)",
            command=self._launch_portable_driver,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            b_row,
            text="🛡 Фикс в Program Files (UAC)",
            fg_color="#334155",
            hover_color="#475569",
            command=self._apply_program_files_uac,
        ).pack(side="left")

    # ------------------------------------------------------------------
    # Tab 6: Beginner-Friendly Onboarding Guide («📖 Как начать»)
    # ------------------------------------------------------------------

    def _build_guide_tab(self, parent: ctk.CTkFrame) -> None:
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        # Card 1: What AULA S75 Pro Hub can do in plain words
        c1 = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        c1.pack(fill="x", padx=6, pady=(6, 8))
        ctk.CTkLabel(
            c1,
            text="✨ Что умеет AULA S75 Pro Hub простыми словами",
            font=ctk.CTkFont(size=14, weight="bold"),
            text_color="#f8fafc",
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 4))
        ctk.CTkLabel(
            c1,
            text=(
                "Эта программа превращает встроенный мини-экран (135×240) клавиатуры AULA S75 Pro в живой инфо-дисплей:\n"
                "плеер с обложками, аудио-спектр, погода, курсы валют и крипто, монитор ПК, мини-экран монитора, 6 аркад и 4 игры казино.\n\n"
                "• Direct-GRAM v2.2 (30–60 FPS, рекомендуем): картинка идёт напрямую в оперативную память экрана по USB — "
                "максимальная плавность, русское меню на роллере и 0% износа встроенной памяти клавиатуры.\n"
                "• Обычный Stock-режим (без прошивки): работает сразу по USB; защита Flash Wear Guard оберегает NOR-память."
            ),
            font=ctk.CTkFont(size=12),
            text_color="#cbd5e1",
            wraplength=540,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=12, pady=(0, 10))

        # Card 2: Quick Start in 3 simple steps
        c2 = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10, border_width=1, border_color="#1e3a5f")
        c2.pack(fill="x", padx=6, pady=(0, 8))
        ctk.CTkLabel(
            c2,
            text="🚀 Быстрый старт за 3 шага",
            font=ctk.CTkFont(size=14, weight="bold"),
            text_color="#38bdf8",
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 4))
        ctk.CTkLabel(
            c2,
            text=(
                "1) Подключите клавиатуру USB-кабелем к ПК (переведите переключатель клавиатуры в проводной режим USB).\n"
                "2) Для максимальной плавности (Direct-GRAM v2.2) откройте «⚡ Прошивка & Утилиты», выберите официальный флешер "
                "S75 Pro Firmware.exe (v1.03) — программа локально соберёт патч-флешер и сохранит заводской бэкап для отката за 20 секунд.\n"
                "3) Нажмите «Fn + Кнопка роллера» прямо на клавиатуре — откроется русское меню для переключения режимов, 6 аркад и 4 игр казино!"
            ),
            font=ctk.CTkFont(size=12),
            text_color="#e2e8f0",
            wraplength=540,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=12, pady=(0, 10))

        # Card 3: Controls & handy tips
        c3 = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        c3.pack(fill="x", padx=6, pady=(0, 8))
        ctk.CTkLabel(
            c3,
            text="🎛 Управление и полезные фишки",
            font=ctk.CTkFont(size=14, weight="bold"),
            text_color="#f8fafc",
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 4))
        ctk.CTkLabel(
            c3,
            text=(
                "• Роллер-меню (Fn + Нажатие роллера): крутите роллер для выбора пункта и нажимайте для запуска. "
                "Повторное Fn + Нажатие возвращает роллер в обычный режим громкости.\n"
                "• Экран ПК с разворотом 90°: во вкладке «💻 ПК & Монитор» широкий экран 16:9 полностью помещается на дисплей без обрезки.\n"
                "• Системный трей Windows: при закрытии окна (✕) программа тихо сворачивается в трей справа внизу Windows и продолжает стримить экран. "
                "Полный выход — ПКМ по иконке в трее → «Выход» или кнопка «✕ Выход» внизу окна.\n"
                "• Выход из игры: клавиша Esc мгновенно отключает перехват стрелок.\n"
                "• Если после перепрошивки перепутались Alt / Win (включился Mac-режим): нажмите «Fn + W» — раскладка Windows и Alt+Shift сразу вернутся!"
            ),
            font=ctk.CTkFont(size=12),
            text_color="#cbd5e1",
            wraplength=540,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=12, pady=(0, 10))

        # Card 4: Quick action buttons + Author & Support card
        c4 = ctk.CTkFrame(scroll, fg_color="#111827", corner_radius=10)
        c4.pack(fill="x", padx=6, pady=(0, 8))
        ctk.CTkLabel(
            c4,
            text="⚡ Быстрые переходы",
            font=ctk.CTkFont(size=14, weight="bold"),
            text_color="#f8fafc",
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 6))

        q_grid = ctk.CTkFrame(c4, fg_color="transparent")
        q_grid.pack(fill="x", padx=10, pady=(0, 10))
        q_grid.grid_columnconfigure((0, 1), weight=1)

        ctk.CTkButton(
            q_grid,
            text="🔍 Проверить клавиатуру",
            height=34,
            fg_color="#0284c7",
            hover_color="#0369a1",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._jump_to_fw_tab,
        ).grid(row=0, column=0, padx=4, pady=4, sticky="ew")

        ctk.CTkButton(
            q_grid,
            text="⚡ Перейти к прошивке",
            height=34,
            fg_color="#059669",
            hover_color="#047857",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._switch_tab(TAB_FW),
        ).grid(row=0, column=1, padx=4, pady=4, sticky="ew")

        ctk.CTkButton(
            q_grid,
            text="🎮 Игры и Казино",
            height=34,
            fg_color="#7c3aed",
            hover_color="#6d28d9",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._switch_tab(TAB_GAMES),
        ).grid(row=1, column=0, padx=4, pady=4, sticky="ew")

        ctk.CTkButton(
            q_grid,
            text="💻 Экран ПК (90°)",
            height=34,
            fg_color="#334155",
            hover_color="#475569",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._jump_to_mirror_90,
        ).grid(row=1, column=1, padx=4, pady=4, sticky="ew")

        # Author & Support card (subtle neutral gray style matching bottom-left footer)
        author_card = ctk.CTkFrame(
            scroll,
            fg_color="#222428",
            corner_radius=10,
            border_width=1,
            border_color="#2d3036",
        )
        author_card.pack(fill="x", padx=6, pady=(0, 8))

        a_hdr = ctk.CTkFrame(author_card, fg_color="transparent")
        a_hdr.pack(fill="x", padx=12, pady=(10, 6))
        ctk.CTkLabel(
            a_hdr,
            text=f"{APP_NAME} v{APP_VERSION} · Автор:",
            font=ctk.CTkFont(size=12),
            text_color="#6b707a",
        ).pack(side="left")

        ctk.CTkButton(
            a_hdr,
            text=AUTHOR_NAME,
            image=self._github_icon_ctk_img,
            compound="left",
            width=82,
            height=26,
            font=ctk.CTkFont(size=12),
            text_color="#6b707a",
            fg_color="#26282d",
            hover_color="#30333a",
            border_width=0,
            cursor="hand2",
            command=self._open_github_repo,
        ).pack(side="left", padx=(6, 0))

        ctk.CTkButton(
            author_card,
            text=f"Support — {SUPPORT_HINT}",
            height=32,
            font=ctk.CTkFont(size=12),
            text_color="#6b707a",
            fg_color="#26282d",
            hover_color="#30333a",
            border_width=0,
            cursor="hand2",
            command=self._open_support_url,
        ).pack(fill="x", padx=12, pady=(2, 12))

    # ------------------------------------------------------------------
    # Branding, Window Icon, System Tray & Single-Instance Wakeup
    # ------------------------------------------------------------------

    def _apply_window_icon(self) -> None:
        if getattr(self, "_closing", False):
            return
        try:
            ico_path = resource_path("assets", "logo.ico")
            if ico_path.is_file():
                self.iconbitmap(str(ico_path))
                if sys.platform == "win32":
                    try:
                        self.wm_iconbitmap(default=str(ico_path))
                    except Exception:
                        pass
        except Exception:
            pass

    def _open_url_async(self, url: str, ok_msg: str, err_prefix: str) -> None:
        self._set_log(ok_msg)

        def _worker() -> None:
            try:
                webbrowser.open(url)
            except Exception as exc:
                self._post_ui(lambda e=exc: self._set_log(f"{err_prefix}: {e}"))

        threading.Thread(target=_worker, name="OpenBrowserThread", daemon=True).start()

    def _open_github_repo(self) -> None:
        self._open_url_async(
            GITHUB_REPO_URL,
            f"Открыта страница проекта {AUTHOR_NAME}: {GITHUB_REPO_URL}",
            "Не удалось открыть ссылку",
        )

    def _show_ton_support_dialog(self, ton_addr: str) -> None:
        existing = getattr(self, "_support_dialog", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    existing.focus_force()
                    return
            except Exception:
                pass

        dlg = ctk.CTkToplevel(self)
        self._support_dialog = dlg
        dlg.title("Support — AULA S75 Pro Hub")
        dlg.geometry("460x215")
        dlg.resizable(False, False)
        try:
            dlg.transient(self)
        except Exception:
            pass

        ctk.CTkLabel(
            dlg,
            text=SUPPORT_HINT,
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color="#cbd5e1",
            wraplength=420,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=16, pady=(14, 6))

        ctk.CTkLabel(
            dlg,
            text="TON / USDT (сеть TON):",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
            anchor="w",
        ).pack(fill="x", padx=16, pady=(2, 3))

        addr_box = ctk.CTkEntry(dlg, font=ctk.CTkFont(family="Consolas", size=12))
        addr_box.insert(0, ton_addr)
        addr_box.configure(state="readonly")
        addr_box.pack(fill="x", padx=16, pady=(0, 10))

        lbl_copied = ctk.CTkLabel(dlg, text="", font=ctk.CTkFont(size=11), text_color="#22c55e")
        lbl_copied.pack(fill="x", padx=16, pady=(0, 4))

        def _copy_ton() -> None:
            try:
                self.clipboard_clear()
                self.clipboard_append(ton_addr)
                self.update_idletasks()
                lbl_copied.configure(text="✓ Адрес TON скопирован в буфер обмена")
                self._set_log("Адрес TON скопирован в буфер обмена.")
            except Exception as exc:
                lbl_copied.configure(text=f"Ошибка копирования: {exc}", text_color="#f87171")

        btns = ctk.CTkFrame(dlg, fg_color="transparent")
        btns.pack(fill="x", padx=16, pady=(2, 12))
        ctk.CTkButton(btns, text="📋 Скопировать TON", height=32, command=_copy_ton).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            btns,
            text="Tonkeeper (ton://)",
            height=32,
            fg_color="#334155",
            hover_color="#475569",
            command=lambda: self._open_url_async(
                f"ton://transfer/{ton_addr}",
                "Открыт перевод TON (ton://transfer/...)...",
                "Не удалось открыть Tonkeeper",
            ),
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            btns,
            text="GitHub",
            width=76,
            height=32,
            fg_color="#26282d",
            hover_color="#30333a",
            command=lambda: self._open_url_async(
                SUPPORT_URL,
                f"Открыта страница поддержки ({SUPPORT_URL})",
                "Не удалось открыть страницу поддержки",
            ),
        ).pack(side="right")

    def _open_support_url(self) -> None:
        ton_addr = SUPPORT_TON_ADDRESS.strip()
        if ton_addr:
            self._show_ton_support_dialog(ton_addr)
            return
        self._open_url_async(
            SUPPORT_URL,
            f"{SUPPORT_HINT} ({SUPPORT_URL})",
            "Не удалось открыть страницу поддержки",
        )

    def _switch_tab(self, tab_name: str) -> None:
        self.tabs.set(tab_name)
        self._on_tab_changed()

    def _jump_to_mirror_90(self) -> None:
        self.var_carousel_enabled.set(False)
        self.var_pc_submode.set(PC_SUBMODES["mirror"])
        self.var_mirror_rotate.set(True)
        self.var_mirror_mode.set("Весь экран (fit)")
        self.var_mirror_enabled.set(True)
        if hasattr(self, "btn_mirror_flip_dir"):
            self.btn_mirror_flip_dir.configure(
                state="normal",
                text="↻ По часовой" if self._mirror_rotate_dir == 90 else "↺ Против часовой",
            )
        self._switch_tab(TAB_PC)
        self._set_log("Открыт «Мини-экран ПК» с разворотом 90° (16:9 целиком).")

    def _get_tray_stream_enabled(self) -> bool:
        try:
            with self._stream_lock:
                return bool(getattr(self, "_live_stream_ui_enabled", False))
        except Exception:
            return False

    def _update_tray_menu(self) -> None:
        tray = getattr(self, "tray", None)
        if tray is not None:
            try:
                tray.update_menu()
            except Exception:
                pass

    def _show_window_from_tray(self) -> None:
        if self._closing:
            return
        self._is_hidden_in_tray = False
        try:
            self.deiconify()
            self.state("normal")
            self.lift()
            self.attributes("-topmost", True)
            self.after(80, lambda: (None if self._closing else self.attributes("-topmost", False)))
            self.focus_force()
            self._apply_window_icon()
        except Exception:
            pass

    def _tray_toggle_live_stream(self) -> None:
        if self._closing:
            return
        new_val = not bool(self.var_live_stream.get())
        self.var_live_stream.set(new_val)
        self._on_live_stream_toggled()

    def _start_single_instance_wakeup_listener(self) -> None:
        if sys.platform != "win32":
            return
        try:
            import ctypes.wintypes as wt

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
            k32.CreateEventW.restype = wt.HANDLE
            h_ev = k32.CreateEventW(None, False, False, _SINGLE_INSTANCE_SHOW_EVENT)
            if not h_ev:
                return
            self._wakeup_event_handle = int(h_ev)
            self._wakeup_thread = threading.Thread(
                target=self._single_instance_wakeup_loop,
                args=(int(h_ev),),
                name="SingleInstanceWakeupThread",
                daemon=True,
            )
            self._wakeup_thread.start()
        except Exception:
            self._wakeup_event_handle = None

    def _single_instance_wakeup_loop(self, handle_int: int) -> None:
        try:
            import ctypes.wintypes as wt

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
            k32.WaitForSingleObject.restype = wt.DWORD
            h = wt.HANDLE(handle_int)
            while not self._stop_event.is_set():
                res = k32.WaitForSingleObject(h, 500)
                if res == 0:  # WAIT_OBJECT_0
                    if not self._closing:
                        self._post_ui(self._show_window_from_tray)
                elif res == 0xFFFFFFFF:  # WAIT_FAILED
                    break
        except Exception:
            pass

    def _close_single_instance_wakeup_event(self) -> None:
        handle_int = getattr(self, "_wakeup_event_handle", None)
        if not handle_int or sys.platform != "win32":
            return
        self._wakeup_event_handle = None
        try:
            import ctypes.wintypes as wt

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.SetEvent.argtypes = [wt.HANDLE]
            k32.SetEvent.restype = wt.BOOL
            k32.CloseHandle.argtypes = [wt.HANDLE]
            k32.CloseHandle.restype = wt.BOOL
            h = wt.HANDLE(handle_int)
            try:
                k32.SetEvent(h)
            except Exception:
                pass
            thr = getattr(self, "_wakeup_thread", None)
            if thr is not None and thr.is_alive():
                thr.join(timeout=0.8)
            k32.CloseHandle(h)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Firmware / Driver Helpers
    # ------------------------------------------------------------------

    def _find_patched_flasher(self) -> Path | None:
        direct = _find_existing_path(
            VENDOR_FW_DIR / "s75_directgram_v2_build" / "S75_Pro_Firmware_patched_directgram.exe",
            PATCHED_OUT_DIR / "S75_Pro_Firmware_patched_directgram.exe",
            VENDOR_FW_DIR / "S75_Pro_Firmware_patched_directgram.exe",
            PROJECT_ROOT / "S75_Pro_Firmware_patched_directgram.exe",
        )
        if direct is not None:
            return direct
        return (
            _find_newest_glob(PATCHED_OUT_DIR, "*_patched_directgram.exe")
            or _find_newest_glob(VENDOR_FW_DIR / "s75_directgram_v2_build", "*_patched_directgram.exe")
            or _find_newest_glob(VENDOR_FW_DIR, "*_patched_directgram.exe")
        )

    def _find_stock_flasher(self) -> Path | None:
        direct = _find_existing_path(
            VENDOR_FW_DIR / "S75_Pro_Firmware.exe",
            PATCHED_OUT_DIR / "S75Pro_Stock_Unbrick_Backup.exe",
            PROJECT_ROOT / "S75_Pro_Firmware.exe",
        )
        if direct is not None:
            return direct
        return _find_newest_glob(PATCHED_OUT_DIR / "backups", "*.stock.*.exe")

    def _get_firmware_files_summary(self) -> str:
        patched_exe = self._find_patched_flasher()
        stock_exe = self._find_stock_flasher()
        p_txt = f"Найден ({patched_exe.name})" if patched_exe else "Не собран (соберите кнопкой ниже)"
        s_txt = f"Найден ({stock_exe.name})" if stock_exe else "Не найден (сохранится при сборке патча)"
        return (
            f"• Патч Direct-GRAM (*_patched_directgram.exe): {p_txt}\n"
            f"• Стоковый откат (бэкап оригинала): {s_txt}"
        )

    def _open_patched_fw_folder(self) -> None:
        target = self._find_patched_flasher()
        folder = target.parent if target is not None else PATCHED_OUT_DIR
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                if target is not None:
                    subprocess.Popen(["explorer", "/select,", str(target)])
                else:
                    os.startfile(str(folder))
            self._set_log(f"Открыта папка патч-прошивки: {folder}")
        except Exception as exc:
            self._set_log(f"Не удалось открыть папку: {exc}")

    def _open_stock_fw_folder(self) -> None:
        target = self._find_stock_flasher()
        default_dir = (PATCHED_OUT_DIR / "backups") if is_frozen() else VENDOR_FW_DIR
        folder = target.parent if target is not None else default_dir
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                if target is not None:
                    subprocess.Popen(["explorer", "/select,", str(target)])
                else:
                    os.startfile(str(folder))
            self._set_log(f"Открыта папка стоковой прошивки: {folder}")
        except Exception as exc:
            self._set_log(f"Не удалось открыть папку: {exc}")

    def _get_config_fix_summary(self) -> str:
        portable_ok = PORTABLE_DRIVER_EXE.exists()
        pf_patched = False
        try:
            if PROGRAM_FILES_CFG.exists():
                pf_patched = "05AC" in PROGRAM_FILES_CFG.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            pass
        return (
            f"• Портативный драйвер с фиксом 05AC:024F: {'Готов' if portable_ok else 'Не найден'}\n"
            f"• Системный Program Files\\S75Pro\\config.xml: {'Патчен' if pf_patched else 'Стоковый (требует UAC для правки)'}"
        )

    def _jump_to_fw_tab(self) -> None:
        self._switch_tab(TAB_FW)
        self._on_probe_directgram()

    # ------------------------------------------------------------------
    # Input & Widget Event Handlers
    # ------------------------------------------------------------------

    def _bind_local_keys(self) -> None:
        mapping = {
            "<Left>": "left",
            "<Right>": "right",
            "<Up>": "up",
            "<Down>": "down",
            "<space>": "space",
            "z": "z",
            "Z": "z",
            "r": "r",
            "R": "r",
        }
        for seq, name in mapping.items():
            self.bind(seq, lambda _e, k=name: self._on_local_key(k))
        self.bind("<Escape>", lambda _e: self._on_escape_local())

    def _on_local_key(self, key_name: str) -> None:
        if self.tabs.get() == TAB_GAMES and not self.key_hook.enabled:
            self._send_game_key(key_name)

    def _on_escape_local(self) -> None:
        if self.key_hook.enabled or self._gui_knob_game_mode:
            self.key_hook.set_enabled(False)
            self._on_global_escape()

    def _send_game_key(self, key_name: str) -> None:
        if getattr(self, "knob_menu", None) is not None and self.knob_menu.active:
            return
        game = self._games.get(self._active_game_key)
        if game is not None:
            game.handle_key(key_name)

    def _post_ui(self, fn: Callable[[], None]) -> None:
        """Non-blocking UI callback enqueue safe from any worker thread."""
        if not self._closing:
            self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        while not self._closing:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                pass

    def _on_global_game_key(self, key_name: str) -> None:
        self._post_ui(lambda k=key_name: self._send_game_key(k))

    def _on_global_escape(self) -> None:
        self._post_ui(self._handle_escape_ui)

    # ------------------------------------------------------------------
    # Properties, Autostart & Russian Roller Menu Integration
    # ------------------------------------------------------------------

    @property
    def carousel_enabled(self) -> bool:
        try:
            return bool(self.var_carousel_enabled.get())
        except Exception:
            return False

    @property
    def current_game(self) -> BaseGame | None:
        return self._games.get(self._active_game_key)

    @property
    def active_mode(self) -> str:
        tab = self.tabs.get()
        if tab == TAB_GAMES:
            return "game"
        if tab == TAB_PC:
            sub = self.var_pc_submode.get()
            if sub == PC_SUBMODES["media"]:
                return "gif"
            if sub == PC_SUBMODES["mirror"]:
                return "mirror"
            return "telemetry"
        if tab == TAB_WIDGETS:
            wkey = self._resolve_active_widget_key()
            if wkey == "clock_rates":
                return "rates"
            return wkey
        return "visualizer" if self.var_visualizer_mode.get() else "player"

    def _safe_is_autostart_enabled(self) -> bool:
        try:
            return bool(is_autostart_enabled())
        except Exception:
            return False

    def _on_autostart_toggled(self) -> None:
        want = bool(self.var_autostart.get())
        try:
            ok, msg = set_autostart(want)
        except Exception as exc:
            ok, msg = False, str(exc)
        if ok:
            self.lbl_autostart_status.configure(
                text="Включено (в трей)" if want else "Выключено",
                text_color="#22c55e" if want else "#94a3b8",
            )
            self._set_log(f"Автозагрузка Windows: {msg}")
        else:
            self.var_autostart.set(not want)
            self.lbl_autostart_status.configure(
                text="Ошибка настройки",
                text_color="#f87171",
            )
            self._set_log(f"Ошибка автозагрузки: {msg}")

    def _auto_enable_live_stream(self) -> None:
        if self._closing or self._live_stream_user_disabled:
            return
        if not self.var_live_stream.get():
            self.var_live_stream.set(True)
        with self._stream_lock:
            self._live_stream_ui_enabled = True
            self._stream_force_full = True
        self._stream_wakeup.set()
        self._update_tray_menu()
        self._set_log("Direct-GRAM v2 обнаружен — Live-стрим и Роллер-Меню запущены автоматически.")

    def _snapshot_screen_state(self) -> dict[str, Any]:
        rot_var = getattr(self, "var_mirror_rotate", None)
        rot_dir_raw = int(getattr(self, "_mirror_rotate_dir", 90))
        rot_dir = rot_dir_raw if rot_dir_raw in (90, 270) else 90
        mirror_rot = rot_dir if (rot_var is None or bool(rot_var.get())) else 0
        return {
            "tab": self.tabs.get(),
            "visualizer": bool(self.var_visualizer_mode.get()),
            "widget": self.var_widget_mode.get(),
            "pc_submode": self.var_pc_submode.get(),
            "carousel": bool(self.var_carousel_enabled.get()),
            "mirror": bool(self.var_mirror_enabled.get()),
            "mirror_rotate": mirror_rot,
            "mirror_rotate_dir": rot_dir,
        }

    def _restore_screen_state(self, state: dict[str, Any] | None) -> None:
        if not state:
            self.tabs.set(TAB_PLAYER)
            self._sync_mirror_state()
            return
        self.var_visualizer_mode.set(bool(state.get("visualizer", False)))
        if state.get("widget") in WIDGET_LABELS.values():
            self.var_widget_mode.set(state["widget"])
        if state.get("pc_submode") in PC_SUBMODES.values():
            self.var_pc_submode.set(state["pc_submode"])
        self.var_carousel_enabled.set(bool(state.get("carousel", False)))
        self.var_mirror_enabled.set(bool(state.get("mirror", False)))
        if "mirror_rotate_dir" in state:
            saved_dir = int(state.get("mirror_rotate_dir") or 90)
            if saved_dir in (90, 270):
                self._mirror_rotate_dir = saved_dir
        if "mirror_rotate" in state:
            rot_val = int(state.get("mirror_rotate") or 0)
            rot_var = getattr(self, "var_mirror_rotate", None)
            flip_btn = getattr(self, "btn_mirror_flip_dir", None)
            if rot_val in (90, 270):
                self._mirror_rotate_dir = rot_val
                if rot_var is not None:
                    rot_var.set(True)
                if flip_btn is not None:
                    flip_btn.configure(
                        state="normal",
                        text="↻ По часовой" if rot_val == 90 else "↺ Против часовой",
                    )
            else:
                if rot_var is not None:
                    rot_var.set(False)
                if flip_btn is not None:
                    cur_dir = int(getattr(self, "_mirror_rotate_dir", 90))
                    flip_btn.configure(
                        state="disabled",
                        text="↻ По часовой" if cur_dir == 90 else "↺ Против часовой",
                    )
        target_tab = state.get("tab")
        if target_tab in (TAB_PLAYER, TAB_WIDGETS, TAB_PC, TAB_GAMES, TAB_FW, TAB_GUIDE):
            self.tabs.set(target_tab)
        else:
            self.tabs.set(TAB_PLAYER)
        self._sync_mirror_state()

    def _apply_screen_mode(self, mode: str) -> None:
        m = str(mode or "").strip().lower()
        if m != "game" and self.key_hook.enabled:
            self._set_game_capture(False, quiet=True)

        if m == "player":
            self.var_visualizer_mode.set(False)
            self.var_carousel_enabled.set(False)
            self.tabs.set(TAB_PLAYER)
        elif m == "visualizer":
            self.var_visualizer_mode.set(True)
            self.var_carousel_enabled.set(False)
            self.tabs.set(TAB_PLAYER)
        elif m == "weather":
            self.var_carousel_enabled.set(False)
            self.var_widget_mode.set(WIDGET_LABELS["weather"])
            self.tabs.set(TAB_WIDGETS)
        elif m in ("rates", "clock_rates"):
            self.var_carousel_enabled.set(False)
            self.var_widget_mode.set(WIDGET_LABELS["clock_rates"])
            self.tabs.set(TAB_WIDGETS)
        elif m == "combo":
            self.var_carousel_enabled.set(False)
            self.var_widget_mode.set(WIDGET_LABELS["combo"])
            self.tabs.set(TAB_WIDGETS)
        elif m == "pomodoro":
            self.var_carousel_enabled.set(False)
            self.var_widget_mode.set(WIDGET_LABELS["pomodoro"])
            self.tabs.set(TAB_WIDGETS)
        elif m == "telemetry":
            self.var_carousel_enabled.set(False)
            self.var_pc_submode.set(PC_SUBMODES["telemetry"])
            self.tabs.set(TAB_PC)
        elif m in ("gif", "media"):
            self.var_carousel_enabled.set(False)
            self.var_pc_submode.set(PC_SUBMODES["media"])
            self.tabs.set(TAB_PC)
        elif m == "mirror":
            self.var_carousel_enabled.set(False)
            self.var_pc_submode.set(PC_SUBMODES["mirror"])
            self.var_mirror_enabled.set(True)
            self.tabs.set(TAB_PC)
        elif m == "game":
            self.tabs.set(TAB_GAMES)
        self._sync_mirror_state()

    def _request_knob_set_mode(self, mode: int) -> None:
        with self._stream_lock:
            self._pending_knob_set_mode = int(mode)
        self._stream_wakeup.set()

    def _exit_knob_launched_game(self, reopen_menu: bool = False) -> None:
        self._set_game_capture(False, quiet=True)
        self._knob_launched_game = False
        if hasattr(self.knob_menu, "in_knob_game"):
            self.knob_menu.in_knob_game = False
        if reopen_menu:
            target_sub = (
                self._knob_game_return_submenu
                if self._knob_game_return_submenu in ("games", "casino")
                else "games"
            )
            self.knob_menu.open(target_sub)
            self._knob_fast_poll_hint = True
            return
        saved = self._saved_mode_before_knob_game
        self._saved_mode_before_knob_game = None
        if saved is not None:
            self._restore_screen_state(saved)
        elif self.tabs.get() == TAB_GAMES:
            self.tabs.set(TAB_PLAYER)
            self._sync_mirror_state()
        self._knob_fast_poll_hint = bool(self.knob_menu.active or self.tabs.get() == TAB_GAMES)

    def _handle_knob_state_ui(self, menu_mode: bool, events: list[str]) -> None:
        if self._closing:
            return
        prev_mode = self._last_knob_menu_mode
        self._last_knob_menu_mode = bool(menu_mode)

        # Fn + Roller Click (or programmatic GUI game roller mode) transitions
        if not prev_mode and menu_mode:
            if (
                self._suppress_knob_menu_open
                or time.monotonic() < getattr(self, "_suppress_knob_menu_until", 0.0)
            ):
                self._suppress_knob_menu_open = False
                self._suppress_knob_menu_until = 0.0
                self._knob_fast_poll_hint = True
            else:
                self.knob_menu.open("main")
                self._knob_fast_poll_hint = True
                self._set_log("Роллер-меню открыто (Fn + Кнопка роллера).")
        elif prev_mode and not menu_mode:
            self.knob_menu.close()
            if hasattr(self.knob_menu, "in_knob_game"):
                self.knob_menu.in_knob_game = False
            if self._gui_knob_game_mode:
                self._gui_knob_game_mode = False
                self._suppress_knob_menu_open = False
            elif self._knob_launched_game or self._saved_mode_before_knob_game is not None:
                self._exit_knob_launched_game(reopen_menu=False)
            self._knob_fast_poll_hint = bool(self.tabs.get() == TAB_GAMES)
            self._set_log("Роллер возвращён в режим громкости.")
            return

        if not events:
            return

        for ev in events:
            ev_s = str(ev).strip().lower()
            if not ev_s:
                continue
            if self.knob_menu.active:
                act = self.knob_menu.on_event(ev_s, carousel_on=self.carousel_enabled)
                self._dispatch_knob_menu_action(act)
            elif self.active_mode == "game" and self.current_game is not None:
                game = self.current_game
                if ev_s == "cw":
                    if hasattr(game, "on_roller"):
                        game.on_roller(+1)
                elif ev_s == "ccw":
                    if hasattr(game, "on_roller"):
                        game.on_roller(-1)
                elif ev_s == "press":
                    if hasattr(game, "on_roller_click"):
                        game.on_roller_click()

    def _dispatch_knob_menu_action(self, act: MenuAction | None) -> None:
        if act is None or act.kind == "none":
            return

        if act.kind == "set_mode":
            self.knob_menu.close()
            if hasattr(self.knob_menu, "in_knob_game"):
                self.knob_menu.in_knob_game = False
            if self._knob_launched_game or self._gui_knob_game_mode:
                self._set_game_capture(False, quiet=True)
                self._knob_launched_game = False
            self._gui_knob_game_mode = False
            self._suppress_knob_menu_open = False
            self._saved_mode_before_knob_game = None
            self._apply_screen_mode(act.value)
            self._knob_fast_poll_hint = bool(self.tabs.get() == TAB_GAMES)
            self._request_knob_set_mode(0)
            self._set_log(f"Роллер-меню: режим «{act.value}».")
            return

        if act.kind == "start_game":
            gkey = act.value if act.value in self._games else (self._game_keys[0] if self._game_keys else "roller_pong")
            self._knob_game_return_submenu = (
                "casino"
                if (getattr(self.knob_menu, "submenu", "") == "casino" or gkey.startswith("casino_"))
                else "games"
            )
            if self._saved_mode_before_knob_game is None and not self._knob_launched_game:
                self._saved_mode_before_knob_game = self._snapshot_screen_state()
            self.knob_menu.close()
            if hasattr(self.knob_menu, "in_knob_game"):
                self.knob_menu.in_knob_game = True
            self._active_game_key = gkey
            label = GAME_LABELS.get(gkey, gkey)
            self.var_game.set(label)
            game = self._games[gkey]
            game.reset()
            self.tabs.set(TAB_GAMES)
            self._sync_mirror_state()
            self._knob_launched_game = True
            self._gui_knob_game_mode = False
            self._suppress_knob_menu_open = False
            self._knob_fast_poll_hint = True
            self._set_game_capture(True, quiet=True)
            self._set_log(
                f"Запущена игра с клавиатуры: {label} (Роллер + Стрелки/Space · Esc — меню · Fn+Роллер — выход)."
            )
            return

        if act.kind == "toggle_carousel":
            new_val = not self.var_carousel_enabled.get()
            self.var_carousel_enabled.set(new_val)
            if new_val:
                if self.key_hook.enabled:
                    self._set_game_capture(False, quiet=True)
                self._knob_launched_game = False
                self._saved_mode_before_knob_game = None
                self.tabs.set(TAB_WIDGETS)
                self._sync_mirror_state()
            if not self.knob_menu.active:
                self._request_knob_set_mode(0)
            self._set_log(f"Авто-карусель виджетов: {'ВКЛ' if new_val else 'ВЫКЛ'}.")
            return

        if act.kind == "sync_time":
            self._on_sync_time()
            if not self.knob_menu.active:
                self._request_knob_set_mode(0)
            return

        if act.kind == "release_stock":
            self.knob_menu.close()
            if self._knob_launched_game or self._saved_mode_before_knob_game is not None:
                self._exit_knob_launched_game(reopen_menu=False)
            self._on_release_screen()
            return

        if act.kind == "exit_menu":
            self.knob_menu.close()
            if hasattr(self.knob_menu, "in_knob_game"):
                self.knob_menu.in_knob_game = False
            if self._knob_launched_game or self._saved_mode_before_knob_game is not None:
                self._exit_knob_launched_game(reopen_menu=False)
            self._knob_fast_poll_hint = bool(self.tabs.get() == TAB_GAMES)
            self._request_knob_set_mode(0)
            self._set_log("Роллер-меню закрыто.")

    def _sync_gui_roller_mode(self, active: bool) -> None:
        """Enable/disable hardware roller routing for GUI-launched roller games without opening the menu."""
        if active:
            wants_roller = bool(
                getattr(self.current_game, "supports_roller", False)
                and getattr(self.streamer, "supports_knob", False)
            )
            if wants_roller:
                self._gui_knob_game_mode = True
                self._knob_fast_poll_hint = True
                if not self._last_knob_menu_mode:
                    self._suppress_knob_menu_open = True
                    self._request_knob_set_mode(1)
            elif self._gui_knob_game_mode:
                self._gui_knob_game_mode = False
                self._suppress_knob_menu_open = False
                self._suppress_knob_menu_until = time.monotonic() + 0.45
                self._request_knob_set_mode(0)
        else:
            was_gui_roller = self._gui_knob_game_mode
            self._gui_knob_game_mode = False
            self._suppress_knob_menu_open = False
            if was_gui_roller:
                self._suppress_knob_menu_until = time.monotonic() + 0.45
                self._request_knob_set_mode(0)

    def _set_game_capture(self, enable: bool, *, quiet: bool = False, from_gui: bool = False) -> bool:
        if enable:
            if from_gui:
                self._knob_launched_game = False
                self._saved_mode_before_knob_game = None
                if hasattr(self.knob_menu, "in_knob_game"):
                    self.knob_menu.in_knob_game = False
                self.knob_menu.close()
                try:
                    self.focus_set()
                except Exception:
                    pass
            self.key_hook.set_enabled(True)
            if from_gui:
                self._sync_gui_roller_mode(True)
            if self.key_hook.enabled or self._gui_knob_game_mode:
                self.btn_capture.configure(
                    text="⏹ Стоп игры (перехват ВКЛ — нажмите Esc для выхода)",
                    fg_color="#dc2626",
                )
                if not quiet:
                    if self._gui_knob_game_mode:
                        self._set_log("Игра активна: управление роллером + стрелки/Space/Z/R! Нажмите Esc для выхода.")
                    else:
                        self._set_log("Перехват стрелок/Space/Z/R включён! Нажмите Esc для выхода.")
                return True
            if not quiet:
                self._set_log("Не удалось активировать глобальный перехват клавиш.")
            return False
        self.key_hook.set_enabled(False)
        self._sync_gui_roller_mode(False)
        if from_gui and self._knob_launched_game:
            self._knob_launched_game = False
            self._saved_mode_before_knob_game = None
            if hasattr(self.knob_menu, "in_knob_game"):
                self.knob_menu.in_knob_game = False
            self._request_knob_set_mode(0)
        self.btn_capture.configure(
            text="▶ Играть (глобальный перехват стрелок, Esc — выход)",
            fg_color="#0284c7",
        )
        if not quiet:
            self._set_log("Перехват клавиш отключён (Esc).")
        return True

    def _handle_escape_ui(self) -> None:
        self.btn_capture.configure(
            text="▶ Играть (глобальный перехват стрелок, Esc — выход)",
            fg_color="#0284c7",
        )
        if self._knob_launched_game:
            if self._last_knob_menu_mode:
                target_sub = self._knob_game_return_submenu
                self._exit_knob_launched_game(reopen_menu=True)
                sub_ru = "казино" if target_sub == "casino" else "игр"
                self._set_log(f"Выход из игры (Esc) → возврат в меню {sub_ru} роллера.")
            else:
                self._exit_knob_launched_game(reopen_menu=False)
                self._set_log("Игра закрыта (Esc).")
            return
        self._sync_gui_roller_mode(False)
        self._set_log("Перехват клавиш отключён (Esc).")

    def _toggle_game_capture(self) -> None:
        if self.key_hook.enabled or self._gui_knob_game_mode:
            self._set_game_capture(False, from_gui=True)
        else:
            self._set_game_capture(True, from_gui=True)

    def _on_game_selected(self, label: str) -> None:
        for key in self._game_keys:
            if GAME_LABELS.get(key, key) == label:
                self._active_game_key = key
                break
        if not self._knob_launched_game and (self.key_hook.enabled or self._gui_knob_game_mode):
            self._sync_gui_roller_mode(True)

    def _select_game_direct(self, key: str, label: str) -> None:
        self._active_game_key = key
        self.var_game.set(label)
        try:
            self.focus_set()
        except Exception:
            pass
        if not self._knob_launched_game and (self.key_hook.enabled or self._gui_knob_game_mode):
            self._sync_gui_roller_mode(True)
        self._set_log(f"Выбрана игра: {label}")

    def _on_tab_changed(self) -> None:
        tab = self.tabs.get()
        self._saved_mode_before_knob_game = None
        if tab != TAB_GAMES:
            if self.key_hook.enabled or self._gui_knob_game_mode:
                self._set_game_capture(False)
            self._sync_gui_roller_mode(False)
            if self._knob_launched_game:
                self._knob_launched_game = False
                if hasattr(self.knob_menu, "in_knob_game"):
                    self.knob_menu.in_knob_game = False
                self._request_knob_set_mode(0)
        self._sync_mirror_state()

    def _on_widget_selected(self, _value: str) -> None:
        # Turning off carousel when user manually picks a specific widget
        if self.var_carousel_enabled.get():
            self.var_carousel_enabled.set(False)

    def _on_apply_city(self) -> None:
        city = self.entry_city.get().strip()
        self.weather_mon.set_city(city)
        self.var_widget_mode.set(WIDGET_LABELS["weather"])
        self._set_log(f"Запрос погоды: {city or 'автоопределение по IP'}...")

    def _run_media_action(self, fn: Callable[[], Any]) -> None:
        def _worker() -> None:
            try:
                fn()
            except Exception:
                pass

        threading.Thread(target=_worker, name="MediaActionWorker", daemon=True).start()

    def _on_refresh_weather(self) -> None:
        self.weather_mon.refresh_now()
        self._set_log("Обновление погоды...")

    def _on_refresh_rates(self) -> None:
        self.rates_mon.refresh_now()
        self._set_log("Обновление курсов валют и криптовалют...")

    def _on_pomo_mode(self, mode: str) -> None:
        self.pomodoro.set_mode(mode)
        self.var_widget_mode.set(WIDGET_LABELS["pomodoro"])
        self.var_carousel_enabled.set(False)

    def _on_pomo_toggle(self) -> None:
        self.pomodoro.toggle()
        self.var_widget_mode.set(WIDGET_LABELS["pomodoro"])
        self.var_carousel_enabled.set(False)

    def _on_pomo_reset(self) -> None:
        self.pomodoro.reset()

    def _on_pc_submode_changed(self, value: str) -> None:
        if value == PC_SUBMODES["mirror"] and not self.var_mirror_enabled.get():
            self.var_mirror_enabled.set(True)
        self._sync_mirror_state()

    def _on_mirror_toggled(self) -> None:
        if self.var_mirror_enabled.get():
            self.var_pc_submode.set(PC_SUBMODES["mirror"])
        self._sync_mirror_state()

    def _on_mirror_mode_changed(self, label: str) -> None:
        with self._mirror_lock:
            self._mirror_mode = MIRROR_MODES.get(label, "fit")

    def _on_mirror_rotate_toggled(self) -> None:
        rot_on = bool(self.var_mirror_rotate.get())
        if rot_on:
            if self.var_mirror_mode.get() == "Центр (center)":
                self.var_mirror_mode.set("Весь экран (fit)")
            if hasattr(self, "btn_mirror_flip_dir"):
                self.btn_mirror_flip_dir.configure(state="normal")
            self._set_log("Мини-экран ПК: включён разворот 90° (весь экран 16:9 без обрезки).")
        else:
            if hasattr(self, "btn_mirror_flip_dir"):
                self.btn_mirror_flip_dir.configure(state="disabled")
            self._set_log("Мини-экран ПК: вертикальный режим (0°).")
        self._sync_mirror_state()

    def _on_mirror_flip_dir(self) -> None:
        self._mirror_rotate_dir = 270 if getattr(self, "_mirror_rotate_dir", 90) == 90 else 90
        if hasattr(self, "var_mirror_rotate") and not self.var_mirror_rotate.get():
            self.var_mirror_rotate.set(True)
        if hasattr(self, "btn_mirror_flip_dir"):
            self.btn_mirror_flip_dir.configure(
                state="normal",
                text="↻ По часовой" if self._mirror_rotate_dir == 90 else "↺ Против часовой",
            )
        self._sync_mirror_state()
        dir_ru = "по часовой (90°)" if self._mirror_rotate_dir == 90 else "против часовой (270°)"
        self._set_log(f"Ориентация мини-экрана ПК: {dir_ru}.")

    def _sync_mirror_state(self) -> None:
        want = (
            self.tabs.get() == TAB_PC
            and self.var_pc_submode.get() == PC_SUBMODES["mirror"]
            and self.var_mirror_enabled.get()
        )
        mode_var = getattr(self, "var_mirror_mode", None)
        mode = MIRROR_MODES.get(mode_var.get(), "fit") if mode_var is not None else "fit"
        rot_var = getattr(self, "var_mirror_rotate", None)
        rot_dir = int(getattr(self, "_mirror_rotate_dir", 90))
        rot = (rot_dir if rot_dir in (90, 270) else 90) if (rot_var is None or bool(rot_var.get())) else 0
        with self._mirror_lock:
            self._mirror_active = want
            self._mirror_mode = mode
            self._mirror_rotate = rot

    def _on_pick_custom_media(self) -> None:
        path = filedialog.askopenfilename(
            title="Выберите GIF или изображение для экрана 135×240",
            filetypes=[
                ("Изображения и GIF", "*.gif *.png *.jpg *.jpeg *.webp *.bmp"),
                ("Все файлы", "*.*"),
            ],
        )
        if not path:
            return
        fname_hint = Path(path).name
        self.lbl_gif_status.configure(text=f"Загрузка {fname_hint}...", text_color="#38bdf8")
        self._set_log(f"Декодирование медиа: {fname_hint}...")

        def _worker() -> None:
            ok, msg = self.gif_player.load_file(path)
            if ok:
                fname = self.gif_player.filename()
                fcnt = self.gif_player.frame_count()

                def _on_ok() -> None:
                    self.lbl_gif_status.configure(
                        text=f"Загружено: {fname} ({fcnt} кадр.)",
                        text_color="#22c55e",
                    )
                    self.var_pc_submode.set(PC_SUBMODES["media"])
                    self._sync_mirror_state()
                    self._set_log(f"Медиа загружено: {msg}")

                self._post_ui(_on_ok)
            else:
                def _on_err() -> None:
                    self.lbl_gif_status.configure(text=f"Ошибка: {msg}", text_color="#f87171")
                    self._set_log(f"Не удалось открыть медиа: {msg}")

                self._post_ui(_on_err)

        threading.Thread(target=_worker, name="GifLoadWorker", daemon=True).start()

    def _on_live_stream_toggled(self) -> None:
        enabled = bool(self.var_live_stream.get())
        if not enabled:
            self._live_stream_user_disabled = True
            with self._stream_lock:
                self._live_stream_ui_enabled = False
            self._set_log("Live-стрим приостановлен (возврат стокового экрана).")
        else:
            self._live_stream_user_disabled = False
            with self._stream_lock:
                self._live_stream_ui_enabled = True
                self._stream_force_full = True
            self._stream_wakeup.set()
            self._set_log("Live-стрим Direct-GRAM включён.")
        self._update_tray_menu()

    # ------------------------------------------------------------------
    # Background Threads: Device Poller, Screen Mirror, Direct-GRAM Streamer
    # ------------------------------------------------------------------

    def _probe_dg_capabilities(self) -> dict[str, Any]:
        info: dict[str, Any] = {}
        if hasattr(self.streamer, "probe_capabilities"):
            try:
                caps = _call_streamer_method(self.streamer, "probe_capabilities", self.device)
                if isinstance(caps, dict):
                    info.update(caps)
                    return info
            except Exception:
                pass
        get_info_fn = getattr(self.device, "get_direct_gram_info", None)
        if callable(get_info_fn):
            try:
                res = get_info_fn()
                if isinstance(res, dict):
                    info.update(res)
            except Exception:
                pass
        return info

    def _device_poll_loop(self) -> None:
        last_full_probe = 0.0
        was_usb_present = False
        while not self._stop_event.is_set():
            now = time.monotonic()
            # Never grab device._lock / send 04 93 while Direct-GRAM streaming is active
            # (prevents 50-150 ms periodic micro-freezes mid-game). Full probing resumes
            # immediately if streaming stops or stream errors drop _direct_gram_active.
            with self._stream_lock:
                streaming_now = self._direct_gram_active and self._stream_want_active
            if streaming_now or self._upload_busy:
                self._stop_event.wait(0.5)
                continue
            if now - last_full_probe >= 2.5:
                last_full_probe = now
                try:
                    st = dict(self.device.detect_status())
                    dg_caps: dict[str, Any] = {}
                    usb_now = bool(st.get("usb_present"))
                    if usb_now:
                        raw_info = st.get("direct_gram_info")
                        if isinstance(raw_info, dict):
                            dg_caps = dict(raw_info)
                            probed_bulk = bool(st.get("supports_bulk"))
                            probed_knob = bool(st.get("supports_knob") or dg_caps.get("supports_knob"))
                            probed_batch = bool(st.get("supports_batch_rects") or dg_caps.get("supports_batch_rects"))
                            probed_rle = bool(st.get("supports_rle") or dg_caps.get("supports_rle"))
                        else:
                            dg_caps = self._probe_dg_capabilities()
                            probed_bulk = bool(st.get("supports_bulk") or dg_caps.get("supports_bulk"))
                            probed_knob = bool(st.get("supports_knob") or dg_caps.get("supports_knob"))
                            probed_batch = bool(st.get("supports_batch_rects") or dg_caps.get("supports_batch_rects"))
                            probed_rle = bool(st.get("supports_rle") or dg_caps.get("supports_rle"))

                        if dg_caps.get("patched") and int(st.get("patched_version", 0)) == 0:
                            st["patched_version"] = 2 if (probed_bulk or probed_knob or probed_batch or probed_rle) else 1

                        prev_patched = int(self.kb_status.get("patched_version", 0))
                        new_patched = int(st.get("patched_version", 0))
                        fresh_connect = (not was_usb_present) or (prev_patched == 0 and new_patched > 0)

                        if fresh_connect and hasattr(self.streamer, "clear_bulk_nack"):
                            self.streamer.clear_bulk_nack()

                        bulk_nacked = bool(getattr(self.streamer, "bulk_nacked", False))
                        if bulk_nacked and not fresh_connect:
                            supports_bulk = False
                        elif fresh_connect:
                            supports_bulk = probed_bulk
                            if hasattr(self.streamer, "supports_bulk"):
                                self.streamer.supports_bulk = supports_bulk
                        else:
                            cur_bulk = (
                                bool(self.streamer.supports_bulk)
                                if hasattr(self.streamer, "supports_bulk")
                                else probed_bulk
                            )
                            supports_bulk = bool(probed_bulk and cur_bulk)
                            if not probed_bulk and hasattr(self.streamer, "supports_bulk"):
                                self.streamer.supports_bulk = False

                        rle_nacked = bool(getattr(self.streamer, "rle_nacked", False))
                        if rle_nacked and not fresh_connect:
                            supports_rle = False
                        elif fresh_connect:
                            supports_rle = probed_rle
                            if hasattr(self.streamer, "supports_rle"):
                                self.streamer.supports_rle = supports_rle
                        else:
                            cur_rle = (
                                bool(self.streamer.supports_rle)
                                if hasattr(self.streamer, "supports_rle")
                                else probed_rle
                            )
                            supports_rle = bool(probed_rle and cur_rle)
                            if not probed_rle and hasattr(self.streamer, "supports_rle"):
                                self.streamer.supports_rle = False

                        if hasattr(self.streamer, "supports_knob"):
                            self.streamer.supports_knob = probed_knob
                        if hasattr(self.streamer, "supports_batch_rects"):
                            self.streamer.supports_batch_rects = probed_batch

                        st["supports_bulk"] = supports_bulk
                        st["supports_knob"] = probed_knob
                        st["supports_batch_rects"] = probed_batch
                        st["supports_rle"] = supports_rle
                        st["dg_version"] = str(dg_caps.get("version") or "")

                        # Auto-enable Live Direct-GRAM cleanly on v2+ connect (or any patched FW when started minimized)
                        if (
                            not self._direct_gram_auto_started
                            and not self._live_stream_user_disabled
                            and (new_patched >= 2 or (self._start_minimized and new_patched >= 1))
                        ):
                            self._direct_gram_auto_started = True
                            self._post_ui(self._auto_enable_live_stream)
                    else:
                        st["supports_bulk"] = False
                        st["supports_knob"] = False
                        st["supports_batch_rects"] = False
                        st["supports_rle"] = False
                        st["dg_version"] = ""
                        self._direct_gram_auto_started = False
                        if hasattr(self.streamer, "mark_disconnected"):
                            self.streamer.mark_disconnected()
                        if hasattr(self.streamer, "clear_bulk_nack"):
                            self.streamer.clear_bulk_nack()
                        if hasattr(self.streamer, "supports_bulk"):
                            self.streamer.supports_bulk = False
                        if hasattr(self.streamer, "supports_knob"):
                            self.streamer.supports_knob = False
                        if hasattr(self.streamer, "supports_batch_rects"):
                            self.streamer.supports_batch_rects = False
                        if hasattr(self.streamer, "supports_rle"):
                            self.streamer.supports_rle = False
                    was_usb_present = usb_now
                    self._dg_caps = dg_caps
                    self.kb_status = st
                except Exception:
                    pass
            self._stop_event.wait(0.5)

    def _mirror_capture_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._mirror_lock:
                active = self._mirror_active
                mode = self._mirror_mode
                rot = self._mirror_rotate
            if not active:
                self._stop_event.wait(0.15)
                continue
            t0 = time.monotonic()
            try:
                frame = self.mirror_cap.capture_frame(mode=mode, rotate=rot)
                if frame is not None:
                    with self._mirror_lock:
                        self._mirror_latest_img = frame
            except Exception:
                pass
            elapsed = time.monotonic() - t0
            self._stop_event.wait(max(0.01, 0.045 - elapsed))

    def _do_takeover(self) -> bool:
        try:
            if hasattr(self.streamer, "ensure_takeover"):
                res = _call_streamer_method(self.streamer, "ensure_takeover", self.device, force=True)
                return bool(res) if res is not None else True
            return bool(self.device.send_fast_feature_batch([DirectGramStreamer.takeover_packet(True)]))
        except Exception:
            return False

    def _do_release(self) -> bool:
        try:
            if hasattr(self.streamer, "release"):
                res = _call_streamer_method(self.streamer, "release", self.device)
                return bool(res) if res is not None else True
            return bool(self.device.send_fast_feature_batch([DirectGramStreamer.takeover_packet(False)]))
        except Exception:
            return False

    def _stream_loop(self) -> None:
        """Latest-frame-wins non-blocking worker for smooth ~30 FPS Direct-GRAM streaming + knob & watchdog."""
        last_knob_poll = 0.0
        last_frame_send = 0.0
        last_heartbeat = 0.0
        keepalive_fail_streak = 0

        def _drop_stream_on_disconnect() -> None:
            nonlocal keepalive_fail_streak
            with self._stream_lock:
                self._direct_gram_active = False
                self._stream_frame_times.clear()
                self._worker_last_menu_mode = False
            if hasattr(self.streamer, "mark_disconnected"):
                try:
                    self.streamer.mark_disconnected()
                except Exception:
                    pass
            self._stream_fail_streak = 0
            keepalive_fail_streak = 0

        def _reacquire_after_watchdog() -> bool:
            nonlocal last_heartbeat, last_frame_send
            reacq_ok = False
            try:
                with self._stream_hw_lock:
                    with self._stream_lock:
                        still_want_reacq = (
                            self._stream_want_active
                            and self._direct_gram_active
                            and not self._upload_busy
                        )
                    if still_want_reacq:
                        reacq_ok = self._do_takeover()
                    else:
                        return True
            except Exception:
                reacq_ok = False
            if reacq_ok:
                try:
                    self.streamer.reset()
                except Exception:
                    pass
                last_heartbeat = time.monotonic()
                last_frame_send = 0.0
                with self._stream_lock:
                    self._stream_force_full = True
                self._stream_wakeup.set()
            return reacq_ok

        while not self._stop_event.is_set():
            if self._upload_busy:
                self._stop_event.wait(0.05)
                continue

            # Clear wakeup BEFORE reading shared state so waiting frames run immediately on schedule.
            self._stream_wakeup.clear()
            now_m = time.monotonic()
            min_frame_gap = 0.032 if self._stream_in_game else 0.0
            with self._stream_lock:
                want = self._stream_want_active
                dg_active = self._direct_gram_active
                req_set_mode = self._pending_knob_set_mode
                self._pending_knob_set_mode = None
                has_img = self._stream_pending_img is not None
                pending_force = self._stream_force_full
                frame_gap_ok = (
                    pending_force
                    or (want != dg_active)
                    or min_frame_gap <= 0.0
                    or (now_m - last_frame_send >= min_frame_gap)
                )
                if has_img and frame_gap_ok:
                    img = self._stream_pending_img
                    force_full = self._stream_force_full
                    self._stream_pending_img = None
                    self._stream_force_full = False
                else:
                    img = None
                    force_full = False

            supports_knob = bool(getattr(self.streamer, "supports_knob", False))
            knob_interval = 0.035 if self._knob_fast_poll_hint else 0.055
            knob_due = (
                want
                and dg_active
                and supports_knob
                and (req_set_mode is not None or (now_m - last_knob_poll >= knob_interval))
            )
            heartbeat_due = want and dg_active and (now_m - last_heartbeat >= 1.4)
            state_change = want != dg_active

            if img is None and not state_change and not knob_due and not heartbeat_due:
                waits: list[float] = [0.15]
                if want and dg_active:
                    if has_img and min_frame_gap > 0.0:
                        waits.append(max(0.002, min_frame_gap - (now_m - last_frame_send)))
                    if supports_knob:
                        waits.append(max(0.004, knob_interval - (now_m - last_knob_poll)))
                    waits.append(max(0.01, 1.4 - (now_m - last_heartbeat)))
                self._stream_wakeup.wait(min(waits))
                continue

            if want and not dg_active:
                if self._do_takeover():
                    with self._stream_lock:
                        still_want = self._stream_want_active
                        if still_want:
                            self._direct_gram_active = True
                            self._worker_last_menu_mode = False
                            dg_active = True
                    if dg_active:
                        self._stream_fail_streak = 0
                        keepalive_fail_streak = 0
                        last_heartbeat = time.monotonic()
                        last_frame_send = 0.0
                        try:
                            self.streamer.reset()
                        except Exception:
                            pass
                        force_full = True
                    else:
                        self._do_release()
            elif not want and dg_active:
                with self._stream_lock:
                    was_menu = self._worker_last_menu_mode
                if was_menu and supports_knob:
                    try:
                        with self._stream_hw_lock:
                            _call_streamer_method(self.streamer, "poll_knob", self.device, set_mode=0)
                    except Exception:
                        pass
                    with self._stream_lock:
                        self._worker_last_menu_mode = False
                    self._post_ui(lambda: self._handle_knob_state_ui(False, []))
                self._do_release()
                with self._stream_lock:
                    self._direct_gram_active = False
                    self._worker_last_menu_mode = False
                    self._stream_frame_times.clear()
                dg_active = False

            if want and dg_active and img is not None and not self._stop_event.is_set():
                sent_cnt = 0
                try:
                    with self._stream_hw_lock:
                        with self._stream_lock:
                            still_active = (
                                self._stream_want_active
                                and self._direct_gram_active
                                and not self._upload_busy
                            )
                        if not still_active:
                            ok_send = True
                        else:
                            prev_bulk = bool(getattr(self.streamer, "supports_bulk", False))
                            prev_rle = bool(getattr(self.streamer, "supports_rle", False))
                            res = _call_streamer_method(
                                self.streamer, "stream_frame", self.device, img, force_full=force_full
                            )
                            if isinstance(res, tuple):
                                ok_send = bool(res[0])
                                sent_cnt = int(res[1]) if len(res) > 1 else 0
                            else:
                                ok_send = res is not False
                                sent_cnt = int(res) if isinstance(res, int) else (1 if ok_send else 0)
                            cur_bulk = bool(getattr(self.streamer, "supports_bulk", False))
                            cur_rle = bool(getattr(self.streamer, "supports_rle", False))
                            if (prev_bulk and not cur_bulk) or (prev_rle and not cur_rle):
                                updated_st = dict(self.kb_status)
                                if prev_bulk and not cur_bulk:
                                    updated_st["supports_bulk"] = False
                                if prev_rle and not cur_rle:
                                    updated_st["supports_rle"] = False
                                self.kb_status = updated_st

                    if not ok_send:
                        self._stream_fail_streak += 1
                    elif sent_cnt > 0:
                        self._stream_fail_streak = 0
                        keepalive_fail_streak = 0
                        now_ts = time.monotonic()
                        last_frame_send = now_ts
                        last_heartbeat = now_ts
                        with self._stream_lock:
                            if self._direct_gram_active and self._stream_want_active:
                                self._stream_frame_times.append(now_ts)
                except Exception:
                    self._stream_fail_streak += 1

                if self._stream_fail_streak >= 4:
                    _drop_stream_on_disconnect()
                    dg_active = False

            # Lightweight EP0 knob/roller polling (~1-2 ms): ~28 Hz in menu/game, ~18 Hz when idle.
            if want and dg_active and supports_knob and not self._stop_event.is_set():
                now_k = time.monotonic()
                knob_interval_k = 0.035 if self._knob_fast_poll_hint else 0.055
                if req_set_mode is not None or (now_k - last_knob_poll >= knob_interval_k):
                    last_knob_poll = now_k
                    still_active_k = False
                    try:
                        with self._stream_hw_lock:
                            with self._stream_lock:
                                still_active_k = (
                                    self._stream_want_active
                                    and self._direct_gram_active
                                    and not self._upload_busy
                                )
                            knob = (
                                _call_streamer_method(
                                    self.streamer, "poll_knob", self.device, set_mode=req_set_mode
                                )
                                if still_active_k
                                else None
                            )
                    except Exception:
                        knob = None
                    if not still_active_k:
                        pass
                    elif isinstance(knob, dict) and knob.get("ok"):
                        self._pending_knob_set_mode_retries = 0
                        if not hasattr(self.device, "ping_heartbeat") and not hasattr(self.device, "ping_heartbeat_info"):
                            last_heartbeat = now_k
                        # Self-heal if MCU 5s auto-release watchdog dropped takeover while streaming.
                        if knob.get("takeover") is False and want and dg_active:
                            if _reacquire_after_watchdog():
                                keepalive_fail_streak = 0
                            else:
                                keepalive_fail_streak += 1
                                if keepalive_fail_streak >= 4:
                                    _drop_stream_on_disconnect()
                                    dg_active = False
                        else:
                            keepalive_fail_streak = 0
                        menu_mode = bool(knob.get("menu_mode", False))
                        events = list(knob.get("events") or [])
                        with self._stream_lock:
                            changed_or_events = (
                                (menu_mode != self._worker_last_menu_mode) or bool(events)
                            )
                            if changed_or_events:
                                self._worker_last_menu_mode = menu_mode
                        if changed_or_events:
                            self._post_ui(
                                lambda mm=menu_mode, evs=events: self._handle_knob_state_ui(mm, evs)
                            )
                    else:
                        if req_set_mode is not None:
                            if self._pending_knob_set_mode_retries < 3:
                                self._pending_knob_set_mode_retries += 1
                                with self._stream_lock:
                                    if self._pending_knob_set_mode is None:
                                        self._pending_knob_set_mode = req_set_mode
                                self._stream_wakeup.set()
                            else:
                                self._pending_knob_set_mode_retries = 0
                                if req_set_mode == 1:
                                    def _clear_failed_gui_roller() -> None:
                                        self._suppress_knob_menu_open = False
                                        self._gui_knob_game_mode = False

                                    self._post_ui(_clear_failed_gui_roller)
                        keepalive_fail_streak += 1
                        if keepalive_fail_streak >= 4:
                            _drop_stream_on_disconnect()
                            dg_active = False

            # Feed the v2.2 5s MCU auto-release watchdog every <= 1.5s when idle & streaming.
            if want and dg_active and not self._stop_event.is_set():
                now_h = time.monotonic()
                if now_h - last_heartbeat >= 1.4:
                    hb_ok = False
                    hb_takeover = True
                    still_active_h = False
                    try:
                        with self._stream_hw_lock:
                            with self._stream_lock:
                                still_active_h = (
                                    self._stream_want_active
                                    and self._direct_gram_active
                                    and not self._upload_busy
                                )
                            if not still_active_h:
                                hb_ok = True
                                hb_takeover = True
                            elif hasattr(self.device, "ping_heartbeat_info"):
                                hb_info = self.device.ping_heartbeat_info()
                                if isinstance(hb_info, dict):
                                    hb_ok = bool(hb_info.get("ok"))
                                    hb_takeover = bool(hb_info.get("takeover"))
                                else:
                                    hb_ok = bool(hb_info)
                                    hb_takeover = hb_ok
                            elif hasattr(self.device, "ping_heartbeat"):
                                hb_ok = bool(self.device.ping_heartbeat())
                                hb_takeover = hb_ok
                            elif supports_knob:
                                hb_res = _call_streamer_method(self.streamer, "poll_knob", self.device)
                                hb_ok = bool(isinstance(hb_res, dict) and hb_res.get("ok"))
                                hb_takeover = (
                                    bool(hb_res.get("takeover", True))
                                    if isinstance(hb_res, dict)
                                    else False
                                )
                            else:
                                hb_ok = True
                                hb_takeover = True
                    except Exception:
                        hb_ok = False
                        hb_takeover = False

                    if hb_ok and not hb_takeover and still_active_h:
                        if _reacquire_after_watchdog():
                            keepalive_fail_streak = 0
                        else:
                            keepalive_fail_streak += 1
                            last_heartbeat = now_h - 0.9
                    elif hb_ok:
                        last_heartbeat = now_h
                        keepalive_fail_streak = 0
                    else:
                        keepalive_fail_streak += 1
                        last_heartbeat = now_h - 0.9

                    if keepalive_fail_streak >= 4:
                        _drop_stream_on_disconnect()
                        dg_active = False

    def _get_live_fps(self) -> float:
        now = time.monotonic()
        with self._stream_lock:
            if not self._direct_gram_active or not self._stream_want_active:
                return 0.0
            while self._stream_frame_times and (now - self._stream_frame_times[0]) > 1.5:
                self._stream_frame_times.popleft()
            n = len(self._stream_frame_times)
            if n < 2:
                return 0.0
            span = max(0.05, now - self._stream_frame_times[0])
            return min(60.0, (n - 1) / span)

    # ------------------------------------------------------------------
    # Main UI Tick (25 FPS) & Active Frame Resolution
    # ------------------------------------------------------------------

    def _resolve_active_vis_theme(self) -> str:
        lbl = self.var_vis_theme.get()
        for k, v in VIS_THEME_LABELS.items():
            if v == lbl:
                return k
        return "cyber"

    def _resolve_active_widget_key(self) -> str:
        lbl = self.var_widget_mode.get()
        for k, v in WIDGET_LABELS.items():
            if v == lbl:
                return k
        return "combo"

    def _render_active_frame(
        self,
        tab: str,
        media: MediaState,
        tel: dict[str, Any],
        weather: WeatherInfo,
        rates: MarketRatesInfo,
        pomo: PomodoroSnapshot,
        dt: float,
        phase: float,
    ) -> tuple[Image.Image, str]:
        bat = self.kb_status.get("battery")

        # 0. Russian roller menu takes top priority on both TFT and GUI preview when open
        if self.knob_menu.active:
            menu_img = self.knob_menu.render(
                active_mode=self.active_mode,
                carousel_on=self.carousel_enabled,
                battery=bat,
            )
            return menu_img, "Роллер-Меню (Fn+Роллер)"

        # 1. Games tab always takes top priority when open
        if tab == TAB_GAMES:
            game = self._games[self._active_game_key]
            game.update(min(dt, 0.05))
            bank = getattr(game, "bank", None)
            if self._active_game_key.startswith("casino_") and bank is not None and hasattr(bank, "balance"):
                self.lbl_game_score.configure(text=f"Фишки: {bank.balance} | Рекорд: {game.high_score}")
            else:
                self.lbl_game_score.configure(text=f"Счёт: {game.score} | Рекорд: {game.high_score}")
            return game.render(), f"Игра: {GAME_LABELS.get(self._active_game_key, self._active_game_key)}"

        # 2. PC & Monitor tab (Telemetry / Custom GIF / Screen Mirror)
        if tab == TAB_PC:
            sub = self.var_pc_submode.get()
            if sub == PC_SUBMODES["media"]:
                if self.gif_player.has_media():
                    gf = self.gif_player.get_current_frame()
                    if gf is not None:
                        return gf, f"Медиа: {self.gif_player.filename()}"
                return self.renderer.render_telemetry(tel, self.kb_status, tick=self._tick), "Свой GIF / Фото (не выбран)"
            if sub == PC_SUBMODES["mirror"] and self.var_mirror_enabled.get():
                with self._mirror_lock:
                    m_img = self._mirror_latest_img
                    m_rot = self._mirror_rotate
                if m_img is not None:
                    cap_txt = f"Мини-экран ПК ({m_rot}°)" if m_rot in (90, 270) else "Мини-экран ПК (Mirror)"
                    return m_img, cap_txt
            return self.renderer.render_telemetry(tel, self.kb_status, tick=self._tick), "Телеметрия ПК"

        # 3. Widgets tab (incl. Auto-Carousel + optional auto-switch to music!)
        if tab == TAB_WIDGETS:
            if self.var_carousel_enabled.get():
                if self.var_auto_music_switch.get() and media.has_session and media.is_playing:
                    if self.var_visualizer_mode.get():
                        bars = self.vis_source.get_bars(n_bars=16, playing=True, track_seed=media.track_key)
                        return (
                            self.renderer.render_visualizer(media, bars, theme=self._resolve_active_vis_theme(), phase=phase),
                            "Карусель → Спектр (музыка)",
                        )
                    return self.renderer.render_player(media, self.kb_status, tick=self._tick), "Карусель → Плеер (музыка)"

                try:
                    interval = max(3.0, float(self.var_carousel_sec.get()))
                except ValueError:
                    interval = 12.0
                now_m = time.monotonic()
                if now_m - self._carousel_last_switch >= interval:
                    self._carousel_last_switch = now_m
                    self._carousel_index = (self._carousel_index + 1) % len(CAROUSEL_SLIDES)
                slide = CAROUSEL_SLIDES[self._carousel_index]
                if slide == "weather":
                    return self.renderer.render_weather(weather), "Карусель · Погода"
                if slide == "clock_rates":
                    return self.renderer.render_clock_rates(rates, battery=bat, weather=weather), "Карусель · Часы & Курсы"
                if slide == "telemetry":
                    return self.renderer.render_telemetry(tel, self.kb_status, tick=self._tick), "Карусель · Телеметрия ПК"
                return self.renderer.render_combo_dashboard(media, tel, weather, battery=bat, phase=phase), "Карусель · Комбо"

            wkey = self._resolve_active_widget_key()
            if wkey == "weather":
                return self.renderer.render_weather(weather), "Виджет: Погода"
            if wkey == "clock_rates":
                return self.renderer.render_clock_rates(rates, battery=bat, weather=weather), "Виджет: Часы & Курсы"
            if wkey == "pomodoro":
                return self.renderer.render_pomodoro(pomo), "Виджет: Помодоро"
            return self.renderer.render_combo_dashboard(media, tel, weather, battery=bat, phase=phase), "Виджет: Комбо-дашборд"

        # 4. Player tab (or Firmware / Guide tab preview) -> Player or Live Audio Visualizer
        if self.var_visualizer_mode.get():
            bars = self.vis_source.get_bars(n_bars=16, playing=media.is_playing, track_seed=media.track_key)
            return (
                self.renderer.render_visualizer(media, bars, theme=self._resolve_active_vis_theme(), phase=phase),
                f"Спектр ({self._resolve_active_vis_theme()})",
            )
        return self.renderer.render_player(media, self.kb_status, tick=self._tick), "Плеер"

    def _ui_tick(self) -> None:
        if self._closing:
            return
        try:
            self._drain_ui_queue()
            if self._closing:
                return

            now = time.monotonic()
            dt = max(0.01, min(0.05, now - self._last_frame_ts))
            self._last_frame_ts = now
            self._tick += 1
            phase = now - self._start_mono

            tab = self.tabs.get()
            self._stream_in_game = bool(tab == TAB_GAMES and not self.knob_menu.active)
            self._knob_fast_poll_hint = bool(self.knob_menu.active or tab == TAB_GAMES)

            if (
                not (self._stream_in_game or self.knob_menu.active)
                and (now - self._last_tel_sample >= 0.9)
            ) or self._last_tel_sample == 0.0:
                self._last_tel_sample = now
                self.tel_mon.sample()

            media = self.media_mon.get_state()
            tel = self.tel_mon.get_telemetry()
            weather = self.weather_mon.get_snapshot()
            rates = self.rates_mon.get_snapshot()
            pomo = self.pomodoro.get_snapshot()

            frame_img, mode_caption = self._render_active_frame(tab, media, tel, weather, rates, pomo, dt, phase)

            is_hidden = bool(getattr(self, "_is_hidden_in_tray", False))
            if not is_hidden:
                try:
                    is_hidden = self.state() in ("iconic", "withdrawn")
                except Exception:
                    pass

            if not is_hidden:
                self.lbl_preview_title.configure(text=f"135×240 · {mode_caption}")
                scaled = frame_img.resize((252, 448), Image.Resampling.NEAREST)
                self._preview_ctk_img = ctk.CTkImage(light_image=scaled, dark_image=scaled, size=(252, 448))
                self.preview_label.configure(image=self._preview_ctk_img)

                # Refresh labels at ~6 Hz to avoid unnecessary Tkinter redraws while keeping 30 FPS preview/stream
                if self._tick % 5 == 1:
                    self._update_status_labels(media, tel, weather, rates, pomo)

            # Auto-upload on track change in USB Stock Mode (protected by FlashWearGuard)
            kb = self.kb_status
            patched = int(kb.get("patched_version", 0)) > 0 and bool(kb.get("usb_present"))
            if (
                self.var_auto_player.get()
                and kb.get("usb_present")
                and not patched
                and media.has_session
                and media.track_key
                and media.track_key != self._last_auto_track_key
                and not self._upload_busy
            ):
                ok_guard, _ = self.guard.can_write(manual=False)
                if ok_guard:
                    self._last_auto_track_key = media.track_key
                    self._push_player_async(manual=False)

            # High-FPS Direct-GRAM Streaming dispatch (~30 FPS in Hybrid Bulk/EP0 mode!)
            live_ui_on = bool(self.var_live_stream.get())
            should_stream = patched and live_ui_on and not self._upload_busy
            with self._stream_lock:
                self._live_stream_ui_enabled = live_ui_on
                self._stream_want_active = should_stream
                self._stream_pending_img = frame_img if should_stream else None
                dg_active = self._direct_gram_active
            if should_stream or dg_active:
                self._stream_wakeup.set()
        except Exception:
            pass
        finally:
            if not self._closing:
                try:
                    # 33ms (~30 FPS) when streaming Direct-GRAM / games / visualizer / knob menu; 40ms idle
                    fast_tick = bool(
                        self._direct_gram_active
                        or self._stream_want_active
                        or self.knob_menu.active
                        or self.tabs.get() == TAB_GAMES
                        or self.var_visualizer_mode.get()
                    )
                    self.after(33 if fast_tick else 40, self._ui_tick)
                except Exception:
                    pass

    def _update_status_labels(
        self,
        media: MediaState,
        tel: dict[str, Any],
        weather: WeatherInfo,
        rates: MarketRatesInfo,
        pomo: PomodoroSnapshot,
    ) -> None:
        st = self.kb_status
        patched = int(st.get("patched_version", 0))
        supports_bulk = bool(
            st.get("supports_bulk")
            and (
                self.streamer.supports_bulk
                if hasattr(self.streamer, "supports_bulk")
                else True
            )
        )
        supports_knob = bool(
            st.get("supports_knob")
            or getattr(self.streamer, "supports_knob", False)
        )
        supports_rle = bool(
            st.get("supports_rle")
            or getattr(self.streamer, "supports_rle", False)
        )

        # Top Bar: Link
        if st.get("usb_present"):
            self.badge_link.configure(text="USB 0C45:800A", fg_color="#0c4a6e", text_color="#38bdf8")
        elif st.get("dongle_present"):
            self.badge_link.configure(text="2.4G 05AC:024F", fg_color="#451a03", text_color="#fbbf24")
        else:
            self.badge_link.configure(text="НЕТ СВЯЗИ", fg_color="#450a0a", text_color="#f87171")

        # Top Bar: Battery
        bat = st.get("battery")
        if bat is not None:
            bcol = "#22c55e" if bat >= 50 else ("#fbbf24" if bat >= 20 else "#f87171")
            self.badge_bat.configure(text=f"🔋 {bat}%", text_color=bcol)
        else:
            self.badge_bat.configure(text="🔋 —", text_color="#94a3b8")

        # Top Bar: Direct-GRAM badge & Install Firmware indicator
        if st.get("usb_present") and patched > 0:
            if supports_rle:
                self.badge_dg.configure(
                    text="Direct-GRAM v2.2 (RLE+Роллер)",
                    fg_color="#052e16",
                    text_color="#22c55e",
                )
            elif supports_knob and supports_bulk:
                self.badge_dg.configure(
                    text="Direct-GRAM v2.1 (Bulk+Роллер)",
                    fg_color="#052e16",
                    text_color="#22c55e",
                )
            elif supports_knob:
                self.badge_dg.configure(
                    text="Direct-GRAM v2.1 (EP0+Роллер)",
                    fg_color="#052e16",
                    text_color="#22c55e",
                )
            elif supports_bulk:
                self.badge_dg.configure(text="Direct-GRAM Bulk 30FPS", fg_color="#052e16", text_color="#22c55e")
            else:
                self.badge_dg.configure(text="Direct-GRAM EP0", fg_color="#083344", text_color="#38bdf8")
            raw_ver = str(st.get("dg_version") or "").strip()
            ver_tag = (
                (raw_ver if raw_ver.lower().startswith("v") else f"v{raw_ver}")
                if raw_ver
                else ("v2.2" if supports_rle else ("v2.1" if supports_knob else f"v{patched}"))
            )
            self.btn_install_dg.configure(
                text=f"✓ Direct-GRAM {ver_tag}",
                fg_color="#15803d",
                hover_color="#166534",
            )
            knob_extra = " · Роллер-Меню (Fn+Кнопка) активно!" if supports_knob else ""
            self.lbl_game_stream_info.configure(
                text=f"Direct-GRAM активен: все 10 игр (6 аркад + 4 казино), виджеты, спектр, GIF и Mirror стримятся без износа флеша!{knob_extra}",
                text_color="#22c55e",
            )
        else:
            self.badge_dg.configure(text="Stock Flash", fg_color="#451a03", text_color="#fbbf24")
            self.btn_install_dg.configure(
                text="⚡ Прошивка Direct-GRAM",
                fg_color="#0284c7",
                hover_color="#0369a1",
            )
            self.lbl_game_stream_info.configure(
                text="Режим Stock / 2.4G: игры и живые виджеты работают в превью слева (Flash-Guard защищает NOR-флеш).",
                text_color="#fbbf24",
            )

        # Top Bar: Live FPS counter
        fps = self._get_live_fps()
        if fps > 0.2:
            self.badge_fps.configure(text=f"FPS: {fps:.1f}", text_color="#22c55e")
        else:
            self.badge_fps.configure(text="FPS: —", text_color="#64748b")

        # Flash Wear Guard stats
        gs = self.guard.get_stats()
        self.lbl_flash.configure(
            text=f"NOR-флеш: {gs['daily_writes']}/{gs['max_daily_writes']} сегодня (всего: {gs['total_writes']})"
        )
        ok_m, msg_m = self.guard.can_write(manual=True)
        self.lbl_guard_detail.configure(
            text=f"• Записей в NOR-флеш сегодня: {gs['daily_writes']} / {gs['max_daily_writes']} (всего: {gs['total_writes']})\n"
                 f"• Статус ручной записи Stock Flash: {'Готов' if ok_m else msg_m}"
        )

        # Media labels
        if media.has_session:
            state_tag = "▶ Воспроизведение" if media.is_playing else "⏸ Пауза"
            self.lbl_media_app.configure(text=f"{state_tag} · {media.app_name}")
            self.lbl_media_title.configure(text=media.title or "Без названия")
            self.lbl_media_artist.configure(text=media.artist or "—")
            self.lbl_media_time.configure(text=f"{self._fmt_sec(media.position_sec)} / {self._fmt_sec(media.duration_sec)}")
            if media.cover_img is not None and id(media.cover_img) != self._last_cover_id:
                self._last_cover_id = id(media.cover_img)
                thumb = media.cover_img.resize((106, 106), Image.Resampling.LANCZOS)
                self._cover_ctk_img = ctk.CTkImage(light_image=thumb, dark_image=thumb, size=(106, 106))
                self.cover_label.configure(image=self._cover_ctk_img, text="")
        else:
            self.lbl_media_app.configure(text="Источник: нет активной сессии")
            self.lbl_media_title.configure(text="Нет активного трека")
            self.lbl_media_artist.configure(text="Запустите плеер или видео в браузере")
            self.lbl_media_time.configure(text="00:00 / 00:00")
            if self._last_cover_id is not None:
                self._last_cover_id = None
                self._cover_ctk_img = None
                self.cover_label.configure(image=None, text="Нет\nобложки")

        # Weather summary label
        if weather.ok:
            t_sign = "+" if round(weather.temp_c) > 0 else ""
            self.lbl_weather_summary.configure(
                text=f"{weather.city}: {t_sign}{round(weather.temp_c)}° · {weather.condition}",
                text_color="#38bdf8",
            )
        else:
            self.lbl_weather_summary.configure(
                text=weather.error or "Загрузка погоды...",
                text_color="#94a3b8",
            )

        # Rates summary label
        if rates.ok:
            usd_s = f"{rates.usd_rub:.2f}₽" if rates.usd_rub else "—"
            eur_s = f"{rates.eur_rub:.2f}₽" if rates.eur_rub else "—"
            btc_s = f"${rates.btc_usd:,.0f}" if rates.btc_usd else "—"
            eth_s = f"${rates.eth_usd:,.0f}" if rates.eth_usd else "—"
            self.lbl_rates_summary.configure(text=f"USD: {usd_s}  |  EUR: {eur_s}  |  BTC: {btc_s}  |  ETH: {eth_s}")
        else:
            self.lbl_rates_summary.configure(text=rates.error or "Загрузка курсов...")

        # Pomodoro summary label
        p_mode_ru = {
            "work": "ФОКУС",
            "short_break": "ПЕРЕРЫВ",
            "long_break": "ОТДЫХ",
            "stopwatch": "СЕКУНДОМЕР",
        }.get(str(pomo.mode).lower(), str(pomo.mode).upper())
        p_sec = pomo.elapsed_sec if str(pomo.mode).lower() == "stopwatch" else pomo.remaining_sec
        self.lbl_pomo_status.configure(
            text=f"{p_mode_ru} · {self._fmt_sec(p_sec)} · {'ИДЁТ' if pomo.running else 'ПАУЗА'} · Сессий: {pomo.completed_sessions}"
        )

        # Telemetry labels
        self.lbl_pc_cpu.configure(text=f"CPU: {tel.get('cpu_percent', 0.0):.1f}%")
        self.lbl_pc_ram.configure(
            text=f"RAM: {tel.get('ram_used_gb', 0.0):.1f} / {tel.get('ram_total_gb', 0.0):.1f} ГБ ({tel.get('ram_percent', 0.0):.0f}%)"
        )
        self.lbl_pc_disk.configure(
            text=f"SSD / Диск: {tel.get('disk_used_gb', 0.0):.0f} / {tel.get('disk_total_gb', 0.0):.0f} ГБ ({tel.get('disk_percent', 0.0):.0f}%)"
        )
        if tel.get("gpu_available"):
            self.lbl_pc_gpu.configure(
                text=f"GPU ({tel.get('gpu_name', 'NVIDIA')}): {tel.get('gpu_percent', 0.0):.0f}% · {tel.get('gpu_temp_c', 0.0):.0f}°C"
            )
        else:
            self.lbl_pc_gpu.configure(text="GPU: N/A (nvidia-smi не найден)")
        self.lbl_pc_net.configure(
            text=f"Сеть: ↓ {tel.get('net_down_kbps', 0.0):.1f} КБ/с | ↑ {tel.get('net_up_kbps', 0.0):.1f} КБ/с"
        )

    @staticmethod
    def _fmt_sec(sec: float) -> str:
        s = max(0, int(sec))
        m, s = divmod(s, 60)
        return f"{m:02d}:{s:02d}"

    def _set_log(self, msg: str) -> None:
        self.lbl_log.configure(text=msg)

    # ------------------------------------------------------------------
    # Hardware Actions: Time Sync, Probe, Release, Stock Uploads
    # ------------------------------------------------------------------

    def _on_sync_time(self) -> None:
        def _worker() -> None:
            ok, msg = self.device.sync_time()
            self._post_ui(lambda: self._set_log(msg if ok else f"Ошибка синхронизации: {msg}"))
        threading.Thread(target=_worker, daemon=True).start()

    def _on_probe_directgram(self) -> None:
        self._set_log("Проверка Direct-GRAM прошивки (04 93)...")

        def _worker() -> None:
            st = dict(self.device.detect_status())
            caps = self._probe_dg_capabilities() if st.get("usb_present") else {}
            patched = bool(caps.get("patched") or int(st.get("patched_version", 0)) > 0)
            bulk = bool(
                st.get("supports_bulk")
                and (caps.get("supports_bulk", True) if caps else True)
            )
            knob = bool(st.get("supports_knob") or caps.get("supports_knob")) if st.get("usb_present") else False
            batch = bool(st.get("supports_batch_rects") or caps.get("supports_batch_rects")) if st.get("usb_present") else False
            rle = bool(st.get("supports_rle") or caps.get("supports_rle")) if st.get("usb_present") else False
            if hasattr(self.streamer, "supports_bulk"):
                self.streamer.supports_bulk = bulk
            if hasattr(self.streamer, "supports_knob"):
                self.streamer.supports_knob = knob
            if hasattr(self.streamer, "supports_batch_rects"):
                self.streamer.supports_batch_rects = batch
            if hasattr(self.streamer, "supports_rle"):
                self.streamer.supports_rle = rle
            ver = caps.get("version") or (f"v{st.get('patched_version')}" if patched else "Stock")
            if not st.get("usb_present"):
                summary = "USB-клавиатура (0C45:800A) не подключена — для Direct-GRAM требуется USB-кабель."
                col = "#f87171"
            elif patched:
                if rle:
                    mode_s = "Direct-GRAM v2.2 (RLE + Batch + Роллер)"
                elif bulk and knob and batch:
                    mode_s = "Hybrid EP0 Batch + EP3 Bulk + Роллер-Меню (v2.1)"
                elif bulk and knob:
                    mode_s = "EP3 Bulk + Роллер-Меню (v2.1)"
                elif bulk:
                    mode_s = "EP3 Bulk (25–30 FPS)"
                elif knob:
                    mode_s = "EP0 Feature + Роллер-Меню"
                else:
                    mode_s = "EP0 Feature"
                summary = f"✓ Обнаружена прошивка Direct-GRAM ({ver}) · Режим: {mode_s} · Экран: {caps.get('width', 135)}×{caps.get('height', 240)}"
                col = "#22c55e"
            else:
                summary = "Обнаружена стоковая прошивка (Direct-GRAM не установлен). Прошейте S75_Pro_Firmware_patched_directgram.exe."
                col = "#fbbf24"
            st["supports_bulk"] = bulk
            st["supports_knob"] = knob
            st["supports_batch_rects"] = batch
            st["supports_rle"] = rle
            st["dg_version"] = str(ver)
            if patched and int(st.get("patched_version", 0)) == 0:
                st["patched_version"] = 2 if (bulk or knob or batch or rle) else 1
            self.kb_status = st
            self._dg_caps = caps
            self._post_ui(lambda: (self.lbl_dg_probe.configure(text=summary, text_color=col), self._set_log(summary)))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_release_screen(self) -> None:
        self._live_stream_user_disabled = True
        self.var_live_stream.set(False)
        self.knob_menu.close()
        if hasattr(self.knob_menu, "in_knob_game"):
            self.knob_menu.in_knob_game = False
        if self._knob_launched_game:
            self._set_game_capture(False, quiet=True)
            self._knob_launched_game = False
        self._gui_knob_game_mode = False
        self._suppress_knob_menu_open = False
        self._suppress_knob_menu_until = 0.0
        self._saved_mode_before_knob_game = None
        self._last_knob_menu_mode = False
        with self._stream_lock:
            self._live_stream_ui_enabled = False
            self._stream_want_active = False
            self._stream_pending_img = None
            self._direct_gram_active = False
            self._pending_knob_set_mode = None
            self._worker_last_menu_mode = False
            self._stream_frame_times.clear()
        self._stream_wakeup.set()
        self._update_tray_menu()

        def _worker() -> None:
            with self._stream_hw_lock:
                if getattr(self.streamer, "supports_knob", False):
                    try:
                        _call_streamer_method(self.streamer, "poll_knob", self.device, set_mode=0)
                    except Exception:
                        pass
                ok = self._do_release()
                with self._stream_lock:
                    self._direct_gram_active = False
                    self._worker_last_menu_mode = False
                    self._stream_frame_times.clear()
            msg = "Экран возвращён в стоковый режим (04 92 00)." if ok else "Не удалось отправить 04 92 00 (проверьте USB)."
            self._post_ui(lambda: self._set_log(msg))

        threading.Thread(target=_worker, daemon=True).start()

    def _run_stock_upload(
        self,
        reason: str,
        start_msg: str,
        build_frames: Callable[[], list[tuple[bytes, int]]],
        manual: bool = True,
    ) -> None:
        if self._upload_busy:
            self._set_log("Дождитесь завершения текущей загрузки на экран.")
            return
        self._upload_busy = True
        self.progress.set(0.0)
        self._set_log(start_msg)
        swap = bool(self.var_swap_bytes.get())

        with self._stream_lock:
            need_release = bool(
                self._direct_gram_active
                or getattr(self.streamer, "_takeover_active", False)
            )
            if need_release:
                self._live_stream_ui_enabled = False
                self._stream_want_active = False
                self._stream_pending_img = None
                self._direct_gram_active = False
                self._worker_last_menu_mode = False
                self._stream_frame_times.clear()
        if need_release:
            self.var_live_stream.set(False)
            self._stream_wakeup.set()
            self._update_tray_menu()

        def _worker() -> None:
            try:
                if need_release:
                    with self._stream_hw_lock:
                        self._do_release()
                frames = build_frames()
                ok, msg = self.device.upload_screen_stock(
                    frames,
                    self.guard,
                    manual=manual,
                    swap_bytes=swap,
                    progress_cb=lambda c, t: self._post_ui(lambda v=c / max(1, t): self.progress.set(v)),
                    reason=reason,
                )
                self._post_ui(lambda: self._set_log(msg if ok else f"Загрузка отменена: {msg}"))
            except Exception as exc:
                self._post_ui(lambda e=exc: self._set_log(f"Ошибка загрузки: {e}"))
            finally:
                self._upload_busy = False

        threading.Thread(target=_worker, daemon=True).start()

    def _push_player_async(self, manual: bool = True) -> None:
        media = self.media_mon.get_state()
        st = dict(self.kb_status)
        anim = "Анимация" in self.var_player_mode.get()
        n_frames = 12 if anim else 1
        self._run_stock_upload(
            reason="player",
            start_msg="Подготовка кадров плеера и загрузка в Stock Flash...",
            build_frames=lambda: self.renderer.render_player_stock_loop(media, st, num_frames=n_frames, delay_ms=80),
            manual=manual,
        )

    def _push_telemetry_async(self, manual: bool = True) -> None:
        tel = self.tel_mon.get_telemetry()
        st = dict(self.kb_status)
        self._run_stock_upload(
            reason="telemetry",
            start_msg="Отправка телеметрии ПК в Stock Flash...",
            build_frames=lambda: self.renderer.render_telemetry_stock_loop(tel, st, num_frames=8, delay_ms=120),
            manual=manual,
        )

    def _push_weather_async(self, manual: bool = True) -> None:
        weather = self.weather_mon.get_snapshot()
        self._run_stock_upload(
            reason="weather",
            start_msg="Отправка виджета погоды в Stock Flash...",
            build_frames=lambda: self.renderer.render_weather_loop_frames(weather, frames=4),
            manual=manual,
        )

    def _push_rates_async(self, manual: bool = True) -> None:
        rates = self.rates_mon.get_snapshot()
        weather = self.weather_mon.get_snapshot()
        bat = self.kb_status.get("battery")
        self._run_stock_upload(
            reason="clock_rates",
            start_msg="Отправка Часов и Курсов в Stock Flash...",
            build_frames=lambda: self.renderer.render_clock_rates_loop_frames(rates, battery=bat, weather=weather, frames=4),
            manual=manual,
        )

    def _push_custom_media_async(self, manual: bool = True) -> None:
        if not self.gif_player.has_media():
            self._set_log("Сначала выберите GIF или изображение.")
            return
        frame = self.gif_player.get_current_frame()
        if frame is None:
            self._set_log("Нет кадра для загрузки.")
            return
        self._run_stock_upload(
            reason="custom_media",
            start_msg=f"Загрузка {self.gif_player.filename()} в Stock Flash...",
            build_frames=lambda: [(image_to_rgb565(frame), 120)],
            manual=manual,
        )

    # ------------------------------------------------------------------
    # External Driver / Firmware Tools
    # ------------------------------------------------------------------

    def _launch_portable_driver(self) -> None:
        if not PORTABLE_DRIVER_EXE.exists():
            self._set_log("Портативный драйвер не найден.")
            return
        try:
            tk = subprocess.run(
                ["taskkill", "/F", "/IM", "DeviceDriver.exe"],
                capture_output=True,
                text=True,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
            if tk.returncode not in (0, 128):
                self._set_log("Внимание: старый DeviceDriver.exe не удалось закрыть (возможно, запущен от администратора).")
            subprocess.Popen([str(PORTABLE_DRIVER_EXE)], cwd=str(PORTABLE_DRIVER_EXE.parent))
            if tk.returncode in (0, 128):
                self._set_log("Запущен S75Pro Driver с фиксом 2.4G (05AC:024F)!")
        except Exception as exc:
            self._set_log(f"Ошибка запуска драйвера: {exc}")

    def _apply_program_files_uac(self) -> None:
        if not FIX_BAT_PATH.exists():
            self._set_log("Скрипт apply_24g_fix_program_files.bat не найден.")
            return
        try:
            subprocess.Popen(["cmd", "/c", str(FIX_BAT_PATH)], cwd=str(PROJECT_ROOT))
            self.after(
                3000,
                lambda: (None if self._closing else self.lbl_cfg_status.configure(text=self._get_config_fix_summary())),
            )
            self._set_log("Запрошено подтверждение UAC для обновления Program Files\\S75Pro\\config.xml.")
        except Exception as exc:
            self._set_log(f"Ошибка запуска фикса UAC: {exc}")

    def _on_pick_firmware_exe(self) -> None:
        path = filedialog.askopenfilename(
            title="Выберите официальный S75 Pro Firmware / Reset (.exe или .zip)",
            filetypes=[("Firmware Packages", "*.exe *.zip"), ("All files", "*.*")],
        )
        if not path:
            return
        self.txt_fw_log.delete("1.0", "end")
        self.txt_fw_log.insert("end", f"Анализ: {path}\n")

        def _worker() -> None:
            try:
                fw_sha = _inspect_firmware_sha256(path)
                use_verified = bool(fw_sha and fw_sha == VERIFIED_V103_SHA256.lower())
                res = analyze_and_build_flasher(
                    path,
                    str(PATCHED_OUT_DIR),
                    use_verified_profile=use_verified,
                    allow_dry_run_without_toolchain=True,
                )
                rep = res.get("report")
                tc = res.get("toolchain")
                lines = [
                    f"Статус          : {res.get('status')}",
                    f"Профиль         : {'verified_v103 (auto SHA-256 match)' if use_verified else 'analysis-only'}",
                    f"Модель          : {getattr(rep, 'model_match', '—')}",
                    f"Безопасно S75Pro: {getattr(rep, 'is_safe_s75pro', False)}",
                    f"Бэкап-оригинал  : {res.get('backup_exe_path')}",
                    f"Заголовок addrs : {res.get('addrs_header_path')}",
                    f"Собранный флешер: {res.get('patched_exe_path') or 'Нет (нужен verified hook_addr и arm-none-eabi-gcc)'}",
                    f"Тулчейн         : {getattr(tc, 'message', '')}",
                ]
                txt = "\n".join(lines) + "\n"
            except Exception as exc:
                txt = f"Ошибка анализа/сборки: {exc}\n"
            self._post_ui(
                lambda t=txt: (
                    self.txt_fw_log.insert("end", t),
                    self.lbl_fw_files.configure(text=self._get_firmware_files_summary()),
                )
            )

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Close-to-Tray & Graceful Shutdown
    # ------------------------------------------------------------------

    def _on_window_close_requested(self) -> None:
        tray = getattr(self, "tray", None)
        close_var = getattr(self, "var_close_to_tray", None)
        close_to_tray = bool(close_var.get()) if close_var is not None else False
        if tray is not None and tray.running and close_to_tray:
            key_hook = getattr(self, "key_hook", None)
            if bool(key_hook is not None and getattr(key_hook, "enabled", False)) or bool(
                getattr(self, "_gui_knob_game_mode", False)
            ):
                try:
                    self._set_game_capture(False, quiet=True, from_gui=True)
                except Exception:
                    pass
            self._is_hidden_in_tray = True
            try:
                self.withdraw()
            except Exception:
                self._is_hidden_in_tray = False
                self._quit_app()
                return
            self._set_log("Приложение свёрнуто в системный трей (справа внизу Windows). Клик по иконке — открыть.")
            return
        self._quit_app()

    def _quit_app(self) -> None:
        if getattr(self, "_closing", False):
            return
        self._closing = True
        self._is_hidden_in_tray = False
        try:
            with self._stream_lock:
                self._live_stream_ui_enabled = False
                self._stream_want_active = False
                self._stream_pending_img = None
        except Exception:
            pass
        self._stop_event.set()
        self._stream_wakeup.set()
        tray = getattr(self, "tray", None)
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        self._close_single_instance_wakeup_event()
        try:
            self.key_hook.stop()
        except Exception:
            pass
        for thr, tout in (
            (getattr(self, "_stream_thread", None), 1.2),
            (getattr(self, "_status_thread", None), 0.5),
            (getattr(self, "_mirror_thread", None), 0.5),
        ):
            if thr is None:
                continue
            try:
                if thr.is_alive():
                    thr.join(timeout=tout)
            except Exception:
                pass
        # Always restore keyboard stock screen (and return roller to Volume mode) if takeover was active
        try:
            with self._stream_lock:
                dg_active = self._direct_gram_active
            if dg_active or getattr(self.streamer, "_takeover_active", False):
                with self._stream_hw_lock:
                    if getattr(self.streamer, "supports_knob", False) and (
                        self.knob_menu.active or self._last_knob_menu_mode or self._gui_knob_game_mode
                    ):
                        try:
                            _call_streamer_method(self.streamer, "poll_knob", self.device, set_mode=0)
                        except Exception:
                            pass
                    self._do_release()
                with self._stream_lock:
                    self._direct_gram_active = False
                    self._worker_last_menu_mode = False
                    self._stream_frame_times.clear()
        except Exception:
            pass
        for mon in (self.media_mon, self.tel_mon, self.weather_mon, self.rates_mon):
            stop_fn = getattr(mon, "stop", None)
            if callable(stop_fn):
                try:
                    stop_fn()
                except Exception:
                    pass
        try:
            self.device.close()
        except Exception:
            pass
        if getattr(self, "_winmm_timer_active", False) and sys.platform == "win32":
            try:
                ctypes.windll.winmm.timeEndPeriod(1)
            except Exception:
                pass
            self._winmm_timer_active = False
        try:
            self.destroy()
        except Exception:
            pass

    def _on_close(self) -> None:
        """Full shutdown alias kept for existing callers and tests."""
        self._quit_app()


def run_gui(start_minimized: bool = False) -> int:
    """Launch the CustomTkinter GUI hub."""
    _set_windows_app_user_model_id()
    app = AulaS75HubApp(start_minimized=start_minimized)
    app.mainloop()
    return 0
