"""Build and package a Direct-GRAM patched Sonix SN32F290 flasher for AULA S75 Pro.

Provides:
- ``generate_addrs_header``: Emit ``addrs.h`` from ``FirmwareAnalysisReport``
- ``check_arm_toolchain``: Detect ``arm-none-eabi-gcc``, ``objcopy``, ``nm``, ``objdump``
- ``splice_thumb_bl``: Encode 32-bit Thumb BL jumps and verify via Capstone
- ``compute_fw_checksum16``: Compute Sonix ISP 16-bit LE halfword sum for RCDATA 4014
- ``analyze_and_build_flasher``: Archive stock backup + SHA-256 first, refuse
  F108Pro or unsafe/unverified images, compile ``s75_patch.c``, inject + splice
  (including SHA-256-locked v1.03 4-hook profile), verify boot marker & Capstone
  disassembly, and repackage a patched updater ``.exe`` copy with updated RCDATA 4014.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
from typing import Any
import zipfile

import capstone
import pefile

from .s75_fw_analyzer import (
    MIN_PATCH_FREE_SPACE,
    SN32_FLASH_MAX,
    SN32_SPI0_BASE,
    SN32_SPI0_DR,
    SN32_SPI0_STAT,
    FirmwareAnalysisReport,
    _select_firmware_zip_member,
    analyze_firmware_bytes,
    extract_rcdata_4000,
)

DEFAULT_PATCH_SRAM_ADDR = 0x20003F00
_ARM_BL_MIN_OFFSET = -0x1000000
_ARM_BL_MAX_OFFSET = 0xFFFFFE

VERIFIED_V103_SHA256 = "7ef0d72f267621beef543a8068602db253872a5a2a0291e4ccdb1a651e669e22"
BOOT_VALID_MARKER_OFFSET = 0x03FFFC
BOOT_VALID_MARKER_BYTES = bytes.fromhex("5555aaaa")

VERIFIED_V103_HOOKS: tuple[dict[str, Any], ...] = (
    {
        "addr": 0x00004638,
        "orig_bytes": bytes.fromhex("fff77afe"),
        "symbol": "patch_dispatch_hook",
        "desc": "hid_state_machine case 0 (bl 0x04330)",
    },
    {
        "addr": 0x000007C8,
        "orig_bytes": bytes.fromhex("0ff08afe"),
        "symbol": "patch_tft_ui_gate",
        "desc": "main() tft_ui_tick (bl 0x104E0)",
    },
    {
        "addr": 0x000007CC,
        "orig_bytes": bytes.fromhex("0ef015fb"),
        "symbol": "patch_tft_draw_gate",
        "desc": "main() tft_draw_exec (bl 0x0EDFA)",
    },
    {
        "addr": 0x0000465E,
        "orig_bytes": bytes.fromhex("fff779fb"),
        "symbol": "patch_ep3_bulk_hook",
        "desc": "hid_state_machine case 5 (bl 0x03D54)",
    },
)

_NM_LINE_RE = re.compile(r"^(?:([0-9a-fA-F]+)\s+)?([A-Za-z?])\s+(\S+)$")
_CREATE_NO_WINDOW = 0x08000000


def _subprocess_no_window_kwargs() -> dict[str, Any]:
    """Return Windows CREATE_NO_WINDOW kwargs so frozen GUI builds never flash consoles."""
    return {"creationflags": _CREATE_NO_WINDOW} if os.name == "nt" else {}


def _resolve_patch_source(c_patch_path: str | None) -> Path:
    """Locate ``s75_patch.c`` in source checkouts or PyInstaller frozen bundles."""
    if c_patch_path:
        return Path(c_patch_path)

    candidates: list[Path] = [Path(__file__).with_name("s75_patch.c")]
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        candidates.append(Path(meipass) / "firmware_patcher" / "s75_patch.c")
    if getattr(sys, "frozen", False):
        candidates.append(
            Path(sys.executable).resolve().parent / "firmware_patcher" / "s75_patch.c"
        )

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


@dataclass
class ToolchainStatus:
    """Availability status of the Arm GNU bare-metal compiler toolchain."""

    available: bool
    gcc_path: str | None = None
    objcopy_path: str | None = None
    size_path: str | None = None
    nm_path: str | None = None
    objdump_path: str | None = None
    version: str | None = None
    message: str = ""

    def __bool__(self) -> bool:
        return self.available


def _candidate_addr(candidate: Any) -> int:
    """Extract an integer address from a candidate dict, tuple, or int."""
    if isinstance(candidate, dict):
        return int(candidate.get("addr", 0))
    if isinstance(candidate, (tuple, list)) and candidate:
        return int(candidate[0])
    if isinstance(candidate, int):
        return candidate
    return 0


def _to_thumb_fn_addr(addr: int) -> int:
    """Set bit 0 for non-zero ARM Thumb function pointers."""
    return (addr | 1) if addr else 0


def compute_fw_checksum16(fw_bytes: bytes) -> int:
    """Compute Sonix ISP 16-bit little-endian halfword checksum (`RCDATA 4014`)."""
    if len(fw_bytes) % 2 != 0:
        raise ValueError(
            f"Firmware size must be even for 16-bit halfword checksum, got {len(fw_bytes)}"
        )
    count = len(fw_bytes) // 2
    return sum(struct.unpack(f"<{count}H", fw_bytes)) & 0xFFFF


def generate_addrs_header(
    report: FirmwareAnalysisReport,
    output_path: str | None = None,
    *,
    extra_addrs: dict[str, int] | None = None,
) -> str:
    """Generate ``addrs.h`` C header definitions from a ``FirmwareAnalysisReport``."""
    blit_raw = _candidate_addr(report.blit_candidates[0]) if report.blit_candidates else 0
    fill_raw = (
        _candidate_addr(report.fillrect_candidates[0]) if report.fillrect_candidates else 0
    )
    cmd_raw = (
        _candidate_addr(report.cmd_dispatch_candidates[0])
        if report.cmd_dispatch_candidates
        else 0
    )
    spi0_ref = report.spi0_dr_refs[0] if report.spi0_dr_refs else 0
    patch_base = report.free_space_addr or report.empty_flash_start

    lines = [
        "/* Auto-generated by s75_build_flasher.py - DO NOT EDIT MANUALLY */",
        "#ifndef S75_ADDRS_H",
        "#define S75_ADDRS_H",
        "",
        f'#define FW_SHA256            "{report.sha256}"',
        f"#define FW_SIZE              0x{report.size:08X}u",
        f"#define FW_SP_INIT           0x{report.sp_init:08X}u",
        f"#define FW_RESET_VECTOR      0x{report.reset_vector:08X}u",
        "",
        "#define SCREEN_W             135u",
        "#define SCREEN_H             240u",
        "#define LCD_X_OFFSET         52u",
        "#define LCD_Y_OFFSET         40u",
        f"#define SN32_FLASH_SIZE      0x{SN32_FLASH_MAX:08X}u",
        f"#define SN_SPI0_BASE         0x{SN32_SPI0_BASE:08X}u",
        f"#define SN32_SPI0_BASE       0x{SN32_SPI0_BASE:08X}u",
        f"#define SN32_SPI0_STAT       0x{SN32_SPI0_STAT:08X}u",
        f"#define SN32_SPI0_DR         0x{SN32_SPI0_DR:08X}u",
        "",
        f"#define ADDR_FREE_SPACE      0x{patch_base:08X}u",
        f"#define ADDR_PATCH_BASE      0x{patch_base:08X}u",
        f"#define FREE_SPACE_SIZE      0x{report.empty_flash_size:08X}u",
        f"#define ADDR_PATCH_SRAM      0x{DEFAULT_PATCH_SRAM_ADDR:08X}u",
        "",
        f"#define ADDR_BLIT_FN_RAW     0x{blit_raw:08X}u",
        f"#define ADDR_BLIT_FN         0x{_to_thumb_fn_addr(blit_raw):08X}u",
        f"#define ADDR_FILLRECT_FN_RAW 0x{fill_raw:08X}u",
        f"#define ADDR_FILLRECT_FN     0x{0:08X}u /* keep 0 unless verified signature */",
        f"#define ADDR_FILLRECT_CAND   0x{_to_thumb_fn_addr(fill_raw):08X}u",
        f"#define ADDR_CMD_DISPATCH    0x{_to_thumb_fn_addr(cmd_raw):08X}u",
        f"#define ADDR_SPI0_REF        0x{spi0_ref:08X}u",
    ]

    if extra_addrs:
        lines.append("")
        for macro_name, macro_val in sorted(extra_addrs.items()):
            safe_name = "".join(
                ch if (ch.isalnum() or ch == "_") else "_" for ch in macro_name
            ).upper()
            lines.append(f"#define {safe_name:<20} 0x{int(macro_val):08X}u")

    lines.extend(["", "#endif /* S75_ADDRS_H */", ""])
    content = "\n".join(lines)

    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content, encoding="utf-8")

    return content


def _find_tool(name: str) -> str | None:
    """Locate a binary on PATH, executable/project-local ``tools/``, or common Windows toolchain paths."""
    found = shutil.which(name)
    if found:
        return found

    exe_name = f"{name}.exe" if os.name == "nt" and not name.endswith(".exe") else name
    project_tools = Path(__file__).resolve().parents[1] / "tools"
    candidate_globs: list[Path] = []
    if getattr(sys, "frozen", False):
        candidate_globs.append(Path(sys.executable).resolve().parent / "tools")
    candidate_globs.extend(
        [
            project_tools,
            Path("C:/Program Files (x86)/Arm GNU Toolchain"),
            Path("C:/Program Files/Arm GNU Toolchain"),
            Path("C:/msys64/mingw64/bin"),
            Path("C:/msys64/ucrt64/bin"),
            Path.home() / "scoop" / "apps" / "gcc-arm-none-eabi" / "current" / "bin",
            Path("C:/ProgramData/chocolatey/bin"),
        ]
    )
    for root in candidate_globs:
        if not root.exists():
            continue
        direct = root / exe_name
        if direct.is_file():
            return str(direct)
        direct_bin = root / "bin" / exe_name
        if direct_bin.is_file():
            return str(direct_bin)
        for hit in sorted(root.glob(f"*/bin/{exe_name}")):
            if hit.is_file():
                return str(hit)
        for hit in sorted(root.glob(f"*/*/bin/{exe_name}")):
            if hit.is_file():
                return str(hit)
    return None


def check_arm_toolchain() -> ToolchainStatus:
    """Check whether ``arm-none-eabi-gcc``, ``objcopy``, ``nm``, and ``objdump`` are available."""
    gcc_path = _find_tool("arm-none-eabi-gcc")
    objcopy_path = _find_tool("arm-none-eabi-objcopy")
    size_path = _find_tool("arm-none-eabi-size")
    nm_path = _find_tool("arm-none-eabi-nm")
    objdump_path = _find_tool("arm-none-eabi-objdump")

    if not gcc_path or not objcopy_path:
        missing = [
            tool
            for tool, path in (
                ("arm-none-eabi-gcc", gcc_path),
                ("arm-none-eabi-objcopy", objcopy_path),
            )
            if not path
        ]
        return ToolchainStatus(
            available=False,
            gcc_path=gcc_path,
            objcopy_path=objcopy_path,
            size_path=size_path,
            nm_path=nm_path,
            objdump_path=objdump_path,
            version=None,
            message=(
                f"Missing Arm GNU Toolchain binaries: {', '.join(missing)}. "
                "Install Arm GNU Toolchain (e.g., `winget install Arm.GnuArmEmbeddedToolchain` "
                "or extract xpack arm-none-eabi-gcc into ./tools/)."
            ),
        )

    version_line: str | None = None
    try:
        proc = subprocess.run(
            [gcc_path, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            **_subprocess_no_window_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout:
            version_line = proc.stdout.splitlines()[0].strip()
    except OSError as exc:
        return ToolchainStatus(
            available=False,
            gcc_path=gcc_path,
            objcopy_path=objcopy_path,
            size_path=size_path,
            nm_path=nm_path,
            objdump_path=objdump_path,
            version=None,
            message=f"Found {gcc_path} but failed to execute --version: {exc}",
        )

    return ToolchainStatus(
        available=True,
        gcc_path=gcc_path,
        objcopy_path=objcopy_path,
        size_path=size_path,
        nm_path=nm_path,
        objdump_path=objdump_path,
        version=version_line,
        message=f"ARM toolchain ready ({version_line or gcc_path})",
    )


def _encode_thumb_bl(src_addr: int, dst_addr: int) -> bytes:
    """Encode an ARMv6-M 32-bit Thumb BL instruction from src_addr to dst_addr."""
    if (src_addr & 1) != 0:
        raise ValueError(f"src_addr must be 2-byte Thumb aligned, got 0x{src_addr:X}")
    target = dst_addr & ~1
    offset = target - (src_addr + 4)
    if (offset & 1) != 0:
        raise ValueError(f"BL target offset must be even, got {offset}")
    if not (_ARM_BL_MIN_OFFSET <= offset <= _ARM_BL_MAX_OFFSET):
        raise ValueError(
            f"BL jump out of +-16MB Cortex-M0 range: src=0x{src_addr:X}, "
            f"dst=0x{target:X}, offset={offset}"
        )

    s_bit = (offset >> 24) & 1
    i1 = (offset >> 23) & 1
    i2 = (offset >> 22) & 1
    j1 = i1 ^ s_bit ^ 1
    j2 = i2 ^ s_bit ^ 1
    imm10 = (offset >> 12) & 0x3FF
    imm11 = (offset >> 1) & 0x7FF

    hw1 = 0xF000 | (s_bit << 10) | imm10
    hw2 = 0xD000 | (j1 << 13) | (j2 << 11) | imm11
    return struct.pack("<HH", hw1, hw2)


def splice_thumb_bl(fw: bytes | bytearray, src_addr: int, dst_addr: int) -> bytes:
    """Splice a 32-bit Thumb BL instruction at ``src_addr`` -> ``dst_addr`` and verify via Capstone."""
    if src_addr < 0 or src_addr + 4 > len(fw):
        raise ValueError(
            f"src_addr 0x{src_addr:X} (+4) out of firmware bounds (size=0x{len(fw):X})"
        )

    bl_bytes = _encode_thumb_bl(src_addr, dst_addr)
    expected_target = dst_addr & ~1

    md = capstone.Cs(capstone.CS_ARCH_ARM, capstone.CS_MODE_THUMB)
    md.detail = True
    insns = list(md.disasm(bl_bytes, src_addr))
    if len(insns) != 1:
        raise ValueError(
            f"Capstone verification failed for BL at 0x{src_addr:X}: expected 1 insn, got {len(insns)}"
        )
    insn = insns[0]
    if insn.mnemonic != "bl" or insn.size != 4:
        raise ValueError(
            f"Capstone verification failed: got '{insn.mnemonic} {insn.op_str}' (size={insn.size})"
        )

    decoded_target = int(insn.op_str.strip().lstrip("#"), 0)
    if decoded_target != expected_target:
        raise ValueError(
            f"Capstone BL target mismatch: expected 0x{expected_target:X}, "
            f"decoded 0x{decoded_target:X}"
        )
    if insn.operands and insn.operands[0].type == capstone.arm.ARM_OP_IMM:
        imm_target = insn.operands[0].imm & 0xFFFFFFFF
        if imm_target != expected_target:
            raise ValueError(
                f"Capstone operand imm mismatch: expected 0x{expected_target:X}, "
                f"got 0x{imm_target:X}"
            )

    patched = bytearray(fw)
    patched[src_addr : src_addr + 4] = bl_bytes
    return bytes(patched)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _archive_stock_backup(exe_path: Path, backup_dir: Path) -> tuple[Path, Path, str]:
    """Archive an untouched copy of the stock updater .exe and its SHA-256 manifest first."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    raw_exe = exe_path.read_bytes()
    exe_sha = _sha256_bytes(raw_exe)
    short_hash = exe_sha[:12]

    backup_exe = backup_dir / f"{exe_path.stem}.stock.{short_hash}.exe"
    if not backup_exe.exists():
        shutil.copy2(exe_path, backup_exe)
    else:
        existing_sha = _sha256_bytes(backup_exe.read_bytes())
        if existing_sha != exe_sha:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_exe = backup_dir / f"{exe_path.stem}.stock.{short_hash}.{stamp}.exe"
            shutil.copy2(exe_path, backup_exe)

    # Verify backup integrity immediately.
    verified_sha = _sha256_bytes(backup_exe.read_bytes())
    if verified_sha != exe_sha:
        raise IOError(
            f"Stock backup verification failed: {verified_sha} != {exe_sha}"
        )

    sha_file = backup_dir / f"{backup_exe.name}.sha256"
    sha_file.write_text(f"{exe_sha}  {backup_exe.name}\n", encoding="utf-8")
    return backup_exe, sha_file, exe_sha


