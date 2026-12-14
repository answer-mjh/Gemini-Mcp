# `agy-computeruse` 轻量化改造过程与测试对比

> **模块目录**：`<repo>/agy-computeruse`
> **对照基线**：原版 `Gemini-computeruse`（`open-computeruse` v3.0.3，可通过环境变量 `ORIG_COMPUTERUSE_ROOT=<path>` 指定用于对比基准）
> **复现命令**（在仓库根目录执行）：
> - 性能与 Token 对比：`& '.\agy-computeruse\.venv\Scripts\python.exe' '.\agy-computeruse\bench_compare.py'`
> - 本地桌面功能端到端测试：`& '.\agy-computeruse\.venv\Scripts\python.exe' '.\agy-computeruse\test_desktop_lite.py'`
> - 远程 24 工具端到端测试：`& '.\agy-computeruse\.venv\Scripts\python.exe' '.\agy-computeruse\test_remote_https.py'`

---

## 一、改造目标与架构演进

### 原版痛点
原版 `Gemini-computeruse`（`open-computeruse` v3.0.3）同时面向“本地 IDE”与“公网远程访问（Web Gemini / Tailscale / SSH / OAuth 2.1）”，存在以下开销：
1. **常驻 GUI 启动成本**：默认依赖 C# WPF `Gemini MCP.exe`（端口 `8001`）+ 本地审批弹窗/授权租约，每次使用前都要先开软件。
2. **代码与依赖体量庞大**：包含 67 个 Python 源文件（30,265 行）、18 个 C#/XAML 文件（9,122 行）、浏览器扩展与 Native Host、Playwright 隔离浏览器、多 Agent Hub、公网隧道和自动更新器。
3. **上下文 Token 开销高**：全量模式注册 67 个工具，仅静态 `tools/list` Schema 就占约 **21,917 tokens**；`lean` 模式虽压缩到 9 个工具（约 5,112 tokens），但调用扩展能力需经 `call_extended_tool` 二次跳转。

### 改造原则
- **零安装程序、免开常驻 GUI**：纯 Python `stdio` 单进程，由 Antigravity / Gemini CLI 按需拉起、退出自动回收。
- **核心 Windows 桌面操控能力不缩水**：完整保留后台 UIA 控件树操控、后台 `PrintWindow` 截图、原生 WinRT OCR、Unicode 键鼠输入、批量动作、剪贴板保护与全局 `Esc` 急停。
- **本地与远程清晰分层**：本地 `stdio` 保持纯净 16 个桌面工具；远程 HTTPS 模式融合本地文件与受控终端工具为 24 工具统一入口。

---

## 二、分阶段演进记录

### 第 1 阶段：核心轻量化架构与裁剪边界

按“本地操控桌面”最小闭环重新划分模块：

| 模块 | 改造决策 | 原因 |
| --- | --- | --- |
| Win32 窗口/截屏/键鼠/剪贴板/急停 | **重写精简保留** → `win_api.py` | 桌面操控核心底座，纯 `ctypes` + `Pillow` 零新增依赖 |
| COM UIAutomation 后台操控 + WinRT OCR | **重写精简保留** → `uia_ocr.py` | 不抢焦点操作窗口、免下载大模型的系统原生中文 OCR |
| MCP Server 协议层与 16 个工具 | **重写精简保留** → `server.py` | 合并同类工具减少静态 Schema 体积，直连 `stdio` |
| C# WPF 桌面端 (`desktop/`) | **移除** | 本地可信宿主直连 `stdio`，无需常驻 GUI 和 HTTP 8001 |
| OAuth 2.1 / 公网隧道 | **按需拆分** → `remote_https.py` | 仅在远程模式下启用，不影响本地 `stdio` 冷启动 |
| 隔离浏览器 / 浏览器扩展 / Native Host | **移除** | Antigravity 已内置浏览器子代理与网页操控能力 |
| 本地文件管理 / PowerShell 工具 | **精简按需注入** → `fs_tools.py` + `shell_tools.py` | 本地 `stdio` 保持纯净 16 工具；远程模式融合为 24 工具统一入口 |

