# agy-computeruse MCP

极简轻量化的 Windows 桌面操控与远程完全访问 MCP（**纯 Python 单进程、零安装程序、免开常驻 GUI**）。

相比原版 `Gemini-computeruse`（核心 4 个源码目录共 93 文件 / 40,076 行，其中 Python 服务端 67 文件 / 30,265 行），本模块在保持完整桌面操控能力的基础上大幅瘦身，同时内置非侵入式视觉反馈与防误触保护，支持两种运行模式：

1. **Antigravity 本地 `stdio` 模式（16 个桌面工具）**：直接由 Antigravity 按需拉起 `server.py`，零端口监听，退出即回收。
2. **Gemini App 远程 HTTPS 完全访问模式（单端点 `/mcp`，26 个工具）**：通过 `remote_https.py` 统一暴露 `https://<YOUR_GATEWAY_ORIGIN>/mcp`（直出 JSON 免 SSE 帧开销），支持标准 OAuth 2.1 + 30 天 Refresh Token 持久化、自备公网隧道（内置压缩 SSH 反向隧道 + Win32 Job Object 防孤儿，或 `--no-tunnel` 对接自有反代/隧道）与 Windows 登录静默自启（`pythonw.exe`，无黑框）。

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
| 后台 UIA 操控 | `observe_window`, `uia_action` | 紧凑 DSL 控件树（`e1..eN`）+ 增量 Diff（膨胀自动回退）；后台免抢焦点调用 `invoke` / `set_value` / `toggle` / `expand` / `collapse` / `scroll` / `focus`（自动拒绝密码框），`uia_action` 支持 `after='observe' \| 'screenshot'` 同轮返回操作后状态 |
| 截屏与 WinRT OCR | `screenshot`, `read_ocr`, `click_text`, `wait_text` | 支持 `PrintWindow` 后台窗口截图（纯内存 WebP `BILINEAR+method=0` 不落盘）与区域截取 `region`、系统原生 WinRT OCR、按文字点击（支持 `after='observe' \| 'screenshot'` 一步闭环）与轮询等待 |
| 键鼠与批量动作 | `mouse_action`, `keyboard_action`, `batch_actions` | 后台窗口消息键鼠（默认不抢物理光标，支持 `coord_space='screen' \| 'screenshot' \| 'relative'`）、Unicode 中英文输入、组合快捷键、输入静默避让 `wait_idle_ms`、`batch_actions` 支持 `click_text` / 按标题或进程 `focus` 以及 `after='observe' \| 'screenshot'` 一步闭环 |
| 系统辅助 | `clipboard`, `launch_app` | 剪贴板读写（密码管理器前台保护）、启动软件/文件/URL |

### 2. 远程 HTTPS 完全访问扩展工具（+10 个，仅在 `remote_https.py` 注册，总计 26 工具）

| 分类 | 工具 | 说明 |
| --- | --- | --- |
| 文件检索与批量切片 | `search_files`, `read_files_batch` | 递归按文件名/关键词/正则检索（自动跳过 `.git`/`.venv`/`node_modules`），一次批量读取多文件或 `path:start-end` 行切片，大幅减少往返轮次与 Token |
| 文件读写与浏览 | `read_file`, `write_file`, `edit_file`, `list_directory` | UTF-8 读写（支持行范围/追加）、自动保留 CRLF 精确替换、目录列举 |
| 文件目录管理 | `mkdir`, `move_path`, `delete_path` | 递归建目录、移动/重命名、`confirm=True` 强制确认删除（拒绝盘符根与 Windows 系统目录） |
| 受控终端执行 | `shell_run` | 支持 `powershell` / `cmd`、UTF-8 防中文乱码、超时强杀进程树、128 KB 截断、高危命令拦截 |

---

## 三、视觉反馈与运行优化

