# agy-computeruse MCP

极简轻量化的 Windows 桌面操控与远程完全访问 MCP（**纯 Python 单进程、零安装程序、免开常驻 GUI**）。

相比原版 `Gemini-computeruse`（核心 4 个源码目录共 93 文件 / 40,076 行，其中 Python 服务端 67 文件 / 30,265 行），本模块在保持完整桌面操控能力的基础上大幅瘦身，同时内置非侵入式视觉反馈与防误触保护，支持两种运行模式：

1. **Antigravity 本地 `stdio` 模式（16 个桌面工具）**：直接由 Antigravity 按需拉起 `server.py`，零端口监听，退出即回收。
2. **Gemini App 远程 HTTPS 完全访问模式（24 个工具）**：通过 `remote_https.py` 统一暴露 `https://<YOUR_GATEWAY_ORIGIN>/mcp`，支持标准 OAuth 2.1 + 30 天 Refresh Token 持久化与 Windows 登录静默自启（`pythonw.exe`，无黑框）。

详细改造记录与实测数据对比见 [MODIFICATION_AND_BENCHMARK.md](./MODIFICATION_AND_BENCHMARK.md)。

---

## 一、环境准备

在 `agy-computeruse/` 目录创建虚拟环境并安装依赖（Windows 10/11，Python 3.12+）：

```powershell
cd agy-computeruse
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

---

## 二、工具清单

### 1. 本地 `stdio` 核心桌面工具（16 个，供 Antigravity 与远程模式共用）

| 分类 | 工具 | 说明 |
| --- | --- | --- |
| 状态与急停 | `get_status`, `emergency_stop`, `resume_control` | 屏幕/OCR/急停状态；支持全局 **`Esc`**（双共享低级钩子）一键急停 |
| 窗口管理 | `list_windows`, `set_window_state` | 列可见窗口；支持 `focus` / `minimize` / `maximize` / `restore` / `restore_bg`（后台无抢焦点还原）/ `close` |
| 后台 UIA 操控 | `observe_window`, `uia_action` | 紧凑 DSL 控件树（`e1..eN`）+ 增量 Diff（膨胀自动回退）；后台免抢焦点调用 `invoke` / `set_value` / `toggle` / `expand` / `collapse` / `scroll` / `focus`（自动拒绝密码框） |
| 截屏与 WinRT OCR | `screenshot`, `read_ocr`, `click_text`, `wait_text` | 支持 `PrintWindow` 后台窗口截图（默认 WebP）与区域截取 `region`、系统原生 WinRT OCR（免下载大模型）、按文字点击（推荐优先于手算坐标）与轮询等待 |
| 键鼠与批量动作 | `mouse_action`, `keyboard_action`, `batch_actions` | 点击/双击/右键/拖拽/滚轮（支持 `coord_space='screen' \| 'screenshot' \| 'relative'`，截图点击直接传原始像素坐标）、Unicode 中英文输入、组合快捷键、输入静默等待 `wait_idle_ms`、单次多步批量执行 |
| 系统辅助 | `clipboard`, `launch_app` | 剪贴板读写（密码管理器前台保护）、启动软件/文件/URL |

### 2. 远程 HTTPS 完全访问扩展工具（+8 个，仅在 `remote_https.py` 注册，总计 24 工具）

| 分类 | 工具 | 说明 |
| --- | --- | --- |
| 文件读写与浏览 | `read_file`, `write_file`, `edit_file`, `list_directory` | UTF-8 读写（支持行范围/追加）、自动保留 CRLF 精确替换、目录列举 |
| 文件目录管理 | `mkdir`, `move_path`, `delete_path` | 递归建目录、移动/重命名、`confirm=True` 强制确认删除（拒绝盘符根与 Windows 系统目录） |
| 受控终端执行 | `shell_run` | 支持 `powershell` / `cmd`、UTF-8 防中文乱码、超时强杀进程树、128 KB 截断、高危命令拦截 |

---

## 三、视觉反馈与运行优化

- **非侵入式覆盖层（`overlay.py`）**：操作期间显示屏幕/窗口级呼吸边缘流光与顶部状态胶囊（`WS_EX_TRANSPARENT | WS_EX_NOACTIVATE` 点击穿透、不抢焦点），操作结束自动隐藏，按 `Esc` 或调用 `emergency_stop` 立即消失。
- **Win11 防截屏入镜**：遵循 Win11 约束在设置 `WS_EX_LAYERED` 之前先行调用 `SetWindowDisplayAffinity(..., WDA_EXCLUDEFROMCAPTURE)`，确保 `screenshot` 与 WinRT OCR 不会拍到状态胶囊或流光。
- **原生指针与 PIL 自动降级**：如本机存在可选的 `dsh-cua-animator.exe`（亦可通过环境变量 `DESKTOP_LITE_NATIVE_ANIMATOR` 指定路径或设为 `0` 关闭），优先使用原生硬件指针动画；不可用时自动无缝降级为内置 PIL 分层虚拟光标。全屏 `screenshot` / `read_ocr` / `click_text` / `wait_text` 采图前自动清理原生指针，避免残留入镜。
- **静态 Schema 瘦身中间件**：`server.py` 通过 `_slim_tools_middleware` 剔除冗余 JSON Schema `title` 并折叠可空 `anyOf`，在不改变工具行为的前提下压缩 `tools/list` 上下文占用。

---

## 四、接入 Antigravity（本地 `stdio` 模式）

在 Antigravity 的 MCP 配置文件（`mcpServers`）中添加：

```json
{
  "mcpServers": {
    "agy-computeruse": {
      "command": "<repo>/agy-computeruse/.venv/Scripts/python.exe",
      "args": [
        "<repo>/agy-computeruse/server.py"
      ]
    }
  }
}
```

> - 无需启动常驻桌面 GUI，无需监听 8001 端口，无需安装程序。
> - `server.py` 始终只暴露 16 个桌面工具，不注入 `shell_run` 或文件工具。

---

## 五、远程 HTTPS 完全访问模式（24 工具）

### 1. 创建本地配置 `remote_config.json`

将模板 [remote_config.example.json](./remote_config.example.json) 复制为同目录 `remote_config.json`（已加入 `.gitignore`，切勿提交真实配置）：

```json
{
  "gateway_dir": "<YOUR_SSH_GATEWAY_DIR>",
  "origin": "https://<YOUR_GATEWAY_ORIGIN>",
  "port": 8001,
  "remote_port": 18001,
  "data_roots": [],
  "shell_default_timeout_s": 30,
  "shell_max_timeout_s": 180,
  "log_max_bytes": 2097152
}
```

字段说明：
- `gateway_dir`：SSH 反向隧道网关目录（包含 `gateway.json`、`id_ed25519`、`known_hosts`）。
- `origin`：可选覆盖公网 `https://<YOUR_GATEWAY_ORIGIN>` 域名；留空或保持占位符时自动读取 `gateway.json`。
- `port` / `remote_port`：本地监听端口（默认 `8001`）与远程转发端口（默认 `18001`）。
- `data_roots`：允许文件工具与 `shell_run` 工作目录访问的绝对路径白名单；空列表 `[]` 表示不限制。
- `shell_default_timeout_s` / `shell_max_timeout_s`：命令默认超时（30s）与最大超时上限（180s）。
- `log_max_bytes`：轮转日志 `agy-computeruse/remote.log` 单文件上限（默认 2 MB，保留 2 份历史）。

