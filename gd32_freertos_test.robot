*** Settings ***
Documentation
...    GD32 FreeRTOS 自动化测试套件
...
...    测试模式 A — 编译 + 测试（build_test）：
...      每个优化等级单独编译，编译完成后立即下载验证，流程：
...        build_one(IDE, opt) → pyocd下载 → 串口验证(启动/心跳/按键)
...
...    测试模式 B — 仅测试（smoke）：
...      使用 hex_output/ 下已存在的 hex 文件，跳过编译步骤。
...
...    运行示例：
...      # 编译并测试 GD32F4xx（Keil + IAR + GDEB + CMake 全部优化等级）
...      robot -v SERIAL_PORT:COM47 --include GD32F4xx gd32_freertos_test.robot
...
...      # 仅用 Keil 编译测试 GD32F4xx
...      robot -v SERIAL_PORT:COM47 -v BUILD_IDE:keil --include GD32F4xx gd32_freertos_test.robot
...
...      # 测试所有系列
...      robot -v SERIAL_PORT:COM47 --include build_test gd32_freertos_test.robot
...
...      # 仅下载测试（hex 已存在，跳过编译）
...      robot -v SERIAL_PORT:COM47 --include smoke gd32_freertos_test.robot

Library     GD32TestLib.py
Library     OperatingSystem
Library     Collections

Suite Setup     Global Suite Setup
Suite Teardown  Global Suite Teardown

*** Variables ***
# ── 配置文件路径 ──────────────────────────────────────────────────
${CONFIG_FILE}        ${CURDIR}/test_config.json

# ── 串口覆盖（命令行 -v 优先，留空则读 test_config.json）────────────
# 示例: robot -v SERIAL_PORT:COM47 ...
${SERIAL_PORT}        ${EMPTY}
${SERIAL_BAUDRATE}    ${EMPTY}

# ── IDE 过滤（命令行 -v 优先，留空则读 test_config.json 的 build_ide）
# 示例: robot -v BUILD_IDE:"keil iar" ...
${BUILD_IDE}          ${EMPTY}

# ── 优化等级过滤（留空=全部）示例: -v OPT_LEVEL:O0 ──────────────
${OPT_LEVEL}          ${EMPTY}

# ── 目标板（板级测试主参数）───────────────────────────────────
# 示例: robot -v BOARD:GD32F470Z_EVAL -v SERIAL_PORT:COM9 --include board_test
${BOARD}              ${EMPTY}

*** Keywords ***
Global Suite Setup
    [Documentation]    加载配置，打开串口
    Load Test Config    ${CONFIG_FILE}
    ${cfg_port}=    Get Config Value    serial_port       COM3
    ${cfg_baud}=    Get Config Value    serial_baudrate    115200
    ${port}=    Set Variable If    '${SERIAL_PORT}' != '${EMPTY}'    ${SERIAL_PORT}    ${cfg_port}
    ${baud}=    Set Variable If    '${SERIAL_BAUDRATE}' != '${EMPTY}'    ${SERIAL_BAUDRATE}    ${cfg_baud}
    Open Serial Port    ${port}    ${baud}
    Log    Suite ready — serial ${port} @ ${baud}    console=True

Global Suite Teardown
    Close Serial Port
    Log    Suite finished.    console=True

# ── 仅测试（已有 hex）关键字 ──────────────────────────────────────────

Run Board Tests
    [Documentation]    下载 hex_output 中已存在的 hex 文件并验证（跳过编译）。
    [Arguments]    ${board_filter}=${EMPTY}

    ${root}=      Get Config Value    hex_output_root    ./hex_output
    ${hex_list}=  Discover Hex Files    ${root}    ${board_filter}
    ${total}=     Get Length    ${hex_list}
    Run Keyword If    ${total} == 0
    ...    Skip    No hex files found for board='${board_filter}' in ${root}

    ${t_boot}=    Get Config Value    boot_timeout         10
    ${t_beat}=    Get Config Value    heartbeat_timeout    15
    ${t_key}=     Get Config Value    key_timeout          20
    ${t_dl}=      Get Config Value    download_timeout     60

    ${pass_count}=    Set Variable    ${0}
    ${fail_count}=    Set Variable    ${0}
    ${failed}=        Create List

    FOR    ${h}    IN    @{hex_list}
        ${path}=    Get From Dictionary    ${h}    path
        ${board}=   Get From Dictionary    ${h}    board
        ${ide}=     Get From Dictionary    ${h}    ide
        ${opt}=     Get From Dictionary    ${h}    opt_level
        ${label}=   Set Variable    ${board} | ${ide} | ${opt}

        Log    Testing: ${label}    console=True

        ${status}    ${err}=    Run Keyword And Ignore Error
        ...    Run Download And Verify    ${path}    ${board}    ${t_dl}    ${t_boot}    ${t_beat}    ${t_key}

        IF    '${status}' == 'PASS'
            ${pass_count}=    Evaluate    ${pass_count} + 1
            Log Test Result    ${board}    ${ide}    ${opt}    True
        ELSE
            ${fail_count}=    Evaluate    ${fail_count} + 1
            Log Test Result    ${board}    ${ide}    ${opt}    False    ${err}
            Append To List    ${failed}    ${label}: ${err}
        END
    END

    Log    PASS=${pass_count}, FAIL=${fail_count}    console=True
    IF    ${fail_count} > 0
        Fail    ${fail_count} test(s) failed
    END

