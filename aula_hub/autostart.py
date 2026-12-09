"""Zero-UAC Windows user-level autostart management via HKCU\\...\\Run."""

from __future__ import annotations

import sys
from pathlib import Path

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]

APP_REG_NAME = "AulaS75ProHub"
_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


def get_autostart_command() -> str:
    """Return the Windows Run command launching AULA S75 Pro Hub minimized.

    Prefers ``pythonw.exe`` alongside ``sys.executable`` when present so no
    console window flashes on login.
    """
    exe_path = Path(sys.executable).absolute()
    if getattr(sys, "frozen", False):
        return f'"{exe_path}" --minimized'

    pythonw = exe_path.with_name("pythonw.exe")
    interpreter = pythonw if pythonw.is_file() else exe_path
    main_script = Path(__file__).resolve().parent.parent / "main.py"
    return f'"{interpreter}" "{main_script}" --minimized'


def get_registered_autostart_command() -> str | None:
    """Return the raw command registered under HKCU Run for ``APP_REG_NAME``, or None."""
    if sys.platform != "win32" or winreg is None:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_REG_NAME)
            s = str(val or "").strip()
            return s or None
    except (FileNotFoundError, OSError):
        return None


def _extract_command_executable(cmd: str) -> str:
    s = cmd.strip()
    if not s:
        return ""
    if s.startswith('"'):
        end = s.find('"', 1)
        return s[1:end] if end > 1 else s.strip('"')
    return s.split(None, 1)[0]


def is_autostart_enabled() -> bool:
    """Check whether ``APP_REG_NAME`` is registered under HKCU Run with a valid target."""
    cmd = get_registered_autostart_command()
    if not cmd:
        return False
    exe = _extract_command_executable(cmd)
    if exe and (":\\" in exe or exe.startswith("\\\\")) and exe.lower().endswith(".exe"):
        try:
            if not Path(exe).is_file():
                return False
        except OSError:
            return False
    return True


def set_autostart(enable: bool) -> tuple[bool, str]:
    """Enable or disable per-user Windows autostart without requiring UAC."""
    if sys.platform != "win32" or winreg is None:
        return False, "Автозапуск поддерживается только в Windows"

    try:
        if enable:
            cmd = get_autostart_command()
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                _RUN_REG_PATH,
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                winreg.SetValueEx(key, APP_REG_NAME, 0, winreg.REG_SZ, cmd)
            return True, f"Автозапуск включён ({APP_REG_NAME})"

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                _RUN_REG_PATH,
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                winreg.DeleteValue(key, APP_REG_NAME)
        except FileNotFoundError:
            pass
        return True, "Автозапуск отключён"
    except OSError as exc:
        return False, f"Ошибка изменения автозапуска: {exc}"
