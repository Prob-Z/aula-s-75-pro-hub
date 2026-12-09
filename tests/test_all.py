"""Comprehensive unit and integration tests for AULA S75 Pro Hub."""

from __future__ import annotations

import datetime
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from aula_hub.autostart import get_autostart_command
from aula_hub.direct_gram import (
    DirectGramStreamer,
    SCREEN_H,
    SCREEN_W,
    decode_rle_rgb565,
    encode_rle_rgb565,
)
from aula_hub.casino import CasinoBank
from aula_hub.flash_guard import FlashWearGuard
from aula_hub.games import ARCADE_GAME_KEYS, CASINO_GAME_KEYS, GAME_REGISTRY
from aula_hub.hid_transport import (
    CHUNK_SIZE,
    HEAD_LEN,
    _parse_direct_gram_info,
    build_screen_blob,
    build_time_payload,
    build_wired_time_packets,
    dongle_frame,
    dongle_short,
    encode_rgb565,
)
from aula_hub.knob_menu import KnobMenuController, MenuAction
from aula_hub.media_telemetry import MediaState
from aula_hub.renderer import ScreenRenderer
from firmware_patcher.s75_build_flasher import check_arm_toolchain, splice_thumb_bl
from firmware_patcher.s75_fw_analyzer import analyze_firmware_bytes


class TestProtocolAndFlashGuard(unittest.TestCase):
    def test_dongle_frame_and_time_sync_checksum(self) -> None:
        dt = datetime.datetime(2026, 11, 7, 13, 5, 9)  # Saturday -> Sunday=0 => 6
        p = build_time_payload(dt, slot=1)
        self.assertEqual(len(p), 64)
        self.assertEqual(p[:11], bytes([0, 1, 0x5A, 26, 11, 7, 13, 5, 9, 0, 6]))
        self.assertEqual(p[62:64], b"\xAA\x55")

        wired = build_wired_time_packets(dt, slot=1)
        self.assertEqual(len(wired), 4)
        self.assertEqual(wired[0][:2], b"\x04\x18")
        self.assertEqual(wired[1][:2], b"\x04\x28")
        self.assertEqual(wired[1][8], 1)
        self.assertEqual(wired[2], p)
        self.assertEqual(wired[3][:2], b"\x04\x02")

        df = dongle_short(0x0C, p)
        self.assertEqual(len(df), 32)
        self.assertEqual(df[0], 0x0C)
        self.assertEqual(df[1], 0x10)
        self.assertEqual(df[2], 0x00)
        self.assertEqual(df[3:17], p[:14])
        self.assertEqual(df[17:19], b"\xAA\x55")
        self.assertEqual(df[31], sum(df[:31]) & 0xFF)

    def test_screen_blob_rgb888_and_rgb565_padding(self) -> None:
        # Pure red pixel (255, 0, 0) -> 0xF800
        rgb888 = bytes([255, 0, 0] * (SCREEN_W * SCREEN_H))
        enc_le = encode_rgb565(rgb888, swap_bytes=False)
        enc_be = encode_rgb565(rgb888, swap_bytes=True)
        self.assertEqual(len(enc_le), 64800)
        self.assertEqual(enc_le[:2], b"\x00\xF8")
        self.assertEqual(enc_be[:2], b"\xF8\x00")

        blob1, chunks1 = build_screen_blob([(rgb888, 100)], swap_bytes=False)
        blob2, chunks2 = build_screen_blob([(enc_le, 100)], swap_bytes=False)
        self.assertEqual(blob1, blob2)
        self.assertEqual(chunks1, chunks2)
        self.assertEqual(len(blob1), chunks1 * CHUNK_SIZE)
        self.assertEqual(blob1[0], 1)
        self.assertEqual(blob1[1], 50)  # 100ms / 2
        self.assertEqual(blob1[HEAD_LEN : HEAD_LEN + 2], b"\x00\xF8")

    def test_flash_wear_guard_limits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stats_path = Path(td) / "stats.json"
            now = 1_700_000_000.0
            with patch("aula_hub.flash_guard.time.time", return_value=now):
                g = FlashWearGuard(
                    stats_path=stats_path,
                    min_auto_interval_sec=45.0,
                    min_manual_interval_sec=5.0,
                    max_daily_writes=2,
                )
                ok, _ = g.can_write(manual=False)
                self.assertTrue(ok)
                g.record_write(16, "test1")

            with patch("aula_hub.flash_guard.time.time", return_value=now + 2.0):
                ok_m, _ = g.can_write(manual=True)
                self.assertFalse(ok_m)

            with patch("aula_hub.flash_guard.time.time", return_value=now + 6.0):
                ok_m, _ = g.can_write(manual=True)
                ok_a, _ = g.can_write(manual=False)
                self.assertTrue(ok_m)
                self.assertFalse(ok_a)
                g.record_write(16, "test2")

            with patch("aula_hub.flash_guard.time.time", return_value=now + 100.0):
                ok_cap, msg = g.can_write(manual=True)
                self.assertFalse(ok_cap)
                self.assertIn("cap", msg.lower())


class TestDirectGramAndRenderer(unittest.TestCase):
    @staticmethod
    def _apply_packets(grid: list[int], packets: list[bytes]) -> list[int]:
        out = list(grid)
        for pkt in packets:
            cmd = pkt[1]
            if cmd == 0x90:
                x0, y0, x1, y1, ch, cl = pkt[2:8]
                assert 0 <= x0 <= x1 < SCREEN_W
                assert 0 <= y0 <= y1 < SCREEN_H
                col = (ch << 8) | cl
                for yy in range(y0, y1 + 1):
                    off = yy * SCREEN_W
                    for xx in range(x0, x1 + 1):
                        out[off + xx] = col
            elif cmd == 0x91:
                x, y, n = pkt[2:5]
                assert 0 <= y < SCREEN_H
                assert 1 <= n <= 28 and x + n <= SCREEN_W
                off = y * SCREEN_W
                for i in range(n):
                    ch, cl = pkt[5 + i * 2], pkt[6 + i * 2]
                    out[off + x + i] = (ch << 8) | cl
        return out

    def test_direct_gram_diff_reconstruction(self) -> None:
        img1 = Image.new("RGB", (SCREEN_W, SCREEN_H), (10, 20, 30))
        img2 = Image.new("RGB", (SCREEN_W, SCREEN_H), (10, 20, 30))
        # Draw a solid colored block + gradient strip
        for y in range(40, 80):
            for x in range(20, 60):
                img2.putpixel((x, y), (255, 0, 128))
        for x in range(0, SCREEN_W):
            img2.putpixel((x, 200), ((x * 2) % 256, 120, 240))

        g1 = DirectGramStreamer.image_to_be565_grid(img1)
        g2 = DirectGramStreamer.image_to_be565_grid(img2)
        pkts = DirectGramStreamer.diff_packets(g1, g2)
        self.assertGreater(len(pkts), 0)
        reconstructed = self._apply_packets(g1, pkts)
        self.assertEqual(reconstructed, g2)

    def test_renderer_cyrillic_and_telemetry(self) -> None:
        r = ScreenRenderer()
        media = MediaState(
            has_session=True,
            app_name="Spotify",
            title="Кириллический Длинный Трек — Test Track Name",
            artist="Исполнитель",
            is_playing=True,
            position_sec=42.0,
            duration_sec=185.0,
            cover_img=Image.new("RGB", (64, 64), (200, 40, 90)),
            track_key="k1",
        )
        kb = {"connected": True, "link": "usb", "battery": 88}
        img = r.render_player(media, kb, tick=5)
        self.assertEqual(img.size, (135, 240))
        self.assertEqual(img.mode, "RGB")

        loop = r.render_player_stock_loop(media, kb, num_frames=4, delay_ms=80)
        self.assertEqual(len(loop), 4)
        self.assertEqual(len(loop[0][0]), 64800)

        tel = {
            "cpu_percent": 37.5,
            "cpu_history": [15, 25, 37.5],
            "ram_percent": 52.0,
            "ram_used_gb": 16.6,
            "ram_total_gb": 32.0,
            "disk_percent": 61.0,
            "disk_used_gb": 500.0,
            "disk_total_gb": 930.0,
            "net_down_kbps": 1200.0,
            "net_up_kbps": 140.0,
            "gpu_available": True,
            "gpu_percent": 44.0,
            "gpu_temp_c": 58.0,
            "gpu_name": "RTX 4060",
        }
        tel_img = r.render_telemetry(tel, kb, tick=2)
        self.assertEqual(tel_img.size, (135, 240))