Run Download And Verify
    [Arguments]    ${hex_path}    ${board}    ${t_dl}    ${t_boot}    ${t_beat}    ${t_key}
    ${device}=     Get Board Device      ${board}
    ${key_str}=    Get Board Key String  ${board}
    Download Firmware    ${hex_path}    device=${device}    timeout=${t_dl}
    Clear Serial Buffer
    Sleep    0.3s
    Clear Serial Buffer
    Reset Target    device=${device}
    Wait For Serial String    System booted, init_task started.    ${t_boot}
    Wait For Serial String    heartbeat [0-9]\\b                    ${t_beat}    use_regex=True
    Wait For Serial String    ${key_str}                            ${t_key}

*** Test Cases ***
# ══════════════════════════════════════════════════════════════════
#  板级测试（推荐）：指定目标板编译 + 测试
#  用法: -v BOARD:GD32F470Z_EVAL -v SERIAL_PORT:COM9 --include board_test
# ══════════════════════════════════════════════════════════════════

Board Build And Test
    [Documentation]
    ...    对 -v BOARD 指定的目标板执行全部 IDE × 优化等级的编译 + 烧录 + 串口验证。
    ...    一次只连接一块板时使用此用例。
    ...    示例: -v BOARD:GD32F470Z_EVAL -v BUILD_IDE:keil
    [Tags]    board_test
    ${ide}=    Set Variable If    '${BUILD_IDE}' != '${EMPTY}'    ${BUILD_IDE}    ${EMPTY}
    Run Build And Test Combinations    ${EMPTY}    ${ide}    ${BOARD}    ${OPT_LEVEL}

# ══════════════════════════════════════════════════════════════════
#  批量测试（CI 用）：遍历全部已发现的板
# ══════════════════════════════════════════════════════════════════

All Boards Build And Test
    [Documentation]
    ...    编译测试全部已发现的板（批量 CI 用）。
    ...    -v BUILD_IDE:keil 可限定 IDE。
    [Tags]    all    build_test    all_build_test
    ${ide}=    Set Variable If    '${BUILD_IDE}' != '${EMPTY}'    ${BUILD_IDE}    ${EMPTY}
    Run Build And Test Combinations    ${EMPTY}    ${ide}    ${EMPTY}    ${OPT_LEVEL}

# ══════════════════════════════════════════════════════════════════
#  仅测试（hex_output 中已存在 hex，跳过编译）
#  Tag: smoke  +  板型 Tag
# ══════════════════════════════════════════════════════════════════

GD32F470Z_EVAL FreeRTOS Test
    [Documentation]    测试 hex_output/GD32F470Z_EVAL/ 下已有的全部 hex 文件。
    [Tags]    GD32F470Z_EVAL    smoke
    Run Board Tests    GD32F470Z_EVAL

GD32F503V_EVAL FreeRTOS Test
    [Documentation]    测试 hex_output/GD32F503V_EVAL/ 下已有的全部 hex 文件。
    [Tags]    GD32F503V_EVAL    smoke
    Run Board Tests    GD32F503V_EVAL

GD32M531R_EVAL FreeRTOS Test
    [Documentation]    测试 hex_output/GD32M531R_EVAL/ 下已有的全部 hex 文件。
    [Tags]    GD32M531R_EVAL    smoke
    Run Board Tests    GD32M531R_EVAL

GD32F5HCR_EVAL FreeRTOS Test
    [Documentation]    测试 hex_output/GD32F5HCR_EVAL/ 下已有的全部 hex 文件。
    [Tags]    GD32F5HCR_EVAL    smoke
    Run Board Tests    GD32F5HCR_EVAL

GD32H77DI_EVAL FreeRTOS Test
    [Documentation]    测试 hex_output/GD32H77DI_EVAL/ 下已有的全部 hex 文件。
    [Tags]    GD32H77DI_EVAL    smoke
    Run Board Tests    GD32H77DI_EVAL

All Boards FreeRTOS Test
    [Documentation]    测试 hex_output/ 下全部已有 hex 文件。
    [Tags]    all    smoke
    Run Board Tests    ${EMPTY}
