# Gemini-Mcp

面向 **Gemini CLI / Antigravity / Gemini App** 的轻量化本地与远程 MCP Server 集合，包含两个可独立使用的模块：

1. **[`local-fs`](./src/)**（TypeScript + `stdio`）：4 个本地文件读写/编辑/目录列举工具，支持 `allowedRoots` 沙箱白名单。
2. **[`agy-computeruse`](./agy-computeruse/)**（Python + Windows）：轻量化 Windows 桌面操控与远程 HTTPS 完全访问 MCP，支持本地 `stdio`（16 个桌面工具）与远程 HTTPS 单端点 `/mcp`（26 个工具：16 桌面 + 9 本地文件 + 1 受控终端），内置防截屏视觉反馈、一步闭环动作、Schema 瘦身、后台预热与全局 `Esc` 急停。

---

## 一、`local-fs`（TypeScript 本地文件 MCP）

### 提供的工具

| 工具名 | 作用 | 主要参数 |
| --- | --- | --- |
| `read_file` | 读取 UTF-8 文本文件（支持行范围） | `path`, `startLine?`, `endLine?` |
| `write_file` | 创建/覆盖/追加写入文件（自动建父目录） | `path`, `content`, `append?` |
| `edit_file` | 精确替换文件内容（自动兼容 Windows CRLF；默认要求唯一匹配防误改） | `path`, `oldText`, `newText`, `replaceAll?` |
| `list_directory` | 列出目录内容（目录优先，显示文件大小） | `path?`, `showHidden?` |

### 本地构建与测试

```bash
npm install
npm run build
npm test
```

### 接入配置

#### 1. Gemini CLI (`~/.gemini/settings.json`)

```json
{
  "mcpServers": {
    "local-fs": {
      "command": "node",
      "args": [
        "<repo>/dist/index.js"
      ]
    }
  }
}
```

#### 2. Antigravity (`mcp_config.json`)

在 Antigravity 的 MCP 配置文件中加入同样的 `mcpServers` 项：

```json
{
  "mcpServers": {
    "local-fs": {
      "command": "node",
      "args": [
        "<repo>/dist/index.js"
      ]
    }
  }
}
```

#### 可选：限制允许访问的目录（推荐用于生产/防误改）

默认不传额外参数时，允许读写本地任意路径。如需限制在指定目录内，在 `args` 后追加目录路径（可多个），或设置环境变量 `MCP_ALLOWED_ROOTS`（Windows 用 `;` 分隔，Linux/macOS 用 `:` 分隔）：

```json
{
  "mcpServers": {
    "local-fs": {
      "command": "node",
      "args": [
        "<repo>/dist/index.js",
        "<allowed-dir>"
      ]
    }
  }
}
```

---

## 二、`agy-computeruse`（Windows 桌面操控 & 远程 HTTPS MCP）

- **本地 `stdio` 模式（16 工具）**：纯 Python 单进程，免装常驻 GUI，由 Antigravity 按需拉起；支持后台 UIA 控件操控、`PrintWindow` 后台截屏（默认 WebP `BILINEAR + method=0`）、系统原生 WinRT OCR、`click_text` / `coord_space='screenshot'` 精准点击、`restore_bg` 后台还原、一步闭环 `after='observe'|'screenshot'`、键鼠/批量动作、剪贴板保护、后台异步预热与 `tools/list` Schema 瘦身。
- **远程 HTTPS 模式（单端点 `/mcp`，26 工具）**：在 16 个桌面工具基础上融合 9 个文件管理工具（含 `search_files` 与 `read_files_batch` 切片批量读取）与 1 个受控 `shell_run`，通过 Streamable HTTP `/mcp`（`json_response=True` 直出 JSON）+ OAuth 2.1（PKCE S256 + 30 天 Refresh Token 持久化）+ 自备公网 HTTPS 隧道（内置压缩 SSH 反向隧道与 Win32 Job Object 零孤儿守护，或 `--no-tunnel` 搭配 Cloudflare Tunnel / Tailscale Funnel 等外部隧道）与 Windows 登录静默自启（`pythonw.exe` 无黑框）提供服务。
- **视觉反馈与急停安全**：屏幕边缘流光 + 顶部状态胶囊（Win11 `WDA_EXCLUDEFROMCAPTURE` 防入镜，先设亲和再加 `WS_EX_LAYERED`）+ 原生 `dsh-cua-animator.exe` 指针（自动降级 PIL 虚拟光标，全屏截图/OCR 前自动清屏）+ 全局 `Esc` 急停。

完整安装、配置、自启与实测基准见：
- 使用与接入指南：[agy-computeruse/README.md](./agy-computeruse/README.md)
- 轻量化改造与测试对比：[agy-computeruse/MODIFICATION_AND_BENCHMARK.md](./agy-computeruse/MODIFICATION_AND_BENCHMARK.md)

---

## 目录结构

```text
<repo>/
├── src/                                  # local-fs TypeScript 源码
├── test/                                 # local-fs 单元与 stdio E2E 测试（5/5）
├── agy-computeruse/                      # Windows 桌面操控 & 远程 HTTPS MCP
│   ├── server.py                         # 本地 stdio 16 工具入口 + overlay / schema 瘦身中间件
│   ├── win_api.py                        # Win32 窗口/截屏/键鼠/剪贴板/输入间隔/Esc 急停
│   ├── uia_ocr.py                        # COM UIAutomation 后台操控 + WinRT OCR + DSL Diff
│   ├── overlay.py                        # 防截屏边缘流光/状态胶囊 + 原生/PIL 虚拟指针
│   ├── fs_tools.py                       # 远程模式 9 个文件检索/批量切片/读写与目录管理工具
│   ├── shell_tools.py                    # 远程模式受控 shell_run 工具
│   ├── remote_https.py                   # 远程 26 工具 Streamable HTTP + OAuth 2.1 + 压缩 SSH 隧道
│   ├── remote_config.example.json        # 远程配置脱敏模板
│   ├── install_autostart.ps1             # Windows 登录静默自启注册脚本
│   ├── uninstall_autostart.ps1           # Windows 登录静默自启卸载脚本
│   ├── test_desktop_lite.py              # 本地桌面 15 项 E2E 测试
│   ├── test_remote_https.py              # 远程 HTTPS 11 项 E2E 测试
│   ├── bench_compare.py                  # 与原版体积/耗时/Token 对比脚本
│   ├── README.md                         # agy-computeruse 使用指南
│   └── MODIFICATION_AND_BENCHMARK.md     # 改造过程与实测对比报告
├── package.json
├── tsconfig.json
└── README.md
```