首版核心三文件（`win_api.py` 599 行 + `uia_ocr.py` 433 行 + `server.py` 422 行，共 **1,454 行**）完成了 DPI Awareness V2、全局 `Esc` 急停、UIA 紧凑 DSL 与增量 Diff、默认 WebP 截图编码、紧凑 WinRT OCR 行输出及隔离桌面自举 E2E 测试。

### 第 2 阶段：远程完全访问融合与 Windows 登录静默自启

在不污染本地 `stdio` 16 工具的前提下，融合远程完全访问能力与无感开机自启，通过单一入口 `https://<YOUR_GATEWAY_ORIGIN>/mcp` 服务 Windows 版 Gemini App：

1. **受控终端执行（`shell_tools.py`）**：
   - 注册 `shell_run(engine, command, cwd=None, timeout_s=30)`，仅由 `remote_https.py` 注入。
   - 前置校验 `stop_guard.is_stopped`；正则拦截 `format`、`diskpart`、`clear-disk`、`initialize-disk`、`set-disk`、`shutdown`、`stop-computer`、`restart-computer`、`runas` 等高危命令。
   - `timeout_s` 限幅 `[1, 180]`，超时通过 `taskkill /PID <pid> /T /F` 强杀整棵子进程树；PowerShell 自动注入 UTF-8 前置防中文乱码；stdout+stderr 上限 128 KB 超长截断。
2. **完整文件管理（`fs_tools.py`）**：
   - 提供 `read_file`、`write_file`、`edit_file`、`list_directory`、`mkdir`、`move_path`、`delete_path` 共 7 个工具。
   - 统一校验 `allowed_roots` 白名单与 `Path.resolve()` 防路径穿越；`delete_path` 强制要求 `confirm=True`，非空目录需 `recursive=True`，硬编码禁止删除盘符根与系统关键目录；写/改/删/移同步联动全局 `Esc` 急停。
3. **无感后台运行与配置化（`remote_https.py` + `remote_config.example.json`）**：
   - 读取 `remote_config.json`（缺失回退默认值，CLI 参数优先级最高），统一注册 **24 个工具**。
   - Windows Named Mutex（`Local\AgyComputerUseRemoteMCP`）防多开撞端口；`RotatingFileHandler` 轮转日志写入 `remote.log`（<= 2 MB，保留 2 份）并内置脱敏过滤器（严禁写入 PIN、Bearer/Refresh Token、`client_secret`、SSH 私钥）。
   - 兼容 `pythonw.exe` 无控制台运行，支持 OAuth 2.1（PKCE S256 + RFC 7591 DCR + CIMD + 30 天 Refresh Token 持久化）。
4. **一键登录静默自启（`install_autostart.ps1` / `uninstall_autostart.ps1`）**：
   - 注册/注销计划任务 `AgyComputerUse-GeminiRemote`：触发器 `AtLogOn`（延迟 `PT5S`）、`Interactive` + `Limited`（不占用 Session 0）、电池模式允许运行、失败自动重启。

### 第 3 阶段：视觉反馈、坐标精准化与防入镜加固

在稳定运行基础上，针对实际操控体验与视觉提示进一步增强：

1. **非侵入式覆盖层与虚拟指针（`overlay.py`）**：
   - Win32 分层窗口（`UpdateLayeredWindow`）实现四边呼吸流光 + 顶部状态胶囊，支持窗口级跟随、点击穿透（`WS_EX_TRANSPARENT | WS_EX_NOACTIVATE`）、活动结束自动隐藏与急停瞬隐。
   - 接入原生 `dsh-cua-animator.exe` 指针动画（可选，环境变量 `DESKTOP_LITE_NATIVE_ANIMATOR` 可覆盖或关闭），不可用时自动无缝降级为内置 PIL 虚拟光标；后台 `uia_action` 亦同步展示虚拟光标位置而不移动物理鼠标。
