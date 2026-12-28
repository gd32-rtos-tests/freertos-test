#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gd32_builder.py — GD32 FreeRTOS 单次优化等级编译引擎

支持 Keil MDK / IAR EWARM / GD32EBuilder (GDEB) 三种 IDE。
每次 build_one() 只编译 **一个** IDE + **一个** 优化等级，立即返回 BuildResult，
供 GD32TestLib.py 实现「编译 → 下载 → 串口验证」的流水线。

与 build_all_opt.py 的区别：
  - 不含 CLI 入口，仅作库使用
  - patch/restore 使用原始字节内存（避免文件锁 / 换行符问题）
  - 每次编译后立即清理中间产物
"""

import os
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

# ═══════════════════════════════════════════════════════════════════
#  优化等级定义
# ═══════════════════════════════════════════════════════════════════

# Keil: <Optim> 1=O0 2=O1 3=O2 4=O3 6=Ofast 7=Os 8=Oz
#       <oTime>  0=size  1=speed
KEIL_OPT_LEVELS: dict = {
    "O0":    {"Optim": "1", "oTime": "0"},
    "O1":    {"Optim": "2", "oTime": "0"},
    "O2":    {"Optim": "3", "oTime": "0"},
    "O3":    {"Optim": "4", "oTime": "1"},
    "Ofast": {"Optim": "6", "oTime": "1"},
    "Os":    {"Optim": "7", "oTime": "0"},
    "Oz":    {"Optim": "8", "oTime": "0"},
}

IAR_OPT_LEVELS: dict = {
    "None":          {"CCOptLevel": "0", "CCOptStrategy": "0"},
    "Low":           {"CCOptLevel": "1", "CCOptStrategy": "0"},
    "Medium":        {"CCOptLevel": "2", "CCOptStrategy": "0"},
    "High_Balanced": {"CCOptLevel": "3", "CCOptStrategy": "0"},
    "High_Speed":    {"CCOptLevel": "3", "CCOptStrategy": "1"},
    "High_Size":     {"CCOptLevel": "3", "CCOptStrategy": "2"},
}

_GDEB_NS = "com.gigadevice.mbs.option.toolSettings.optimization.level"
GDEB_OPT_LEVELS: dict = {
    "O0":    {"enum": f"{_GDEB_NS}.none",     "flag": "-O0"},
    "O1":    {"enum": f"{_GDEB_NS}.optimize", "flag": "-O1"},
    "O2":    {"enum": f"{_GDEB_NS}.more",     "flag": "-O2"},
    "O3":    {"enum": f"{_GDEB_NS}.most",     "flag": "-O3"},
    "Ofast": {"enum": f"{_GDEB_NS}.most",     "flag": "-Ofast"},
    "Os":    {"enum": f"{_GDEB_NS}.size",     "flag": "-Os"},
    "Og":    {"enum": f"{_GDEB_NS}.none",     "flag": "-Og"},
}

CMAKE_OPT_LEVELS: dict = {
    "O0": {"flag": "-O0"},
    "O1": {"flag": "-O1"},
    "O2": {"flag": "-O2"},
    "O3": {"flag": "-O3"},
    "Os": {"flag": "-Os"},
    "Og": {"flag": "-Og"},
}

_IDE_OPT_MAP = {
    "keil":  KEIL_OPT_LEVELS,
    "iar":   IAR_OPT_LEVELS,
    "gdeb":  GDEB_OPT_LEVELS,
    "cmake": CMAKE_OPT_LEVELS,
}


# ═══════════════════════════════════════════════════════════════════
#  数据类
# ═══════════════════════════════════════════════════════════════════

@dataclass
class BuildResult:
    """单次编译结果。"""
    success:  bool
    hex_path: str = ""   # 成功时为 hex 文件绝对路径，失败时为空
    log:      str = ""   # 编译日志（含 stderr）


# ═══════════════════════════════════════════════════════════════════
#  工程发现
# ═══════════════════════════════════════════════════════════════════

def discover_series(
    freertos_root: Path,
    gdeb_build_config: str = "GD ARM MCU Debug",
) -> list:
    """
    扫描 freertos_root/ 下 GD32* 目录，返回所有已适配 FreeRTOS 工程的信息列表。

    期望结构::

        <freertos_root>/
          <Series>/           # e.g. GD32F4xx
            <Board>/          # e.g. GD32F470Z_EVAL
              Project/
                MDK-ARM/      # *.uvprojx  → Keil
                EWARM/        # *.ewp      → IAR
                GD32EBuilder/ # .cproject  → GDEB
                cmake_project/ # CMakeLists.txt → CMake

    每项返回 dict 包含路径信息，供 build_one() 使用。
    """
    results = []
    for series_dir in sorted(freertos_root.iterdir()):
        if not series_dir.is_dir():
            continue
        name = series_dir.name
        if not name.startswith("GD32") or "Demo_Suites" in name:
            continue

        for board_dir in sorted(series_dir.iterdir()):
            if not board_dir.is_dir() or "Firmware_Library" in board_dir.name:
                continue

            proj_dir  = board_dir / "Project"
            mdk_dir   = proj_dir / "MDK-ARM"
            ewarm_dir = proj_dir / "EWARM"
            gdeb_dir  = proj_dir / "GD32EBuilder"

            if not proj_dir.exists():
                continue

            # ── Keil ──────────────────────────────────────────────
            keil_projs = sorted(
                p for p in mdk_dir.glob("*.uvprojx")
                if not p.name.startswith("_")
            ) if mdk_dir.exists() else []

            # ── IAR ───────────────────────────────────────────────
            iar_projs = sorted(ewarm_dir.glob("*.ewp")) if ewarm_dir.exists() else []
            iar_keep: list = []
            if ewarm_dir.exists():
                for ext in ("*.ewd", "*.ewp", "*.ewt", "*.eww"):
                    iar_keep.extend(f.name for f in ewarm_dir.glob(ext))

            # ── GDEB ──────────────────────────────────────────────
            cproject_path = gdeb_dir / ".cproject"
            gdeb_project  = f"{name}_FreeRTOS"
            dot_project   = gdeb_dir / ".project"
            if dot_project.exists():
                txt = dot_project.read_text(encoding="utf-8", errors="replace")
                m = re.search(r"<name>([^<]+)</name>", txt)
                if m:
                    gdeb_project = m.group(1).strip()

            # Read actual build-config name from .cproject (each series differs)
            this_gdeb_cfg = gdeb_build_config  # global default
            if cproject_path.exists():
                try:
                    ctext = cproject_path.read_text(encoding="utf-8", errors="replace")
                    mc = re.search(
                        r'moduleId="org\.eclipse\.cdt\.core\.settings"[^>]+name="([^"]+)"',
                        ctext,
                    )
                    if mc:
                        this_gdeb_cfg = mc.group(1)
                except Exception:
                    pass

            has_keil = bool(keil_projs)
            has_iar  = bool(iar_projs)
            has_gdeb = cproject_path.exists()

            cmake_dir = proj_dir / "cmake_project"
            has_cmake = (cmake_dir / "CMakeLists.txt").exists()

            if not (has_keil or has_iar or has_gdeb or has_cmake):
                continue

            results.append({
                "series":            name,
                "board":             board_dir.name,
                "proj_dir":          proj_dir,
                "has_cmake":         has_cmake,
                "cmake_dir":         cmake_dir,
                "has_keil":          has_keil,
                "has_iar":           has_iar,
                "has_gdeb":          has_gdeb,
                "keil_proj":         keil_projs[0] if keil_projs else None,
                "iar_proj":          iar_projs[0]  if iar_projs  else None,
                "iar_keep":          iar_keep,
                "gdeb_dir":          gdeb_dir,
                "gdeb_project":      gdeb_project,
                "gdeb_build_config": this_gdeb_cfg,
            })

    return results


# ═══════════════════════════════════════════════════════════════════
#  统一入口
# ═══════════════════════════════════════════════════════════════════

def iter_opt_levels(ide: str) -> list:
    """返回指定 IDE 的优化等级标签列表（保持定义顺序）。"""
    return list(_IDE_OPT_MAP.get(ide.lower(), {}).keys())


def build_one(
    info: dict,
    ide: str,
    opt_label: str,
    ide_exe: Path,
    hex_out_dir: Path,
    timeout: int = 600,
    dry_run: bool = False,
) -> BuildResult:
    """
    编译单个优化等级，返回 BuildResult。

    成功时 hex 输出到::

        hex_out_dir / <series>_<IDE>_<opt_label>.hex

    无论成功失败，编译完成后都会清理中间产物并还原工程文件。
    """
    hex_out_dir = Path(hex_out_dir)
    hex_out_dir.mkdir(parents=True, exist_ok=True)

    ide_lower = ide.lower()
    dispatch = {
        "keil": _build_keil,
        "iar":  _build_iar,
        "gdeb": _build_gdeb,
        "cmake": _build_cmake,
    }
    fn = dispatch.get(ide_lower)
    if fn is None:
        return BuildResult(False, "", f"Unknown IDE: '{ide}'")

    return fn(info, opt_label, Path(ide_exe), hex_out_dir, timeout, dry_run)


# ═══════════════════════════════════════════════════════════════════
#  Keil
# ═══════════════════════════════════════════════════════════════════

def _build_keil(
    info: dict, opt_label: str, keil_exe: Path,
    hex_out_dir: Path, timeout: int, dry_run: bool,
) -> BuildResult:
    if not info["has_keil"]:
        return BuildResult(False, "", "No Keil project in this series")
    if not keil_exe.is_file():
        return BuildResult(False, "", f"UV4.exe not found: {keil_exe}")
    opt = KEIL_OPT_LEVELS.get(opt_label)
    if opt is None:
        return BuildResult(False, "", f"Unknown Keil opt level: '{opt_label}'")

    proj_path = Path(info["keil_proj"]).resolve()
    mdk_dir = proj_path.parent
    series = info["series"]
    original_bytes = proj_path.read_bytes()
    try:
        root = ET.fromstring(original_bytes)
        targets = root.findall("./Targets/Target")
        if len(targets) != 1:
            return BuildResult(False, "", f"Keil project has {len(targets)} targets; expected exactly one: {proj_path}")
        target = targets[0]
        target_name = (target.findtext("TargetName") or "").strip()
        common = target.find("./TargetOption/TargetCommonOption")
        if not target_name or common is None:
            return BuildResult(False, "", f"Missing Keil target name or common options: {proj_path}")
        output_dir_value = (common.findtext("OutputDirectory") or "").strip()
        output_name = (common.findtext("OutputName") or "").strip()
        hex_enabled = (common.findtext("CreateHexFile") or "").strip() == "1"
        if not output_dir_value or not output_name or re.search(r"[\\/<>:\"|?*]", output_name):
            return BuildResult(False, "", "Invalid or missing Keil OutputDirectory/OutputName")
        if any(char in output_dir_value for char in ("$", "%", "*", "?")):
            return BuildResult(False, "", f"Unsupported Keil output directory expression: {output_dir_value}")
        output_dir = Path(output_dir_value.replace("\\", os.sep)).expanduser()
        if not output_dir.is_absolute():
            output_dir = mdk_dir / output_dir
        output_dir = output_dir.resolve()
        expected = output_dir / f"{output_name}.{'hex' if hex_enabled else 'axf'}"
        content = original_bytes.decode("utf-8")
    except (ET.ParseError, UnicodeDecodeError, OSError) as exc:
        return BuildResult(False, "", f"Cannot read Keil project {proj_path}: {exc}")

    content = re.sub(r"(<Optim>)\d+(</Optim>)", rf"\g<1>{opt['Optim']}\g<2>", content)
    content = re.sub(r"(<oTime>)\d+(</oTime>)", rf"\g<1>{opt['oTime']}\g<2>", content)
    log_parts = [f"[Keil] {series} | {opt_label}", f"Target: {target_name}", f"Expected artifact: {expected}"]
    if dry_run:
        log_parts.append("[dry-run] No project files modified and no build executed")
        return BuildResult(True, "", "\n".join(log_parts))

    try:
        # 单独的日志文件避免覆盖工程目录中的用户文件。
        with tempfile.TemporaryDirectory(prefix="gd32_keil_log_") as tmp:
            log_file = Path(tmp) / "build.log"
            cmd = [str(keil_exe.resolve()), "-r", str(proj_path), "-t", target_name, "-j0", "-o", str(log_file)]
            log_parts.append(f"CMD: {' '.join(cmd)}")
            # 记录旧产物元数据；不删除用户文件。强制重建必须更新预期文件。
            before = expected.stat() if expected.is_file() else None
            before_state = (before.st_mtime_ns, before.st_size, before.st_ctime_ns) if before else None
            try:
                proj_path.write_text(content, encoding="utf-8")
                result = subprocess.run(cmd, timeout=timeout, capture_output=True, text=True, encoding="utf-8", errors="replace")
            finally:
                proj_path.write_bytes(original_bytes)
            if log_file.exists():
                log_parts.append(log_file.read_text(encoding="utf-8", errors="replace")[-6000:])
            if result.stdout:
                log_parts.append(result.stdout[-2000:])
            if result.stderr:
                log_parts.append(result.stderr[-2000:])
            if result.returncode not in (0, 1):
                return BuildResult(False, "", f"Keil build failed (rc={result.returncode})\n" + "\n".join(log_parts))
            if not expected.is_file():
                return BuildResult(False, "", f"Keil returned rc={result.returncode}, but expected artifact is missing: {expected}\n" + "\n".join(log_parts))
            after = expected.stat()
            after_state = (after.st_mtime_ns, after.st_size, after.st_ctime_ns)
            if not after.st_size or (before_state is not None and after_state == before_state):
                return BuildResult(False, "", f"Keil returned rc={result.returncode}, but artifact was not updated or is empty: {expected}\n" + "\n".join(log_parts))

            dst = (hex_out_dir / f"{series}_Keil_{opt_label}.hex").resolve()
            # Generate into a separate file so a failed conversion cannot be used as a valid result.
            with tempfile.TemporaryDirectory(prefix="gd32_keil_hex_", dir=str(dst.parent)) as hex_tmp:
                generated = Path(hex_tmp) / "output.hex"
                if hex_enabled:
                    shutil.copy2(expected, generated)
                else:
                    keil_root = keil_exe.resolve().parent.parent
                    fromelf_candidates = [keil_root / "ARM" / "ARMCLANG" / "bin" / "fromelf.exe", keil_root / "ARM" / "ARMCC" / "bin" / "fromelf.exe"]
                    fromelf = next((f for f in fromelf_candidates if f.is_file()), None)
                    if not fromelf:
                        return BuildResult(False, "", f"fromelf.exe not found for {expected}\n" + "\n".join(log_parts))
                    conv = subprocess.run([str(fromelf), "--i32", str(expected), "--output", str(generated)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
                    log_parts.append(f"fromelf rc={conv.returncode}: {expected} -> {dst}")
                    if conv.stdout:
                        log_parts.append(conv.stdout[-2000:])
                    if conv.stderr:
                        log_parts.append(conv.stderr[-2000:])
                    if conv.returncode != 0 or not generated.is_file() or not generated.stat().st_size:
                        return BuildResult(False, "", "AXF to HEX conversion failed\n" + "\n".join(log_parts))
                os.replace(generated, dst)
            log_parts.append(f"-> {dst}")
            return BuildResult(True, str(dst), "\n".join(log_parts))
    except subprocess.TimeoutExpired:
        return BuildResult(False, "", f"Keil build or conversion timed out\n" + "\n".join(log_parts))
    except OSError as exc:
        return BuildResult(False, "", f"Keil build or file operation failed: {exc}\n" + "\n".join(log_parts))


def _clean_keil(mdk_dir: Path):
    # Only remove build output directories; keep RTE/ (needed for subsequent builds)
    keep_ext   = {".uvprojx", ".uvoptx", ".uvoptjx"}
    clean_dirs = {"output", "list", "Objects", "Listings"}  # covers both output/ and Objects/
    for item in list(mdk_dir.iterdir()):
        if item.is_file():
            if (item.name.startswith(("_bld.", "_bak."))
                    or item.suffix.lower() not in keep_ext):
                try:
                    item.unlink()
                except OSError:
                    pass
        elif item.is_dir() and item.name in clean_dirs:
            shutil.rmtree(item, ignore_errors=True)


# ═══════════════════════════════════════════════════════════════════
#  IAR
# ═══════════════════════════════════════════════════════════════════

def _build_iar(
    info: dict, opt_label: str, iar_exe: Path,
    hex_out_dir: Path, timeout: int, dry_run: bool,
) -> BuildResult:
    if not info["has_iar"]:
        return BuildResult(False, "", "No IAR project in this series")
    if not iar_exe.exists():
        return BuildResult(False, "", f"IarIdePm.exe not found: {iar_exe}")

    opt = IAR_OPT_LEVELS.get(opt_label)
    if opt is None:
        return BuildResult(False, "", f"Unknown IAR opt level: '{opt_label}'")

    ewp_path  = info["iar_proj"]
    ewarm_dir = ewp_path.parent
    series    = info["series"]

    eww_files = sorted(ewarm_dir.glob("*.eww"))
    if not eww_files:
        return BuildResult(False, "", f"No .eww file in {ewarm_dir}")
    eww_path = eww_files[0]

    # ── Patch ─────────────────────────────────────────────────────
    original_bytes = ewp_path.read_bytes()
    content = original_bytes.decode("utf-8")

    def _sub_simple(text, tag, val):
        return re.sub(
            rf"(<name>{re.escape(tag)}</name>\s*<state>)\d+(</state>)",
            rf"\g<1>{val}\g<2>", text,
        )

    def _sub_versioned(text, tag, val):
        return re.sub(
            rf"(<name>{re.escape(tag)}</name>\s*<version>\d+</version>\s*<state>)\d+(</state>)",
            rf"\g<1>{val}\g<2>", text,
        )

    level    = opt["CCOptLevel"]
    strategy = opt["CCOptStrategy"]
    content = _sub_simple(content,    "CCOptLevel",         level)
    content = _sub_versioned(content, "CCOptStrategy",      strategy)
    content = _sub_simple(content,    "CCOptLevelSlave",    level)
    content = _sub_versioned(content, "CCOptStrategySlave", strategy)
    ewp_path.write_text(content, encoding="utf-8")

    log_parts = [f"[IAR] {series} | {opt_label}"]
    try:
        # IarBuild.exe is the headless CLI build tool:
        #   IarIdePm.exe:  ...\Embedded Workbench 8.x\common\bin\IarIdePm.exe  (GUI)
        #   IarBuild.exe:  ...\Embedded Workbench 8.x\arm\bin\IarBuild.exe    (CLI)
        iar_build = Path(iar_exe).parent.parent.parent / "arm" / "bin" / "IarBuild.exe"
        if not iar_build.exists():
            iar_build = Path(iar_exe).parent / "IarBuild.exe"  # same dir fallback
        if not iar_build.exists():
            return BuildResult(False, "", f"IarBuild.exe not found near {iar_exe}")

        # Auto-detect IAR configuration name from .ewp (first <configuration><name>)
        iar_config = "Debug"  # safe fallback
        try:
            m = re.search(
                r"<configuration>\s*<name>([^<]+)</name>",
                original_bytes.decode("utf-8", errors="replace"),
            )
            if m:
                iar_config = m.group(1).strip()
        except Exception:
            pass

        # -build: full build all files (IAR has no -rebuild; use -build for Rebuild All)
        cmd = [str(iar_build), str(ewp_path), "-build", iar_config, "-log", "all"]
        log_parts.append(f"CMD: {' '.join(cmd)}")

        if dry_run:
            log_parts.append("[dry-run]")
            return BuildResult(True, "", "\n".join(log_parts))

        result = subprocess.run(
            cmd, timeout=timeout,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if result.stdout:
            log_parts.append(result.stdout[-3000:])
        if result.stderr:
            log_parts.append(result.stderr[-1000:])

        hex_files = list(ewarm_dir.rglob("*.hex"))
        if not hex_files:
            # IAR outputs .out (ELF) by default; convert to .hex using ielftool.
            # ielftool is always in arm/bin/ (derived from iar_exe, not iar_build).
            arm_bin   = Path(iar_exe).parent.parent.parent / "arm" / "bin"
            ielftool  = arm_bin / "ielftool.exe"
            out_files = list(ewarm_dir.rglob("*.out"))
            if out_files:
                out_path  = out_files[0]
                hex_path  = out_path.with_suffix(".hex")
                if ielftool.exists():
                    conv = subprocess.run(
                        [str(ielftool), "--ihex", "--strip", str(out_path), str(hex_path)],
                        capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=60,
                    )
                    log_parts.append(f"ielftool rc={conv.returncode}: {out_path.name} -> {hex_path.name}")
                    if conv.returncode == 0 and hex_path.exists():
                        _hex_align_pad(hex_path, align=8)  # pad to 8-byte boundary for CM33 ECC
                        hex_files = [hex_path]
                else:
                    log_parts.append(f"[WARN] ielftool not found: {ielftool}")

        if hex_files:
            dst = hex_out_dir / f"{series}_IAR_{opt_label}.hex"
            shutil.copy2(hex_files[0], dst)
            log_parts.append(f"-> {dst.name}")
            return BuildResult(True, str(dst), "\n".join(log_parts))
        else:
            return BuildResult(
                False, "",
                f"No hex file found in {ewarm_dir} (rc={result.returncode})\n"
                + "\n".join(log_parts),
            )

    except subprocess.TimeoutExpired:
        return BuildResult(False, "", f"IAR build timed out ({timeout}s)")
    finally:
        ewp_path.write_bytes(original_bytes)
        _clean_iar(ewarm_dir, info["iar_keep"])


def _hex_align_pad(hex_path: Path, align: int = 8) -> None:
    """
    Pad each hex segment's last record so that the segment ends on an `align`-byte
    boundary.  Required for Cortex-M33 flash controllers that use ECC and demand
    writes to be double-word (8-byte) aligned; misaligned last records cause
    GDLink_CLI "Verification failed" errors.

    Only data records (type 0x00) are modified; all other record types pass through
    unchanged.  0xFF is used as the fill value (erased-flash state).
    """
    def _checksum(record_body: bytes) -> int:
        """Compute Intel HEX record checksum (two's-complement of byte sum)."""
        return (-sum(record_body)) & 0xFF

    lines = hex_path.read_text(encoding="utf-8", errors="replace").splitlines()
    out_lines: list = []
    extended_addr: int = 0  # upper 16 bits of current base address

    for line in lines:
        line = line.rstrip()
        if not line or line[0] != ":":
            out_lines.append(line)
            continue

        byte_count = int(line[1:3], 16)
        offset     = int(line[3:7], 16)
        rec_type   = int(line[7:9], 16)
        data_hex   = line[9 : 9 + byte_count * 2]

        if rec_type == 4:          # Extended Linear Address
            extended_addr = int(line[9:13], 16) << 16

        if rec_type == 0:          # Data — may need padding
            end_offset = offset + byte_count
            remainder  = end_offset % align
            if remainder != 0:
                pad_count = align - remainder
                data_hex  = data_hex + "FF" * pad_count
                byte_count += pad_count
                # Rebuild record
                body = bytes([byte_count, (offset >> 8) & 0xFF, offset & 0xFF, 0x00])
                body += bytes.fromhex(data_hex)
                cs   = _checksum(body)
                line = f":{byte_count:02X}{offset:04X}00{data_hex}{cs:02X}"

        out_lines.append(line)

    hex_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def _clean_iar(ewarm_dir: Path, keep_files: list):
    keep_set  = set(keep_files)
    keep_dirs = {"settings"}  # IAR project settings — must not be deleted
    for item in list(ewarm_dir.iterdir()):
        if item.is_file() and item.name not in keep_set:
            try:
                item.unlink()
            except OSError:
                pass
        elif item.is_dir() and item.name not in keep_dirs:
            shutil.rmtree(item, ignore_errors=True)


# ═══════════════════════════════════════════════════════════════════
#  GDEB
# ═══════════════════════════════════════════════════════════════════

def _build_gdeb(
    info: dict, opt_label: str, gdeb_exe: Path,
    hex_out_dir: Path, timeout: int, dry_run: bool,
) -> BuildResult:
    if not info["has_gdeb"]:
        return BuildResult(False, "", "No GDEB project in this series")
    if not gdeb_exe.exists():
        return BuildResult(False, "", f"GD32EBuilder.exe not found: {gdeb_exe}")

    opt = GDEB_OPT_LEVELS.get(opt_label)
    if opt is None:
        return BuildResult(False, "", f"Unknown GDEB opt level: '{opt_label}'")

    gdeb_dir      = info["gdeb_dir"]
    cproject_path = gdeb_dir / ".cproject"
    series        = info["series"]
    project_name  = info["gdeb_project"]
    build_config  = info["gdeb_build_config"]

    # Use a fresh temp workspace for each build to avoid Eclipse workspace
    # corruption / stale state across builds. Eclipse creates .metadata automatically.
    tmp_ws = tempfile.mkdtemp(prefix="_gdeb_ws_")
    ws_dir = Path(tmp_ws)

    # ── Patch ─────────────────────────────────────────────────────
    original_bytes = cproject_path.read_bytes()
    content = original_bytes.decode("utf-8")
    content = re.sub(
        r'(superClass="com\.gigadevice\.mbs\.arm\.option\.optimization\.level"'
        r'[^/\n]*value=")[^"]*(")',
        rf"\g<1>{opt['enum']}\g<2>", content,
    )
    content = re.sub(
        r'(superClass="com\.gigadevice\.mbs\.arm\.option\.optimization\.allOptions"'
        r'[^/\n]*value=")-O\S*',
        rf"\g<1>{opt['flag']}", content,
    )
    if opt_label in ("Og", "Ofast"):
        def add_other_flag(match):
            value = match.group(2).rstrip()
            return match.group(1) + (value + " " if value else "") + opt["flag"] + match.group(3)

        content, changed = re.subn(
            r'(superClass="com\.gigadevice\.mbs\.arm\.option\.optimization\.other"[^>]*?\bvalue=")([^"]*)(")',
            add_other_flag, content,
        )
        if changed == 0:
            shutil.rmtree(tmp_ws, ignore_errors=True)
            return BuildResult(False, "", f"GDEB {opt_label}: Other optimization flags field not found; no build performed")
    cproject_path.write_text(content, encoding="utf-8")

    log_parts = [f"[GDEB] {series} | {opt_label}"]
    try:
        cmd = [
            str(gdeb_exe),
            "--launcher.suppressErrors",   # suppress GUI error dialogs
            "-nosplash",
            "-application", "org.eclipse.cdt.managedbuilder.core.headlessbuild",
            "-data",        str(ws_dir),
            "-import",      str(gdeb_dir),
            "-cleanBuild",  f"{project_name}/{build_config}",
            "-vmargs", "-Djava.awt.headless=true",
        ]
        log_parts.append(f"CMD: {' '.join(cmd)}")

        if dry_run:
            log_parts.append("[dry-run]")
            return BuildResult(True, "", "\n".join(log_parts))

        result = subprocess.run(
            cmd, timeout=timeout,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if result.stdout:
            log_parts.append(result.stdout[-3000:])
        if result.stderr:
            log_parts.append(result.stderr[-1000:])

        # Detect Eclipse/JVM startup failure (JVM DLL path / -vmargs in output
        # with no actual build output). Retry once after a longer cool-down.
        _jvm_fail_markers = ("jvm.dll", "-vmargs", "org.eclipse.equinox.launcher")
        _combined_out = (result.stdout or "") + (result.stderr or "")
        _is_jvm_crash = (
            any(m in _combined_out for m in _jvm_fail_markers)
            and "BUILD SUCCESSFUL" not in _combined_out
        )
        if _is_jvm_crash:
            log_parts.append(
                "[WARN] Eclipse/JVM startup failure detected — waiting 15 s then retrying..."
            )
            time.sleep(15)
            cproject_path.write_bytes(original_bytes)
            cproject_path.write_text(content, encoding="utf-8")
            tmp_ws2 = tempfile.mkdtemp(prefix="_gdeb_ws_")
            try:
                cmd2 = [a.replace(str(ws_dir), tmp_ws2) if str(ws_dir) in a else a for a in cmd]
                result = subprocess.run(
                    cmd2, timeout=timeout,
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
            finally:
                shutil.rmtree(tmp_ws2, ignore_errors=True)
            log_parts.append("[RETRY]")
            if result.stdout:
                log_parts.append(result.stdout[-3000:])
            if result.stderr:
                log_parts.append(result.stderr[-1000:])

        if opt_label in ("Og", "Ofast"):
            output = result.stdout or ""
            commands = [line for line in output.splitlines()
                        if re.search(r'(?:^|[\\/\s"])arm-none-eabi-gcc(?:\.exe)?(?:["\s]|$)', line, re.IGNORECASE)
                        and re.search(r'\.c(?:"|\s|$)', line, re.IGNORECASE)
                        and re.search(r'(?:^|\s)-c(?:\s|$)', line)]
            expected = opt["flag"]
            invalid = []
            for line in commands:
                flags = re.findall(r'(?<!\S)-O(?:0|1|2|3|s|g|fast|z)(?!\S)', line)
                if not flags or flags[-1] != expected or re.search(r'(?:^|\s)@(?:"[^"]+"|\S+)', line):
                    invalid.append(line)
            if result.returncode != 0 or not commands or invalid:
                detail = invalid[0] if invalid else "No verifiable C compiler commands" if not commands else "Build returned nonzero"
                return BuildResult(False, "", "\n".join(log_parts) + f"\nGDEB {opt_label}: optimization not verified (rc={result.returncode}): {detail}")
            log_parts.append(f"[GDEB] verified {len(commands)} C compiler commands: final optimization flag {expected}")

        build_out = gdeb_dir / build_config
        out_dirs = [
            build_out,
            gdeb_dir / "GD ARM MCU Debug",
            gdeb_dir / "Debug",
            gdeb_dir,
        ]

        def _scan_artifacts(pattern: str):
            found = []
            for d in out_dirs:
                if d.exists():
                    found.extend(d.glob(pattern))
            return found

        # Eclipse/GNU post-build steps can finish slightly after the process
        # returns, so retry briefly before declaring the artifact missing.
        hex_files = []
        for _ in range(3):
            hex_files = _scan_artifacts("*.hex")
            if not hex_files:
                hex_files = list(gdeb_dir.rglob("*.hex"))
            if hex_files:
                break
            time.sleep(1)

        # Some GDEB projects generate only ELF/LST/SIZ by default.
        # In that case, convert ELF to Intel HEX so the downstream download
        # flow stays unchanged.
        if not hex_files:
            elf_files = []
            for _ in range(3):
                elf_files = _scan_artifacts("*.elf")
                if not elf_files:
                    elf_files = list(gdeb_dir.rglob("*.elf"))
                if elf_files:
                    break
                time.sleep(1)

            if elf_files:
                elf_path = elf_files[0]
                hex_path = elf_path.with_suffix(".hex")

                objcopy_candidates = [
                    shutil.which("arm-none-eabi-objcopy"),
                    str(Path(gdeb_exe).parent / "buildtools" / "bin" / "arm-none-eabi-objcopy.exe"),
                    str(Path(gdeb_exe).parent.parent / "buildtools" / "bin" / "arm-none-eabi-objcopy.exe"),
                ]
                objcopy = next((c for c in objcopy_candidates if c and Path(c).exists()), None)

                if objcopy:
                    conv = subprocess.run(
                        [objcopy, "-O", "ihex", str(elf_path), str(hex_path)],
                        capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=60,
                    )
                    log_parts.append(f"objcopy rc={conv.returncode}: {elf_path.name} -> {hex_path.name}")
                    if conv.returncode == 0 and hex_path.exists():
                        hex_files = [hex_path]
                    else:
                        if conv.stdout:
                            log_parts.append(conv.stdout[-800:])
                        if conv.stderr:
                            log_parts.append(conv.stderr[-800:])
                else:
                    log_parts.append("[WARN] arm-none-eabi-objcopy not found; cannot convert ELF to HEX")

        if hex_files:
            dst = hex_out_dir / f"{series}_GDEB_{opt_label}.hex"
            shutil.copy2(hex_files[0], dst)
            log_parts.append(f"-> {dst.name}")
            return BuildResult(True, str(dst), "\n".join(log_parts))
        return BuildResult(
            False, "",
            "No hex file found "
            f"(rc={result.returncode}, searched={', '.join(str(d) for d in out_dirs)})\n"
            + "\n".join(log_parts),
        )

    except subprocess.TimeoutExpired:
        return BuildResult(False, "", f"GDEB build timed out ({timeout}s)")
    finally:
        cproject_path.write_bytes(original_bytes)
        _clean_gdeb(gdeb_dir, build_config)
        shutil.rmtree(tmp_ws, ignore_errors=True)  # always remove temp workspace
        time.sleep(5)  # allow Eclipse/JVM to release project-directory locks before next build


def _build_cmake(
    info: dict, opt_label: str, cmake_exe: Path,
    hex_out_dir: Path, timeout: int, dry_run: bool,
) -> BuildResult:
    if not info["has_cmake"]:
        return BuildResult(False, "", "No CMake project in this series")
    if not cmake_exe.exists():
        return BuildResult(False, "", f"cmake.exe not found: {cmake_exe}")

    opt = CMAKE_OPT_LEVELS.get(opt_label)
    if opt is None:
        return BuildResult(False, "", f"Unknown CMake opt level: '{opt_label}'")

    cmake_dir  = Path(info["cmake_dir"]).resolve()
    cml_path   = cmake_dir / "CMakeLists.txt"
    series     = info["series"]
    build_dir  = Path(tempfile.mkdtemp(prefix="_cmake_build_"))

    # CMAKE_C_FLAGS_<TYPE> is set with CACHE FORCE, so -D cannot override it; patch and restore.
    original_bytes = cml_path.read_bytes()
    content = original_bytes.decode("utf-8")
    types = re.findall(r'set\(CMAKE_C_FLAGS_(\w+)\s+"-O\w+', content)
    if not types:
        shutil.rmtree(build_dir, ignore_errors=True)
        return BuildResult(False, "", "CMAKE_C_FLAGS_<BuildType> with -O flag not found in CMakeLists.txt")
    flag_type = "DEBUG" if "DEBUG" in types else types[0]
    content = re.sub(
        rf'(set\(CMAKE_C_FLAGS_{flag_type}\s+")-O\w+', rf"\g<1>{opt['flag']}", content,
    )
    build_type = "Debug" if flag_type == "DEBUG" else flag_type
    cml_path.write_bytes(content.encode("utf-8"))

    log_parts = [f"[CMake] {series} | {opt_label}"]
    env = dict(os.environ)
    env["PATH"] = str(cmake_exe.parent) + os.pathsep + env.get("PATH", "")  # ninja next to cmake
    try:
        cfg_cmd = [
            str(cmake_exe), "-S", str(cmake_dir), "-B", str(build_dir), "-G", "Ninja",
            f"-DCMAKE_TOOLCHAIN_FILE={cmake_dir / 'arm-none-eabi-gcc.cmake'}",
            "-DCMAKE_BUILD_TYPE=" + build_type,
        ]
        bld_cmd = [str(cmake_exe), "--build", str(build_dir)]
        log_parts.append(f"CMD: {' '.join(cfg_cmd)}")
        log_parts.append(f"CMD: {' '.join(bld_cmd)}")

        if dry_run:
            log_parts.append("[dry-run]")
            return BuildResult(True, "", "\n".join(log_parts))

        for cmd in (cfg_cmd, bld_cmd):
            r = subprocess.run(
                cmd, timeout=timeout, env=env,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            out = (r.stdout or "") + (r.stderr or "")
            log_parts.append(out[-1500:])  # keep tail so compiler errors stay visible
            if r.returncode != 0:
                return BuildResult(
                    False, "",
                    f"CMake {'configure' if cmd is cfg_cmd else 'build'} failed "
                    f"(rc={r.returncode})\n" + "\n".join(log_parts),
                )

        hex_src = build_dir / "Project.hex"
        hex_files = [hex_src] if hex_src.exists() else list(build_dir.glob("*.hex"))
        if not hex_files:
            return BuildResult(False, "", "No hex file found\n" + "\n".join(log_parts))

        dst = hex_out_dir / f"{series}_CMake_{opt_label}.hex"
        shutil.copy2(hex_files[0], dst)
        log_parts.append(f"-> {dst.name}")
        return BuildResult(True, str(dst), "\n".join(log_parts))

    except subprocess.TimeoutExpired:
        return BuildResult(False, "", f"CMake build timed out ({timeout}s)")
    finally:
        cml_path.write_bytes(original_bytes)
        shutil.rmtree(build_dir, ignore_errors=True)


def _clean_gdeb(gdeb_dir: Path, build_config: str = ""):
    keep_names = {".cproject", ".project", ".settings"}
    clean_dirs = {"GD ARM MCU Debug", "GD ARM MCU Release", "Debug", "Release"}
    if build_config:
        clean_dirs.add(build_config)  # also clean the actual config output dir
    for item in list(gdeb_dir.iterdir()):
        if item.is_file() and item.name not in keep_names:
            try:
                item.unlink()
            except OSError:
                pass
        elif item.is_dir() and item.name in clean_dirs:
            shutil.rmtree(item, ignore_errors=True)