class TestGamesAndFirmwareAnalyzer(unittest.TestCase):
    def test_all_ten_games(self) -> None:
        expected_arcade = {
            "roller_pong",
            "arkanoid",
            "tetris",
            "snake",
            "2048",
            "invaders",
        }
        expected_casino = {
            "casino_slots",
            "casino_roulette",
            "casino_dice",
            "casino_blackjack",
        }
        self.assertNotIn("flappy", GAME_REGISTRY)
        self.assertNotIn("flappy", ARCADE_GAME_KEYS)
        self.assertEqual(set(GAME_REGISTRY.keys()), expected_arcade | expected_casino)
        self.assertEqual(len(GAME_REGISTRY), 10)
        self.assertEqual(len(ARCADE_GAME_KEYS), 6)
        self.assertEqual(len(CASINO_GAME_KEYS), 4)
        self.assertEqual(set(ARCADE_GAME_KEYS), expected_arcade)
        self.assertEqual(set(CASINO_GAME_KEYS), expected_casino)

        with tempfile.TemporaryDirectory() as td:
            tmp_bank = CasinoBank(stats_path=Path(td) / "casino_stats.json")
            self.assertEqual(tmp_bank.balance, CasinoBank.STARTING_BALANCE)

            for key, cls in GAME_REGISTRY.items():
                game = cls(bank=tmp_bank) if key in expected_casino else cls()
                self.assertIsInstance(game.supports_roller, bool, msg=f"Missing supports_roller in {key}")
                if key in expected_casino:
                    self.assertTrue(game.supports_roller, msg=f"Casino game {key} must support roller")
                    self.assertGreater(game.bank.balance, 0, msg=f"Non-positive chip balance in {key}")
                    self.assertEqual(game.score, game.bank.balance)

                for action in ("left", "right", "up", "down", "space", "z"):
                    game.handle_key(action)
                    game.update(1.0 / 30.0)
                game.on_roller(+1)
                game.update(1.0 / 30.0)
                game.on_roller(-1)
                game.update(1.0 / 30.0)
                game.on_roller_click()
                for _ in range(25 if key in expected_casino else 1):
                    game.update(1.0 / 30.0)
                frame = game.render()
                self.assertEqual(frame.size, (135, 240), msg=f"Bad frame size in {key}")
                self.assertEqual(frame.mode, "RGB", msg=f"Bad mode in {key}")
                if key in expected_casino:
                    self.assertGreaterEqual(game.bank.balance, 0, msg=f"Negative chip balance in {key}")
                game.handle_key("r")
                self.assertFalse(game.game_over)
        self.assertTrue(GAME_REGISTRY["roller_pong"]().supports_roller)

    def test_knob_menu_navigation_and_russian_render(self) -> None:
        menu = KnobMenuController()
        self.assertFalse(menu.active)

        menu.open("main")
        self.assertTrue(menu.active)
        self.assertEqual(menu.submenu, "main")
        self.assertEqual(menu.selected_idx, 0)

        # Wrap-around check: ccw from 0 goes to last item ("Закрыть меню"), cw returns to 0
        self.assertEqual(menu.on_event("ccw"), MenuAction("none"))
        self.assertGreater(menu.selected_idx, 0)
        self.assertEqual(menu.on_event("cw"), MenuAction("none"))
        self.assertEqual(menu.selected_idx, 0)

        img_main = menu.render(active_mode="player", carousel_on=False, battery=85)
        self.assertEqual(img_main.size, (135, 240))
        self.assertEqual(img_main.mode, "RGB")

        # Navigate to Games submenu (index 2: "Игры  >") and launch roller_pong
        for _ in range(2):
            self.assertEqual(menu.on_event("cw"), MenuAction("none"))
        self.assertEqual(menu.on_event("press"), MenuAction("none"))
        self.assertEqual(menu.submenu, "games")
        self.assertEqual(menu.selected_idx, 0)

        img_games = menu.render(active_mode="player", carousel_on=False, battery=85)
        self.assertEqual(img_games.size, (135, 240))
        self.assertEqual(img_games.mode, "RGB")

        act_game = menu.on_event("press")
        self.assertEqual(act_game, MenuAction("start_game", "roller_pong"))
        self.assertFalse(menu.active)
        self.assertTrue(menu.in_knob_game)

        # Navigate to Casino submenu (index 3: "Казино  >") and launch casino_slots
        menu.open("main")
        for _ in range(3):
            self.assertEqual(menu.on_event("cw"), MenuAction("none"))
        self.assertEqual(menu.on_event("press"), MenuAction("none"))
        self.assertEqual(menu.submenu, "casino")
        self.assertEqual(menu.selected_idx, 0)

        img_casino = menu.render(active_mode="player", carousel_on=False, battery=90)
        self.assertEqual(img_casino.size, (135, 240))
        self.assertEqual(img_casino.mode, "RGB")

        act_casino = menu.on_event("press")
        self.assertEqual(act_casino, MenuAction("start_game", "casino_slots"))
        self.assertFalse(menu.active)
        self.assertTrue(menu.in_knob_game)
        self.assertEqual(menu.submenu, "casino")

        # Verify Games & Casino sit near top of main menu, far away from "Экран ПК"
        menu.open("main")
        main_items = menu._get_items()
        labels = [it.label for it in main_items]
        self.assertEqual(labels[2], "Игры  >")
        self.assertEqual(labels[3], "Казино  >")
        self.assertGreater(labels.index("Экран ПК") - labels.index("Казино  >"), 4)

        # Open casino directly, navigate to "< Назад" and verify return to main
        menu.open("casino")
        menu.on_event("ccw")  # "< Назад"
        self.assertEqual(menu.on_event("press"), MenuAction("none"))
        self.assertEqual(menu.submenu, "main")

        # Navigate into Settings submenu and verify toggle_carousel / sync_time / release_stock / back
        menu.open("main")
        menu.on_event("ccw")  # exit_menu
        menu.on_event("ccw")  # settings submenu
        self.assertEqual(menu.on_event("press"), MenuAction("none"))
        self.assertEqual(menu.submenu, "settings")
        self.assertEqual(menu.selected_idx, 0)

        img_settings = menu.render(active_mode="weather", carousel_on=True, battery=64)
        self.assertEqual(img_settings.size, (135, 240))
        self.assertEqual(img_settings.mode, "RGB")

        self.assertEqual(menu.on_event("press", carousel_on=False), MenuAction("toggle_carousel"))
        self.assertTrue(menu.active)
        menu.on_event("cw")
        self.assertEqual(menu.on_event("press"), MenuAction("sync_time"))
        menu.on_event("cw")
        self.assertEqual(menu.on_event("press"), MenuAction("release_stock"))
        self.assertFalse(menu.active)

        menu.open("settings")
        menu.on_event("ccw")  # "< Назад"
        self.assertEqual(menu.on_event("press"), MenuAction("none"))
        self.assertEqual(menu.submenu, "main")

    def test_gui_play_roller_game_does_not_open_menu_or_switch_tab(self) -> None:
        import threading
        from aula_hub.gui import AulaS75HubApp, GAME_LABELS, TAB_GAMES, TAB_PC

        class _FakeTabs:
            def __init__(self, cur: str) -> None:
                self.cur = cur
                self.history: list[str] = [cur]

            def get(self) -> str:
                return self.cur

            def set(self, val: str) -> None:
                self.cur = val
                self.history.append(val)

        class _FakeVar:
            def __init__(self, val: object) -> None:
                self._val = val

            def get(self) -> object:
                return self._val

            def set(self, val: object) -> None:
                self._val = val

        class _FakeBtn:
            def __init__(self) -> None:
                self.cfg: dict[str, object] = {}

            def configure(self, **kw: object) -> None:
                self.cfg.update(kw)

        class _FakeKeyHook:
            def __init__(self) -> None:
                self.enabled = False

            def set_enabled(self, val: bool) -> None:
                self.enabled = bool(val)

        class _FakeStreamer:
            supports_knob = True

        class _FakeRollerGame:
            supports_roller = True

            def __init__(self) -> None:
                self.deltas: list[int] = []
                self.clicks = 0

            def on_roller(self, d: int) -> None:
                self.deltas.append(d)

            def on_roller_click(self) -> None:
                self.clicks += 1

        class _FakeNonRollerGame:
            supports_roller = False

        app = AulaS75HubApp.__new__(AulaS75HubApp)
        app._closing = False
        app.tabs = _FakeTabs(TAB_GAMES)
        app.var_game = _FakeVar(GAME_LABELS["roller_pong"])
        app.var_carousel_enabled = _FakeVar(False)
        app.var_visualizer_mode = _FakeVar(False)
        app.var_widget_mode = _FakeVar("")
        app.var_pc_submode = _FakeVar("")
        app.var_mirror_enabled = _FakeVar(False)
        app.btn_capture = _FakeBtn()
        app.lbl_log = _FakeBtn()
        app.key_hook = _FakeKeyHook()
        app.streamer = _FakeStreamer()
        app.knob_menu = KnobMenuController()
        app._stream_lock = threading.Lock()
        app._stream_wakeup = threading.Event()
        app._pending_knob_set_mode = None
        app._last_knob_menu_mode = False
        app._knob_launched_game = True  # Stale state from an earlier knob game
        app._knob_game_return_submenu = "games"
        app._gui_knob_game_mode = False
        app._suppress_knob_menu_open = False
        app._saved_mode_before_knob_game = {"tab": TAB_PC}  # Must NOT jump back to TAB_PC!
        app._knob_fast_poll_hint = False
        app._game_keys = ["roller_pong", "tetris"]
        roller_game = _FakeRollerGame()
        app._games = {"roller_pong": roller_game, "tetris": _FakeNonRollerGame()}
        app._active_game_key = "roller_pong"
        app.focus_set = lambda: None  # type: ignore[method-assign]
        app._sync_mirror_state = lambda: None  # type: ignore[method-assign]

        # 1. Click GUI "▶ Играть" for a roller game -> arms roller without opening menu or leaving TAB_GAMES
        app._toggle_game_capture()
        self.assertTrue(app.key_hook.enabled)
        self.assertFalse(app._knob_launched_game)
        self.assertIsNone(app._saved_mode_before_knob_game)
        self.assertTrue(app._gui_knob_game_mode)
        self.assertTrue(app._suppress_knob_menu_open)
        self.assertEqual(app._pending_knob_set_mode, 1)
        self.assertFalse(app.knob_menu.active)
        self.assertEqual(app.tabs.get(), TAB_GAMES)

        # 2. Firmware confirms menu_mode=True -> suppressed so menu stays closed & roller drives the game!
        app._handle_knob_state_ui(True, ["cw", "ccw", "press"])
        self.assertFalse(app.knob_menu.active)
        self.assertFalse(app._suppress_knob_menu_open)
        self.assertEqual(app.tabs.get(), TAB_GAMES)
        self.assertEqual(roller_game.deltas, [1, -1])
        self.assertEqual(roller_game.clicks, 1)

        # 3. Switching to non-roller game while playing disables roller mode, staying on TAB_GAMES
        app._pending_knob_set_mode = None
        app._select_game_direct("tetris", GAME_LABELS["tetris"])
        self.assertFalse(app._gui_knob_game_mode)
        self.assertEqual(app._pending_knob_set_mode, 0)
        self.assertEqual(app.tabs.get(), TAB_GAMES)

        # Simulate hardware ACK back to volume mode (menu_mode=False) -> stays on TAB_GAMES!
        app._handle_knob_state_ui(False, [])
        self.assertEqual(app.tabs.get(), TAB_GAMES)

        # 4. Switch back to roller_pong -> re-arms roller mode with suppression, stays on TAB_GAMES
        app._pending_knob_set_mode = None
        app._select_game_direct("roller_pong", GAME_LABELS["roller_pong"])
        self.assertTrue(app._gui_knob_game_mode)
        self.assertTrue(app._suppress_knob_menu_open)
        self.assertEqual(app._pending_knob_set_mode, 1)
        app._handle_knob_state_ui(True, [])
        self.assertFalse(app.knob_menu.active)

        # 5. User presses Fn+Roller to exit roller mode during GUI game -> stays on TAB_GAMES (never TAB_PC!)
        app._handle_knob_state_ui(False, [])
        self.assertFalse(app._gui_knob_game_mode)
        self.assertEqual(app.tabs.get(), TAB_GAMES)

        # 6. Re-enable and press Esc -> requests set_mode(0) and stays on TAB_GAMES
        app._toggle_game_capture()  # stop (key_hook was still enabled)
        app._toggle_game_capture()  # start again
        app._handle_knob_state_ui(True, [])
        app._pending_knob_set_mode = None
        app.key_hook.set_enabled(False)
        app._handle_escape_ui()
        self.assertFalse(app._gui_knob_game_mode)
        self.assertEqual(app._pending_knob_set_mode, 0)
        self.assertEqual(app.tabs.get(), TAB_GAMES)
        self.assertNotIn(TAB_PC, app.tabs.history)

    def test_direct_gram_hybrid_ep0_vs_ep3_bulk_and_cache_sync(self) -> None:
        class MockHybridDevice:
            def __init__(self) -> None:
                self.bulk_calls: list[tuple[bytes, list[bytes]]] = []
                self.ep0_batches: list[list[bytes]] = []
                self.xfer_calls: list[bytes] = []

            def send_bulk_gram_band(
                self, start_pkt: bytes, chunks: list[bytes], ack_timeout_ms: int = 300
            ) -> tuple[bool, bool]:
                self.bulk_calls.append((start_pkt, list(chunks)))
                return True, False

            def send_fast_feature_batch(self, packets: list[bytes], delay: float = 0.002) -> bool:
                self.ep0_batches.append(list(packets))
                return True

            def xfer_feature(
                self, pkt: bytes, delay: float = 0.005, retries: int = 3
            ) -> tuple[bool, bytes]:
                self.xfer_calls.append(bytes(pkt))
                return True, b"\x00" + bytes(pkt[:64])

        dev = MockHybridDevice()
        streamer = DirectGramStreamer(dev)
        streamer.supports_bulk = True

        # 1. Full-screen rich frame -> picks EP3 Bulk and keeps _prev_rgb & _prev_grid in sync
        img1 = Image.new("RGB", (SCREEN_W, SCREEN_H))
        px1 = img1.load()
        for y in range(SCREEN_H):
            for x in range(SCREEN_W):
                px1[x, y] = ((x * 5) & 0xFF, (y * 3) & 0xFF, ((x + y) * 2) & 0xFF)

        ok1, cnt1 = streamer.stream_frame(img1, force_full=True)
        self.assertTrue(ok1)
        self.assertGreater(cnt1, 0)
        self.assertEqual(len(dev.bulk_calls), 1)
        self.assertEqual(len(dev.ep0_batches), 0)
        self.assertEqual(streamer._prev_rgb, img1.tobytes())
        self.assertEqual(streamer._prev_grid, DirectGramStreamer.image_to_be565_grid(img1))

        # 2. Small dirty rect update -> picks fast EP0 over EP3 Bulk and keeps both caches in sync
        img2 = img1.copy()
        for y in range(110, 118):
            for x in range(60, 68):
                img2.putpixel((x, y), (0, 255, 255))
        dev.bulk_calls.clear()
        dev.ep0_batches.clear()
        dev.xfer_calls.clear()

        ok2, cnt2 = streamer.stream_frame(img2)
        self.assertTrue(ok2)
        self.assertGreater(cnt2, 0)
        self.assertEqual(len(dev.bulk_calls), 0, "Small dirty rect should pick fast EP0 instead of EP3 Bulk")
        self.assertGreater(len(dev.ep0_batches) + len(dev.xfer_calls), 0)
        self.assertEqual(streamer._prev_rgb, img2.tobytes())
        self.assertEqual(streamer._prev_grid, DirectGramStreamer.image_to_be565_grid(img2))

        # 3. Full-screen rich change -> picks EP3 Bulk and keeps both caches in sync
        img3 = Image.new("RGB", (SCREEN_W, SCREEN_H))
        px3 = img3.load()
        for y in range(SCREEN_H):
            for x in range(SCREEN_W):
                px3[x, y] = ((x * 11 + 40) & 0xFF, (y * 7 + 80) & 0xFF, ((x ^ y) * 3) & 0xFF)
        dev.bulk_calls.clear()
        dev.ep0_batches.clear()
        dev.xfer_calls.clear()

        ok3, cnt3 = streamer.stream_frame(img3)
        self.assertTrue(ok3)
        self.assertGreater(cnt3, 0)
        self.assertEqual(len(dev.bulk_calls), 1, "Full-screen rich frame should pick EP3 Bulk")
        self.assertEqual(streamer._prev_rgb, img3.tobytes())
        self.assertEqual(streamer._prev_grid, DirectGramStreamer.image_to_be565_grid(img3))

        # 4. Identical frame -> 0 packets sent
        dev.bulk_calls.clear()
        dev.ep0_batches.clear()
        dev.xfer_calls.clear()
        ok4, cnt4 = streamer.stream_frame(img3)
        self.assertTrue(ok4)
        self.assertEqual(cnt4, 0)
        self.assertEqual(len(dev.bulk_calls), 0)
        self.assertEqual(len(dev.ep0_batches), 0)

    def test_parse_direct_gram_info_v21_caps(self) -> None:
        # v2.1 response: magic 'S75P', ver=(2, 1), 135x240, takeover=1, caps=0x07 (EP0 + Bulk + Knob)
        raw64 = bytearray(64)
        raw64[0:4] = bytes([0x04, 0x93, 0x01, 0x01])
        raw64[4:8] = b"S75P"
        raw64[8] = 2
        raw64[9] = 1
        raw64[10] = SCREEN_W
        raw64[11] = SCREEN_H
        raw64[12] = 1
        raw64[13] = 0x07

        for raw in (bytes(raw64), b"\x00" + bytes(raw64)):
            info = _parse_direct_gram_info(raw, ok=True)
            self.assertTrue(info["patched"])
            self.assertEqual(info["version"], "2.1")
            self.assertEqual(info["width"], SCREEN_W)
            self.assertEqual(info["height"], SCREEN_H)
            self.assertTrue(info["takeover"])
            self.assertTrue(info["supports_bulk"])
            self.assertTrue(info["supports_knob"])

        # v2.0 response with caps=0x03 -> bulk supported, knob NOT supported
        raw_v20 = bytearray(raw64)
        raw_v20[9] = 0
        raw_v20[13] = 0x03
        info20 = _parse_direct_gram_info(bytes(raw_v20), ok=True)
        self.assertTrue(info20["patched"])
        self.assertTrue(info20["supports_bulk"])
        self.assertFalse(info20["supports_knob"])

    def test_rle_roundtrip_and_v22_caps(self) -> None:
        # 1. Mixed synthetic RGB565 stream: long runs (>127), short runs, and long literals (>127)
        synth_pixels = (
            [0x1234] * 300
            + [(i * 257) & 0xFFFF for i in range(180)]
            + [0xF800] * 2
            + [0x07E0] * 128
            + [0x001F]
            + [0xFFFF] * 55
        )
        synth_be565 = struct.pack(f">{len(synth_pixels)}H", *synth_pixels)
        synth_rle = encode_rle_rgb565(synth_be565)
        self.assertEqual(synth_rle[-1], 0x00)
        self.assertEqual(decode_rle_rgb565(synth_rle, max_pixels=len(synth_pixels)), synth_be565)

        # 2. Rendered KnobMenuController frame: bit-exact roundtrip + high compression (< 12 KB)
        menu = KnobMenuController()
        menu.open("main")
        menu_img = menu.render(active_mode="player", carousel_on=False, battery=88)
        menu_be565 = encode_rgb565(menu_img.tobytes(), swap_bytes=True)
        menu_rle = encode_rle_rgb565(menu_be565)
        self.assertEqual(decode_rle_rgb565(menu_rle, max_pixels=SCREEN_W * SCREEN_H), menu_be565)
        self.assertLess(
            len(menu_rle),
            12 * 1024,
            msg=f"Expected KnobMenuController RLE < 12 KB, got {len(menu_rle)} B",
        )

        # Also test Casino submenu render via encode_rle_band_chunks
        menu.open("casino")
        casino_img = menu.render(active_mode="player", carousel_on=False, battery=75)
        start_pkt, chunks, rle_len = DirectGramStreamer.encode_rle_band_chunks(casino_img, 0, SCREEN_H - 1)
        self.assertEqual(len(start_pkt), 64)
        self.assertEqual(start_pkt[:6], bytes([0x04, 0x98, 0, 0, SCREEN_W, SCREEN_H]))
        self.assertEqual(struct.unpack_from("<H", start_pkt, 6)[0], len(chunks))
        self.assertEqual(struct.unpack_from("<I", start_pkt, 8)[0], rle_len)
        self.assertTrue(all(len(c) == 4096 for c in chunks))
        self.assertLess(rle_len, 12 * 1024)
        reassembled_rle = b"".join(chunks)[:rle_len]
        casino_be565 = encode_rgb565(casino_img.tobytes(), swap_bytes=True)
        self.assertEqual(decode_rle_rgb565(reassembled_rle, max_pixels=SCREEN_W * SCREEN_H), casino_be565)

        # 3. rle_start_packet (04 98) field layout check
        pkt98 = DirectGramStreamer.rle_start_packet(0, 12, 135, 120, 2, 5432)
        self.assertEqual(len(pkt98), 64)
        self.assertEqual(pkt98[:6], bytes([0x04, 0x98, 0, 12, 135, 120]))
        self.assertEqual(struct.unpack_from("<H", pkt98, 6)[0], 2)
        self.assertEqual(struct.unpack_from("<I", pkt98, 8)[0], 5432)

        # 4. _parse_direct_gram_info v2.2 caps=0x1F (EP0 + Bulk + Knob + BatchRects + RLE)
        raw_v22 = bytearray(64)
        raw_v22[0:4] = bytes([0x04, 0x93, 0x01, 0x01])
        raw_v22[4:8] = b"S75P"
        raw_v22[8] = 2
        raw_v22[9] = 2
        raw_v22[10] = SCREEN_W
        raw_v22[11] = SCREEN_H
        raw_v22[12] = 1
        raw_v22[13] = 0x1F

        for raw in (bytes(raw_v22), b"\x00" + bytes(raw_v22)):
            info22 = _parse_direct_gram_info(raw, ok=True)
            self.assertTrue(info22["patched"])
            self.assertEqual(info22["version"], "2.2")
            self.assertEqual(info22["width"], SCREEN_W)
            self.assertEqual(info22["height"], SCREEN_H)
            self.assertTrue(info22["takeover"])
            self.assertTrue(info22["supports_bulk"])
            self.assertTrue(info22["supports_knob"])
            self.assertTrue(info22["supports_batch_rects"])
            self.assertTrue(info22["supports_rle"])

        # Verify v2.1 caps=0x0F -> batch_rects True, supports_rle False
        raw_v21 = bytearray(raw_v22)
        raw_v21[9] = 1
        raw_v21[13] = 0x0F
        info21 = _parse_direct_gram_info(bytes(raw_v21), ok=True)
        self.assertTrue(info21["supports_batch_rects"])
        self.assertFalse(info21["supports_rle"])

    def test_autostart_command_format(self) -> None:
        cmd = get_autostart_command()
        self.assertIsInstance(cmd, str)
        self.assertIn("main.py", cmd)
        self.assertIn("--minimized", cmd)

    def test_bulk_directgram_and_new_widgets(self) -> None:
        from aula_hub.widgets_data import (
            AudioVisualizerSource,
            MarketRatesInfo,
            PomodoroTimer,
            WeatherInfo,
        )

        img = Image.new("RGB", (135, 240), (16, 64, 192))
        start_pkt, chunks = DirectGramStreamer.encode_bulk_band_chunks(img, 0, 239)
        self.assertEqual(len(start_pkt), 64)
        self.assertEqual(start_pkt[:6], bytes([0x04, 0x94, 0, 0, 135, 240]))
        self.assertEqual(len(chunks), 16)
        self.assertTrue(all(len(c) == 4096 for c in chunks))

        r = ScreenRenderer()
        w = WeatherInfo(
            city="Moscow",
            temp_c=14.2,
            feels_like_c=12.8,
            humidity=63,
            wind_kmh=11.5,
            weather_code=2,
            condition="Облачно",
            icon_key="partly_cloudy",
            temp_min_c=9.0,
            temp_max_c=17.0,
            hourly=[("15:00", 15.0, "sun"), ("18:00", 13.0, "cloud")],
            updated_at=time.time(),
            ok=True,
        )
        rates = MarketRatesInfo(
            usd_rub=91.5,
            eur_rub=99.2,
            btc_usd=96500.0,
            eth_usd=3420.0,
            btc_change_24h=2.4,
            eth_change_24h=-1.1,
            updated_at=time.time(),
            ok=True,
        )
        pomo = PomodoroTimer()
        pomo.start()
        bars = AudioVisualizerSource().get_bars(16, playing=True, track_seed="test")
        media = {"title": "Привет", "artist": "Кино", "status": "Playing", "position_sec": 30, "duration_sec": 180}
        tel = {"cpu_percent": 30.0, "ram_percent": 50.0, "gpu_available": False, "net_down_kbps": 100.0, "net_up_kbps": 20.0}

        for rendered in (
            r.render_weather(w),
            r.render_clock_rates(rates, battery=80, weather=w),
            r.render_visualizer(media, bars, theme="cyber"),
            r.render_pomodoro(pomo.get_snapshot()),
            r.render_combo_dashboard(media, tel, w, battery=80),
        ):
            self.assertEqual(rendered.size, (135, 240))
            self.assertEqual(rendered.mode, "RGB")

    def test_firmware_analyzer_safety_and_bl_splice(self) -> None:
        # Synthetic 256KB Cortex-M0 firmware for S75Pro vs F108Pro
        base = bytearray(b"\xFF" * 0x40000)
        base[0:0x40] = b"\x00" * 0x40
        struct.pack_into("<II", base, 0, 0x20003800, 0x00000101)
        # Thumb nop sled at 0x100..0x200
        for off in range(0x100, 0x200, 2):
            struct.pack_into("<H", base, off, 0xBF00)

        s75_img = bytearray(base)
        s75_img[0x1000 : 0x1000 + len(b"AULA-S75Pro")] = b"AULA-S75Pro"
        rep_s75 = analyze_firmware_bytes(bytes(s75_img))
        self.assertEqual(rep_s75.model_match, "S75Pro")
        self.assertTrue(rep_s75.is_safe_s75pro)
        self.assertGreaterEqual(rep_s75.empty_flash_size, 4096)

        f108_img = bytearray(base)
        f108_img[0x1000 : 0x1000 + len(b"AULA F108Pro")] = b"AULA F108Pro"
        rep_f108 = analyze_firmware_bytes(bytes(f108_img))
        self.assertEqual(rep_f108.model_match, "F108Pro")
        self.assertFalse(rep_f108.is_safe_s75pro)
        self.assertTrue(any("F108" in e for e in rep_f108.errors))

        # Test Thumb BL encoding & Capstone round-trip verification
        buf = bytearray(0x20000)
        splice_thumb_bl(buf, 0x41CA, 0x1A000)
        _ = check_arm_toolchain()


