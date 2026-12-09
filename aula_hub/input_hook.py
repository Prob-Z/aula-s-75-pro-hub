"""Safe global Win32 WH_KEYBOARD_LL key capture for 135x240 keyboard mini-games."""

from __future__ import annotations

import ctypes
import os
import queue
import threading
import time
from ctypes import wintypes
from typing import Callable


WH_KEYBOARD_LL = 13
HC_ACTION = 0

WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
PM_NOREMOVE = 0x0000

VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_R = 0x52
VK_Z = 0x5A
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF

VOLUME_VKS: frozenset[int] = frozenset({VK_VOLUME_MUTE, VK_VOLUME_DOWN, VK_VOLUME_UP})

GAME_VK_MAP: dict[int, str] = {
    VK_LEFT: "left",
    VK_UP: "up",
    VK_RIGHT: "right",
    VK_DOWN: "down",
    VK_SPACE: "space",
    VK_Z: "z",
    VK_R: "r",
}

LRESULT = ctypes.c_ssize_t
LPARAM = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    """Win32 low-level keyboard hook event payload."""

    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


if os.name == "nt":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _user32.SetWindowsHookExW.argtypes = [
        ctypes.c_int,
        HOOKPROC,
        wintypes.HMODULE,
        wintypes.DWORD,
    ]
    _user32.SetWindowsHookExW.restype = wintypes.HHOOK

    _user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, WPARAM, LPARAM]
    _user32.CallNextHookEx.restype = LRESULT

    _user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
    _user32.UnhookWindowsHookEx.restype = wintypes.BOOL

    _user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
    ]
    _user32.GetMessageW.restype = ctypes.c_int

    _user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
        wintypes.UINT,
    ]
    _user32.PeekMessageW.restype = wintypes.BOOL

    _user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.TranslateMessage.restype = wintypes.BOOL

    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.DispatchMessageW.restype = LRESULT

    _user32.PostThreadMessageW.argtypes = [
        wintypes.DWORD,
        wintypes.UINT,
        WPARAM,
        LPARAM,
    ]
    _user32.PostThreadMessageW.restype = wintypes.BOOL

    _kernel32.GetCurrentThreadId.argtypes = []
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD
else:  # pragma: no cover - non-Windows guard
    _user32 = None
    _kernel32 = None