- **非侵入式覆盖层（`overlay.py`）**：操作期间显示屏幕/窗口级呼吸边缘流光与顶部状态胶囊（`WS_EX_TRANSPARENT | WS_EX_NOACTIVATE` 点击穿透、不抢焦点），操作结束自动隐藏，按 `Esc` 或调用 `emergency_stop` 立即消失。
- **Win11 防截屏入镜**：遵循 Win11 约束在设置 `WS_EX_LAYERED` 之前先行调用 `SetWindowDisplayAffinity(..., WDA_EXCLUDEFROMCAPTURE)`，确保 `screenshot` 与 WinRT OCR 不会拍到状态胶囊或流光。
- **原生指针与 PIL 自动降级**：如本机存在可选的 `dsh-cua-animator.exe`（亦可通过环境变量 `DESKTOP_LITE_NATIVE_ANIMATOR` 指定路径或设为 `0` 关闭），优先使用原生硬件指针动画；不可用时自动无缝降级为内置 PIL 分层虚拟光标。全屏 `screenshot` / `read_ocr` / `click_text` / `wait_text` 采图前自动清理原生指针，避免残留入镜。
- **静态 Schema 瘦身与描述精简**：`server.py` 通过 `_slim_tools_middleware` 剔除 `outputSchema`、`title` 与 `default: null` 并折叠可空 `anyOf`，26 工具 `tools/list` 压至 **8,888 字符**（较瘦身前降低约 46%）。
- **低延迟与稳定性优化**：启动后台异步预热 `warmup_engines()`（提前初始化 UIA COM / WinRT OCR / WebP 编码器）；WebP 截屏改用 `BILINEAR + method=0`（编码提速 ~48%–53%，纯内存 `BytesIO` 不落盘）；远程模式默认 `DESKTOP_LITE_INPUT_GAP_MS=120`（20ms 轮询）、`set_window_state` 条件轮询；Streamable HTTP 开启 `json_response=True` 直出 JSON；SSH 反向隧道启用 `Compression=yes` 并绑定 Win32 `KILL_ON_JOB_CLOSE` Job Object，父进程退出时自动清理 `ssh.exe`（零孤儿）。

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

## 五、远程 HTTPS 完全访问模式（单端点 `/mcp`，26 工具）

本仓库**不包含任何作者本人的公网域名、服务器 IP、SSH 密钥或 OAuth 凭证**（真实配置与状态目录均已列入 `.gitignore`）。部署时请使用你自己的公网 HTTPS 入口，支持下面两种方式任选其一：

### 方案 A：使用内置 SSH 反向隧道（自备一台公网 VPS / 中转机）

适合有一台带公网 HTTPS（Nginx / Caddy / Tailscale Funnel 等）的 Linux 中转机，由本机 `remote_https.py` 自动维护到中转机的压缩反向 SSH 隧道。

#### 1. 在中转机准备反向代理与隧道账号

1. 在中转机创建一个仅用于端口转发的低权限 SSH 用户（例如 `<YOUR_TUNNEL_USER>`），把本机生成的公钥 `id_ed25519.pub` 写入该用户的 `~/.ssh/authorized_keys`（建议加 `restrict,port-forwarding,permitopen="127.0.0.1:18001"` 限制）。
2. 在中转机配置 HTTPS 反向代理，将 `https://<YOUR_GATEWAY_ORIGIN>` 转发到中转机本地的 `http://127.0.0.1:18001`（以下三选一）：
   - **Caddy 示例**：
     ```caddyfile
     <YOUR_GATEWAY_ORIGIN> {
         reverse_proxy 127.0.0.1:18001
     }
     ```
   - **Nginx 示例**：`proxy_pass http://127.0.0.1:18001;` 并透传 `Host` / `X-Forwarded-Proto`。
   - **Tailscale Funnel 示例**：在中转机执行 `tailscale funnel --bg http://127.0.0.1:18001`，即可获得 `https://<your-node>.<your-tailnet>.ts.net`。

#### 2. 在本机准备网关目录（如 `agy-computeruse/.state/ssh-v2/`）

该目录已在 `.gitignore` 中被忽略，存放以下 3 个文件：

```powershell
mkdir agy-computeruse\.state\ssh-v2 -Force
# 1) 生成专用 Ed25519 密钥对（无口令，仅用于隧道）
ssh-keygen -t ed25519 -N "" -f agy-computeruse\.state\ssh-v2\id_ed25519
# 2) 固定中转机主机指纹，避免 MITM
ssh-keyscan -t ed25519 -p 22 <YOUR_VPS_HOST_OR_IP> > agy-computeruse\.state\ssh-v2\known_hosts
```

再在同一目录新建 `gateway.json`（使用你自己的服务器信息）：

```json
{
  "host": "<YOUR_VPS_HOST_OR_IP>",
  "port": 22,
  "account": "<YOUR_TUNNEL_USER>",
  "origin": "https://<YOUR_GATEWAY_ORIGIN>"
}
```

#### 3. 创建本地配置 `remote_config.json`

将模板 [remote_config.example.json](./remote_config.example.json) 复制为同目录 `remote_config.json`（已加入 `.gitignore`，切勿提交真实配置）：