def _write_linker_script(ld_path: Path, base_addr: int, max_size: int) -> None:
    """Emit a minimal Cortex-M0 linker script anchored at free_space_addr."""
    ld_content = f"""ENTRY(patch_dispatch_hook)
MEMORY
{{
  PATCH_FLASH (rx) : ORIGIN = 0x{base_addr:08X}, LENGTH = 0x{max_size:X}
}}
SECTIONS
{{
  .text 0x{base_addr:08X} :
  {{
    KEEP(*(.text.entry))
    *(.text*)
    *(.rodata*)
    . = ALIGN(4);
  }} > PATCH_FLASH
  /DISCARD/ :
  {{
    *(.ARM.exidx*)
    *(.ARM.extab*)
    *(.comment)
    *(.note*)
  }}
}}
"""
    ld_path.write_text(ld_content, encoding="utf-8")


def _read_elf_symbols(toolchain: ToolchainStatus, elf_path: Path) -> dict[str, int]:
    """Read symbol addresses from compiled ELF using ``arm-none-eabi-nm``."""
    if not toolchain.nm_path:
        raise RuntimeError(
            "arm-none-eabi-nm was not found; cannot resolve exact ELF hook symbol addresses."
        )
    proc = subprocess.run(
        [toolchain.nm_path, "-n", str(elf_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        **_subprocess_no_window_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"arm-none-eabi-nm failed (exit {proc.returncode}): {proc.stderr or proc.stdout}"
        )

    symbols: dict[str, int] = {}
    undefined: list[str] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _NM_LINE_RE.match(line)
        if not match:
            continue
        addr_hex, sym_type, sym_name = match.groups()
        if sym_type == "U" or not addr_hex:
            undefined.append(sym_name)
            continue
        symbols[sym_name] = int(addr_hex, 16)

    if undefined:
        raise RuntimeError(
            f"Compiled patch ELF has undefined external symbols (libgcc/libc leak): {undefined}"
        )
    return symbols


def _compile_patch_c(
    toolchain: ToolchainStatus,
    c_patch_path: Path,
    build_dir: Path,
    base_addr: int,
    max_size: int,
) -> tuple[bytes, Path, Path]:
    """Compile s75_patch.c into a flat binary anchored at base_addr with zero warnings."""
    assert toolchain.gcc_path and toolchain.objcopy_path
    ld_path = build_dir / "patch.ld"
    elf_path = build_dir / "s75_patch.elf"
    bin_path = build_dir / "s75_patch.bin"
    _write_linker_script(ld_path, base_addr, max_size)

    gcc_cmd = [
        toolchain.gcc_path,
        "-mcpu=cortex-m0",
        "-mthumb",
        "-Os",
        "-ffreestanding",
        "-nostdlib",
        "-nostartfiles",
        "-fno-builtin",
        "-fno-jump-tables",
        "-Wall",
        "-Wextra",
        "-Werror",
        f"-I{build_dir}",
        f"-T{ld_path}",
        str(c_patch_path),
        "-o",
        str(elf_path),
    ]
    proc = subprocess.run(
        gcc_cmd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        **_subprocess_no_window_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"arm-none-eabi-gcc compilation failed (exit {proc.returncode}):\n"
            f"{proc.stderr or proc.stdout}"
        )

    objcopy_cmd = [
        toolchain.objcopy_path,
        "-O",
        "binary",
        str(elf_path),
        str(bin_path),
    ]
    proc_obj = subprocess.run(
        objcopy_cmd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        **_subprocess_no_window_kwargs(),
    )
    if proc_obj.returncode != 0:
        raise RuntimeError(
            f"arm-none-eabi-objcopy failed (exit {proc_obj.returncode}):\n"
            f"{proc_obj.stderr or proc_obj.stdout}"
        )

    patch_bin = bin_path.read_bytes()
    if not patch_bin:
        raise RuntimeError("Compiled s75_patch.bin is empty.")
    if len(patch_bin) > max_size:
        raise ValueError(
            f"Compiled patch ({len(patch_bin)} bytes) exceeds free flash size ({max_size} bytes)."
        )
    return patch_bin, elf_path, bin_path


def _find_verified_bl_hook(fw: bytes, report: FirmwareAnalysisReport) -> int | None:
    """Locate an existing 4-byte Thumb BL inside top cmd_dispatch candidate for safe splicing."""
    if not report.cmd_dispatch_candidates:
        return None
    fn_addr = _candidate_addr(report.cmd_dispatch_candidates[0])
    if fn_addr < 0x40 or fn_addr >= len(fw) - 4:
        return None

    window_end = min(len(fw), fn_addr + 512)
    md = capstone.Cs(capstone.CS_ARCH_ARM, capstone.CS_MODE_THUMB)
    md.detail = False
    md.skipdata = True
    for insn in md.disasm(fw[fn_addr:window_end], fn_addr):
        if insn.mnemonic == "bl" and insn.size == 4:
            return int(insn.address)
    return None


def _find_pe_rcdata_lang_entry(pe: pefile.PE, res_id: int) -> Any | None:
    """Locate the first language data entry for ``RT_RCDATA / <res_id>``."""
    if not hasattr(pe, "DIRECTORY_ENTRY_RESOURCE"):
        return None
    rcdata_type_id = pefile.RESOURCE_TYPE["RT_RCDATA"]
    res_str = str(res_id)
    for type_entry in pe.DIRECTORY_ENTRY_RESOURCE.entries:
        is_rcdata = type_entry.id == rcdata_type_id or (
            type_entry.name is not None and str(type_entry.name).upper() == "RCDATA"
        )
        if not is_rcdata or not hasattr(type_entry, "directory"):
            continue
        for res_entry in type_entry.directory.entries:
            is_match = res_entry.id == res_id or (
                res_entry.name is not None and str(res_entry.name) == res_str
            )
            if not is_match or not hasattr(res_entry, "directory"):
                continue
            for lang_entry in res_entry.directory.entries:
                if hasattr(lang_entry, "data"):
                    return lang_entry
    return None


def _repack_rcdata_4000_exe(
    orig_exe_path: Path,
    out_exe_path: Path,
    patched_fw: bytes,
    rc_offset: int,
    rc_size: int,
    raw_rcdata: bytes,
) -> tuple[int, bool]:
    """Build a patched updater .exe copy, updating RCDATA 4000 and RCDATA 4014 checksum.

    Returns:
        ``(checksum16, rc4014_updated)``
    """
    if raw_rcdata[:2] == b"PK" or zipfile.is_zipfile(io.BytesIO(raw_rcdata)):
        with zipfile.ZipFile(io.BytesIO(raw_rcdata), "r") as zf_in:
            target_member = _select_firmware_zip_member(zf_in)
            other_entries = [
                (info, zf_in.read(info.filename))
                for info in zf_in.infolist()
                if not info.is_dir() and info.filename != target_member
            ]

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(
            zip_buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
        ) as zf_out:
            zf_out.writestr(target_member, patched_fw)
            for info, payload in other_entries:
                zf_out.writestr(info.filename, payload)
        new_rcdata = zip_buf.getvalue()
    else:
        new_rcdata = patched_fw

    if len(new_rcdata) > rc_size:
        raise ValueError(
            f"Patched RCDATA 4000 payload ({len(new_rcdata)} bytes) exceeds original "
            f"resource slot ({rc_size} bytes); cannot repack without shifting PE sections."
        )

    checksum16 = compute_fw_checksum16(patched_fw)
    rc4014_text = f"{checksum16:04X}"
    rc4014_bytes = rc4014_text.encode("utf-16-le")
    rc4014_updated = False

    pe = pefile.PE(str(orig_exe_path), fast_load=False)
    try:
        padded = new_rcdata + (b"\x00" * (rc_size - len(new_rcdata)))
        pe.set_bytes_at_offset(rc_offset, padded)

        entry_4000 = _find_pe_rcdata_lang_entry(pe, 4000)
        if entry_4000 is not None:
            entry_4000.data.struct.Size = len(new_rcdata)

        entry_4014 = _find_pe_rcdata_lang_entry(pe, 4014)
        if entry_4014 is not None:
            ds4014 = entry_4014.data.struct
            off4014 = pe.get_offset_from_rva(int(ds4014.OffsetToData))
            size4014 = int(ds4014.Size)
            if off4014 is None or off4014 < 0 or size4014 < len(rc4014_bytes):
                raise ValueError(
                    f"Cannot update RCDATA 4014 checksum: invalid slot offset={off4014}, "
                    f"size={size4014} (need >= {len(rc4014_bytes)} bytes)."
                )
            padded_4014 = rc4014_bytes + (b"\x00" * (size4014 - len(rc4014_bytes)))
            pe.set_bytes_at_offset(off4014, padded_4014)
            ds4014.Size = len(rc4014_bytes)
            rc4014_updated = True

        if pe.OPTIONAL_HEADER.CheckSum != 0:
            pe.OPTIONAL_HEADER.CheckSum = pe.generate_checksum()

        out_bytes = bytes(pe.write())
    finally:
        pe.close()

    out_exe_path.parent.mkdir(parents=True, exist_ok=True)
    out_exe_path.write_bytes(out_bytes)

    # Post-write integrity verification: re-extract both RCDATA 4000 and RCDATA 4014.
    verify_fw, _, _, _ = extract_rcdata_4000(str(out_exe_path))
    if verify_fw != patched_fw:
        raise IOError(
            f"Post-write RCDATA 4000 verification failed for '{out_exe_path}'."
        )

    if rc4014_updated:
        pe_chk = pefile.PE(str(out_exe_path), fast_load=False)
        try:
            chk_4014 = _find_pe_rcdata_lang_entry(pe_chk, 4014)
            if chk_4014 is None:
                raise IOError("Post-write verification failed: RCDATA 4014 missing.")
            ds_chk = chk_4014.data.struct
            off_chk = pe_chk.get_offset_from_rva(int(ds_chk.OffsetToData))
            size_chk = int(ds_chk.Size)
            raw_chk = bytes(pe_chk.__data__[off_chk : off_chk + size_chk])
            if raw_chk != rc4014_bytes:
                raise IOError(
                    f"Post-write RCDATA 4014 mismatch: expected {rc4014_bytes!r} "
                    f"('{rc4014_text}'), got {raw_chk!r}."
                )
        finally:
            pe_chk.close()

    return checksum16, rc4014_updated


def _verify_boot_marker(fw_bytes: bytes, context: str) -> None:
    """Verify the SN32F290 valid-app boot marker `55 55 AA AA` at 0x03FFFC..0x03FFFF."""
    if len(fw_bytes) >= BOOT_VALID_MARKER_OFFSET + 4:
        marker = fw_bytes[BOOT_VALID_MARKER_OFFSET : BOOT_VALID_MARKER_OFFSET + 4]
        if marker != BOOT_VALID_MARKER_BYTES:
            raise ValueError(
                f"SN32F290 boot marker corrupted ({context}): expected "
                f"{BOOT_VALID_MARKER_BYTES.hex()} at 0x{BOOT_VALID_MARKER_OFFSET:06X}, "
                f"got {marker.hex()}."
            )


def analyze_and_build_flasher(
    exe_path: str,
    output_dir: str | None = None,
    *,
    c_patch_path: str | None = None,
    hook_addr: int | None = None,
    use_verified_profile: bool = False,
    allow_dry_run_without_toolchain: bool = False,
) -> dict[str, Any]:
    """Archive stock backup + SHA-256 first, validate S75Pro safety, compile & build patched flasher."""
    if hook_addr is not None and use_verified_profile:
        raise ValueError("Cannot specify both explicit hook_addr and use_verified_profile=True.")

    src_input = Path(exe_path)
    if not src_input.is_file():
        raise FileNotFoundError(f"Updater executable not found: {exe_path}")

    out_root = (
        Path(output_dir)
        if output_dir is not None
        else src_input.parent / f"{src_input.stem}_s75_patch_build"
    )
    out_root.mkdir(parents=True, exist_ok=True)
    backup_dir = out_root / "backups"

    # Support .zip archives containing a single vendor .exe updater (never misclassify
    # a Windows PE .exe that embeds a ZIP resource such as RCDATA 4011 as a .zip file).
    src_exe = src_input
    with src_input.open("rb") as _hdr_fh:
        _magic2 = _hdr_fh.read(2)
    is_pe_exe = _magic2 == b"MZ"
    if not is_pe_exe and (src_input.suffix.lower() == ".zip" or zipfile.is_zipfile(src_input)):
        with zipfile.ZipFile(src_input, "r") as zf:
            exe_members = [
                n for n in zf.namelist()
                if not n.endswith("/") and n.lower().endswith(".exe")
            ]
            if len(exe_members) == 1:
                extracted = backup_dir / Path(exe_members[0]).name
                backup_dir.mkdir(parents=True, exist_ok=True)
                extracted.write_bytes(zf.read(exe_members[0]))
                src_exe = extracted
            elif len(exe_members) > 1:
                raise ValueError(f"Expected 1 .exe inside zip, found {exe_members}")
            else:
                raise ValueError(f"No .exe updater found inside zip '{src_input.name}'")

    # 1. Always archive stock .exe backup + SHA-256 FIRST before any extraction/patching.
    backup_exe, backup_sha_file, stock_exe_sha = _archive_stock_backup(src_exe, backup_dir)

    # 2. Extract RCDATA 4000 firmware and archive stock .bin + SHA-256 too.
    fw_bytes, rc_offset, rc_size, raw_rcdata = extract_rcdata_4000(str(src_exe))
    report = analyze_firmware_bytes(fw_bytes)

    stock_bin_backup = backup_dir / f"{src_exe.stem}.stock.{report.sha256[:12]}.bin"
    if not stock_bin_backup.exists():
        stock_bin_backup.write_bytes(fw_bytes)
    stock_bin_sha_file = backup_dir / f"{stock_bin_backup.name}.sha256"
    stock_bin_sha_file.write_text(
        f"{report.sha256}  {stock_bin_backup.name}\n", encoding="utf-8"
    )

    manifest_path = backup_dir / f"{src_exe.stem}.backup_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "source_exe": str(src_exe.resolve()),
                "backup_exe": str(backup_exe.resolve()),
                "backup_exe_sha256": stock_exe_sha,
                "backup_bin": str(stock_bin_backup.resolve()),
                "backup_bin_sha256": report.sha256,
                "model_match": report.model_match,
                "is_safe_s75pro": report.is_safe_s75pro,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # 3. Safety gates: explicitly refuse F108Pro or any unsafe/unverified firmware.
    if report.model_match == "F108Pro":
        raise ValueError(
            "REFUSED: F108Pro firmware image detected. Stock backup saved at "
            f"'{backup_exe}', but building a flasher for F108Pro is blocked to prevent bricking."
        )
    if not report.is_safe_s75pro or report.model_match != "S75Pro" or report.errors:
        detail = "; ".join(report.errors) if report.errors else f"model_match={report.model_match}"
        raise ValueError(
            f"REFUSED: Firmware failed S75Pro safety verification ({detail}). "
            f"Stock backup preserved at '{backup_exe}'."
        )
    if report.free_space_addr == 0 or report.empty_flash_size < MIN_PATCH_FREE_SPACE:
        raise ValueError(
            f"REFUSED: Insufficient 0x400-aligned 0xFF empty space "
            f"(found {report.empty_flash_size} bytes, require >= {MIN_PATCH_FREE_SPACE})."
        )

    # 4. Generate addrs.h header for s75_patch.c.
    addrs_path = out_root / "addrs.h"
    generate_addrs_header(report, output_path=str(addrs_path))

    # 5. Safety gate: require verified profile or explicit hook_addr before splicing flash.
    if hook_addr is None and not use_verified_profile:
        return {
            "status": "analysis_and_backup_ready",
            "report": report,
            "backup_exe_path": str(backup_exe),
            "backup_sha256_path": str(backup_sha_file),
            "backup_bin_path": str(stock_bin_backup),
            "manifest_path": str(manifest_path),
            "addrs_header_path": str(addrs_path),
            "toolchain": check_arm_toolchain(),
            "patched_exe_path": None,
            "patched_bin_path": None,
        }

    # 5b. SHA-256 lock for verified v1.03 profile.
    has_orig_boot_marker = (
        len(fw_bytes) >= BOOT_VALID_MARKER_OFFSET + 4
        and fw_bytes[BOOT_VALID_MARKER_OFFSET : BOOT_VALID_MARKER_OFFSET + 4]
        == BOOT_VALID_MARKER_BYTES
    )
    if use_verified_profile:
        if report.sha256.lower() != VERIFIED_V103_SHA256:
            raise ValueError(
                "REFUSED: Firmware SHA-256 does not match verified v1.03 profile!\n"
                f"  Expected: {VERIFIED_V103_SHA256}\n"
                f"  Actual  : {report.sha256}\n"
                f"Stock backup preserved at '{backup_exe}'."
            )
        if len(fw_bytes) != SN32_FLASH_MAX:
            raise ValueError(
                f"REFUSED: Expected 256 KB (0x{SN32_FLASH_MAX:X}) firmware for v1.03 profile, "
                f"got 0x{len(fw_bytes):X}."
            )
        _verify_boot_marker(fw_bytes, "stock pre-patch")

    # 6. Check Arm GNU toolchain availability.
    toolchain = check_arm_toolchain()
    if not toolchain.available:
        if allow_dry_run_without_toolchain:
            return {
                "status": "dry_run_no_toolchain",
                "report": report,
                "backup_exe_path": str(backup_exe),
                "backup_sha256_path": str(backup_sha_file),
                "backup_bin_path": str(stock_bin_backup),
                "manifest_path": str(manifest_path),
                "addrs_header_path": str(addrs_path),
                "toolchain": toolchain,
                "patched_exe_path": None,
                "patched_bin_path": None,
            }
        raise RuntimeError(
            f"{toolchain.message} Stock backup ({backup_exe}) and addrs.h ({addrs_path}) were saved."
        )

    # 7. Compile s75_patch.c at free_space_addr and resolve exact ELF symbols.
    patch_src = _resolve_patch_source(c_patch_path)
    if not patch_src.is_file():
        raise FileNotFoundError(f"C patch source not found: {patch_src}")

    patch_bin, elf_path, patch_bin_path = _compile_patch_c(
        toolchain,
        patch_src,
        out_root,
        report.free_space_addr,
        report.empty_flash_size,
    )
    elf_symbols = _read_elf_symbols(toolchain, elf_path) if toolchain.nm_path else {}

    # Verify target flash range is strictly erased 0xFF and does not touch boot marker.
    free_end = report.free_space_addr + len(patch_bin)
    if free_end > len(fw_bytes):
        raise ValueError("Patch binary overflows firmware image bounds.")
    if has_orig_boot_marker and free_end > BOOT_VALID_MARKER_OFFSET:
        raise ValueError(
            f"Patch binary end 0x{free_end:06X} overlaps SN32F290 boot marker at "
            f"0x{BOOT_VALID_MARKER_OFFSET:06X}."
        )
    target_slice = fw_bytes[report.free_space_addr : free_end]
    if any(b != 0xFF for b in target_slice):
        raise ValueError(
            f"Target flash region 0x{report.free_space_addr:X}..0x{free_end:X} is not purely 0xFF."
        )

    patched_fw = bytearray(fw_bytes)
    patched_fw[report.free_space_addr : free_end] = patch_bin
    patched_fw_bytes = bytes(patched_fw)

    # 8. Splice Thumb BL hook(s) and verify every spliced instruction with Capstone.
    hooks_spliced: list[dict[str, Any]] = []
    chosen_hook: int | None = None

    if use_verified_profile:
        if not elf_symbols:
            raise RuntimeError(
                "arm-none-eabi-nm is required to resolve exact ELF symbol addresses "
                "for --verified-v103 profile."
            )
        for spec in VERIFIED_V103_HOOKS:
            h_addr: int = spec["addr"]
            expected_orig: bytes = spec["orig_bytes"]
            sym_name: str = spec["symbol"]

            actual_orig = fw_bytes[h_addr : h_addr + 4]
            if actual_orig != expected_orig:
                raise ValueError(
                    f"REFUSED: Original opcode mismatch at 0x{h_addr:06X} ({spec['desc']}): "
                    f"expected {expected_orig.hex()}, got {actual_orig.hex()}."
                )
            if sym_name not in elf_symbols:
                raise RuntimeError(
                    f"Required hook symbol '{sym_name}' not found in compiled ELF '{elf_path}'."
                )
            sym_addr = elf_symbols[sym_name] & ~1
            if not (report.free_space_addr <= sym_addr < free_end):
                raise ValueError(
                    f"Symbol '{sym_name}' address 0x{sym_addr:08X} lies outside injected patch "
                    f"range 0x{report.free_space_addr:08X}..0x{free_end:08X}."
                )

            patched_fw_bytes = splice_thumb_bl(patched_fw_bytes, h_addr, sym_addr)
            hooks_spliced.append(
                {
                    "addr": h_addr,
                    "orig_bytes": expected_orig.hex(),
                    "patched_bytes": patched_fw_bytes[h_addr : h_addr + 4].hex(),
                    "symbol": sym_name,
                    "target_addr": sym_addr,
                    "desc": spec["desc"],
                }
            )
        chosen_hook = VERIFIED_V103_HOOKS[0]["addr"]
    else:
        chosen_hook = hook_addr if hook_addr is not None else _find_verified_bl_hook(fw_bytes, report)
        if chosen_hook is None:
            raise ValueError(
                "Could not automatically locate a safe 4-byte Thumb BL hook site in "
                "cmd_dispatch_candidates; pass an explicit verified `hook_addr`."
            )
        target_addr = elf_symbols.get("patch_dispatch_hook", report.free_space_addr) & ~1
        patched_fw_bytes = splice_thumb_bl(patched_fw_bytes, chosen_hook, target_addr)
        hooks_spliced.append(
            {
                "addr": chosen_hook,
                "orig_bytes": fw_bytes[chosen_hook : chosen_hook + 4].hex(),
                "patched_bytes": patched_fw_bytes[chosen_hook : chosen_hook + 4].hex(),
                "symbol": "patch_dispatch_hook",
                "target_addr": target_addr,
                "desc": "explicit custom hook",
            }
        )

    # Verify boot marker is 100% intact after patching.
    if has_orig_boot_marker:
        _verify_boot_marker(patched_fw_bytes, "post-patch")

    # Re-verify patched binary still passes Cortex-M0 + S75Pro safety checks.
    post_report = analyze_firmware_bytes(patched_fw_bytes)
    if not post_report.is_safe_s75pro:
        raise ValueError(
            f"Post-patch firmware failed safety validation: {'; '.join(post_report.errors)}"
        )

    patched_bin_path = out_root / f"{src_exe.stem}.patched_directgram.bin"
    patched_bin_path.write_bytes(patched_fw_bytes)
    patched_bin_sha = _sha256_bytes(patched_fw_bytes)
    (out_root / f"{patched_bin_path.name}.sha256").write_text(
        f"{patched_bin_sha}  {patched_bin_path.name}\n", encoding="utf-8"
    )

    # 9. Repackage patched RCDATA 4000 + recalculated RCDATA 4014 into a new .exe copy.
    patched_exe_path = out_root / f"{src_exe.stem}_patched_directgram.exe"
    fw_checksum16, rc4014_updated = _repack_rcdata_4000_exe(
        src_exe,
        patched_exe_path,
        patched_fw_bytes,
        rc_offset,
        rc_size,
        raw_rcdata,
    )
    patched_exe_sha = _sha256_bytes(patched_exe_path.read_bytes())
    (out_root / f"{patched_exe_path.name}.sha256").write_text(
        f"{patched_exe_sha}  {patched_exe_path.name}\n", encoding="utf-8"
    )

    return {
        "status": "built",
        "profile": "verified_v103" if use_verified_profile else "custom_single_hook",
        "report": report,
        "post_patch_report": post_report,
        "backup_exe_path": str(backup_exe),
        "backup_sha256_path": str(backup_sha_file),
        "backup_bin_path": str(stock_bin_backup),
        "manifest_path": str(manifest_path),
        "addrs_header_path": str(addrs_path),
        "patch_elf_path": str(elf_path),
        "patch_bin_path": str(patch_bin_path),
        "patch_size": len(patch_bin),
        "elf_symbols": elf_symbols,
        "hook_addr": chosen_hook,
        "hooks_spliced": hooks_spliced,
        "fw_checksum16": fw_checksum16,
        "rcdata_4014_hex": f"{fw_checksum16:04X}",
        "rcdata_4014_updated": rc4014_updated,
        "patched_bin_path": str(patched_bin_path),
        "patched_bin_sha256": patched_bin_sha,
        "patched_exe_path": str(patched_exe_path),
        "patched_exe_sha256": patched_exe_sha,
        "toolchain": toolchain,
    }


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build Direct-GRAM patched AULA S75 Pro firmware flasher."
    )
    parser.add_argument("exe_path", nargs="?", help="Path to stock S75 Pro updater .exe")
    parser.add_argument("-o", "--output-dir", default=None, help="Output build directory")
    parser.add_argument(
        "--verified-v103",
        action="store_true",
        help="Use SHA-256-locked verified v1.03 4-hook Direct-GRAM v2 profile",
    )
    parser.add_argument(
        "--hook-addr",
        type=lambda s: int(s, 0),
        default=None,
        help="Explicit single BL hook address",
    )
    parser.add_argument(
        "--check-toolchain",
        action="store_true",
        help="Check Arm GNU toolchain availability and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run backup, safety checks, and addrs.h generation even if GCC is missing",
    )
    args = parser.parse_args(argv)

    if args.check_toolchain:
        status = check_arm_toolchain()
        print(status.message)
        if status.gcc_path:
            print(f"  gcc    : {status.gcc_path}")
        if status.objcopy_path:
            print(f"  objcopy: {status.objcopy_path}")
        if status.nm_path:
            print(f"  nm     : {status.nm_path}")
        if status.objdump_path:
            print(f"  objdump: {status.objdump_path}")
        return 0 if status.available else 1

    if not args.exe_path:
        parser.error("exe_path is required unless --check-toolchain is passed")

    result = analyze_and_build_flasher(
        args.exe_path,
        args.output_dir,
        hook_addr=args.hook_addr,
        use_verified_profile=args.verified_v103,
        allow_dry_run_without_toolchain=args.dry_run,
    )
    print(f"Status       : {result['status']}")
    print(f"Stock Backup : {result['backup_exe_path']}")
    print(f"addrs.h      : {result['addrs_header_path']}")
    if result.get("hooks_spliced"):
        print(f"Patch Size   : {result['patch_size']} bytes")
        for h in result["hooks_spliced"]:
            print(
                f"  Hook 0x{h['addr']:06X} ({h['orig_bytes']} -> {h['patched_bytes']}) "
                f"-> {h['symbol']} @ 0x{h['target_addr']:06X}"
            )
    if result.get("patched_exe_path"):
        print(f"RCDATA 4014  : {result['rcdata_4014_hex']} (updated={result['rcdata_4014_updated']})")
        print(f"Patched BIN  : {result['patched_bin_path']}")
        print(f"BIN SHA-256  : {result['patched_bin_sha256']}")
        print(f"Patched EXE  : {result['patched_exe_path']}")
        print(f"EXE SHA-256  : {result['patched_exe_sha256']}")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