class GlobalGameKeyCapture:
    """Safe global WH_KEYBOARD_LL capture that intercepts game keys only when enabled.

    VK_ESCAPE (0x1B) ALWAYS immediately disables capture and invokes on_escape_cb().
    """

    def __init__(
        self,
        on_key: Callable[[str], None] | None = None,
        on_escape: Callable[[], None] | None = None,
        *,
        on_key_cb: Callable[[str], None] | None = None,
        on_escape_cb: Callable[[], None] | None = None,
        auto_start: bool = False,
    ) -> None:
        self._on_key_cb = on_key_cb if on_key_cb is not None else on_key
        self._on_escape_cb = on_escape_cb if on_escape_cb is not None else on_escape

        self._lock = threading.Lock()
        self._enabled = False
        self._suppress_volume_until = 0.0
        self._running = False
        self._hook_handle: Any = None
        self._hook_thread_id: int = 0
        self._hook_proc: Any = None  # Keep ctypes callback alive for hook lifetime.
        self._swallowed_vks: set[int] = set()

        self._hook_thread: threading.Thread | None = None
        self._dispatch_thread: threading.Thread | None = None
        self._ready_event = threading.Event()
        self._queue: queue.SimpleQueue[tuple[str, str | None] | None] = queue.SimpleQueue()

        if auto_start:
            self.start()

    @property
    def enabled(self) -> bool:
        """Whether game key interception is currently active."""
        return self._enabled

    def is_enabled(self) -> bool:
        """Return whether game key interception is currently active."""
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable game key interception (auto-starting hook if needed)."""
        flag = bool(enabled)
        if flag:
            if not self._running and not self.start():
                self._enabled = False
                return
            self._enabled = True
        else:
            if self._enabled:
                # Brief 0.5s guard prevents trailing roller momentum from cranking Windows volume on exit
                self._suppress_volume_until = time.monotonic() + 0.5
            self._enabled = False

    def set_callbacks(
        self,
        on_key_cb: Callable[[str], None] | None = None,
        on_escape_cb: Callable[[], None] | None = None,
    ) -> None:
        """Update key and escape callbacks."""
        with self._lock:
            if on_key_cb is not None:
                self._on_key_cb = on_key_cb
            if on_escape_cb is not None:
                self._on_escape_cb = on_escape_cb

    def start(self) -> bool:
        """Start the dispatcher thread and Win32 WH_KEYBOARD_LL message pump."""
        with self._lock:
            if self._running and self._hook_thread is not None and self._hook_thread.is_alive():
                return True
            if os.name != "nt" or _user32 is None or _kernel32 is None:
                return False

            self._running = True
            self._ready_event.clear()

            if self._dispatch_thread is None or not self._dispatch_thread.is_alive():
                self._dispatch_thread = threading.Thread(
                    target=self._dispatch_loop,
                    name="GameKeyDispatch",
                    daemon=True,
                )
                self._dispatch_thread.start()

            self._hook_thread = threading.Thread(
                target=self._hook_loop,
                name="GlobalKeyboardHook",
                daemon=True,
            )
            self._hook_thread.start()

        self._ready_event.wait(timeout=1.5)
        return self._hook_handle is not None

    def stop(self) -> None:
        """Unhook WH_KEYBOARD_LL, post WM_QUIT, and shut down worker threads."""
        self._enabled = False
        with self._lock:
            self._running = False
            tid = self._hook_thread_id
            hook_thread = self._hook_thread
            dispatch_thread = self._dispatch_thread

        if os.name == "nt" and _user32 is not None and tid:
            try:
                _user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass

        if hook_thread is not None and hook_thread.is_alive():
            hook_thread.join(timeout=2.0)

        with self._lock:
            if self._hook_handle and os.name == "nt" and _user32 is not None:
                try:
                    _user32.UnhookWindowsHookEx(self._hook_handle)
                except Exception:
                    pass
                self._hook_handle = None
            self._hook_thread = None
            self._hook_thread_id = 0
            self._hook_proc = None

        self._queue.put(None)
        if dispatch_thread is not None and dispatch_thread.is_alive():
            dispatch_thread.join(timeout=1.5)
        with self._lock:
            self._dispatch_thread = None

    def _dispatch_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                break
            kind, payload = item
            try:
                if kind == "escape":
                    cb = self._on_escape_cb
                    if cb is not None:
                        cb()
                elif kind == "key" and payload is not None:
                    cb = self._on_key_cb
                    if cb is not None:
                        cb(payload)
            except Exception:
                pass

    def _process_key_event(self, wparam: int, vk_code: int) -> bool:
        """Process a Win32 keyboard hook event. Returns True if event should be swallowed."""
        is_keydown = wparam in (WM_KEYDOWN, WM_SYSKEYDOWN)
        is_keyup = wparam in (WM_KEYUP, WM_SYSKEYUP)

        if vk_code == VK_ESCAPE:
            if is_keydown:
                was_enabled = self._enabled
                self.set_enabled(False)
                if was_enabled:
                    self._queue.put(("escape", None))
            return False  # Never swallow Escape.

        if vk_code in VOLUME_VKS:
            if self._enabled or time.monotonic() < self._suppress_volume_until:
                if is_keydown:
                    with self._lock:
                        self._swallowed_vks.add(vk_code)
                    return True
                if is_keyup:
                    with self._lock:
                        self._swallowed_vks.discard(vk_code)
                    return True
            elif is_keyup:
                with self._lock:
                    if vk_code in self._swallowed_vks:
                        self._swallowed_vks.discard(vk_code)
                        return True
            return False

        if not self._enabled:
            if is_keyup:
                with self._lock:
                    if vk_code in self._swallowed_vks:
                        self._swallowed_vks.discard(vk_code)
                        return True
            return False

        key_name = GAME_VK_MAP.get(vk_code)
        if key_name is None:
            return False

        if is_keydown:
            with self._lock:
                self._swallowed_vks.add(vk_code)
            self._queue.put(("key", key_name))
            return True
        if is_keyup:
            with self._lock:
                if vk_code in self._swallowed_vks:
                    self._swallowed_vks.discard(vk_code)
                    return True
            return False
        return False

    def _hook_loop(self) -> None:
        assert _user32 is not None and _kernel32 is not None
        tid = int(_kernel32.GetCurrentThreadId())
        msg = wintypes.MSG()
        # Force message queue creation before signaling readiness so PostThreadMessageW is safe.
        _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)

        def _proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= HC_ACTION and l_param:
                try:
                    kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    if self._process_key_event(int(w_param), int(kb.vkCode)):
                        return 1
                except Exception:
                    pass
            return _user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

        hook_cb = HOOKPROC(_proc)
        hook_handle = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, hook_cb, None, 0)

        with self._lock:
            self._hook_thread_id = tid
            self._hook_proc = hook_cb
            self._hook_handle = hook_handle if hook_handle else None

        self._ready_event.set()
        if not hook_handle:
            with self._lock:
                self._running = False
            return

        try:
            while self._running:
                ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            with self._lock:
                handle = self._hook_handle
                self._hook_handle = None
                self._running = False
                self._hook_thread_id = 0
            if handle:
                try:
                    _user32.UnhookWindowsHookEx(handle)
                except Exception:
                    pass

    def __del__(self) -> None:  # pragma: no cover
        try:
            self.stop()
        except Exception:
            pass
