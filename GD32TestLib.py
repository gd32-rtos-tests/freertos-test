#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GD32TestLib.py — Robot Framework keyword library for GD32 FreeRTOS automated testing.

Provides:
  - gd32_builder integration: compile one IDE × one opt-level at a time
  - pyOCD + CMSIS device pack firmware download
  - Serial port monitoring with line-buffered background reader
  - Run Build And Test Combinations: the main pipeline keyword
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import serial
import serial.tools.list_ports
from robot.api import logger
from robot.api.deco import keyword, library

# Ensure gd32_builder (same directory) is importable
_HERE = Path(__file__).parent.resolve()
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gd32_builder

LOCAL_CONFIG_NAME = "local_config.json"
_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


@library(scope="SUITE")
class GD32TestLib:
    """Robot Framework keyword library for GD32 FreeRTOS automated testing."""

    ROBOT_LIBRARY_SCOPE = "SUITE"

    def __init__(self):
        self._serial: serial.Serial = None
        self._buffer_lines: list = []
        self._raw_tail: str = ""
        self._lock = threading.Lock()
        self._reader_thread: threading.Thread = None
        self._running: bool = False
        self._config: dict = {}

    # ─────────────────────── Configuration ───────────────────────

    @keyword("Load Test Config")
    def load_test_config(self, config_path: str) -> dict:
        """Load test configuration from a JSON file and cache it internally."""
        path = Path(config_path)
        if not path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        local_vars = self._load_local_vars(path.parent)
        missing: set = set()
        self._config = self._expand_vars(cfg, local_vars, missing)
        if missing:
            raise KeyError(
                f"test_config.json 引用了 {LOCAL_CONFIG_NAME} 中未定义的变量: "
                f"{sorted(missing)}；请参照 {LOCAL_CONFIG_NAME}.example 补全。"
            )
        logger.info(f"Loaded test config: {config_path}")
        return self._config

    @staticmethod
    def _load_local_vars(config_dir: Path) -> dict:
        """Read the git-ignored per-machine variable file next to the config."""
        local = config_dir / LOCAL_CONFIG_NAME
        if not local.exists():
            logger.warn(f"未找到 {local}，${{VAR}} 占位符将无法解析")
            return {}
        with open(local, encoding="utf-8") as fh:
            return {k: v for k, v in json.load(fh).items() if not k.startswith("_")}

    @classmethod
    def _expand_vars(cls, node, local_vars: dict, missing: set):
        """Replace ``${NAME}`` placeholders with values from *local_vars*.

        A string that is exactly one placeholder keeps the variable's own type
        (e.g. a list of pack paths); otherwise the value is substituted inline.
        """
        if isinstance(node, dict):
            return {k: cls._expand_vars(v, local_vars, missing) for k, v in node.items()}
        if isinstance(node, list):
            return [cls._expand_vars(v, local_vars, missing) for v in node]
        if not isinstance(node, str):
            return node
        whole = _VAR_PATTERN.fullmatch(node)
        if whole:
            name = whole.group(1)
            if name not in local_vars:
                missing.add(name)
                return node
            return local_vars[name]

        def _sub(m):
            name = m.group(1)
            if name not in local_vars:
                missing.add(name)
                return m.group(0)
            return str(local_vars[name])

        return _VAR_PATTERN.sub(_sub, node)

    @keyword("Get Config Value")
    def get_config_value(self, key: str, default=None):
        """Return a value from the cached configuration."""
        return self._config.get(key, default)

    # ─────────────────────── Serial port ─────────────────────────

    @keyword("Open Serial Port")
    def open_serial_port(self, port: str = None, baudrate=115200):
        """Open the serial port and start background line-buffered reader.

        If *port* / *baudrate* are omitted the values from the loaded config
        (``serial_port`` / ``serial_baudrate``) are used.
        """
        if port is None:
            port = self._config.get("serial_port", "COM3")
        baudrate = int(self._config.get("serial_baudrate", baudrate))

        if self._serial and self._serial.is_open:
            self.close_serial_port()

        try:
            self._serial = serial.Serial(port, baudrate, timeout=0.1)
        except serial.SerialException as exc:
            available = serial.tools.list_ports.comports()
            ports_info = ", ".join(
                f"{p.device}({p.description})" for p in available
            ) or "（未发现任何串口）"
            raise serial.SerialException(
                f"无法打开串口 '{port}': {exc}\n"
                f"当前系统可用串口: {ports_info}\n"
                f"请在 test_config.json 中修改 serial_port 为正确的端口号。"
            ) from exc

        self._buffer_lines = []
        self._raw_tail = ""
        self._running = True
        self._reader_thread = threading.Thread(
            target=self._bg_reader, daemon=True, name="serial-reader"
        )
        self._reader_thread.start()
        logger.info(f"Opened serial port {port} @ {baudrate} baud")

    def _bg_reader(self):
        """Background thread: read bytes, decode, split into lines."""
        while self._running:
            try:
                if self._serial and self._serial.is_open:
                    chunk = self._serial.read(256)
                    if chunk:
                        text = chunk.decode("utf-8", errors="replace")
                        with self._lock:
                            self._raw_tail += text
                            parts = self._raw_tail.split("\n")
                            self._raw_tail = parts[-1]
                            for part in parts[:-1]:
                                line = part.rstrip("\r")
                                self._buffer_lines.append(line)
                                logger.debug(f"[SERIAL] {line}")
            except Exception as exc:
                if self._running:
                    logger.warn(f"Serial read error: {exc}")
                time.sleep(0.1)

    @keyword("Close Serial Port")
    def close_serial_port(self):
        """Stop the background reader and close the serial port."""
        self._running = False
        if self._reader_thread:
            self._reader_thread.join(timeout=2.0)
            self._reader_thread = None
        if self._serial:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None
        logger.info("Serial port closed")

    @keyword("Clear Serial Buffer")
    def clear_serial_buffer(self):
        """Discard all buffered serial lines and flush the hardware RX buffer."""
        with self._lock:
            self._buffer_lines = []
            self._raw_tail = ""
        if self._serial and self._serial.is_open:
            self._serial.reset_input_buffer()
        logger.info("Serial buffer cleared")

    @keyword("Wait For Serial String")
    def wait_for_serial_string(
        self,
        expected: str,
        timeout: float = 10.0,
        use_regex: bool = False,
    ) -> str:
        """Block until *expected* appears in a received serial line.

        Returns the matching line.  Raises ``AssertionError`` on timeout.
        Set ``use_regex=True`` to treat *expected* as a regular expression.
        """
        timeout = float(timeout)
        deadline = time.time() + timeout
        checked_idx = 0

        logger.info(f"Waiting for: '{expected}'  (timeout={timeout}s)")

        while time.time() < deadline:
            with self._lock:
                snapshot = list(self._buffer_lines)

            for i in range(checked_idx, len(snapshot)):
                line = snapshot[i]
                matched = (
                    re.search(expected, line) if use_regex else expected in line
                )
                if matched:
                    logger.info(f"  Found: '{line}'")
                    return line

            checked_idx = len(snapshot)
            time.sleep(0.05)

        with self._lock:
            recent = self._buffer_lines[-30:]
        logger.warn(f"Last {len(recent)} serial lines before timeout:")
        for ln in recent:
            logger.warn(f"  | {ln}")
        raise AssertionError(
            f"Timeout ({timeout}s): string not received: '{expected}'"
        )

    @keyword("Get All Serial Lines")
    def get_all_serial_lines(self) -> list:
        """Return a copy of all received serial lines."""
        with self._lock:
            return list(self._buffer_lines)

    # ─────────────────────── pyOCD helpers ────────────────────────

    def _resolve_packs(self, pack=None) -> list:
        """Return the list of .pack files to pass to pyOCD ``--pack``.

        *pack* (or config ``pyocd_pack``) may be a file, a directory
        (every ``*.pack`` inside is used) or a list of those. Relative paths
        are resolved against the current working directory.
        """
        if pack is None:
            pack = self._config.get("pyocd_pack", "")
        entries = [pack] if isinstance(pack, str) else list(pack or [])

        packs = []
        for entry in entries:
            if not entry:
                continue
            p = Path(entry).expanduser().resolve()
            if p.is_dir():
                found = sorted(p.glob("*.pack"))
                if not found:
                    raise FileNotFoundError(f"No *.pack file found in: {p}")
                packs.extend(found)
            elif p.is_file():
                packs.append(p)
            else:
                raise FileNotFoundError(f"pyOCD pack not found: {p}")
        return packs

    def _run_pyocd(
        self,
        subcmd: str,
        device: str,
        timeout: int,
        extra_args: list = None,
        files: list = None,
        pack=None,
    ) -> str:
        """Run ``python -m pyocd <subcmd>`` with the configured pack/target/probe."""
        if not device:
            raise ValueError(
                "pyOCD target name is empty. Set 'device' for the board in "
                "boards_config (or 'pyocd_target') in test_config.json; "
                "see 'pyocd list --targets --pack <pack>' for valid names."
            )

        # -W: fail fast instead of waiting forever when no probe is attached
        cmd = [sys.executable, "-m", "pyocd", subcmd, "-W"]
        for p in self._resolve_packs(pack):
            cmd += ["--pack", str(p)]
        cmd += ["-t", device]

        uid = self._config.get("pyocd_probe_uid", "")
        if uid:
            cmd += ["-u", str(uid)]
        freq = self._config.get("pyocd_frequency", "")
        if freq:
            cmd += ["-f", str(freq)]
        connect_mode = self._config.get("pyocd_connect_mode", "")
        if connect_mode:
            cmd += ["-M", str(connect_mode)]

        cmd += list(extra_args or [])
        cmd += [str(f) for f in (files or [])]
        logger.info(f"CMD: {' '.join(cmd)}")

        # libusb-1.0.dll shipped next to this file lets pyOCD see CMSIS-DAPv2 probes
        env = dict(os.environ)
        env["PATH"] = str(_HERE) + os.pathsep + env.get("PATH", "")

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"pyocd {subcmd} timed out after {timeout}s")

        output = (result.stdout or "") + (result.stderr or "")
        logger.info(f"pyocd {subcmd} output:\n{output[-3000:]}")

        if result.returncode != 0:
            raise RuntimeError(
                f"pyocd {subcmd} exited with rc={result.returncode}.\n"
                f"Output: {output[-800:]}"
            )
        return output

    # ─────────────────────── Download / Reset ────────────────────

    @keyword("Download Firmware")
    def download_firmware(
        self,
        hex_path: str,
        device: str = None,
        pack: str = None,
        timeout: int = 60,
    ) -> bool:
        """Download a hex file with pyOCD using a CMSIS device pack.

        Equivalent to ``pyocd load --pack <pack> -t <device> -e <erase> <hex>``.
        *device* is the pyOCD target name (default: config ``pyocd_target``);
        *pack* defaults to config ``pyocd_pack``. pyOCD resets the target
        after programming.
        """
        hex_path = Path(hex_path).resolve()
        if not hex_path.exists():
            raise FileNotFoundError(f"Hex file not found: {hex_path}")

        if not device:
            device = self._config.get("pyocd_target", "")
        erase = self._config.get("pyocd_erase", "sector")

        logger.info(f"Downloading: {hex_path.name}  target='{device}'")
        self._run_pyocd(
            "load",
            device,
            int(timeout),
            extra_args=["-e", str(erase)],
            files=[hex_path],
            pack=pack,
        )
        logger.info(f"Download OK: {hex_path.name}")
        return True

    @keyword("Reset Target")
    def reset_target(self, device: str = None, pack: str = None, timeout: int = 30):
        """Reset the target MCU via pyOCD."""
        if not device:
            device = self._config.get("pyocd_target", "")
        logger.info("Resetting target via pyOCD")
        try:
            self._run_pyocd("reset", device, int(timeout), pack=pack)
        except Exception as exc:
            logger.warn(f"Reset target warning: {exc}")

    # ═══════════════════════════════════════════════════════════════
    #  Build + Test pipeline  (核心关键字)
    # ═══════════════════════════════════════════════════════════════

    @keyword("Run Build And Test Combinations")
    def run_build_and_test_combinations(
        self,
        series_filter: str = "",
        ide_filter: str = "",
        board_filter: str = "",
        opt_filter: str = "",
    ) -> dict:
        """Compile → download → serial-verify for every (board, IDE, opt_level).

        For each combination the steps are::

            1. gd32_builder.build_one()              → hex file
            2. pyOCD download                        → firmware on target
            3. Wait "System booted, init_task started."
            4. Wait "LED1_task heartbeat"
            5. Wait "The WAKEUP key is pressed."

        Parameters
        ----------
        series_filter :
            Exact series name (e.g. ``"GD32F4xx"``).  Empty = all discovered.
        ide_filter :
            Space-separated IDE list (``"keil iar gdeb cmake"``).  Empty = read from
            ``test_config.json`` key ``build_ide``, else all four.
        board_filter :
            Exact board name (e.g. ``"GD32F470Z_EVAL"``).  Empty = all boards.
            **Primary filter for single-board tests.**
        opt_filter :
            Space-separated opt-level labels (e.g. ``"O0"``).  Empty = all levels.

        Raises ``AssertionError`` if any combination fails.
        Returns summary dict ``{total, passed, failed, skipped, failed_items}``.
        """
        # ── Resolve config ─────────────────────────────────────────
        freertos_root_str = self._config.get("freertos_root", "")
        # resolve() converts relative paths to absolute so pyOCD can find hex files
        hex_output_root   = Path(self._config.get("hex_output_root", "./hex_output")).resolve()
        gdeb_build_config = self._config.get("gdeb_build_config", "GD ARM MCU Debug")

        ide_paths = self._config.get("ide_paths", {})
        keil_exe  = Path(ide_paths.get("keil", ""))
        iar_exe   = Path(ide_paths.get("iar",  ""))
        gdeb_exe  = Path(ide_paths.get("gdeb", ""))
        cmake_exe = Path(ide_paths.get("cmake") or shutil.which("cmake") or "cmake.exe")
        if ide_paths.get("gcc_bin"):  # gcc < 12 rejects --no-warn-rwx-segments used by cmake_project
            os.environ["PATH"] = ide_paths["gcc_bin"] + os.pathsep + os.environ.get("PATH", "")

        boot_timeout      = float(self._config.get("boot_timeout",      10))
        heartbeat_timeout = float(self._config.get("heartbeat_timeout", 15))
        key_timeout       = float(self._config.get("key_timeout",       20))
        dl_timeout        = int(self._config.get("download_timeout",    60))
        keil_timeout      = int(self._config.get("keil_timeout",       600))
        iar_timeout       = int(self._config.get("iar_timeout",        600))
        gdeb_timeout      = int(self._config.get("gdeb_timeout",       900))
        cmake_timeout     = int(self._config.get("cmake_timeout",      300))

        # ── Resolve IDE list ───────────────────────────────────────
        if not ide_filter.strip():
            ide_filter = self._config.get("build_ide", "")
        if not ide_filter.strip():
            ide_filter = "keil iar gdeb cmake"
        ide_list = [i.strip().lower() for i in ide_filter.split() if i.strip()]

        # ── Discover series ────────────────────────────────────────
        freertos_root = Path(freertos_root_str)
        if not freertos_root.exists():
            raise FileNotFoundError(
                f"freertos_root not found: '{freertos_root}'. "
                "Set 'freertos_root' in test_config.json."
            )

        all_series = gd32_builder.discover_series(freertos_root, gdeb_build_config)
        if series_filter:
            all_series = [s for s in all_series if s["series"] == series_filter]
        if board_filter:
            all_series = [s for s in all_series if s["board"] == board_filter]
        if not all_series:
            raise RuntimeError(
                f"No series discovered under '{freertos_root}'"
                + (f" matching board='{board_filter}'" if board_filter else
                   f" matching series='{series_filter}'" if series_filter else "")
            )

        exe_map = {"keil": keil_exe, "iar": iar_exe, "gdeb": gdeb_exe, "cmake": cmake_exe}
        has_key = {"keil": "has_keil", "iar": "has_iar", "gdeb": "has_gdeb", "cmake": "has_cmake"}
        build_to = {"keil": keil_timeout, "iar": iar_timeout, "gdeb": gdeb_timeout, "cmake": cmake_timeout}

        summary = {
            "total": 0, "passed": 0, "failed": 0,
            "skipped": 0, "failed_items": [],
        }

        for info in all_series:
            series      = info["series"]
            board       = info["board"]
            hex_out_dir = hex_output_root / board
            hex_out_dir.mkdir(parents=True, exist_ok=True)

            for ide in ide_list:
                opt_levels = gd32_builder.iter_opt_levels(ide)
                if opt_filter.strip():
                    wanted = {o.lower() for o in opt_filter.split()}
                    opt_levels = [o for o in opt_levels if o.lower() in wanted]

                if not info.get(has_key.get(ide, ""), False):
                    logger.info(
                        f"  [{ide.upper()}] No project for {series}, "
                        f"skip {len(opt_levels)} level(s)"
                    )
                    summary["skipped"] += len(opt_levels)
                    continue

                ide_exe = exe_map.get(ide, Path(""))
                if not ide_exe or not Path(ide_exe).exists():
                    logger.warn(
                        f"  [{ide.upper()}] Executable not found: '{ide_exe}', "
                        f"skip {len(opt_levels)} level(s)"
                    )
                    summary["skipped"] += len(opt_levels)
                    continue

                for opt_label in opt_levels:
                    summary["total"] += 1
                    label = f"{board} | {ide.upper()} | {opt_label}"
                    idx   = summary["total"]
                    t0    = time.time()
                    self._cur_combo = (idx, t0)

                    logger.info(f"\n{'='*64}")
                    logger.info(f"[{idx}] {label}")
                    logger.info(f"{'='*64}")

                    # ── 1. Delete stale hex so build is always fresh ─
                    ide_tag = {"keil": "Keil", "iar": "IAR", "gdeb": "GDEB", "cmake": "CMake"}.get(ide, ide)
                    stale_hex = hex_out_dir / f"{series}_{ide_tag}_{opt_label}.hex"
                    if stale_hex.exists():
                        stale_hex.unlink()
                        logger.info(f"  Removed stale hex: {stale_hex.name}")

                    # ── 2. Build ───────────────────────────────────
                    br = gd32_builder.build_one(
                        info, ide, opt_label,
                        Path(ide_exe), hex_out_dir,
                        timeout=build_to[ide],
                    )
                    logger.info(f"[BUILD LOG]\n{br.log[-2000:]}")

                    if not br.success:
                        self._record_fail(
                            summary, label, f"Build FAILED | {br.log[-300:]}"
                        )
                        continue

                    # ── 2. Clear buffer BEFORE download so boot msgs
                    #        are not lost after MCU reset ────────────
                    self.clear_serial_buffer()

                    # ── 3. Download ────────────────────────────────
                    device = self.get_board_device(board)
                    try:
                        self.download_firmware(
                            br.hex_path, device=device, timeout=dl_timeout
                        )
                    except Exception as exc:
                        self._record_fail(
                            summary, label, f"Download FAILED | {exc}"
                        )
                        continue

                    # ── 4. Serial verification ─────────────────────
                    # Drop output of the previous firmware, then reset so only fresh boot output is checked.
                    self.clear_serial_buffer()
                    time.sleep(0.3)  # reader thread may still append a chunk read before the clear
                    self.clear_serial_buffer()
                    self.reset_target(device=device)
                    key_str = self.get_board_key_string(board)

                    try:
                        self.wait_for_serial_string(
                            "System booted, init_task started.", boot_timeout
                        )
                        logger.info("  [BOOT  OK]")

                        # Heartbeat 0-9 = within ~5 s of this boot, rules out a stale counter
                        self.wait_for_serial_string(
                            r"heartbeat [0-9]\b", heartbeat_timeout, use_regex=True
                        )
                        logger.info("  [LED   OK]")

                        self.wait_for_serial_string(key_str, key_timeout)
                        logger.info(f"  [KEY   OK] '{key_str}'")

                    except AssertionError as exc:
                        self._record_fail(
                            summary, label, f"Serial verify FAILED | {exc}"
                        )
                        continue

                    logger.info(f"  PASS: {label}")
                    summary["passed"] += 1
                    logger.console(f"[{idx}] {label}  ->  PASS  ({time.time() - t0:.1f}s)")

        # ── Print summary ──────────────────────────────────────────
        logger.info(f"\n{'*'*64}")
        logger.info(
            f"Summary  TOTAL={summary['total']}  "
            f"PASS={summary['passed']}  "
            f"FAIL={summary['failed']}  "
            f"SKIP={summary['skipped']}"
        )
        for item in summary["failed_items"]:
            logger.warn(f"  FAILED: {item}")
        logger.info(f"{'*'*64}")

        if summary["failed"] > 0:
            raise AssertionError(
                f"{summary['failed']} combination(s) failed — see log for details"
            )
        if summary["passed"] == 0:
            raise AssertionError(
                f"No combination was executed (skipped={summary['skipped']}) — "
                "check BOARD / BUILD_IDE / OPT_LEVEL and project discovery"
            )

        return summary

    def _record_fail(self, summary: dict, label: str, msg: str):
        logger.warn(f"  FAIL: {label}: {msg}")
        summary["failed"] += 1
        summary["failed_items"].append(f"{label}: {msg}")
        idx, t0 = getattr(self, "_cur_combo", (summary["total"], time.time()))
        reason = msg.split("|", 1)[0].strip()
        logger.console(f"[{idx}] {label}  ->  FAIL  ({time.time() - t0:.1f}s, {reason})")

    # ─────────────────────── Test-only flow ───────────────────────

    @keyword("Discover Hex Files")
    def discover_hex_files(
        self, hex_output_root: str, board_filter: str = ""
    ) -> list:
        """Discover pre-built hex files (test-only flow, no compilation).

        Expected layout::

            hex_output_root/<Board>/<Series>_<IDE>_<OptLevel>.hex
        """
        root = Path(hex_output_root)
        if not root.exists():
            logger.warn(f"hex_output_root does not exist: {root}")
            return []

        pattern   = f"{board_filter}/*.hex" if board_filter else "**/*.hex"
        ide_names = {"Keil", "IAR", "GDEB", "CMake"}
        results   = []

        for hex_file in sorted(root.glob(pattern)):
            parts   = hex_file.stem.split("_")
            ide_idx = next(
                (i for i, p in enumerate(parts) if p in ide_names), None
            )
            if ide_idx is None:
                continue
            results.append({
                "path":      str(hex_file),
                "board":     hex_file.parent.name,
                "ide":       parts[ide_idx],
                "opt_level": "_".join(parts[ide_idx + 1:]),
            })

        logger.info(
            f"Discovered {len(results)} hex file(s) in {root}"
            + (f" (filter: {board_filter})" if board_filter else "")
        )
        return results

    @keyword("Get Board Device")
    def get_board_device(self, board: str) -> str:
        """Return the pyOCD target name for *board* from ``boards_config``."""
        entry = self._config.get("boards_config", {}).get(board, {})
        return entry.get("device") or self._config.get("pyocd_target", "")

    @keyword("Get Board Key String")
    def get_board_key_string(self, board: str) -> str:
        """Return the expected key-press serial string for *board* from ``boards_config``."""
        entry = self._config.get("boards_config", {}).get(board, {})
        return entry.get("key_string") or self._config.get(
            "key_string", "The WAKEUP key is pressed."
        )

    # ─────────────────────── Miscellaneous ───────────────────────

    @keyword("Wait Seconds")
    def wait_seconds(self, seconds):
        """Sleep for *seconds* (int or float)."""
        time.sleep(float(seconds))

    @keyword("Log Test Result")
    def log_test_result(
        self,
        series: str,
        ide: str,
        opt_level: str,
        passed: bool,
        message: str = "",
    ):
        """Emit a structured PASS / FAIL line to the Robot Framework log."""
        status = "PASS" if passed else "FAIL"
        line = f"[{status}] {series} | {ide} | {opt_level}"
        if message:
            line += f" | {message}"
        if passed:
            logger.info(line)
        else:
            logger.warn(line)