class TestHostQARegressions(unittest.TestCase):
    def test_casino_bank_corrupted_infinity_and_bool_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stats_path = Path(td) / "casino_stats.json"
            stats_path.write_text(
                '{"balance": Infinity, "best_balance": NaN, "spins": true, "wins": false, "jackpots": -5}\n',
                encoding="utf-8",
            )
            bank = CasinoBank(stats_path=stats_path)
            self.assertEqual(bank.balance, CasinoBank.STARTING_BALANCE)
            self.assertEqual(bank.best_balance, CasinoBank.STARTING_BALANCE)
            self.assertEqual(bank.spins, 0)
            self.assertEqual(bank.wins, 0)
            self.assertEqual(bank.jackpots, 0)

    def test_roulette_fair_full_wheel_and_blackjack_dealer_natural(self) -> None:
        from aula_hub.casino import CasinoBlackjackGame, CasinoRouletteGame

        with tempfile.TemporaryDirectory() as td:
            bank = CasinoBank(stats_path=Path(td) / "casino_stats.json")
            bank.reset_bank(100_000)
            roulette = CasinoRouletteGame(bank=bank)
            roulette._rng.seed(12345)

            seen: set[int] = set()
            for _ in range(250):
                roulette.on_roller_click()
                self.assertTrue(roulette.spinning)
                steps = 0
                while roulette.spinning and steps < 60:
                    roulette.update(0.05)
                    steps += 1
                self.assertFalse(roulette.spinning)
                self.assertIsNotNone(roulette.last_number)
                seen.add(int(roulette.last_number))  # type: ignore[arg-type]

            self.assertIn(0, seen, "Roulette failed to hit Green 0 over 250 seeded spins")
            self.assertGreaterEqual(
                len(seen),
                30,
                f"Expected >= 30 distinct pockets over 250 spins, got {len(seen)}",
            )

            # Blackjack: Dealer 2-card Natural 21 beats Player 3-card 21 (not Push)
            bj = CasinoBlackjackGame(bank=bank)
            bank.reset_bank(1000)
            self.assertTrue(bank.place_bet(100))
            bj.current_stake = 100
            bj.dealer_hand = [("A", "S"), ("K", "H")]
            bj.player_hand = [("7", "C"), ("7", "D"), ("7", "H")]
            bj.dealer_hidden = False
            bj._settle_hand()
            self.assertEqual(bank.balance, 900)
            self.assertIn("БЛЭКДЖЕК ДИЛЕРА", bj._banner_text)

            # Blackjack: 2-card Natural 21 vs 2-card Natural 21 remains Push (refunded)
            bank.reset_bank(1000)
            self.assertTrue(bank.place_bet(100))
            bj.current_stake = 100
            bj.dealer_hand = [("A", "S"), ("K", "H")]
            bj.player_hand = [("A", "D"), ("Q", "C")]
            bj._settle_hand()
            self.assertEqual(bank.balance, 1000)

    def test_rle_4097_byte_two_chunk_boundary_roundtrip(self) -> None:
        # 1678 distinct non-zero pixels (13*255 + 1 + 27*2 = 3370 B)
        # + 30722 zero pixels (242*3 = 726 B) + 0x00 terminator (1 B) == 4097 B exact!
        n_total = SCREEN_W * SCREEN_H
        n_lit = 1678
        pixels = [i + 1 for i in range(n_lit)] + [0] * (n_total - n_lit)
        be565 = struct.pack(f">{n_total}H", *pixels)

        rle = DirectGramStreamer.encode_rle_rgb565(be565)
        self.assertEqual(len(rle), 4097)
        self.assertEqual(rle[-1], 0x00)

        # Split into 4096-byte EP3 bulk chunks and verify 2-chunk boundary reassembly
        chunks = [
            rle[off : off + CHUNK_SIZE].ljust(CHUNK_SIZE, b"\x00")
            for off in range(0, len(rle), CHUNK_SIZE)
        ]
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[1][0], 0x00)
        reassembled = b"".join(chunks)[: len(rle)]
        decoded = DirectGramStreamer.decode_rle_rgb565(reassembled, max_pixels=n_total)
        self.assertEqual(decoded, be565)

    def test_gui_qa_guards_and_heartbeat_takeover(self) -> None:
        import threading
        from aula_hub.gui import AulaS75HubApp, GAME_LABELS, TAB_GAMES, TAB_PC
        from aula_hub.hid_transport import AulaS75Device

        class _FakeTabs:
            def __init__(self, cur: str) -> None:
                self.cur = cur

            def get(self) -> str:
                return self.cur

            def set(self, val: str) -> None:
                self.cur = val

        class _FakeVar:
            def __init__(self, val: object) -> None:
                self._val = val

            def get(self) -> object:
                return self._val

            def set(self, val: object) -> None:
                self._val = val

        class _FakeBtn:
            def __init__(self) -> None:
                self.cfg: dict[str, object] = {}

            def configure(self, **kw: object) -> None:
                self.cfg.update(kw)

        class _FakeKeyHook:
            def __init__(self) -> None:
                self.enabled = False

            def set_enabled(self, val: bool) -> None:
                self.enabled = bool(val)

        class _FakeGame:
            supports_roller = True

            def __init__(self) -> None:
                self.keys: list[str] = []

            def handle_key(self, key: str) -> None:
                self.keys.append(key)

        app = AulaS75HubApp.__new__(AulaS75HubApp)
        app._closing = False
        app.tabs = _FakeTabs(TAB_GAMES)
        app.var_game = _FakeVar(GAME_LABELS["roller_pong"])
        app.var_carousel_enabled = _FakeVar(False)
        app.var_visualizer_mode = _FakeVar(False)
        app.var_widget_mode = _FakeVar("")
        app.var_pc_submode = _FakeVar("")
        app.var_mirror_enabled = _FakeVar(False)
        app.btn_capture = _FakeBtn()
        app.lbl_log = _FakeBtn()
        app.key_hook = _FakeKeyHook()
        app.streamer = DirectGramStreamer()
        app.streamer.supports_knob = True
        app.knob_menu = KnobMenuController()
        app._stream_lock = threading.Lock()
        app._stream_wakeup = threading.Event()
        app._pending_knob_set_mode = None
        app._last_knob_menu_mode = True
        app._knob_launched_game = True
        app._knob_game_return_submenu = "games"
        app._gui_knob_game_mode = False
        app._suppress_knob_menu_open = False
        app._suppress_knob_menu_until = 0.0
        app._worker_last_menu_mode = False
        app._saved_mode_before_knob_game = {"tab": TAB_PC}
        app._knob_fast_poll_hint = False
        app._game_keys = ["roller_pong"]
        fake_game = _FakeGame()
        app._games = {"roller_pong": fake_game}
        app._active_game_key = "roller_pong"
        app.focus_set = lambda: None  # type: ignore[method-assign]
        app._sync_mirror_state = lambda: None  # type: ignore[method-assign]

        # [L14] _send_game_key must be ignored while knob_menu.active is True
        app.knob_menu.open("main")
        self.assertTrue(app.knob_menu.active)
        app._send_game_key("left")
        self.assertEqual(fake_game.keys, [])
        app.knob_menu.close()
        app._send_game_key("left")
        self.assertEqual(fake_game.keys, ["left"])

        # [H5] Clicking GUI Stop during a roller-menu-launched game clears state & requests set_mode(0)
        app.key_hook.set_enabled(True)
        app.knob_menu.in_knob_game = True
        app._knob_launched_game = True
        app._saved_mode_before_knob_game = {"tab": TAB_PC}
        app._pending_knob_set_mode = None
        app._toggle_game_capture()
        self.assertFalse(app.key_hook.enabled)
        self.assertFalse(app._knob_launched_game)
        self.assertIsNone(app._saved_mode_before_knob_game)
        self.assertFalse(app.knob_menu.in_knob_game)
        self.assertEqual(app._pending_knob_set_mode, 0)
        self.assertEqual(app.tabs.get(), TAB_GAMES)

        # Firmware confirms menu_mode=False -> stays on TAB_GAMES (never teleports to TAB_PC)
        app._handle_knob_state_ui(False, [])
        self.assertEqual(app.tabs.get(), TAB_GAMES)

        # [M10] _suppress_knob_menu_until absorbs late menu_mode=True without opening knob_menu
        app._suppress_knob_menu_open = False
        app._suppress_knob_menu_until = time.monotonic() + 1.0
        app._handle_knob_state_ui(True, [])
        self.assertFalse(app.knob_menu.active)

        # [H3] mark_disconnected clears takeover flag and cached frames
        app.streamer._takeover_active = True
        app.streamer._prev_rgb = b"\x01\x02\x03"
        app.streamer._prev_grid = [1, 2, 3]
        app.streamer.mark_disconnected()
        self.assertFalse(app.streamer._takeover_active)
        self.assertIsNone(app.streamer._prev_rgb)
        self.assertIsNone(app.streamer._prev_grid)

        # [M9] ping_heartbeat_info & ping_heartbeat distinguish takeover=1, takeover=0, and USB failure
        dev = AulaS75Device()
        raw_active = bytearray(65)
        raw_active[1:6] = bytes([0x04, 0x92, 0x02, 0x01, 0x01])
        raw_released = bytearray(65)
        raw_released[1:6] = bytes([0x04, 0x92, 0x02, 0x01, 0x00])

        with patch.object(dev, "xfer_feature", return_value=(True, bytes(raw_active))):
            self.assertEqual(dev.ping_heartbeat_info(), {"ok": True, "takeover": True})
            self.assertTrue(dev.ping_heartbeat())

        with patch.object(dev, "xfer_feature", return_value=(True, bytes(raw_released))):
            self.assertEqual(dev.ping_heartbeat_info(), {"ok": True, "takeover": False})
            self.assertFalse(dev.ping_heartbeat())

        with patch.object(dev, "xfer_feature", return_value=(False, b"")):
            self.assertEqual(dev.ping_heartbeat_info(), {"ok": False, "takeover": False})
            self.assertFalse(dev.ping_heartbeat())


