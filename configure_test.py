#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交互式生成 GD32 FreeRTOS Robot 测试配置，不执行构建或烧录。"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import gd32_builder

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "test_config.json"
LOCAL_FILE = HERE / "local_config.json"
EXAMPLE_FILE = HERE / "local_config.json.example"
PACK_DIR = HERE / "pack"
IDE_KEYS = {"keil": "KEIL_PATH", "iar": "IAR_PATH", "gdeb": "GDEB_PATH", "cmake": "CMAKE_PATH"}


def read_json(path):
    with path.open(encoding="utf-8-sig") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise ValueError(f"配置必须是 JSON 对象: {path}")
    return data


def ask(message, default=""):
    suffix = f" [{default}]" if default else ""
    return input(f"{message}{suffix}: ").strip().strip('"') or default


def choose(message, choices, default_index=None):
    print(f"\n{message}")
    for number, (_, label) in enumerate(choices, 1):
        print(f"  {number}. {label}")
    while True:
        suffix = f" [默认 {default_index + 1}]" if default_index is not None else ""
        text = input(f"输入序号{suffix}: ").strip()
        if not text and default_index is not None:
            return choices[default_index][0]
        if text.isdigit() and 1 <= int(text) <= len(choices):
            return choices[int(text) - 1][0]
        print("请输入列表中的序号。")


def project_root(config):
    current = config.get("freertos_root", "../GD32_FreeRTOS")
    if not isinstance(current, str):
        raise ValueError("freertos_root 必须是路径字符串")
    root = Path(current).expanduser()
    root = root if root.is_absolute() else HERE / root
    if not root.is_dir():
        raise ValueError(f"FreeRTOS 工程根目录不存在: {root}；请修改 test_config.json 的 freertos_root。")
    return root.resolve()


def board_choice(root, config, requested=""):
    boards = gd32_builder.discover_series(root, config.get("gdeb_build_config", "GD ARM MCU Debug"))
    if not boards:
        raise ValueError(f"未发现板级工程: {root}\n需要 <根目录>/GD32系列/板名/Project/ 下存在受支持的工程。")
    if not requested:
        print("\n已发现板级工程:")
        for board in boards:
            print(f"  {board['series']} / {board['board']}")
        requested = input("请输入要测试的板级名称: ").strip()
    matches = [board for board in boards if board["board"].casefold() == requested.casefold()]
    if len(matches) != 1:
        raise ValueError(f"板型 {requested!r} 匹配到 {len(matches)} 个工程，请提供唯一的板级目录名称。")
    return matches[0]


def pack_choice(current):
    packs = sorted((p.resolve() for p in PACK_DIR.rglob("*") if p.is_file() and p.suffix.lower() == ".pack"), key=lambda p: str(p).lower()) if PACK_DIR.is_dir() else []
    if not packs:
        raise ValueError(f"{PACK_DIR} 中没有 .pack 文件，请先放入目标芯片对应的 pack。")
    default = next((i for i, path in enumerate(packs) if str(path).replace("\\", "/").lower() == str(current).replace("\\", "/").lower()), None)
    return choose("无法自动匹配，请选择芯片 pack", [(path, str(path)) for path in packs], default)


def project_devices(board):
    """读取明确的完整芯片型号；不把板名或通配型号当作芯片型号。"""
    found = []
    project = board["proj_dir"]

    def add(source, value):
        if isinstance(value, str) and re.fullmatch(r"GD32[A-Z0-9]+", value, re.IGNORECASE):
            found.append((source, value.upper()))

    keil = board.get("keil_proj")
    if keil:
        try:
            tree = ET.parse(keil)
            for node in tree.findall(".//TargetCommonOption/Device"):
                add(str(keil), (node.text or "").strip())
        except (ET.ParseError, OSError) as exc:
            print(f"警告：无法读取 Keil 芯片型号 {keil}: {exc}")

    cmake = project / "cmake_project" / ".project.json"
    if cmake.is_file():
        try:
            add(str(cmake), read_json(cmake).get("mcu"))
        except (ValueError, OSError) as exc:
            print(f"警告：无法读取 CMake 芯片型号 {cmake}: {exc}")

    gdeb = project / "GD32EBuilder" / ".settings" / "com.gigadevice.utils.prefs"
    if gdeb.is_file():
        try:
            for line in gdeb.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                key, separator, value = line.partition("=")
                if separator and key.strip() == "mcu.target":
                    add(str(gdeb), value.strip())
        except OSError as exc:
            print(f"警告：无法读取 GDEB 芯片型号 {gdeb}: {exc}")
    return found


