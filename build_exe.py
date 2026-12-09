"""Standalone PyInstaller builder for AULA S75 Pro Hub (Windows).

Builds a self-contained Windows executable at ``dist/AULA_S75_Pro_Hub.exe``
(default ``--onefile`` mode) or a debug folder bundle (``--onedir``).

Usage:
    python build_exe.py
    python build_exe.py --onedir
    python build_exe.py --dry-run
"""

from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import subprocess
import sys

APP_NAME = "AULA_S75_Pro_Hub"
PROJECT_ROOT = Path(__file__).resolve().parent

EXCLUDED_MODULES: tuple[str, ...] = (
    "matplotlib",
    "scipy",
    "pandas",
    "pytest",
    "IPython",
    "jupyter",
)

HIDDEN_IMPORTS: tuple[str, ...] = (
    "PIL._tkinter_finder",
    "pefile",
    "capstone",
    "hid",
    "winrt._winrt",
)

COLLECT_SUBMODULES: tuple[str, ...] = (
    "pystray",
    "winrt.runtime",
    "winrt.system",
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "winrt.windows.media.control",
    "winrt.windows.storage.streams",
)

COLLECT_DATA: tuple[str, ...] = (
    "customtkinter",
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "winrt.windows.media.control",
    "winrt.windows.storage.streams",
)

COLLECT_BINARIES: tuple[str, ...] = (
    "capstone",
    "winrt.runtime",
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "winrt.windows.media.control",
    "winrt.windows.storage.streams",
)


def _format_add_data(src: Path, dst: str) -> str:
    """Format a PyInstaller ``--add-data`` spec using the host separator."""
    return f"{src}{os.pathsep}{dst}"


def _verify_required_files(root: Path) -> tuple[Path, Path, Path, Path, Path]:
    """Verify all required entrypoints and bundled assets exist before building."""
    main_py = root / "main.py"
    logo_ico = root / "assets" / "logo.ico"
    logo_png = root / "assets" / "logo.png"
    github_icon = root / "assets" / "github_icon.png"
    patch_c = root / "firmware_patcher" / "s75_patch.c"

    required = [
        ("Entry script", main_py),
        ("App icon (.ico)", logo_ico),
        ("App logo (.png)", logo_png),
        ("GitHub footer icon (.png)", github_icon),
        ("Firmware C patch source", patch_c),
    ]
    missing = [f"  - {label}: {path}" for label, path in required if not path.is_file()]
    if missing:
        raise FileNotFoundError(
            "Cannot build executable — required files are missing:\n" + "\n".join(missing)
        )
    return main_py, logo_ico, logo_png, github_icon, patch_c


def build_pyinstaller_command(
    *,
    root: Path = PROJECT_ROOT,
    onedir: bool = False,
    console: bool = False,
) -> list[str]:
    """Construct the complete PyInstaller command-line invocation."""
    main_py, logo_ico, logo_png, github_icon, patch_c = _verify_required_files(root)

    cmd: list[str] = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--onedir" if onedir else "--onefile",
        "--console" if console else "--windowed",
        "--noconfirm",
        "--clean",
        "--name",
        APP_NAME,
        "--icon",
        str(logo_ico),
        "--add-data",
        _format_add_data(logo_ico, "assets"),
        "--add-data",
        _format_add_data(logo_png, "assets"),
        "--add-data",
        _format_add_data(github_icon, "assets"),
        "--add-data",
        _format_add_data(patch_c, "firmware_patcher"),
    ]

    for pkg in COLLECT_DATA:
        cmd.extend(["--collect-data", pkg])

    for pkg in COLLECT_SUBMODULES:
        cmd.extend(["--collect-submodules", pkg])

    for mod in HIDDEN_IMPORTS:
        cmd.extend(["--hidden-import", mod])

    for pkg in COLLECT_BINARIES:
        cmd.extend(["--collect-binaries", pkg])

    for mod in EXCLUDED_MODULES:
        cmd.extend(["--exclude-module", mod])

    cmd.append(str(main_py))
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Build {APP_NAME}.exe using PyInstaller."
    )
    parser.add_argument(
        "--onedir",
        action="store_true",
        help="Build a directory bundle instead of a single-file --onefile executable (useful for debugging).",
    )
    parser.add_argument(
        "--console",
        action="store_true",
        help="Keep console window attached instead of --windowed (useful for debugging).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify required assets and print the PyInstaller command without executing it.",
    )
    args = parser.parse_args(argv)

    try:
        cmd = build_pyinstaller_command(
            root=PROJECT_ROOT,
            onedir=args.onedir,
            console=args.console,
        )
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print("PyInstaller command:")
    print(" ", " ".join(f'"{c}"' if " " in c else c for c in cmd))

    if args.dry_run:
        print("Dry run complete (build not executed).")
        return 0

    if importlib.util.find_spec("PyInstaller") is None:
        print(
            "ERROR: PyInstaller is not installed in the current Python environment.\n"
            "Install it with: pip install pyinstaller>=6.0.0",
            file=sys.stderr,
        )
        return 1

    result = subprocess.run(cmd, cwd=str(PROJECT_ROOT), check=False)
    if result.returncode != 0:
        print(f"ERROR: PyInstaller exited with code {result.returncode}.", file=sys.stderr)
        return int(result.returncode)

    if args.onedir:
        out_path = PROJECT_ROOT / "dist" / APP_NAME / f"{APP_NAME}.exe"
    else:
        out_path = PROJECT_ROOT / "dist" / f"{APP_NAME}.exe"

    if out_path.is_file():
        size_mb = out_path.stat().st_size / (1024 * 1024)
        print(f"\nBuild succeeded: {out_path} ({size_mb:.2f} MB)")
    else:
        print(f"\nBuild finished, check output under: {PROJECT_ROOT / 'dist'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