```json
{
  "gateway_dir": "<repo>/agy-computeruse/.state/ssh-v2",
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
- `origin`：你的公网 HTTPS 域名（`https://<YOUR_GATEWAY_ORIGIN>`）；留空或保持占位符时自动读取 `gateway.json`。
- `port` / `remote_port`：本机监听端口（默认 `8001`）与中转机转发端口（默认 `18001`）。
- `data_roots`：允许文件工具与 `shell_run` 工作目录访问的绝对路径白名单；空列表 `[]` 表示不限制。
- `shell_default_timeout_s` / `shell_max_timeout_s`：命令默认超时（30s）与最大超时上限（180s）。
- `log_max_bytes`：轮转日志 `agy-computeruse/remote.log` 单文件上限（默认 2 MB，保留 2 份历史）。

### 方案 B：使用外部隧道（Cloudflare Tunnel / Tailscale Funnel / ngrok / frp）

如果你不想配置 SSH 反向隧道，可以直接关闭内置隧道并把你自己的 HTTPS 隧道指向本机 `http://127.0.0.1:8001`：

```powershell
.\agy-computeruse\.venv\Scripts\python.exe .\agy-computeruse\remote_https.py `
  --no-tunnel --origin https://<YOUR_PUBLIC_DOMAIN> --port 8001
```

随后用你自己的隧道工具将 `https://<YOUR_PUBLIC_DOMAIN>` 转发至 `http://127.0.0.1:8001` 即可（支持 Cloudflare `cloudflared tunnel`、本机 `tailscale funnel 8001`、自建 frp 等任意标准 HTTPS 反代）。

### 首次前台配对、接入 Gemini 与工具权限建议

1. 在终端运行一次 `remote_https.py`（或 `start_gemini_remote.cmd`），查看本机生成的 6 位配对 PIN（`<6_DIGIT_PIN>`），并用 `curl https://<YOUR_GATEWAY_ORIGIN>/health` 确认返回 `{"ok":true,...}`。
2. 在 Gemini App / 网页版进入 **更多 → 自定义 → 关联应用 → + 自定义**，填入 MCP 入口 `https://<YOUR_GATEWAY_ORIGIN>/mcp`，按提示输入 6 位 PIN 完成 OAuth 2.1 授权（Refresh Token 持久化在本地 `.remote_oauth.json`，有效期 30 天，重启后免重新配对）。
3. **工具确认权限**：在 **关联应用 → 你的 MCP** 详情页可为 26 个工具设置「允许」或「始终询问」——推荐常规读写/桌面工具设为「允许」，将高风险的 **`delete_path`** 与 **`shell_run`** 保留为「始终询问」以防误删。

### 一键注册与卸载 Windows 登录静默自启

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
- **单实例互斥、零落盘截屏与脱敏日志**：通过 Windows Named Mutex（`Local\AgyComputerUseRemoteMCP`）避免重复启动撞端口；所有 `screenshot` 图像均在内存 `BytesIO` 中编码发送，本机硬盘不保留截图文件；`remote.log` 自动轮转并脱敏，记录精确到工具名的毫秒级打点（`rpc=tools/call:<tool> dur=..ms bytes=..`），严禁记录 `<6_DIGIT_PIN>`、Bearer Token、Refresh Token、`client_secret` 或 SSH 私钥。
- **文件系统防护**：所有 9 个文件工具均校验 `data_roots` 白名单与 `Path.resolve()` 防路径穿越；`delete_path` 强制要求 `confirm=True`，非空目录需 `recursive=True`，且硬编码禁止删除盘符根目录及 `Windows`、`Program Files`、`Program Files (x86)`、`ProgramData`、`System32`、`Users` 等系统目录。
- **受控终端防护**：`shell_run` 拦截 `format`、`diskpart`、`clear-disk`、`initialize-disk`、`set-disk`、`shutdown`、`stop-computer`、`restart-computer`、`runas` 等高危命令；超时限幅 `[1, 180]` 秒并强杀整棵子进程树；输出总量上限 128 KB 超长截断。

---

## 七、本地端到端验证

```powershell
# 本地 stdio 16 工具桌面操控 + overlay + 坐标映射 + 急停验证（15 项检查）
& '.\agy-computeruse\.venv\Scripts\python.exe' '.\agy-computeruse\test_desktop_lite.py'

# 远程 HTTPS 26 工具 + OAuth 2.1 + 一步闭环 + 重启持久化验证（11 项检查）
& '.\agy-computeruse\.venv\Scripts\python.exe' '.\agy-computeruse\test_remote_https.py'
```
