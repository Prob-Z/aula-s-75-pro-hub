"""Sonix SN32F290 Firmware Analyzer for AULA S75 Pro (135x240 TFT).

Extracts embedded firmware from PE updater resources (RCDATA 4000 ZIP),
validates ARM Cortex-M0 vector tables, verifies S75/S75Pro model strings
while explicitly rejecting F108/F108Pro images, locates 0x400-aligned 0xFF
free flash blocks, and disassembles Thumb code via Capstone to detect
SPI0_DR (0x4001C01C) references, BL hot targets, fill-rect routines, and
HID command dispatchers.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
import hashlib
import io
import json
from pathlib import Path
import re
import struct
import sys
from typing import Any, Literal
import zipfile

import capstone
import pefile

ModelMatch = Literal["S75Pro", "F108Pro", "UNKNOWN"]

SN32_SPI0_BASE = 0x4001C000
SN32_SPI0_STAT = 0x4001C00C
SN32_SPI0_DR = 0x4001C01C
SN32_FLASH_MAX = 0x40000
SN32_SRAM_START = 0x20000000
SN32_SRAM_END = 0x20020000
FLASH_SECTOR_ALIGN = 0x400
MIN_PATCH_FREE_SPACE = 4096

_LDR_PC_RE = re.compile(r"^r(\d+),\s*\[pc(?:,\s*#(-?(?:0x[0-9a-fA-F]+|\d+)))?\]$")
_MEM_OFFSET_RE = re.compile(r"^r(\d+),\s*\[r(\d+)(?:,\s*#(-?(?:0x[0-9a-fA-F]+|\d+)))?\]$")
_CMP_IMM_RE = re.compile(r"^r(\d+),\s*#(-?(?:0x[0-9a-fA-F]+|\d+))$")
_PUSH_RE = re.compile(r"^\{([^}]+)\}$")

_COND_BRANCHES = frozenset(
    {
        "beq",
        "bne",
        "bcs",
        "bhs",
        "bcc",
        "blo",
        "bmi",
        "bpl",
        "bvs",
        "bvc",
        "bhi",
        "bls",
        "bge",
        "blt",
        "bgt",
        "ble",
        "beq.w",
        "bne.w",
    }
)
_ALL_BRANCHES = _COND_BRANCHES | frozenset({"b", "b.w"})

_F108_ASCII_RE = re.compile(
    rb"(?<![0-9A-Za-z])(?:aula[-_\s]*)?f108(?:\s*[-_]?\s*pro)?(?![0-9])",
    re.IGNORECASE,
)
_S75PRO_ASCII_RE = re.compile(
    rb"(?<![0-9A-Za-z])(?:aula[-_\s]*)?s75\s*[-_]?\s*pro(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_S75_ASCII_RE = re.compile(
    rb"(?<![0-9A-Za-z])(?:aula[-_\s]*)?s75(?![0-9A-Za-z])",
    re.IGNORECASE,
)


@dataclass
class FirmwareAnalysisReport:
    """Structured analysis and safety report for an SN32F290 firmware image."""

    sha256: str
    size: int
    sp_init: int
    reset_vector: int
    model_match: ModelMatch
    is_safe_s75pro: bool
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    empty_flash_start: int = 0
    empty_flash_size: int = 0
    spi0_dr_refs: list[int] = field(default_factory=list)
    blit_candidates: list[dict[str, Any]] = field(default_factory=list)
    cmd_dispatch_candidates: list[dict[str, Any]] = field(default_factory=list)
    fillrect_candidates: list[dict[str, Any]] = field(default_factory=list)
    free_space_addr: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize report into a JSON-friendly dictionary."""
        return asdict(self)

    def format_summary(self) -> str:
        """Format a human-readable summary of the firmware analysis."""
        lines = [
            f"SHA-256         : {self.sha256}",
            f"Size            : {self.size} bytes (0x{self.size:X})",
            f"SP Init         : 0x{self.sp_init:08X}",
            f"Reset Vector    : 0x{self.reset_vector:08X}",
            f"Model Match     : {self.model_match}",
            f"Safe S75 Pro    : {self.is_safe_s75pro}",
            f"Empty Flash     : 0x{self.empty_flash_start:08X} ({self.empty_flash_size} bytes)",
            f"Free Space Addr : 0x{self.free_space_addr:08X}",
            f"SPI0_DR Refs    : {len(self.spi0_dr_refs)}",
            f"Blit Candidates : {len(self.blit_candidates)}",
            f"FillRect Cands  : {len(self.fillrect_candidates)}",
            f"Cmd Dispatchers : {len(self.cmd_dispatch_candidates)}",
        ]
        if self.errors:
            lines.append("Errors:")
            lines.extend(f"  - {err}" for err in self.errors)
        if self.warnings:
            lines.append("Warnings:")
            lines.extend(f"  - {warn}" for warn in self.warnings)
        return "\n".join(lines)