class TestReleasePolishFeatures(unittest.TestCase):
    def test_screen_mirror_rotate_90_and_270(self) -> None:
        from aula_hub.widgets_data import ScreenMirrorCapture

        # Synthetic 1920x1080 (16:9) desktop with bright red top-left quadrant and blue bottom-right quadrant
        desktop = Image.new("RGB", (1920, 1080), (10, 20, 30))
        red_block = Image.new("RGB", (600, 400), (255, 0, 0))
        blue_block = Image.new("RGB", (600, 400), (0, 80, 255))
        desktop.paste(red_block, (0, 0))
        desktop.paste(blue_block, (1320, 680))

        cap = ScreenMirrorCapture()
        with patch("aula_hub.widgets_data.ImageGrab.grab", return_value=desktop):
            f90 = cap.capture_frame(mode="fit", rotate=90)
            f270 = cap.capture_frame(mode="fit", rotate=270)
            f_center_90 = cap.capture_frame(mode="center", rotate=90)
            f0 = cap.capture_frame(mode="fit", rotate=0)

        for frame in (f90, f270, f_center_90, f0):
            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertEqual(frame.size, (135, 240))
            self.assertEqual(frame.mode, "RGB")

        # 90 deg CW places landscape top-left (red) at TFT top-right; 270 deg CCW places it at TFT bottom-left
        assert f90 is not None and f270 is not None
        r_tr, g_tr, b_tr = f90.getpixel((120, 20))
        self.assertGreater(r_tr, 200)
        self.assertLess(b_tr, 40)

        r_bl, g_bl, b_bl = f270.getpixel((15, 220))
        self.assertGreater(r_bl, 200)
        self.assertLess(b_bl, 40)

        # Also test cursor mode with rotation=90
        crop_shot = Image.new("RGB", (480, 270), (40, 220, 90))
        with patch.object(ScreenMirrorCapture, "_get_cursor_pos", return_value=(960, 540)), patch.object(
            ScreenMirrorCapture, "_get_virtual_screen_bounds", return_value=(0, 0, 1920, 1080)
        ), patch("aula_hub.widgets_data.ImageGrab.grab", return_value=crop_shot):
            f_cur = cap.capture_frame(mode="cursor", rotate=90)
        self.assertIsNotNone(f_cur)
        assert f_cur is not None
        self.assertEqual(f_cur.size, (135, 240))
        self.assertEqual(f_cur.mode, "RGB")

    def test_branding_constants_and_frozen_safe_paths(self) -> None:
        from aula_hub import branding

        self.assertEqual(branding.AUTHOR_NAME, "ProZ")
        self.assertEqual(branding.AUTHOR_TAG, "@ProZ")
        self.assertEqual(branding.GITHUB_REPO_URL, "https://github.com/Prob-Z/aula-s-75-pro-hub")
        self.assertEqual(branding.SUPPORT_TON_ADDRESS, "UQDDDODDDpHlqGr4lxkNoOhpopPMk6BM-JZcK90nAyvadk1i")
        self.assertTrue(branding.SUPPORT_URL.startswith("https://github.com/Prob-Z/aula-s-75-pro-hub"))
        self.assertTrue(bool(branding.SUPPORT_HINT))
        self.assertTrue((PROJECT_ROOT / "assets" / "github_icon.png").is_file())

        # Verify GlobalGameKeyCapture suppresses stray VK_VOLUME_UP/DOWN/MUTE during games & brief cooldown
        from aula_hub.input_hook import (
            GlobalGameKeyCapture,
            VK_VOLUME_DOWN,
            VK_VOLUME_MUTE,
            VK_VOLUME_UP,
            WM_KEYDOWN,
            WM_KEYUP,
        )

        hook = GlobalGameKeyCapture(auto_start=False)
        self.assertFalse(hook._process_key_event(WM_KEYDOWN, VK_VOLUME_UP))
        hook._enabled = True
        for vk in (VK_VOLUME_UP, VK_VOLUME_DOWN, VK_VOLUME_MUTE):
            self.assertTrue(hook._process_key_event(WM_KEYDOWN, vk))
            self.assertTrue(hook._process_key_event(WM_KEYUP, vk))
        hook.set_enabled(False)
        self.assertTrue(hook._process_key_event(WM_KEYDOWN, VK_VOLUME_UP))
        hook._suppress_volume_until = 0.0
        self.assertTrue(hook._process_key_event(WM_KEYUP, VK_VOLUME_UP))
        self.assertFalse(hook._process_key_event(WM_KEYDOWN, VK_VOLUME_UP))
        self.assertIn("AULA S75 Pro", branding.APP_NAME)
        self.assertIn("AULA S75 Pro", branding.APP_WINDOW_TITLE)
        self.assertTrue(bool(branding.APP_USER_MODEL_ID))

        # Source mode checks
        self.assertFalse(branding.is_frozen())
        self.assertEqual(branding.app_dir(), PROJECT_ROOT)
        self.assertEqual(branding.resource_dir(), PROJECT_ROOT)
        self.assertEqual(branding.resource_path("assets", "logo.png"), PROJECT_ROOT / "assets" / "logo.png")
        self.assertEqual(branding.user_data_dir(), PROJECT_ROOT / "data")

        # Mocked PyInstaller frozen mode checks
        with tempfile.TemporaryDirectory() as td:
            fake_meipass = Path(td) / "bundle_res"
            fake_exe_dir = Path(td) / "dist_app"
            fake_local = Path(td) / "local_appdata"
            fake_meipass.mkdir()
            fake_exe_dir.mkdir()
            fake_local.mkdir()
            fake_exe = fake_exe_dir / "AulaS75ProHub.exe"
            fake_exe.write_bytes(b"")

            with patch.object(sys, "frozen", True, create=True), patch.object(
                sys, "_MEIPASS", str(fake_meipass), create=True
            ), patch.object(sys, "executable", str(fake_exe)), patch.dict(
                "os.environ", {"LOCALAPPDATA": str(fake_local)}
            ):
                self.assertTrue(branding.is_frozen())
                self.assertEqual(branding.resource_dir(), fake_meipass)
                self.assertEqual(branding.resource_path("assets", "logo.ico"), fake_meipass / "assets" / "logo.ico")
                self.assertEqual(branding.app_dir(), fake_exe.resolve().parent)
                udata = branding.user_data_dir()
                self.assertTrue(udata.is_dir())

    def test_system_tray_controller_init_and_russian_menu(self) -> None:
        from aula_hub.tray import SystemTrayController, generate_fallback_tray_icon

        fb = generate_fallback_tray_icon(64)
        self.assertEqual(fb.size, (64, 64))
        self.assertEqual(fb.mode, "RGBA")

        calls: list[str] = []
        ctrl = SystemTrayController(
            on_show=lambda: calls.append("show"),
            on_toggle_stream=lambda: calls.append("toggle"),
            on_sync_time=lambda: calls.append("sync"),
            on_release_screen=lambda: calls.append("release"),
            on_exit=lambda: calls.append("exit"),
            get_stream_enabled=lambda: True,
        )
        self.assertFalse(ctrl.running)
        self.assertEqual(ctrl.icon_image.size, (64, 64))
        self.assertEqual(ctrl.icon_image.mode, "RGBA")

        menu = ctrl.build_menu()
        if ctrl.available:
            self.assertIsNotNone(menu)
            texts = [str(getattr(it, "text", "")) for it in menu.items]
            self.assertIn("Открыть AULA S75 Pro Hub", texts)
            self.assertIn("Live-стрим Direct-GRAM", texts)
            self.assertIn("Синхронизировать время", texts)
            self.assertIn("Вернуть стоковый экран", texts)
            self.assertIn("Выход", texts)

    def test_gui_release_polish_constants_and_state(self) -> None:
        import threading
        import main as main_mod
        from aula_hub import branding
        from aula_hub.gui import (
            ARCADE_GAME_ORDER,
            AulaS75HubApp,
            CASINO_GAME_ORDER,
            GAME_LABELS,
            GAME_ORDER,
            MIRROR_MODES,
            PC_SUBMODES,
            TAB_GUIDE,
            TAB_PC,
            TAB_PLAYER,
            _SINGLE_INSTANCE_SHOW_EVENT,
        )

        self.assertEqual(TAB_GUIDE, "📖 Как начать")
        self.assertNotIn("flappy", GAME_LABELS)
        self.assertNotIn("flappy", GAME_ORDER)
        self.assertEqual(len(ARCADE_GAME_ORDER), 6)
        self.assertEqual(len(CASINO_GAME_ORDER), 4)
        self.assertEqual(len(GAME_ORDER), 10)
        self.assertEqual(set(GAME_LABELS.keys()), set(GAME_ORDER))
        self.assertEqual(set(MIRROR_MODES.values()), {"center", "fit", "cursor"})
        self.assertEqual(main_mod._GUI_WINDOW_TITLE, branding.APP_WINDOW_TITLE)
        self.assertEqual(main_mod._SINGLE_INSTANCE_SHOW_EVENT, _SINGLE_INSTANCE_SHOW_EVENT)

        class _FakeTabs:
            def __init__(self, cur: str) -> None:
                self.cur = cur

            def get(self) -> str:
                return self.cur

            def set(self, val: str) -> None:
                self.cur = val

        class _FakeVar:
            def __init__(self, val: object) -> None:
                self._val = val

            def get(self) -> object:
                return self._val

            def set(self, val: object) -> None:
                self._val = val

        class _FakeWidget:
            def __init__(self) -> None:
                self.cfg: dict[str, object] = {}

            def configure(self, **kw: object) -> None:
                self.cfg.update(kw)

        class _FakeTray:
            def __init__(self, running: bool) -> None:
                self.running = running

        app = AulaS75HubApp.__new__(AulaS75HubApp)
        app._closing = False
        app._is_hidden_in_tray = False
        app._mirror_lock = threading.Lock()
        app._mirror_active = False
        app._mirror_mode = "fit"
        app._mirror_rotate = 90
        app._mirror_rotate_dir = 270
        app.tabs = _FakeTabs(TAB_GUIDE)
        app.var_visualizer_mode = _FakeVar(False)
        app.var_widget_mode = _FakeVar("Погода")
        app.var_pc_submode = _FakeVar(PC_SUBMODES["mirror"])
        app.var_carousel_enabled = _FakeVar(False)
        app.var_mirror_enabled = _FakeVar(True)
        app.var_mirror_mode = _FakeVar("Весь экран (fit)")
        app.var_mirror_rotate = _FakeVar(True)
        app.var_close_to_tray = _FakeVar(True)
        app.btn_mirror_flip_dir = _FakeWidget()
        app.lbl_log = _FakeWidget()

        snap = app._snapshot_screen_state()
        self.assertEqual(snap["tab"], TAB_GUIDE)
        self.assertEqual(snap["mirror_rotate"], 270)

        # Mutate and restore -> preserves TAB_GUIDE and mirror_rotate=270
        app.tabs.set(TAB_PC)
        app._mirror_rotate_dir = 90
        app.var_mirror_rotate.set(False)
        app._restore_screen_state(snap)
        self.assertEqual(app.tabs.get(), TAB_GUIDE)
        self.assertEqual(app._mirror_rotate_dir, 270)
        self.assertTrue(app.var_mirror_rotate.get())
        self.assertEqual(app._mirror_rotate, 270)

        # Close-to-tray behavior when tray running + switch enabled vs disabled
        withdrawn: list[bool] = []
        quitted: list[bool] = []
        capture_calls: list[tuple[bool, bool, bool]] = []

        class _FakeHook:
            enabled = True

        app.key_hook = _FakeHook()  # type: ignore[assignment]
        app._gui_knob_game_mode = True
        app._set_game_capture = lambda en, *, quiet=False, from_gui=False: (  # type: ignore[method-assign]
            capture_calls.append((en, quiet, from_gui)),
            setattr(app.key_hook, "enabled", en),
            setattr(app, "_gui_knob_game_mode", False),
            True,
        )[-1]
        app.withdraw = lambda: withdrawn.append(True)  # type: ignore[method-assign]
        app._quit_app = lambda: quitted.append(True)  # type: ignore[method-assign]
        app.tray = _FakeTray(running=True)  # type: ignore[assignment]

        # [C1] Close-to-tray must disable active game key capture BEFORE withdraw()
        app._on_window_close_requested()
        self.assertEqual(capture_calls, [(False, True, True)])
        self.assertFalse(app.key_hook.enabled)
        self.assertEqual(len(withdrawn), 1)
        self.assertEqual(len(quitted), 0)
        self.assertTrue(app._is_hidden_in_tray)

        app.var_close_to_tray.set(False)
        app._on_window_close_requested()
        self.assertEqual(len(quitted), 1)

        # [M1] Tray stream checkmark reflects user toggle (_live_stream_ui_enabled) even when disconnected
        app._stream_lock = threading.Lock()
        app._live_stream_ui_enabled = True
        app._stream_want_active = False
        app._direct_gram_active = False
        self.assertTrue(app._get_tray_stream_enabled())
        app._live_stream_ui_enabled = False
        self.assertFalse(app._get_tray_stream_enabled())

        # [L1] Preserve mirror_rotate_dir=270 even when mirror_rotate is disabled (0)
        app._mirror_rotate_dir = 270
        app.var_mirror_rotate.set(False)
        snap0 = app._snapshot_screen_state()
        self.assertEqual(snap0["mirror_rotate"], 0)
        self.assertEqual(snap0["mirror_rotate_dir"], 270)
        app._mirror_rotate_dir = 90
        app._restore_screen_state(snap0)
        self.assertEqual(app._mirror_rotate_dir, 270)
        self.assertFalse(app.var_mirror_rotate.get())

        # [H3] Patched/stock flasher glob discovery handles spaces and backups/*.stock.*.exe
        import aula_hub.gui as gui_mod

        with tempfile.TemporaryDirectory() as td:
            p_out = Path(td) / "firmware_out"
            v_dir = Path(td) / "vendor_fw"
            b_dir = p_out / "backups"
            b_dir.mkdir(parents=True)
            v_dir.mkdir(parents=True)
            patched_spaced = p_out / "S75 Pro Firmware_patched_directgram.exe"
            patched_spaced.write_bytes(b"MZ")
            stock_bkp = b_dir / "S75 Pro Firmware.stock.20261208.exe"
            stock_bkp.write_bytes(b"MZ")

            with patch.object(gui_mod, "PATCHED_OUT_DIR", p_out), patch.object(
                gui_mod, "VENDOR_FW_DIR", v_dir
            ), patch.object(gui_mod, "PROJECT_ROOT", Path(td)):
                self.assertEqual(app._find_patched_flasher(), patched_spaced)
                self.assertEqual(app._find_stock_flasher(), stock_bkp)


if __name__ == "__main__":
    unittest.main(verbosity=2)