def get_pack_targets(pack):
    cmd = [sys.executable, "-m", "pyocd", "list", "--targets", "--pack", str(pack)]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, cwd=str(HERE))
    if result.returncode:
        raise ValueError(f"pyOCD 查询 pack 失败:\n{result.stderr or result.stdout}")
    targets = []
    for line in result.stdout.splitlines():
        fields = line.split()
        # 只接受来源标记为 pack 的目标，不把 pyOCD 内置目标误当作 pack 提供。
        if len(fields) >= 2 and fields[-1].lower() == "pack" and re.fullmatch(r"gd32[a-z0-9_]+", fields[0], re.IGNORECASE):
            targets.append((fields[0], line.strip()))
    if not targets:
        raise ValueError(f"未从 pyOCD 输出中找到 GD32 pack 目标:\n{result.stdout}")
    return targets


def target_choice(pack, board_name):
    targets
    match = re.search(r"GD32([A-Z]\d{3})", board_name, re.IGNORECASE)
    filtered = [item for item in targets if match and match.group(1).lower() in item[0].lower()]
    if filtered:
        choices = filtered + [("__all__", "显示该 pack 的全部 GD32 目标")]
        target = choose(f"选择 pyOCD 目标（按板名筛选 {match.group(1)}；请核对芯片丝印）", choices)
        if target != "__all__":
            return target
    return choose("选择 pyOCD 目标（请核对芯片丝印及 Flash/RAM 容量）", targets)


def auto_pack_target(board, current):
    devices = project_devices(board)
    if not devices:
        raise ValueError("工程中没有可识别的芯片型号，不能安全自动选择 pack 和目标。")
    print("\n工程芯片信息（仅供参考，必须核对实板丝印）：")
    for source, device in devices:
        print(f"  {device}  <- {source}")

    packs = sorted((p.resolve() for p in PACK_DIR.rglob("*") if p.is_file() and p.suffix.lower() == ".pack"), key=lambda p: str(p).lower()) if PACK_DIR.is_dir() else []
    if not packs:
        raise ValueError(f"{PACK_DIR} 中没有 .pack 文件，请先放入目标芯片对应的 pack。")
    catalog = []
    failures = []
    for pack in packs:
        try:
            catalog.append((pack, get_pack_targets(pack)))
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            failures.append(f"{pack}: {exc}")
    if failures:
        raise ValueError("部分 pack 无法查询，不能确定唯一匹配：\n" + "\n".join(failures))

    # 只接受完整目标名或目标名加常见封装订货后缀，避免短前缀误匹配。
    by_source = []
    for source, device in devices:
        candidates = []
        for pack, targets in catalog:
            for target, label in targets:
                name = target.upper()
                suffix = device[len(name):] if device.startswith(name) else None
                if suffix == "" or (suffix is not None and re.fullmatch(r"[A-Z]\d[A-Z0-9]*", suffix)):
                    candidates.append((pack, target, label))
        if candidates:
            longest = max(len(target) for _, target, _ in candidates)
            candidates = [item for item in candidates if len(item[1]) == longest]
        by_source.append((source, device, candidates))

    target_sets = [{target.lower() for _, target, _ in candidates} for _, _, candidates in by_source]
    if any(not values for values in target_sets):
        raise ValueError("部分工程芯片型号未在 pack 中找到精确匹配，请检查工程型号与 pack。")
    common = set.intersection(*target_sets)
    if len(common) != 1:
        raise ValueError("工程芯片型号对应多个目标或互相冲突，请核对工程及实板型号。")
    selected = next(iter(common))
    choices = [(pack, target) for pack, target, _ in by_source[0][2] if target.lower() == selected]
    if len(choices) != 1:
        paths = "\n".join(f"  {pack}" for pack, _ in choices)
        raise ValueError(f"多个 pack 支持 {selected}，请在 pack 目录中只保留所需版本：\n{paths}")
    pack, target = choices[0]
    print(f"自动匹配 pack: {pack}\n自动匹配 pyOCD 目标: {target}")
    return pack, target


def auto_serial(current):
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        raise ValueError("未安装 pyserial，请先安装 pyserial。") from exc
    ports = list(list_ports.comports())
    # 排除主板的 AMT SOL；多个候选时绝不猜测。
    usable = [p for p in ports if "intel" not in p.description.lower() or "sol" not in p.description.lower()]
    if len(usable) == 1:
        return usable[0].device
    details = "\n".join(f"  {p.device}: {p.description}" for p in usable) or "  无"
    raise ValueError(f"无法唯一确定目标串口，请只连接目标串口后重试：\n{details}")