def _select_firmware_zip_member(zf: zipfile.ZipFile) -> str:
    """Select the primary firmware binary entry inside a ZIP archive."""
    files = [info for info in zf.infolist() if not info.is_dir() and info.file_size > 0]
    if not files:
        raise ValueError("ZIP archive inside RCDATA 4000 contains no non-empty files.")

    bin_files = [info for info in files if info.filename.lower().endswith(".bin")]
    pool = bin_files if bin_files else files

    def _score_member(info: zipfile.ZipInfo) -> tuple[int, int]:
        name_l = info.filename.lower()
        score = 0
        if "s75" in name_l:
            score += 40
        if "fw" in name_l or "firmware" in name_l or "app" in name_l:
            score += 20
        if "boot" in name_l or "dongle" in name_l:
            score -= 25
        return (score, info.file_size)

    best = max(pool, key=_score_member)
    return best.filename


def _looks_like_cortex_m0_prefix(data: bytes) -> bool:
    """Quickly check whether bytes start with a plausible Cortex-M0 vector table."""
    if len(data) < 64:
        return False
    sp_init, reset_vec = struct.unpack_from("<II", data, 0)
    if not (SN32_SRAM_START < sp_init <= SN32_SRAM_END) or (sp_init & 0x3) != 0:
        return False
    if (reset_vec & 1) == 0:
        return False
    reset_addr = reset_vec & ~1
    return 0x10 <= reset_addr < len(data)


def extract_rcdata_4000(path: str) -> tuple[bytes, int, int, bytes]:
    """Extract firmware bytes and PE RCDATA 4000 location from a Windows updater .exe.

    Returns:
        (fw_bytes, rcdata_file_offset, rcdata_size, raw_rcdata_bytes)
    """
    exe_path = Path(path)
    if not exe_path.is_file():
        raise FileNotFoundError(f"Executable not found: {path}")

    pe = pefile.PE(str(exe_path), fast_load=False)
    try:
        if not hasattr(pe, "DIRECTORY_ENTRY_RESOURCE"):
            raise ValueError(f"PE file has no resource directory: {path}")

        rcdata_type_id = pefile.RESOURCE_TYPE["RT_RCDATA"]
        target_entry = None
        for type_entry in pe.DIRECTORY_ENTRY_RESOURCE.entries:
            is_rcdata = type_entry.id == rcdata_type_id or (
                type_entry.name is not None and str(type_entry.name).upper() == "RCDATA"
            )
            if not is_rcdata or not hasattr(type_entry, "directory"):
                continue
            for res_entry in type_entry.directory.entries:
                is_4000 = res_entry.id == 4000 or (
                    res_entry.name is not None and str(res_entry.name) == "4000"
                )
                if is_4000 and hasattr(res_entry, "directory"):
                    target_entry = res_entry
                    break
            if target_entry is not None:
                break

        if target_entry is None:
            raise ValueError(f"RCDATA 4000 resource not found in PE file: {path}")

        lang_entries = [
            entry for entry in target_entry.directory.entries if hasattr(entry, "data")
        ]
        if not lang_entries:
            raise ValueError(f"RCDATA 4000 resource contains no data entries: {path}")

        data_struct = lang_entries[0].data.struct
        data_rva = int(data_struct.OffsetToData)
        rc_size = int(data_struct.Size)
        rc_offset = pe.get_offset_from_rva(data_rva)
        if rc_offset is None or rc_offset < 0 or rc_offset + rc_size > len(pe.__data__):
            raise ValueError(
                f"Invalid RCDATA 4000 offset/size in {path}: "
                f"rva=0x{data_rva:X}, offset={rc_offset}, size={rc_size}"
            )
        raw_rcdata = bytes(pe.__data__[rc_offset : rc_offset + rc_size])
    finally:
        pe.close()

    if raw_rcdata[:2] == b"PK" or zipfile.is_zipfile(io.BytesIO(raw_rcdata)):
        with zipfile.ZipFile(io.BytesIO(raw_rcdata), "r") as zf:
            member_name = _select_firmware_zip_member(zf)
            fw_bytes = zf.read(member_name)
    elif _looks_like_cortex_m0_prefix(raw_rcdata):
        fw_bytes = raw_rcdata
    else:
        raise ValueError(
            f"RCDATA 4000 in {path} is neither a valid ZIP archive nor a Cortex-M0 image."
        )

    return fw_bytes, int(rc_offset), int(rc_size), raw_rcdata