2. **Win11 防截屏入镜修复 + 采图前清屏**：
   - 修正 Win11 窗口显示亲和顺序：在附加 `WS_EX_LAYERED` 样式之前先行调用 `SetWindowDisplayAffinity(..., WDA_EXCLUDEFROMCAPTURE)`，防止覆盖层出现在截图或 OCR 结果中。
   - 全屏 `screenshot` / `read_ocr` / `click_text` / `wait_text` 执行前自动调用 `overlay.clear_native_pointer_for_capture()` 清理原生指针。
3. **坐标空间映射、输入避让与 Schema 瘦身（`server.py` / `win_api.py` / `uia_ocr.py`）**：
   - `mouse_action` 与 `batch_actions` 支持 `coord_space='screen' | 'screenshot' | 'relative'`，配合 `server.py` 提示词引导模型优先使用 `click_text` 或直接传截图原始像素坐标，避免手算缩放偏差。
   - 新增 `set_window_state(state='restore_bg')` 后台还原、物理键鼠输入间隔避让（`wait_idle_ms` / 人工活跃检测）、UIA Delta 膨胀自动回退、双共享低级钩子 `Esc` 急停，以及 `tools/list` JSON Schema 自动瘦身中间件。

---

## 三、远程模式 24 工具对照表

| 模块来源 | 工具数 | 工具名称 | 本地 `stdio` | 远程 `/mcp` | 安全机制 |
| --- | ---: | --- | --- | --- | --- |
| 桌面操控 (`server.py`) | 16 | `get_status`, `emergency_stop`, `resume_control`, `list_windows`, `set_window_state`, `observe_window`, `screenshot`, `uia_action`, `read_ocr`, `click_text`, `wait_text`, `mouse_action`, `keyboard_action`, `batch_actions`, `clipboard`, `launch_app` | 是 | 是 | 全局 `Esc` 急停、输入间隔避让、密码框拒绝、密码管理器剪贴板保护 |
| 本地文件 (`fs_tools.py`) | 7 | `read_file`, `write_file`, `edit_file`, `list_directory`, `mkdir`, `move_path`, `delete_path` | 否 | 是 | `allowed_roots` 白名单、`Path.resolve()` 防穿越、`confirm=True`、系统目录/盘符根防护、急停联动 |
| 受控终端 (`shell_tools.py`) | 1 | `shell_run` | 否 | 是 | 高危命令正则拦截、`[1,180]` 超时杀进程树、128 KB 截断、UTF-8 前置、急停联动 |
| **合计** | **24** | — | **16** | **24** | OAuth 2.1 + PKCE S256 + `<6_DIGIT_PIN>` + 30 天持久化 Refresh Token |

---

## 四、功能对比（原版 vs `agy-computeruse`）

| 维度 | 原版 `Gemini-computeruse` | 新版 `agy-computeruse` |
| --- | --- | --- |
| 启动方式 | 需先运行 `Gemini MCP.exe`（8001 端口）或长命令桥接 | **本地 Antigravity `stdio` 自动启停；远程模式 Windows 登录静默自启（`pythonw.exe` 无黑框）** |
| 桌面窗口与后台 UIA 操控 | 支持（多工具分散） | **完整保留**（`list_windows` / `set_window_state` 含 `restore_bg` / `observe_window` / `uia_action`） |
| 截屏与系统原生 WinRT OCR | 支持（WGC + PrintWindow + OCR） | **PrintWindow/ImageGrab + WinRT OCR**（默认 WebP + 紧凑 OCR + 区域截屏 + 防覆盖层入镜） |
| 键鼠、中英文输入、批量执行 | 支持 | **完整保留**，并增加 `coord_space='screenshot'` 像素直映与 `wait_idle_ms` 人工输入避让 |
| 视觉反馈 | 依赖外部 WPF 窗口 | **纯 Python 分层流光/状态胶囊 + 原生/PIL 虚拟指针**（点击穿透、防截屏入镜、自动隐藏） |
| 本地文件与终端完全访问 | 需开启全量 67 工具 | **远程模式 24 工具统一融合**（7 文件工具 + 1 `shell_run`），本地 `stdio` 保持 16 工具零污染 |
| 急停与安全保护 | 全局热键 + GUI 审批弹窗 + 密码框/密码管理器保护 | **双共享低级钩子全局 `Esc` 急停（覆盖桌面/文件/终端）+ 密码框拒绝 + 密码管理器剪贴板保护 + 危险命令/系统目录拦截** |