### 2. 首次前台配对与授权

在终端执行一次 `remote_https.py`（或运行 `start_gemini_remote.cmd`）查看本机生成的 6 位配对 PIN（`<6_DIGIT_PIN>`），在 Gemini App 中添加 MCP 入口 `https://<YOUR_GATEWAY_ORIGIN>/mcp` 并完成 OAuth 2.1 授权即可。Refresh Token 持久化保存在本地 `.remote_oauth.json`（有效期 30 天），重启电脑后无需重复授权。

### 3. 一键注册与卸载 Windows 登录静默自启

通过 Windows 计划任务 `AgyComputerUse-GeminiRemote` 在当前用户登录 5 秒后以交互式非提权会话（`Interactive` + `Limited`）调用 `pythonw.exe` 静默启动，无黑框且不占用 Session 0：

```powershell
# 注册开机登录静默自启（可加 -StartNow 立即拉起）
powershell -ExecutionPolicy Bypass -File .\agy-computeruse\install_autostart.ps1 -StartNow

# 如需显式指定虚拟环境中的 pythonw.exe
powershell -ExecutionPolicy Bypass -File .\agy-computeruse\install_autostart.ps1 `
  -PythonwPath ".\agy-computeruse\.venv\Scripts\pythonw.exe" -StartNow

# 一键停止并卸载开机自启
powershell -ExecutionPolicy Bypass -File .\agy-computeruse\uninstall_autostart.ps1
```

---

## 六、安全边界说明

- **全局 `Esc` 急停**：触发后立即阻断所有桌面操控、文件写/改/删/移与 `shell_run`，并即刻隐藏视觉覆盖层，直至调用 `resume_control`。
- **用户输入避让**：物理键鼠与焦点切换前检测人工输入间隔（`wait_idle_ms`），用户正在操作时自动避让；后台 UIA 操作不移动物理鼠标。
- **单实例互斥与脱敏日志**：通过 Windows Named Mutex（`Local\AgyComputerUseRemoteMCP`）避免重复启动撞端口；`remote.log` 自动轮转并脱敏，严禁记录 `<6_DIGIT_PIN>`、Bearer Token、Refresh Token、`client_secret` 或 SSH 私钥。
- **文件系统防护**：所有 7 个文件工具均校验 `data_roots` 白名单与 `Path.resolve()` 防路径穿越；`delete_path` 强制要求 `confirm=True`，非空目录需 `recursive=True`，且硬编码禁止删除盘符根目录及 `Windows`、`Program Files`、`Program Files (x86)`、`ProgramData`、`System32`、`Users` 等系统目录。
- **受控终端防护**：`shell_run` 拦截 `format`、`diskpart`、`clear-disk`、`initialize-disk`、`set-disk`、`shutdown`、`stop-computer`、`restart-computer`、`runas` 等高危命令；超时限幅 `[1, 180]` 秒并强杀整棵子进程树；输出总量上限 128 KB 超长截断。

---

## 七、本地端到端验证

```powershell
# 本地 stdio 16 工具桌面操控 + overlay + 坐标映射 + 急停验证（13 项检查）
& '.\agy-computeruse\.venv\Scripts\python.exe' '.\agy-computeruse\test_desktop_lite.py'

# 远程 HTTPS 24 工具 + OAuth 2.1 + 重启持久化验证（10 项检查）
& '.\agy-computeruse\.venv\Scripts\python.exe' '.\agy-computeruse\test_remote_https.py'
```