def _compile_utf16le_ci_pattern(text: str) -> re.Pattern[bytes]:
    """Build a case-insensitive UTF-16LE byte regex for an ASCII identifier."""
    parts: list[bytes] = []
    for ch in text:
        if "a" <= ch.lower() <= "z":
            lo = ch.lower().encode("ascii")
            hi = ch.upper().encode("ascii")
            parts.append(b"[" + lo + hi + b"]\x00")
        else:
            parts.append(re.escape(ch.encode("ascii")) + b"\x00")
    return re.compile(b"".join(parts))


_UTF16_F108_PATTERNS = (
    _compile_utf16le_ci_pattern("F108Pro"),
    _compile_utf16le_ci_pattern("F108 Pro"),
    _compile_utf16le_ci_pattern("F108-Pro"),
    _compile_utf16le_ci_pattern("F108_Pro"),
    _compile_utf16le_ci_pattern("F108"),
)
_UTF16_S75PRO_PATTERNS = (
    _compile_utf16le_ci_pattern("S75Pro"),
    _compile_utf16le_ci_pattern("S75 Pro"),
    _compile_utf16le_ci_pattern("S75-Pro"),
    _compile_utf16le_ci_pattern("S75_Pro"),
    _compile_utf16le_ci_pattern("AULA-S75"),
    _compile_utf16le_ci_pattern("AULA S75"),
)
_UTF16_S75_PATTERN = _compile_utf16le_ci_pattern("S75")


def _detect_model_strings(
    fw: bytes, errors: list[str], warnings: list[str]
) -> ModelMatch:
    """Detect S75/S75Pro vs F108/F108Pro model strings in ASCII and UTF-16LE."""
    f108_hits: list[str] = []
    for m in _F108_ASCII_RE.finditer(fw):
        f108_hits.append(f"ASCII '{m.group(0).decode('ascii', errors='replace')}' @ 0x{m.start():X}")
    for pat in _UTF16_F108_PATTERNS:
        m = pat.search(fw)
        if m:
            decoded = m.group(0).decode("utf-16-le", errors="replace")
            f108_hits.append(f"UTF-16LE '{decoded}' @ 0x{m.start():X}")
            break

    if f108_hits:
        errors.append(
            "REJECTED F108Pro firmware detected ("
            + "; ".join(f108_hits[:3])
            + ") — flashing F108Pro firmware onto AULA S75 Pro will brick the keyboard."
        )
        return "F108Pro"

    has_s75pro = bool(_S75PRO_ASCII_RE.search(fw)) or any(
        pat.search(fw) is not None for pat in _UTF16_S75PRO_PATTERNS
    )
    if has_s75pro:
        return "S75Pro"

    has_s75 = bool(_S75_ASCII_RE.search(fw)) or (_UTF16_S75_PATTERN.search(fw) is not None)
    if has_s75:
        warnings.append(
            "Found 'S75' identifier string without explicit 'Pro' suffix; treating as S75Pro."
        )
        return "S75Pro"

    errors.append(
        "Model verification failed: no S75/S75Pro identifier string found in ASCII or UTF-16LE."
    )
    return "UNKNOWN"


