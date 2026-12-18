# GD32 FreeRTOS 自动化测试框架

本框架对 GD32 FreeRTOS 工程进行**编译 + 烧录 + 串口验证**的全流程自动化测试，支持 Keil MDK、IAR EWARM、GD32EBuilder、CMake 四种构建方式，覆盖多个优化等级。

---

## 目录

1. [硬件 & 软件前提](#1-硬件--软件前提)
2. [目录结构说明](#2-目录结构说明)
3. [环境安装](#3-环境安装)
4. [配置文件](#4-配置文件)
5. [运行测试](#5-运行测试)
6. [测试报告](#6-测试报告)
7. [框架架构说明](#7-框架架构说明)
8. [常见问题排查](#8-常见问题排查)

---

## 1. 硬件 & 软件前提

### 硬件
| 项目 | 说明 |
|---|---|
| GD32 评估板 | 已适配 FreeRTOS 工程的 GD32 系列评估板（见 `GD32_FreeRTOS/` 目录） |
| GD-Link / CMSIS-DAP 调试器 | 板载或外接均可，用于烧录 hex |
| USB 串口线 | 连接评估板的 UART 接口（见板子原理图） |

### 软件（在测试 PC 上安装）
| 软件 | 最低版本 | 用途 |
|---|---|---|
| Python | 3.9+ | 运行框架 |
| Robot Framework | 6.x | 测试执行引擎 |
| pyserial | 3.5+ | 串口通信 |
| Keil MDK (UV4.exe) | — | 编译 Keil 工程（可选） |
| IAR EWARM | — | 编译 IAR 工程（可选） |
| GD32EBuilder | — | 编译 GDEB 工程（可选） |
| CMake + Ninja + arm-none-eabi-gcc | — | 编译 `Project/cmake_project` 工程（可选，需在 PATH 中） |
| pyocd | 0.40+ | 烧录 hex 固件（配合 CMSIS pack） |

---

## 2. 目录结构说明

分发时将 `gd32_freertos_test/` 与 `GD32_FreeRTOS/` 放到同一父目录下即可：

```
<部署根目录>/
├── GD32_FreeRTOS/                    # FreeRTOS 源码工程（各系列）
│   ├── GD32F4xx/
│   ├── GD32F50x/
│   ├── GD32M53x/
│   └── GD32W51x_F5HC/
│
├── gd32_freertos_test/               # 测试框架（本文件夹，直接拷贝）
│   ├── gd32_freertos_test.robot      # Robot 测试套件（主入口）
│   ├── GD32TestLib.py                # Robot keyword 库
│   ├── gd32_builder.py               # 编译引擎（Keil/IAR/GDEB/CMake）
│   ├── test_config.json              # 通用配置（超时/板型等，已提交；路径用 ${VAR} 引用本地变量）
│   ├── local_config.json             # 本机路径变量（不提交，需自行创建）
│   ├── local_config.json.example     # local_config.json 模板
│   └── README.md                     # 本文档
│
└── test_output/                      # 自动创建；所有产物输出到此
    ├── hex_output/                   # 编译生成的 hex 文件
    │   ├── GD32F4xx/
    │   └── ...
    └── reports/                      # 测试报告（每次运行一个子目录）
        └── 20260526_143012/
            ├── log.html
            ├── report.html
            └── output.xml
```

---

## 3. 环境安装

### 3.1 安装 Python

从 [https://www.python.org/downloads/](https://www.python.org/downloads/) 下载并安装 Python 3.9 或更高版本。

安装时勾选 **「Add Python to PATH」**，安装完成后验证：

```bat
python --version
```

### 3.2 安装 Robot Framework 及依赖

打开命令提示符或 PowerShell，执行：

```bat
pip install robotframework pyserial pyocd
```

- `robotframework`：测试执行引擎
- `pyserial`：串口通信库
- `pyocd`：烧录工具（配合 CMSIS pack 支持新型号）

### 3.3 验证安装

```bat
python -m robot --version
python -c "import serial; print('pyserial', serial.__version__)"
```

正常输出示例：

```
Robot Framework 7.x.x (Python 3.x.x ...)
pyserial 3.5
```

---

## 4. 配置文件

配置分两个文件：

| 文件 | 是否提交 | 内容 |
|---|---|---|
| `test_config.json` | 是 | 通用配置；本机相关的值写成 `${变量名}` 占位符 |
| `local_config.json` | **否**（已在 `.gitignore`） | 本机路径变量：IDE、编译器、pack、串口 |

加载时框架读取与 `test_config.json` 同目录的 `local_config.json`，把 `${变量名}` 替换为其中的值。`git pull` 不会覆盖 `local_config.json`，拉取后可直接使用。

### 4.1 创建 local_config.json

首次使用把模板复制一份，再改成本机路径（正斜杠 `/`）：

```powershell
Copy-Item local_config.json.example local_config.json
```

```json
{
  "KEIL_PATH": "D:/Program Files/Keil_v5_35/UV4/UV4.exe",
  "IAR_PATH": "D:/Program Files (x86)/IAR Systems/Embedded Workbench 8.2/common/bin/IarBuild.exe",
  "GDEB_PATH": "D:/Program Files/gd32_ide/GD32EB_v1.9.0.39454_Alpha/GD32EmbeddedBuilderc.exe",
  "CMAKE_PATH": "",
  "GCC_BIN": "",
  "PYOCD_PACK": "D:/software/packs/GigaDevice.GD32xxx_DFP.pack",
  "SERIAL_PORT": "COM3"
}
```

| 变量 | 对应 test_config.json 字段 | 说明 |
|---|---|---|
| `KEIL_PATH` / `IAR_PATH` / `GDEB_PATH` | `ide_paths.keil/iar/gdeb` | 本机 IDE 路径；不使用的 IDE 留空，框架会自动跳过 |
| `CMAKE_PATH` | `ide_paths.cmake` | 留空则从 PATH 查找 |
| `GCC_BIN` | `ide_paths.gcc_bin` | arm-none-eabi-gcc 的 bin 目录（需 ≥ 12，否则链接选项 `--no-warn-rwx-segments` 报错），留空用 PATH；ninja 需在 PATH 中 |
| `PYOCD_PACK` | `pyocd_pack` | CMSIS Device Family Pack（.pack）路径；可填含 `.pack` 的目录，或路径列表 `["a.pack", "b.pack"]` |
| `SERIAL_PORT` | `serial_port` | 评估板串口号 |

> `test_config.json` 引用了 `local_config.json` 中未定义的变量时会报错并列出缺失项。
> 新增本机相关配置：在 `local_config.json` 加变量，并在 `test_config.json` 用 `${变量名}` 引用。
> 烧录通过 `python -m pyocd load --pack ... -t <device>` 完成，新型号只需更新 pack 并填写 `boards_config` 中对应的 `device`。
> 串口号查看：设备管理器 → 端口（COM 和 LPT），或运行 `python -m serial.tools.list_ports -v`。
> **也可不改串口变量，在运行命令中用 `-v SERIAL_PORT:COMxx` 临时指定**，命令行优先级更高（见第 5 节）。

### 4.2 test_config.json 中的通用字段

```json
{
  "freertos_root": "../GD32_FreeRTOS",
```
> 默认使用**相对路径**，`gd32_freertos_test/` 与 `GD32_FreeRTOS/` 平级时无需修改。
> 若目录结构不同，改为绝对路径，使用正斜杠 `/`，例如 `"D:/myproject/GD32_FreeRTOS"`。

```json
  "ide_paths": { "keil": "${KEIL_PATH}", "iar": "${IAR_PATH}", "gdeb": "${GDEB_PATH}",
                 "cmake": "${CMAKE_PATH}", "gcc_bin": "${GCC_BIN}" },
  "pyocd_pack": "${PYOCD_PACK}",
  "serial_port": "${SERIAL_PORT}",
  "serial_baudrate": 115200,
```
> 以上路径、串口均来自 `local_config.json`，一般无需改动此文件。

### 其他可选字段

| 字段 | 默认值 | 说明 |
|---|---|---|
| `build_ide` | `""` (全部) | 限定 IDE，如 `"keil"` / `"keil iar"` |
| `pyocd_target` | `""` | 默认 pyocd 目标名（`boards_config` 中的 `device` 优先） |
| `pyocd_probe_uid` | `""` | 多探针时指定探针 UID |
| `pyocd_frequency` | `""` | SWD 时钟，如 `"4m"` |
| `pyocd_connect_mode` | `""` | 连接模式：halt / pre-reset / under-reset / attach |
| `pyocd_erase` | `"sector"` | 擦除方式：auto / chip / sector |
| `boot_timeout` | `10` | 等待启动串口消息超时（秒） |
| `heartbeat_timeout` | `15` | 等待心跳消息超时（秒） |
| `key_timeout` | `20` | 等待按键消息超时（秒） |
| `download_timeout` | `60` | 烧录超时（秒） |
| `keil_timeout` | `600` | Keil 编译超时（秒） |
| `iar_timeout` | `600` | IAR 编译超时（秒） |
| `gdeb_timeout` | `900` | GDEB 编译超时（秒） |
| `cmake_timeout` | `300` | CMake 配置/编译单步超时（秒） |

---

## 5. 运行测试

> 所有命令均在 `gd32_freertos_test/` 目录下执行。
> 报告自动保存到 `../test_output/reports/<指定名>/`，不覆盖历史记录。
>
> **串口号优先级：** 命令行 `-v SERIAL_PORT:COMxx` > `local_config.json` 中的 `SERIAL_PORT`。
> 不确定串口号时，先运行 `python -m serial.tools.list_ports -v` 查看当前系统可用串口。

### 5.1 编译 + 测试（模式 A）

每个优化等级单独编译，编译完成后立即烧录并串口验证。

**PowerShell（推荐，支持时间戳自动命名）：**

```powershell
cd gd32_freertos_test

# 指定目标板 GD32F470Z_EVAL，全部 IDE、全部优化等级（最常用）
$out = "../test_output/reports/$(Get-Date -Format 'yyyyMMdd_HHmmss')"
python -m robot --outputdir $out -v SERIAL_PORT:COM9 -v BOARD:GD32F470Z_EVAL --include board_test gd32_freertos_test.robot

# 指定目标板，仅用 Keil 编译测试
$out = "../test_output/reports/$(Get-Date -Format 'yyyyMMdd_HHmmss')"
python -m robot --outputdir $out -v SERIAL_PORT:COM9 -v BOARD:GD32F470Z_EVAL -v BUILD_IDE:keil --include board_test gd32_freertos_test.robot

# 指定目标板，仅用 GDEB 编译测试
$out = "../test_output/reports/$(Get-Date -Format 'yyyyMMdd_HHmmss')"
python -m robot --outputdir $out -v SERIAL_PORT:COM9 -v BOARD:GD32F470Z_EVAL -v BUILD_IDE:gdeb --include board_test gd32_freertos_test.robot

# 指定目标板，仅用 IAR 编译测试
$out = "../test_output/reports/$(Get-Date -Format 'yyyyMMdd_HHmmss')"
python -m robot --outputdir $out -v SERIAL_PORT:COM9 -v BOARD:GD32F503V_EVAL -v BUILD_IDE:iar --include board_test gd32_freertos_test.robot

# CI 批量：编译测试全部已发现的板（不指定 BOARD）
$out = "../test_output/reports/$(Get-Date -Format 'yyyyMMdd_HHmmss')"
python -m robot --outputdir $out -v SERIAL_PORT:COM9 --include all_build_test gd32_freertos_test.robot
```

**Windows 命令提示符（cmd）：**

```bat
cd gd32_freertos_test

python -m robot --outputdir ..\test_output\reports\run01 -v SERIAL_PORT:COM9 -v BOARD:GD32F470Z_EVAL --include board_test gd32_freertos_test.robot

python -m robot --outputdir ..\test_output\reports\run01 -v SERIAL_PORT:COM9 -v BOARD:GD32F470Z_EVAL -v BUILD_IDE:gdeb --include board_test gd32_freertos_test.robot
```

> **板级测试说明：** 一次连接一块板，因此用 `-v BOARD:<板名>` 指定目标板，配合 `--include board_test` 只运行该板的测试用例。
> 不指定 `BOARD` 时，`--include all_build_test` 会遍历所有已发现的板（CI 批量场景）。

**支持的板型 Tag：**

| Tag | 说明 |
|---|---|
| `board_test` | 对 `-v BOARD` 指定的目标板执行编译 + 测试（**主要用法**） |
| `GD32F470Z_EVAL` | 直接运行 GD32F470Z_EVAL 的仅测试用例（已有 hex） |
| `GD32F503V_EVAL` | 直接运行 GD32F503V_EVAL 的仅测试用例（已有 hex） |
| `GD32M531R_EVAL` | 直接运行 GD32M531R_EVAL 的仅测试用例（已有 hex） |
| `GD32F5HCR_EVAL` | 直接运行 GD32F5HCR_EVAL 的仅测试用例（已有 hex） |
| `all_build_test` | 编译测试全部已发现的板（CI 批量） |
| `smoke` | 仅测试（跳过编译，使用 hex_output 中已有 hex） |

**支持的 IDE（`-v BUILD_IDE`）：**

| 值 | 说明 |
|---|---|
| `keil` | 仅 Keil MDK |
| `iar` | 仅 IAR EWARM |
| `gdeb` | 仅 GD32EBuilder |
| `cmake` | 仅 CMake 工程 |
| `keil iar` | Keil + IAR（空格分隔） |
| 不指定 | 全部 IDE |

---

### 5.2 新增板型测试

当 `GD32_FreeRTOS/` 下加入新板型工程后，按以下步骤纳入测试：

**第一步：** 在 `test_config.json` 的 `boards_config` 中添加新板配置：

```json
"boards_config": {
    "GD32F470Z_EVAL":  { "device": "", "key_string": "is pressed." },
    "GD32XXX_EVAL":    { "device": "GD32XXXXX", "key_string": "is pressed." }
}
```

- `device`：pyocd 目标名（必填，或用 `pyocd_target` 设默认值）
- `key_string`：串口验证时等待的按键字符串

**第二步：** 直接用 `-v BOARD:<新板名>` 运行，无需改 `.robot` 文件：

```powershell
cd gd32_freertos_test
$out = "../test_output/reports/$(Get-Date -Format 'yyyyMMdd_HHmmss')"
python -m robot --outputdir $out -v SERIAL_PORT:COM9 -v BOARD:GD32XXX_EVAL --include board_test gd32_freertos_test.robot
```

> 若需将新板型作为独立 Tag 固化，可在 `gd32_freertos_test.robot` 的 `*** Test Cases ***` 段仿照现有条目新增一个测试用例。

---

## 6. 测试报告

每次运行后，报告自动保存到（与 `gd32_freertos_test/` 平级）：

```
test_output\
    hex_output\               ← 编译生成的 hex 文件（按系列子目录）
    reports\
        <yyyyMMdd_HHmmss>\
            log.html          ← 详细执行日志（推荐用浏览器打开）
            report.html       ← 测试摘要（PASS / FAIL 统计）
            output.xml        ← 机器可读结果（CI 集成用）
```

用浏览器打开 `log.html` 可查看每个编译 + 下载 + 验证步骤的详细日志。

---

## 7. 框架架构说明

```
gd32_freertos_test.robot
        │
        │ Library
        ▼
GD32TestLib.py  (Robot keyword 库)
   ├── Load Test Config          读取 test_config.json（并用 local_config.json 解析 ${VAR}）
   ├── Open/Close Serial Port    pyserial 后台线程读串口
   ├── Wait For Serial String    等待关键串口消息
   ├── Download Firmware         调用 pyocd + pack 烧录
   └── Run Build And Test Combinations   ← 核心流水线
              │
              │ import
              ▼
        gd32_builder.py  (编译引擎)
           ├── discover_series()    扫描工程目录
           ├── build_one()          单次编译（patch → build → restore）
           ├── _build_keil()        Keil UV4.exe -build
           ├── _build_iar()         IarBuild.exe -build
           ├── _build_gdeb()        GD32EBuilder headlessbuild
           └── _build_cmake()       cmake -G Ninja + cmake --build（临时目录）
```

### 测试流水线（模式 A）

```
对每个 (系列, IDE, 优化等级) 组合：
  1. patch 工程文件（注入优化等级）
  2. 调用 IDE 命令行编译  →  生成 hex
  3. 还原工程文件 + 清理中间产物
  4. pyocd 烧录 hex 到硬件
  5. 串口等待 "System booted, init_task started."
  6. 串口等待 "heartbeat"
  7. 串口等待 "is pressed."（按键任务）
  8. PASS / FAIL 记录
```

### 优化等级覆盖

| IDE | 优化等级 |
|---|---|
| Keil | O0, O1, O2, O3, Ofast, Os, Oz |
| IAR | None, Low, Medium, High_Balanced, High_Speed, High_Size |
| GDEB | O0, O1, O2, O3, Ofast, Os, Og |
| CMake | O0, O1, O2, O3, Os, Og |

---

## 8. 常见问题排查

### 串口无法打开
- 检查设备管理器中串口号是否正确
- 确保评估板 USB 串口线已插好、驱动已安装（CH340 / Prolific）
- 确认没有其他程序（如串口助手）占用该串口

### 编译失败（Build FAILED）
- 查看 `reports/.../log.html` 中的 `[BUILD LOG]` 段
- 确认 IDE 安装路径正确
- 确认 IDE License 有效（Keil / IAR 需要有效许可证）
- 检查 `freertos_root` 路径是否存在且完整

### 烧录失败（Download FAILED）
- 确认调试器已连接并被 Windows 识别（`python -m pyocd list` 可看到探针；若提示 "no libusb library was found"，需把 x64 的 `libusb-1.0.dll` 放在 `GD32TestLib.py` 同目录，或加入 PATH）
- 检查 `pyocd_pack` 路径是否正确，且 pack 中包含对应芯片
- 用 `python -m pyocd list --targets --pack <pack>` 确认 `device` 填写的目标名有效
- 可手动运行 `python -m pyocd load --pack <pack> -t <device> <hex>` 确认工具可用

### 串口验证超时（Serial verify FAILED）
- 检查串口号及波特率（默认 115200）
- 查看 log.html 中 "Last N serial lines" — 如果有输出但字符串不匹配，检查 `key_string` 配置
- 适当增大 `boot_timeout` / `heartbeat_timeout` / `key_timeout`
- 确认评估板上 WAKEUP 按键可以被自动/手动触发

### GDEB 编译很慢
- GDEB 基于 Eclipse，首次编译（`-cleanBuild`）较慢，建议 `gdeb_timeout` 设为 900 或更大
- 确保防病毒软件未拦截 Eclipse JVM 进程

### 报告显示乱码
- 使用支持 UTF-8 的浏览器（Edge / Chrome）打开 `log.html`