def auto_ide(board, config, local):
    commands = {"keil": "UV4.exe", "iar": "IarBuild.exe", "gdeb": "GD32EmbeddedBuilderc.exe", "cmake": "cmake"}
    available = {}
    for ide, key in IDE_KEYS.items():
        if not board[f"has_{ide}"]:
            continue
        configured = local.get(key, "")
        if not isinstance(configured, str):
            configured = ""
        candidate = Path(configured).expanduser() if configured else None
        resolved = str(candidate.resolve()) if candidate and candidate.is_file() else (shutil.which(configured) if configured else None)
        resolved = resolved or shutil.which(commands[ide])
        if resolved:
            available[ide] = Path(resolved).resolve().as_posix()
            local[key] = available[ide]
    if not available:
        raise ValueError("未发现该板可用的 IDE；请先在 local_config.json 配置 IDE 可执行文件路径。")
    print("可用 IDE: " + ", ".join(available))
    unavailable = [name for name in IDE_KEYS if name not in available]
    if unavailable:
        print("未发现工程或工具（测试时可能跳过）: " + ", ".join(unavailable))
    if "cmake" in available:
        print("提示：CMake 还需要 Ninja 和 arm-none-eabi-gcc，请检查 PATH 或 GCC_BIN。")
    return ""


def auto_key_string(board, existing):
    source = board["proj_dir"] / "main.c"
    keys = set()
    if source.is_file():
        text = source.read_text(encoding="utf-8", errors="replace")
        matches = set(re.findall(r'printf\s*\(\s*"([^"\\]*(?:\\.[^"\\]*)*)"', text))
        keys = {value.replace(r"\r", "").replace(r"\n", "") for value in matches if "is pressed." in value and "%" not in value}
        if len(keys) == 1:
            return next(iter(keys))
    if keys:
        print("固件中发现多条可能的按键输出：")
        for key in sorted(keys):
            print(f"  {key}")
    else:
        print("未能从 main.c 自动识别按键输出。")
    value = existing.get("key_string", "")
    default = value.strip() if isinstance(value, str) and value.strip() and not re.fullmatch(r"COM\d+", value.strip(), re.IGNORECASE) else ""
    while True:
        value = ask("请输入固件按键串口输出的匹配文本（不是串口号）", default).strip()
        if value and not re.fullmatch(r"COM\d+", value, re.IGNORECASE):
            return value
        print("匹配文本不能为空，也不能是串口号。")


def main():
    parser = argparse.ArgumentParser(description="自动生成 Robot 测试配置，不运行测试或烧录")
    parser.add_argument("--board", default="", help="板级目录名称，如 GD32E503Z_EVAL；省略时询问")
    args = parser.parse_args()
    config = read_json(CONFIG_FILE)
    local = read_json(LOCAL_FILE) if LOCAL_FILE.exists() else read_json(EXAMPLE_FILE)
    print("GD32 FreeRTOS 测试配置向导（不会运行测试或操作目标板）")
    print(f"pack 搜索目录: {PACK_DIR}")
    root = project_root(config)
    board = board_choice(root, config, args.board)
    pack, target = auto_pack_target(board, local.get("PYOCD_PACK", ""))
    port = auto_serial(local.get("SERIAL_PORT", ""))
    ide = auto_ide(board, config, local)
    existing = config.get("boards_config", {}).get(board["board"], {})
    key_string = auto_key_string(board, existing)
    for key in ("KEIL_PATH", "IAR_PATH", "GDEB_PATH", "CMAKE_PATH", "GCC_BIN", "PYOCD_PACK", "SERIAL_PORT"):
        local.setdefault(key, "")
    local["PYOCD_PACK"] = pack.as_posix()
    local["SERIAL_PORT"] = port
    try:
        config["freertos_root"] = Path(os.path.relpath(root, HERE)).as_posix()
    except ValueError:
        config["freertos_root"] = root.as_posix()
    config["build_ide"] = ide
    board_config = config.setdefault("boards_config", {}).setdefault(board["board"], {})
    board_config["device"] = target
    board_config["key_string"] = key_string
    print("\n配置预览：")
    print(f"  工程根目录: {root}\n  板型: {board['board']}\n  pack: {pack}\n  pyOCD 目标: {target}\n  串口: {port}\n  IDE: 全部（可用项见上方）\n  按键文本: {key_string}")
    print("将写入 test_config.json 和 local_config.json；其他现有配置保留。")
    if input("确认保存？输入 y 确认: ").strip().lower() != "y":
        print("已取消，未写入配置。")
        return
    for path, data in ((CONFIG_FILE, config), (LOCAL_FILE, local)):
        temporary = path.with_name(path.name + ".tmp")
        try:
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    print("配置已保存；没有启动 Robot 测试。")
    print(f"运行板型参数: -v BOARD:{board['board']}")
    print("请从测试工程目录运行 Robot，以正确解析相对输出路径。")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"配置未完成: {exc}", file=sys.stderr)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        print("\n已取消。", file=sys.stderr)
        sys.exit(1)