def _validate_vector_table(
    fw: bytes, errors: list[str], warnings: list[str]
) -> tuple[int, int]:
    """Validate Cortex-M0 vector table and return (sp_init, reset_vector)."""
    if len(fw) < 64:
        sp_init = struct.unpack_from("<I", fw, 0)[0] if len(fw) >= 4 else 0
        reset_vec = struct.unpack_from("<I", fw, 4)[0] if len(fw) >= 8 else 0
        errors.append(
            f"Firmware too small ({len(fw)} bytes): minimum 64 bytes required for Cortex-M0 vector table."
        )
        return sp_init, reset_vec

    sp_init, reset_vec = struct.unpack_from("<II", fw, 0)
    if not (SN32_SRAM_START < sp_init <= SN32_SRAM_END) or (sp_init & 0x3) != 0:
        errors.append(
            f"Invalid initial MSP 0x{sp_init:08X}: expected 4-byte aligned SRAM address in "
            f"0x{SN32_SRAM_START:08X}..0x{SN32_SRAM_END:08X}."
        )

    if (reset_vec & 1) == 0:
        errors.append(
            f"Invalid reset vector 0x{reset_vec:08X}: Cortex-M0 Thumb bit (bit 0) must be 1."
        )
    else:
        reset_addr = reset_vec & ~1
        if reset_addr < 0x10 or reset_addr >= len(fw):
            errors.append(
                f"Reset vector target 0x{reset_addr:08X} lies outside firmware image "
                f"(size 0x{len(fw):X})."
            )
        else:
            if reset_addr < 0x40:
                warnings.append(
                    f"Reset vector target 0x{reset_addr:08X} overlaps standard 64-byte vector table."
                )
            if reset_addr + 2 <= len(fw) and fw[reset_addr : reset_addr + 2] == b"\xff\xff":
                errors.append(
                    f"Reset vector target 0x{reset_addr:08X} points to erased flash (0xFFFF)."
                )

    for vec_idx in (2, 3, 11, 14, 15):
        vec = struct.unpack_from("<I", fw, vec_idx * 4)[0]
        if vec == 0:
            continue
        if (vec & 1) == 0 or (vec & ~1) >= max(len(fw), SN32_FLASH_MAX):
            errors.append(
                f"Invalid core exception vector #{vec_idx} = 0x{vec:08X} "
                "(expected Thumb odd address within flash)."
            )

    if len(fw) > SN32_FLASH_MAX:
        warnings.append(
            f"Firmware image size ({len(fw)} bytes) exceeds standard SN32F290 256 KB flash."
        )

    return sp_init, reset_vec


def _find_empty_flash_region(fw: bytes, warnings: list[str]) -> tuple[int, int, int]:
    """Locate the largest 0x400-aligned 0xFF region and check >= 4096 bytes availability.

    Returns:
        (empty_flash_start, empty_flash_size, free_space_addr)
    """
    n = len(fw)
    scan_start = min(0x40, n)
    best_aligned_start = 0
    best_aligned_size = 0
    best_raw_start = 0
    best_raw_size = 0

    i = scan_start
    while i < n:
        if fw[i] != 0xFF:
            i += 1
            continue
        run_start = i
        while i < n and fw[i] == 0xFF:
            i += 1
        run_end = i
        raw_len = run_end - run_start
        if raw_len > best_raw_size:
            best_raw_start = run_start
            best_raw_size = raw_len

        aligned_start = (run_start + FLASH_SECTOR_ALIGN - 1) & ~(FLASH_SECTOR_ALIGN - 1)
        if aligned_start < run_end:
            usable = run_end - aligned_start
            if usable > best_aligned_size:
                best_aligned_start = aligned_start
                best_aligned_size = usable

    if best_aligned_size >= MIN_PATCH_FREE_SPACE:
        return best_aligned_start, best_aligned_size, best_aligned_start

    if best_aligned_size > 0:
        warnings.append(
            f"Largest 0x400-aligned 0xFF region is {best_aligned_size} bytes at "
            f"0x{best_aligned_start:08X} (< {MIN_PATCH_FREE_SPACE} bytes required for auto-patch)."
        )
        return best_aligned_start, best_aligned_size, 0

    if best_raw_size > 0:
        warnings.append(
            f"No 0x400-aligned 0xFF region found (largest raw 0xFF run is {best_raw_size} bytes "
            f"at 0x{best_raw_start:08X})."
        )
        return best_raw_start, best_raw_size, 0

    warnings.append("No contiguous 0xFF empty flash region found.")
    return 0, 0, 0