---

## 五、实测数据对比

### 1. 代码体量对比

| 项目 / 模块 | 文件数 | 代码行数 | 说明 |
| --- | ---: | ---: | --- |
| 原版 Python 服务端 (`src/gemini_computer_use`) | 67 | 30,265 | 基线（仅 Python） |
| 原版 C# / WPF 桌面端 (`desktop`) | 18 | 9,122 | 已移除 |
| 原版浏览器扩展 (`extension`) | 5 | 483 | 已移除 |
| 原版 Native Host (`native_host`) | 3 | 206 | 已移除 |
| 原版 4 个核心源码目录合计 | **93** | **40,076** | 总基线 |
| 首版核心 3 文件（`win_api.py` + `uia_ocr.py` + `server.py`） | 3 | 1,454 | 较原版 Python 减少 95.2% |
| 当前桌面核心 3 文件（含坐标映射/输入避让/Schema 瘦身/急停增强） | 3 | 2,190 | `win_api.py` 958 + `uia_ocr.py` 641 + `server.py` 591（较原版 Python 减少 92.8%） |
| 当前全量运行时（含视觉反馈 `overlay.py` + 远程 24 工具） | 7 | 6,312 | 较原版 4 目录总计仍减少 **84.3%** |

### 2. 静态工具 Schema 与真实 Stdio 冷启动耗时对比（基线实测）

> 通过真实 `mcp.client.stdio.stdio_client` 实测 `initialize` + `tools/list`，估算 Token 按 `chars / 3.8` 计算。

| 版本 / Profile | 工具数 | Schema 字符数 | 估算静态 Token | 静态 Token 降幅 | `initialize` 耗时 | 总冷启动耗时 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| 原版 `gemini_v1_full` | 67 | 83,286 | ~21,917 | 基准 | 3,143.7 ms | 3,163.0 ms |
| 原版 `gemini_v1_lean` | 9 | 19,427 | ~5,112 | -76.7% vs full | 3,220.5 ms | 3,229.3 ms |
| **`agy-computeruse` (stdio 基线)** | **16** | **11,535** | **~3,036** | **-86.1% vs full / -40.6% vs lean** | **2,457.5 ms** | **2,466.4 ms（快 22.0%～23.6%）** |

> 后续新增的 `_slim_tools_middleware` 会进一步剔除 `inputSchema` 中的冗余 `title` 与可空 `anyOf` 包装。

### 3. 运行时输出 Token 与图片传输体积对比

#### (1) UIA 80 控件窗口观测输出

| 格式 | 字符数 | 估算 Token | 相对标准 JSON 降幅 |
| --- | ---: | ---: | --- |
| 未压缩 JSON (`indent=2`) | 18,158 | ~4,778 | 基准 |
| 原版 `UIADeltaCache` 全量 DSL | 2,861 | ~753 | -84.2% |
| **新版 DSL 全量 (`delta=False`)** | **2,765** | **~728** | **-84.8%**（比原版再省 3.4%） |
| **新版增量 Diff（1 个控件变化）** | **119** | **~31** | **-99.3%** |
| **新版增量 Diff（界面无变化）** | **98** | **~26** | **-99.5%** |

#### (2) 1280×800 桌面 UI 截图编码体积

| 编码格式 | 体积（Bytes） | 体积（KB） | 对比变化 |
| --- | ---: | ---: | --- |
| `JPEG (quality=80)` | 112,595 | 110.0 KB | 基准 |
| `PNG (optimize=True)` | 40,613 | 39.7 KB | -63.9% vs JPEG |
| **`WEBP (quality=75, method=4)`（新版默认）** | **21,034** | **20.5 KB** | **-81.3% vs JPEG / -48.2% vs PNG** |

