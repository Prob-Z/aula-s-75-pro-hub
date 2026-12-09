"""Branding metadata and frozen-safe path helpers for AULA S75 Pro Hub."""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "AULA S75 Pro Hub"
APP_VERSION = "2.2.0"
APP_WINDOW_TITLE = "AULA S75 Pro — Screen, Widgets, Audio & Game Hub"
APP_USER_MODEL_ID = "ProZ.AulaS75ProHub.2.2"
AUTHOR_NAME = "ProZ"
AUTHOR_TAG = "@ProZ"
GITHUB_REPO_URL = "https://github.com/Prob-Z/aula-s-75-pro-hub"
# TON / USDT (TON network) wallet address shown in the built-in 1-click Copy Support dialog.
SUPPORT_TON_ADDRESS = "UQDDDODDDpHlqGr4lxkNoOhpopPMk6BM-JZcK90nAyvadk1i"
SUPPORT_URL = "https://github.com/Prob-Z/aula-s-75-pro-hub#-поддержать-проект--support"
SUPPORT_HINT = "Поддержать разработку (TON / USDT-TON — на подписку Gemini и фиксы багов)"


def is_frozen() -> bool:
    """Return True when running inside a frozen bundle (e.g. PyInstaller)."""
    return bool(getattr(sys, "frozen", False))


def resource_dir() -> Path:
    """Return the root directory containing bundled read-only resources."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
    return Path(__file__).resolve().parent.parent


def resource_path(*parts: str | os.PathLike[str]) -> Path:
    """Resolve a path relative to the bundled resource root."""
    return resource_dir().joinpath(*parts)


def app_dir() -> Path:
    """Return the directory housing the executable (frozen) or project root (source)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def user_data_dir() -> Path:
    """Return the writable persistent data directory (frozen-safe).

    When frozen on Windows, prefers ``%LOCALAPPDATA%/AulaS75ProHub`` (auto-created)
    with a fallback to ``app_dir() / "data"``. When running from source, returns
    ``<project_root>/data``.
    """
    if is_frozen():
        if sys.platform == "win32":
            base = os.environ.get("LOCALAPPDATA") or str(Path.home())
            target = Path(base) / "AulaS75ProHub"
            try:
                target.mkdir(parents=True, exist_ok=True)
                return target
            except OSError:
                pass
        fallback = app_dir() / "data"
        try:
            fallback.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return fallback

    return Path(__file__).resolve().parent.parent / "data"


__all__ = [
    "APP_NAME",
    "APP_VERSION",
    "APP_WINDOW_TITLE",
    "APP_USER_MODEL_ID",
    "AUTHOR_NAME",
    "AUTHOR_TAG",
    "GITHUB_REPO_URL",
    "SUPPORT_TON_ADDRESS",
    "SUPPORT_URL",
    "SUPPORT_HINT",
    "is_frozen",
    "resource_dir",
    "resource_path",
    "app_dir",
    "user_data_dir",
]