def _iter_code_chunks(fw: bytes, start_offset: int) -> list[tuple[int, bytes]]:
    """Split firmware into non-erased chunks for fast Capstone linear disassembly."""
    n = len(fw)
    chunks: list[tuple[int, bytes]] = []
    cur_start: int | None = None
    i = start_offset & ~1
    while i < n:
        if fw[i] == 0xFF:
            j = i
            while j < n and fw[j] == 0xFF:
                j += 1
            if j - i >= 4:
                chunk_end = (i + 1) & ~1
                if cur_start is not None and chunk_end > cur_start:
                    chunks.append((cur_start, fw[cur_start:chunk_end]))
                    cur_start = None
                next_i = j & ~1
                i = next_i if next_i > i else (j + 1) & ~1
                continue
            if cur_start is None:
                cur_start = i & ~1
            i = j
        else:
            if cur_start is None:
                cur_start = i & ~1
            i += 1

    if cur_start is not None and cur_start < n:
        chunks.append((cur_start, fw[cur_start:n]))
    return chunks


def _parse_int_literal(token: str) -> int:
    return int(token.strip().lstrip("#"), 0)


def _find_enclosing_func(addr: int, func_starts: list[int], max_lookback: int = 1024) -> int:
    """Binary-search the nearest function start preceding addr."""
    lo, hi = 0, len(func_starts) - 1
    best = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        val = func_starts[mid]
        if val <= addr:
            best = val
            lo = mid + 1
        else:
            hi = mid - 1
    if best >= 0 and addr - best <= max_lookback:
        return best
    return addr