#### (3) WinRT OCR 识别输出（13 行界面文字）

| 格式 | 字符数 | 估算 Token | 降幅 |
| --- | ---: | ---: | --- |
| 完整 JSON (`indent=2`) | 9,965 | ~2,622 | 基准 |
| **新版紧凑行格式 (`text\|x1,y1,x2,y2`)** | **386** | **~102** | **-96.1%** |

### 4. 功能端到端自动化验证结果

| 测试套件 | 测试项 | 结果 | 实测摘要 |
| --- | --- | --- | --- |
| `agy-computeruse/test_desktop_lite.py` | 13 项桌面操控 E2E | **13/13 PASS** | 校验 `list_tools`(16)、`get_status`、`list_windows`、`observe_window`（DSL+WebP+delta）、后台 `uia_action`（不移动物理鼠标）、WebP `screenshot`+区域截取+`read_ocr`、`emergency_stop`/`resume_control`、`clipboard`、overlay 自动隐藏与原生/PIL 虚拟指针降级、`coord_space` 坐标映射与边界校验、输入间隔避让、UIA delta 膨胀回退与 `restore_bg`、`uia_action` 中心坐标与双共享低级钩子 `Esc` 急停 |
| `agy-computeruse/test_remote_https.py` | 10 项远程完全访问 E2E | **10/10 PASS** | 校验 401/WWW-Authenticate 发现、RFC 9728/8414 元数据、RFC 7591 DCR、PIN+PKCE `/authorize`、`/token` 与 refresh 轮换、24 工具清单、`fs_tools` 增删移与安全防护、`shell_run` 正常/截断/超时/高危拦截/急停联动、远程 `get_status`、跨重启 Refresh Token 持久化 |
| 根目录 `npm test` (`local-fs` MCP) | 2 套件 5 项文件读写 E2E | **5/5 PASS** | 校验读写/行范围/追加、编辑保留 CRLF、目录列表排序与隐藏文件过滤、`allowedRoots` 沙箱边界、stdio 全链路 |

---

## 六、目录结构一览

```text
<repo>/
├── src/ & test/                        # 本地文件读写 MCP (local-fs，5/5 测试通过)
└── agy-computeruse/                    # 轻量化桌面操控与远程完全访问 MCP
    ├── server.py                       # MCP stdio 入口、16 个桌面工具注册、overlay/schema 中间件
    ├── win_api.py                      # Win32 窗口/截屏/键鼠/坐标映射/输入间隔/剪贴板/Esc 急停
    ├── uia_ocr.py                      # COM UIAutomation 后台操控 + WinRT OCR + DSL Diff
    ├── overlay.py                      # 防截屏边缘流光/状态胶囊 + 原生/PIL 虚拟指针
    ├── fs_tools.py                     # 7 个本地文件读写与增删移管理工具（白名单/系统目录/急停防护）
    ├── shell_tools.py                  # 受控 shell_run 工具（PowerShell/CMD、高危拦截、超时杀树、128KB 截断）
    ├── remote_https.py                 # 24 工具 Streamable HTTP /mcp + OAuth 2.1 + Mutex + 脱敏轮转日志 + SSH 隧道
    ├── remote_config.example.json      # 远程配置脱敏模板
    ├── install_autostart.ps1           # Windows 登录静默计划任务一键注册脚本
    ├── uninstall_autostart.ps1         # Windows 登录静默计划任务一键卸载脚本
    ├── start_gemini_remote.cmd         # 前台手动启动脚本（用于首次配对查看 PIN）
    ├── requirements.txt                # Python 依赖锁版本清单
    ├── test_desktop_lite.py            # 13 项本地桌面端到端自动化测试
    ├── test_remote_https.py            # 10 项远程 24 工具 + OAuth 跨重启持久化端到端测试
    ├── bench_compare.py                # 与原版体积/耗时/Token 可复现对比脚本
    ├── README.md                       # 快速接入与远程自启说明
    └── MODIFICATION_AND_BENCHMARK.md   # 本修改过程与测试对比报告
```