def _analyze_thumb_code(
    fw: bytes, reset_vector: int
) -> tuple[
    list[int],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Disassemble Thumb instructions with Capstone and extract code candidates."""
    if len(fw) < 64:
        return [], [], [], []

    md = capstone.Cs(capstone.CS_ARCH_ARM, capstone.CS_MODE_THUMB)
    md.detail = False
    md.skipdata = True

    code_start = 0x40
    # If the reset vector starts after a larger vector table and nothing precedes it,
    # keeping 0x40 ensures compact synthetic binaries with handlers at 0x40 are scanned.
    chunks = _iter_code_chunks(fw, code_start)

    insns: list[tuple[int, str, str]] = []
    for base_addr, chunk in chunks:
        for insn in md.disasm(chunk, base_addr):
            if insn.mnemonic == ".byte":
                continue
            insns.append((insn.address, insn.mnemonic, insn.op_str))

    if not insns:
        return [], [], [], []

    bl_counts: Counter[int] = Counter()
    bl_call_sites: dict[int, list[int]] = defaultdict(list)
    push_starts: set[int] = set()
    push_reg_counts: dict[int, int] = {}

    if (reset_vector & 1) == 1 and 0x40 <= (reset_vector & ~1) < len(fw):
        push_starts.add(reset_vector & ~1)

    spi0_dr_code_refs: set[int] = set()
    spi0_base_regs: dict[int, int] = {}  # reg_num -> expiry index
    matched_pool_addrs: set[int] = set()
    spi0_stat_funcs: set[int] = set()
    lcd_cmd_constants: dict[int, set[int]] = defaultdict(set)

    n_fw = len(fw)
    for idx, (addr, mnem, op_str) in enumerate(insns):
        if mnem == "push":
            m_push = _PUSH_RE.match(op_str)
            if m_push:
                regs = [r.strip() for r in m_push.group(1).split(",") if r.strip()]
                if "lr" in regs or len(regs) >= 2:
                    push_starts.add(addr)
                    push_reg_counts[addr] = len(regs)
            spi0_base_regs.clear()

        elif mnem == "bl":
            try:
                target = _parse_int_literal(op_str) & ~1
            except ValueError:
                target = -1
            if 0x40 <= target < n_fw and fw[target : target + 2] != b"\xff\xff":
                bl_counts[target] += 1
                bl_call_sites[target].append(addr)

        elif mnem == "ldr":
            m_ldr = _LDR_PC_RE.match(op_str)
            if m_ldr:
                reg = int(m_ldr.group(1))
                imm = _parse_int_literal(m_ldr.group(2)) if m_ldr.group(2) else 0
                pool_addr = ((addr + 4) & ~3) + imm
                if 0 <= pool_addr <= n_fw - 4:
                    val = struct.unpack_from("<I", fw, pool_addr)[0]
                    if val == SN32_SPI0_DR:
                        spi0_dr_code_refs.add(addr)
                        matched_pool_addrs.add(pool_addr)
                    elif val == SN32_SPI0_BASE:
                        spi0_base_regs[reg] = idx + 16
                        matched_pool_addrs.add(pool_addr)
                    elif val == SN32_SPI0_STAT:
                        spi0_stat_funcs.add(addr)
                    continue

        # Track [Rn, #0x1C] accesses when Rn holds SN32_SPI0_BASE.
        if mnem in ("str", "strh", "strb", "ldr", "ldrh", "ldrb"):
            m_mem = _MEM_OFFSET_RE.match(op_str)
            if m_mem:
                base_reg = int(m_mem.group(2))
                off = _parse_int_literal(m_mem.group(3)) if m_mem.group(3) else 0
                expiry = spi0_base_regs.get(base_reg)
                if expiry is not None and idx <= expiry:
                    if off == 0x1C:
                        spi0_dr_code_refs.add(addr)
                    elif off == 0x0C:
                        spi0_stat_funcs.add(addr)

        if mnem in ("movs", "cmp") and "#" in op_str:
            m_cmp = _CMP_IMM_RE.match(op_str)
            if m_cmp:
                try:
                    imm_val = _parse_int_literal(m_cmp.group(2))
                except ValueError:
                    imm_val = -1
                if imm_val in (0x2A, 0x2B, 0x2C, 0x87, 0xF0):
                    lcd_cmd_constants[addr].add(imm_val)

        if mnem in ("pop", "bx"):
            spi0_base_regs.clear()

    # Fallback scan for any literal pool occurrence of 0x4001C01C not yet matched by LDR.
    raw_pattern = struct.pack("<I", SN32_SPI0_DR)
    search_pos = code_start
    while True:
        hit = fw.find(raw_pattern, search_pos)
        if hit == -1:
            break
        if (hit & 3) == 0 and hit not in matched_pool_addrs:
            spi0_dr_code_refs.add(hit)
        search_pos = hit + 1

    spi0_dr_refs = sorted(spi0_dr_code_refs)

    # Combine PUSH prologues and hot BL targets to approximate function starts.
    func_start_set = set(push_starts)
    for target, cnt in bl_counts.items():
        if cnt >= 2:
            func_start_set.add(target)
    func_starts = sorted(func_start_set)

    # Map code facts to enclosing functions.
    func_spi0_refs: dict[int, list[int]] = defaultdict(list)
    for ref in spi0_dr_refs:
        fn = _find_enclosing_func(ref, func_starts)
        func_spi0_refs[fn].append(ref)

    func_stat_refs: set[int] = {_find_enclosing_func(a, func_starts) for a in spi0_stat_funcs}
    func_lcd_consts: dict[int, set[int]] = defaultdict(set)
    for a, consts in lcd_cmd_constants.items():
        func_lcd_consts[_find_enclosing_func(a, func_starts)].update(consts)

    func_out_bls: dict[int, list[int]] = defaultdict(list)
    func_has_loop: set[int] = set()
    func_has_muls: set[int] = set()
    func_insns: dict[int, list[tuple[int, str, str]]] = defaultdict(list)

    for addr, mnem, op_str in insns:
        fn = _find_enclosing_func(addr, func_starts)
        func_insns[fn].append((addr, mnem, op_str))
        if mnem == "bl":
            try:
                target = _parse_int_literal(op_str) & ~1
                if 0x40 <= target < n_fw:
                    func_out_bls[fn].append(target)
            except ValueError:
                pass
        elif mnem == "muls":
            func_has_muls.add(fn)
        elif mnem in _ALL_BRANCHES:
            try:
                br_target = _parse_int_literal(op_str)
                if fn <= br_target < addr:
                    func_has_loop.add(fn)
            except ValueError:
                pass

    spi0_direct_fns = set(func_spi0_refs.keys())

    # 1. Blit candidates: functions touching SPI0_DR directly or hot BL targets calling SPI0 helpers.
    blit_score_map: dict[int, dict[str, Any]] = {}
    all_blit_pool = set(spi0_direct_fns) | {t for t, c in bl_counts.items() if c >= 2}
    for fn in sorted(all_blit_pool):
        has_spi0 = fn in spi0_direct_fns
        calls_spi0 = any(callee in spi0_direct_fns for callee in func_out_bls.get(fn, ()))
        calls = bl_counts.get(fn, 0)
        has_loop = fn in func_has_loop
        has_stat = fn in func_stat_refs
        score = (
            (100 if has_spi0 else 0)
            + (45 if calls_spi0 else 0)
            + (25 if has_stat else 0)
            + (15 if has_loop else 0)
            + min(calls, 40) * 8
        )
        if has_spi0 or calls_spi0 or calls >= 3:
            blit_score_map[fn] = {
                "addr": fn,
                "bl_count": calls,
                "has_spi0": has_spi0,
                "calls_spi0": calls_spi0,
                "has_loop": has_loop,
                "spi0_ref_count": len(func_spi0_refs.get(fn, ())),
                "score": score,
            }

    blit_candidates = sorted(
        blit_score_map.values(),
        key=lambda item: (-item["score"], -item["bl_count"], item["addr"]),
    )[:20]
    top_blit_addrs = {item["addr"] for item in blit_candidates[:8]}

    # 2. Fill-rect candidates: functions with coordinate/pixel-count traits calling blit/SPI0 helpers.
    fillrect_list: list[dict[str, Any]] = []
    for fn, fn_body in func_insns.items():
        if fn < 0x40:
            continue
        out_bls = func_out_bls.get(fn, [])
        blit_calls = sum(1 for callee in out_bls if callee in top_blit_addrs or callee in spi0_direct_fns)
        reg_count = push_reg_counts.get(fn, 0)
        has_muls = fn in func_has_muls
        has_loop = fn in func_has_loop
        consts = func_lcd_consts.get(fn, set())
        has_spi0 = fn in spi0_direct_fns

        signals: list[str] = []
        score = 0
        if blit_calls >= 2:
            score += 45
            signals.append(f"calls_blit_x{blit_calls}")
        elif blit_calls == 1:
            score += 20
            signals.append("calls_blit")
        if has_spi0 and has_loop:
            score += 30
            signals.append("direct_spi0_loop")
        if reg_count >= 4:
            score += 18
            signals.append(f"push_{reg_count}_regs")
        if has_muls:
            score += 22
            signals.append("muls_area")
        if has_loop:
            score += 12
            signals.append("loop")
        if 0x87 in consts or 0xF0 in consts:
            score += 20
            signals.append("screen_dim_135_240")
        if consts & {0x2A, 0x2B, 0x2C}:
            score += 20
            signals.append("st7789_window_cmds")

        if score >= 35 and (blit_calls >= 1 or has_spi0 or has_muls or (consts & {0x2A, 0x2B, 0x2C})):
            fillrect_list.append(
                {
                    "addr": fn,
                    "bl_count": bl_counts.get(fn, 0),
                    "blit_call_count": blit_calls,
                    "score": score,
                    "signals": signals,
                }
            )

    fillrect_candidates = sorted(
        fillrect_list,
        key=lambda item: (-item["score"], -item["blit_call_count"], item["addr"]),
    )[:15]

    # 3. Command dispatch candidates: CMP+branch switch chains or jump tables inside functions.
    cmd_candidates: list[dict[str, Any]] = []
    for fn, fn_body in func_insns.items():
        if fn < 0x40:
            continue
        cmp_imms: list[int] = []
        cmp_branch_pairs = 0
        jump_table = False

        for k, (addr, mnem, op_str) in enumerate(fn_body):
            if mnem in ("cmp", "subs"):
                m_cmp = _CMP_IMM_RE.match(op_str)
                if m_cmp:
                    try:
                        imm = _parse_int_literal(m_cmp.group(2))
                    except ValueError:
                        continue
                    next_mnem = fn_body[k + 1][1] if k + 1 < len(fn_body) else ""
                    next2_mnem = fn_body[k + 2][1] if k + 2 < len(fn_body) else ""
                    if next_mnem in _COND_BRANCHES or next2_mnem in _COND_BRANCHES:
                        cmp_branch_pairs += 1
                        cmp_imms.append(imm)
                        if mnem == "cmp" and next_mnem == "bhi":
                            # Look ahead for Thumb-1 jump-table shift/pc-add pattern.
                            lookahead = [m for _, m, _ in fn_body[k + 2 : k + 8]]
                            if "lsls" in lookahead and ("add" in lookahead or "adds" in lookahead or "mov" in lookahead):
                                jump_table = True

        distinct_cases = sorted(set(cmp_imms))
        if cmp_branch_pairs >= 4 and (len(distinct_cases) >= 3 or jump_table):
            hid_bonus = 20 if any(c in (0x04, 0x06, 0x08, 0x23, 0x25, 0x55, 0xAA) for c in distinct_cases) else 0
            jt_bonus = 25 if jump_table else 0
            score = cmp_branch_pairs * 10 + len(distinct_cases) * 5 + hid_bonus + jt_bonus
            cmd_candidates.append(
                {
                    "addr": fn,
                    "cmp_count": cmp_branch_pairs,
                    "distinct_cases": distinct_cases[:24],
                    "jump_table": jump_table,
                    "out_bl_count": len(func_out_bls.get(fn, ())),
                    "score": score,
                }
            )

    cmd_dispatch_candidates = sorted(
        cmd_candidates,
        key=lambda item: (-item["score"], -item["cmp_count"], item["addr"]),
    )[:15]

    return spi0_dr_refs, blit_candidates, cmd_dispatch_candidates, fillrect_candidates


def analyze_firmware_bytes(fw: bytes) -> FirmwareAnalysisReport:
    """Validate and analyze a raw Sonix SN32F290 firmware binary image."""
    if not isinstance(fw, (bytes, bytearray, memoryview)):
        raise TypeError("fw must be bytes-like")
    fw_bytes = bytes(fw)
    sha256 = hashlib.sha256(fw_bytes).hexdigest()
    warnings: list[str] = []
    errors: list[str] = []

    sp_init, reset_vector = _validate_vector_table(fw_bytes, errors, warnings)
    model_match = _detect_model_strings(fw_bytes, errors, warnings)
    empty_start, empty_size, free_space_addr = _find_empty_flash_region(fw_bytes, warnings)

    if len(fw_bytes) >= 64:
        spi0_refs, blit_cands, cmd_cands, fillrect_cands = _analyze_thumb_code(
            fw_bytes, reset_vector
        )
    else:
        spi0_refs, blit_cands, cmd_cands, fillrect_cands = [], [], [], []

    is_safe = (
        model_match == "S75Pro"
        and len(errors) == 0
    )

    return FirmwareAnalysisReport(
        sha256=sha256,
        size=len(fw_bytes),
        sp_init=sp_init,
        reset_vector=reset_vector,
        model_match=model_match,
        is_safe_s75pro=is_safe,
        warnings=warnings,
        errors=errors,
        empty_flash_start=empty_start,
        empty_flash_size=empty_size,
        spi0_dr_refs=spi0_refs,
        blit_candidates=blit_cands,
        cmd_dispatch_candidates=cmd_cands,
        fillrect_candidates=fillrect_cands,
        free_space_addr=free_space_addr,
    )


def analyze_firmware_file(path: str) -> FirmwareAnalysisReport:
    """Load an updater .exe, .zip, or raw .bin firmware file and analyze it."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"Firmware file not found: {path}")

    head = target.read_bytes()
    if head[:2] == b"MZ":
        fw_bytes, _, _, _ = extract_rcdata_4000(str(target))
    elif head[:2] == b"PK" and zipfile.is_zipfile(io.BytesIO(head)):
        with zipfile.ZipFile(io.BytesIO(head), "r") as zf:
            member_name = _select_firmware_zip_member(zf)
            fw_bytes = zf.read(member_name)
    else:
        fw_bytes = head

    return analyze_firmware_bytes(fw_bytes)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Analyze AULA S75 Pro (SN32F290) firmware .exe/.zip/.bin images."
    )
    parser.add_argument("path", help="Path to updater .exe, .zip, or raw .bin firmware")
    parser.add_argument("--json", action="store_true", help="Output report as JSON")
    args = parser.parse_args(argv)

    report = analyze_firmware_file(args.path)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.format_summary())
    return 0 if report.is_safe_s75pro else 2


if __name__ == "__main__":
    sys.exit(_main())
