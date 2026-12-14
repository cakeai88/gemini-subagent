# gemini-subagent

> **将云端高强度深度思考（Web `4 Neon Max` / `Carbon`）与本地零弹窗执行（macOS `Gemini.app` 写盘与单测）融合为一的双通道统一引擎，同时对两大 MIT 上游能力保持 100% 无损继承与兼容。**

[English Documentation](./README.en.md) | [架构与 100x 优化原理](./docs/ARCHITECTURE.md) | [风险提示与安全免责声明](./docs/RISK_AND_SECURITY.md) | [上游合规与第三方声明](./THIRD_PARTY_NOTICES.md) | [Skill v5.0.0 规范](./skills/gemini-subagent/SKILL.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Desktop Channel](https://img.shields.io/badge/Desktop%20Channel-macOS%20Apple%20Silicon-black.svg)](#一键安装与快速开始)
[![Built on agx + geminidock](https://img.shields.io/badge/Built%20on-agx%20%2B%20geminidock-green.svg)](#上游项目致谢与血缘说明)

## 核心价值与双通道定位

`gemini-subagent` 面向 Antigravity、Claude Code、Codex 与 Cursor 等宿主编排器，提供统一的 CLI、MCP Server 与账号级风控护栏（默认单账号安全并发 `Cloud + Desktop <= 3`，双独立账号显式认证后支持最高 `4+4`）：

- **Cloud 通道（Web 深度思考引擎）**：承接纯推理、架构评审、长上下文合规审计与复杂方案推演，直连 Gemini 网页端 `4 Neon Max` / `Carbon` 思考链路，零本地写盘副作用。
- **Desktop 通道（macOS 零弹窗本地执行器）**：承接代码改写、目录重构、文件生成与 Seatbelt 沙箱内单元测试，通过 macOS `Gemini.app` 后台任务模式无焦点落盘执行。
- **双上游 100% 无损兼容**：完整保留 `agx` 的 Cloud 参数语义与 `geminidock` 的 Desktop 任务目录语义，可按通道独立调用，亦可随时单行回退至上游原生工具。

## 架构拓扑与数据流

更深入的协议层与进程模型剖析请参阅 [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md)。

```mermaid
flowchart LR
    subgraph Host["宿主编排层 (Host Orchestrators)"]
        H1["Antigravity / Codex"]
        H2["Claude Code / Cursor"]
    end

    subgraph Subagent["gemini-subagent 统一路由层 (CLI / MCP / Account Guard)"]
        R1["Task Router (Intent & Lease Trie)"]
        R2["AccountConcurrencyGuard (Default <=3 / Dual 4+4)"]
        R3["Telemetry (model_actual & 429 Cooldown)"]
    end

    subgraph Cloud["Cloud 通道 (Web Reasoning Engine)"]
        C1["HTTP/2 Connection Pool"]
        C2["In-Process Async Worker"]
        C3["1061 Ego / Chrome CDP Self-Heal"]
        C4["Gemini Web (4 Neon Max / Carbon)"]
    end

    subgraph Desktop["Desktop 通道 (macOS Zero-Popup Executor)"]
        D1["Swift UDS AX Daemon"]
        D2["kqueue Event Wakeup"]
        D3["Seatbelt .venv Self-Heal"]
        D4["macOS Gemini.app (Disk & Pytest)"]
    end

    H1 --> R1
    H2 --> R1
    R1 --> R2
    R2 -->|"纯思考与架构审计 (单号<=2 / 双号<=4)"| C1
    R2 -->|"写盘修改与本机单测 (单号<=2 / 双号<=4)"| D1

    C1 --> C2 --> C4
    C2 -.->|"1061 会话失效自愈"| C3
    C3 -.-> C1

    D1 --> D2 --> D4
    D4 -.->|"沙箱依赖修复"| D3
    D3 -.-> D4

    C4 -.->|"Cloud 限流或降级回落"| R2
    D4 -.->|"Desktop 沙箱越界回落宿主"| R3
    C4 --> R3
    D4 --> R3
```

## 上游项目致谢与血缘说明

`gemini-subagent` 并非从零重写，而是站在两个优秀 MIT 开源项目的肩膀上完成的双通道融合与底层性能优化。我们向两位上游作者及社区贡献者致以诚挚敬意，并在 [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md) 与 [`LICENSE`](./LICENSE) 中完整保留双份 MIT 版权声明：

| 上游项目 | 许可证 | 上游原生核心贡献（100% 无损继承） | `gemini-subagent` 新增与重构的 100 倍级底层优化 |
| :--- | :--- | :--- | :--- |
| **[`xsser/agx`](https://github.com/xsser/agx)** | MIT | 开创性打通 Gemini 网页版 Agent 协议，提供 CLI、MCP Server、Vertex 兼容网关与交互式 TUI 基础架构。 | 引入持久 HTTP/2 连接池与进程内常驻异步 Worker；重构 `1061` Ego 异常与 Chrome CDP 会话自愈链路；强制解析并透出 `model_actual` 遥测以识别服务端静默降级。 |
| **[`hejingzhouai/geminidock`](https://github.com/hejingzhouai/geminidock)** | MIT | 率先实现 macOS `Gemini.app` 任务模式后台零弹窗调度，打通基于辅助功能（AX）的无焦点 CLI 与 MCP 子代理闭环。 | 将冷启动脚本重构为常驻 Swift Unix Domain Socket（UDS）AX 守护进程与单遍 `batch-status`；以内核级 `kqueue` 事件唤醒替代固定周期忙轮询；补齐任务书首行自动命名（终结无意义“初始化”侧栏名）、全路径 `--model Neon` 强锁、Seatbelt `.venv` 隔离自愈与跨通道单账号并发上限守卫。 |

## 优化对比矩阵（机制原理与可复现基准）

下表严格区分“架构机制优化”与“宿主机实测基准数据”。所有量化性能数据必须通过本仓库基准脚本 `benchmarks/bench_100x.py` 在目标宿主机实跑并回填至下方锚点区域，拒绝编造未经实测的虚假数据。

<!-- BENCHMARK_TABLE_START -->
> **宿主机实测环境指纹**：`Darwin 27.2.0` / `arm64`（Apple Silicon 10 cores）/ Python `3.11.18` / `benchmarks/bench_100x.py` 完整模式（`full`）零网络本地实测，外加实编译 Swift `gemini-ax-helper daemon` 真实 UDS 实测。

| 优化维度 | 上游基线机制（`agx` / `geminidock`） | `gemini-subagent` 底层优化机制 | 宿主机实测对照（Baseline -> Optimized / 加速比） |
| :--- | :--- | :--- | :--- |
| **Cloud 任务派发开销** | 每次任务冷启动独立 Python `_mcp-worker` 子进程。 | 进程内 `CloudWorkerPool` 热派发（保留 `SUBAGENT_CLOUD_ISOLATED_WORKER=1` 兼容回退）。 | `19.569 ms` -> `0.0102 ms`（均值 **`1918.5x`** / P50 **`2930.9x`**） |
| **Cloud 控制面连接复用** | 每次控制面请求冷启动子进程重建短连接。 | `httpx` HTTP/2 Keep-Alive 长连接池（异常零损回落 `curl`）。 | `30.590 ms` -> `0.3199 ms`（均值 **`95.6x`** / P50 **`101.2x`**） |
| **Cloud 8 路并发 1061 防踩踏** | 8 路并发各自独立拉起浏览器刷新 Cookie。 | 跨进程 `fcntl.flock` + `10s` 原子磁盘缓存单飞合并（`8 -> 1` 次刷新）。 | `686.950 ms` -> `80.0000 ms`（总耗时降 **`87.5%`** / **`8.6x`**） |
| **Desktop 状态查询 IPC** | 8 任务各自冷启子进程并重复遍历 AX 侧边栏。 | 常驻 Swift UDS AX Daemon + 单遍 `batch-status` 快照（断线无缝回落 CLI）。 | 基准 IPC：`158.055 ms` -> `0.0298 ms`（**`5303.9x`**）；真实 Swift UDS `ping` **`0.43 ms`**、单遍扫描 `59` 侧边栏会话 `714 ms` |
| **Desktop 完成感知唤醒** | 固定周期 `sleep(1.0s)` 忙轮询检查 `result.md`。 | macOS 内核 `select.kqueue()` (`EVFILT_VNODE`) 文件写入瞬时唤醒。 | `916.905 ms` -> `0.0069 ms`（均值 **`132884.8x`**） |
| **单账号全局并发防风控** | 双上游各自并发，未做跨通道账号级总在途约束。 | 默认 `single_account` Fail-Closed 硬上限（`Cloud + Desktop <= 3`，单通道 `<= 2`，错峰 `1.5s/3.0s`）；命中 `429`/`8`/`1030`/`1037`/`1087` 秒降并发至 `1` 并冷却；仅双账号指纹核验后放开 `4+4`。 | 单测验证 4+4 突发在默认单账号下实测峰值严格 `<= 3`，同号/缺指纹 100% 强制回落 |
| **侧栏任务零抢焦点源头命名** | 预建槽位发送“初始化”提示且派活提示词无主题，导致侧栏全堆满“初始化后台复用会话”。 | 从首条提示词源头根治：派活首行自动注入 `任务主题：<brief.md 首行>`，预建槽位首行注入 `<目录名> 后台任务槽 #N`，由 Gemini 原生自动命名，**彻底禁用自动 GUI `rename-conv`，零弹窗、零抢占鼠标与焦点**。 | 消除“初始化”占位标题且 0 次自动鼠标/焦点抢占，单测物理锁死防回归 |
| **模型保真与 Seatbelt 自愈** | 未强制回读 `model_actual`/`model_tier`；外链 `.venv` 遇 Seatbelt 报 `exit 126`。 | Cloud 强制断言 `model_actual` 防静默降级 `Hydrogen`；Desktop 全路径强锁 `Neon` 并自动自愈 `.venv/_python` 相对软链。 | `tests/` 全套 **`75/75`** 测试用例通过（`0 failed`，含跨平台、多账号槽位隔离、AI 自适应绑定、原子 `0600` 与 MCP 防污染验证） |
<!-- BENCHMARK_TABLE_END -->

在任意开发机零外网复现基准测试的标准命令：

```bash
PYTHONPATH=src python3 benchmarks/bench_100x.py --json-out benchmarks/results.json --markdown benchmarks/results.md
```

## 平台支持与浏览器兼容矩阵

| 操作系统 | 支持通道 | 一键安装脚本 | 默认浏览器登录方式 |
| :--- | :--- | :--- | :--- |
| **macOS（首选完整版）** | **Cloud + Desktop 双通道**（完整支持 `Gemini.app` 本地改码、单测、UDS AX Daemon 与 `kqueue`） | `bash install.sh` | **默认首选 Google Chrome**（及系统默认 Chromium / Brave / Arc / Edge 钥匙串 WAL 零配置直连）；同时原生支持并推荐 **Ego Lite**（免钥匙串弹窗复用日常登录态）；Safari / Firefox 用户可用 `--clipboard` |
| **Windows（Cloud-Only）** | **Cloud 通道 + 统一路由 / MCP / CLI**（Desktop 需 macOS，自动返回 `ERR_DESKTOP_MACOS_ONLY` 友好提示） | `powershell -ExecutionPolicy Bypass -File .\install.ps1` | 默认检测 **Google Chrome** / Edge / Brave：因 Chrome v127+ App-Bound 加密限制，内置 `gemini-subagent login --launch-chrome-cdp` 一键独立调试窗口与 `--clipboard`（兼容 `Copy as cURL (cmd)`） |
| **Linux（Cloud-Only）** | **Cloud 通道 + 统一路由 / MCP / CLI** | `bash install.sh` | 默认检测 Google Chrome / Chromium / Brave / Edge（`secret-tool` / WAL）或 `--cdp-port` / `--clipboard` |

> **未安装 Chrome 或 Ego Lite 时的自动引导**：如果宿主机既未安装 Google Chrome（及其他受支持 Chromium 浏览器）也未安装 Ego Lite（例如仅装有 Safari 或 Firefox），`install.sh` / `install.ps1` 与 `gemini-subagent login` 会自动输出清晰引导：优先提示安装 **Google Chrome**（`brew install --cask google-chrome` / `winget install --id Google.Chrome -e` / `https://www.google.com/chrome/`），同时推荐适合高频 AI Agent 协同的 **Ego Lite** 浏览器，并始终保留任意浏览器免安装兜底 `gemini-subagent login --clipboard`（DevTools 复制 cURL）。

## 一键安装与快速开始

### 1. 克隆并一键安装

```bash
# macOS / Linux
git clone https://github.com/cakeai88/gemini-subagent.git
cd gemini-subagent
bash install.sh
```

Windows PowerShell（Cloud-only 模式）：

```powershell
git clone https://github.com/cakeai88/gemini-subagent.git
cd gemini-subagent
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

`install.sh` 会自动定位 Python 3.11+（支持 PATH、Homebrew、Framework 与 pyenv）创建 `.venv`、安装 `gemini-subagent` 命令、在 macOS 有 `swiftc` 时编译并链接 `gemini-ax-helper`（缺失 Xcode CLT 时自动保留 Cloud 通道并给出提示）、仅在检测到 Ego Lite 时按需生成 `agx-ego-login` 兼容别名，并在安装末尾自动输出本机浏览器探测结果。

### 2. 登录并连接默认浏览器（Chrome 优先，支持 Ego Lite 与剪贴板）

```bash
# 默认自动模式：系统默认 Chromium / Google Chrome 优先 -> Ego Lite CDP -> 通用 CDP
gemini-subagent login

# 显式使用推荐的 Ego Lite 协同浏览器
gemini-subagent login --browser ego

# Windows Chrome v20 推荐：启动独立调试窗口并自动等待捕获登录态（单命令闭环），或从任意浏览器复制 cURL 剪贴板/标准输入秒连
gemini-subagent login --launch-chrome-cdp --wait
gemini-subagent login --clipboard
cat curl.txt | gemini-subagent login --stdin

# 一键生成各客户端 MCP JSON 配置（自动填充绝对路径，避免 GUI 客户端 PATH 丢失）
gemini-subagent mcp-config --client cursor
gemini-subagent mcp-config --client claude-code

# macOS 多账号/多项目自适应目录绑定（AI 自动推荐安全父级工作区，复制路径至剪贴板并静默轮询收敛；外接 SSD 正常放行，SMB/NFS 网络卷给告警，可选 GEMINI_SUBAGENT_BLOCK_NETWORK_MOUNTS=1 硬拦截）
gemini-subagent bind-folder --dir /path/to/your-project

# 仅探测当前机器浏览器生态与登录建议（不写入凭据）
gemini-subagent login --detect-only
```

### 3. 运行全栈环境自检

```bash
gemini-subagent doctor
```

自检项依次覆盖：Cloud 凭据与连接池、本机浏览器生态（Chrome / Ego Lite / 缺失下载建议）、macOS `Gemini.app` 与 Swift UDS AX Daemon 状态（Windows / Linux 自动标示为 Cloud-only）、内核事件唤醒后端（`kqueue` / `epoll`）以及 `--deep` 下的 Git 工作区洁净度。

### 4. 统一 MCP 配置示例（Claude Code / Cursor / Codex / Antigravity）

```json
{
  "mcpServers": {
    "gemini-subagent": {
      "command": "gemini-subagent",
      "args": ["mcp-serve", "--transport", "stdio", "--compat-only", "all"],
      "env": {
        "SUBAGENT_ACCOUNT_TOPOLOGY": "single_account"
      }
    }
  }
}
```

### 5. 安全并发编排示例（默认单账号 `<= 3` / 显式双账号 `4+4`）

> **账号并发保护说明**：公开场景默认绝大多数用户 Web 与桌面端登录**同一个 Google 账号**，因此系统强制启用 `single_account` 保护（Cloud + Desktop 合并在途并发 `<= 3`、单通道 `<= 2`，错峰 `1.5s/3.0s`），避免高并发触发 Google 风控；仅当您确认为两个独立 Google 账号时，才通过 `--account-topology dual_account` 并提供双方账号指纹解锁 `4+4`。

```bash
# 默认单账号安全模式：即使清单含 6 个任务，引擎也会自动限流在总在途 <= 3 且互斥文件租约零冲突
gemini-subagent fanout \
  --spec ./tasks_manifest.json \
  --account-topology single_account \
  --policy wave_schedule \
  --repo /path/to/your-project \
  --json

# 仅当 Web 与 Desktop 确认为两个不同 Google 账号时，显式解锁 4+4 全速模式
gemini-subagent fanout \
  --spec ./tasks_4plus4.json \
  --account-topology dual_account \
  --cloud-max 4 --desktop-max 4 \
  --cloud-account-hash "<16位Web账号SHA256前缀>" \
  --desktop-account-hash "<16位桌面账号SHA256前缀>" \
  --policy wave_schedule \
  --repo /path/to/your-project \
  --json
```

### 6. 单行回退与彻底卸载

```bash
# 停止可能运行的 AX 守护进程、移除本地命令软链并清理编译产物（不触碰任何用户代码仓库）
pkill -f "gemini-ax-helper daemon" 2>/dev/null || true; rm -f "$HOME/.local/bin/gemini-subagent" "$HOME/.local/bin/gemini-ax-helper" "$HOME/.local/bin/agx-ego-login" native/macos/gemini-ax-helper
```

如需单独回退至上游原生工具，直接在宿主 MCP 配置中切回原 `agx` 或 `geminidock` 条目即可，本项目不修改上游任何配置或目录结构。

## 风险提示与安全免责声明

> **重要警告：在安装或运行 `gemini-subagent` 之前，请完整阅读以下 7 大类真实风险以及详尽的安全硬化手册 [`docs/RISK_AND_SECURITY.md`](./docs/RISK_AND_SECURITY.md)。继续使用即表示您已知悉并自行承担全部风险。**

1. **非官方协议、ToS 与账号限流封禁风险**：Cloud 通道依赖 Gemini 网页版非官方协议，Desktop 通道依赖 macOS Accessibility（AX）UI 自动化，二者均非 Google 官方支持 API。上游页面改版、客户端更新或高频请求随时可能导致失效、触发风控限流、强制人机验证乃至账号封禁。严禁用于商业转售、自动化刷量或生产核心链路无人值守运行。
2. **Cookie 与钥匙串凭据安全风险**：`cookie.txt` 与会话状态文件等同于您的 Google 完整登录凭据。必须严格保持文件权限为 `0600`，严禁提交至 Git、写入日志或跨机共享；启用 Chrome CDP 读取本机 Cookie 仅限个人独占、开启全盘加密的受信任物理环境。
3. **macOS TCC 与自动确认命令执行风险（严禁挂载 `$HOME` / NAS）**：开启辅助功能（TCC）与工具自动放行后，Desktop 代理可在挂载目录内自主编辑文件并执行 Shell 命令。**绝对禁止挂载 `$HOME` 用户根目录、系统根目录 `/`、`/Applications` 以及 iCloud / Dropbox / NAS 等共享网盘**；必须仅挂载受 Git 管控的单一项目目录或独立 `git worktree`。
4. **Seatbelt 沙箱物理边界与宿主验收责任**：macOS Seatbelt 沙箱禁止绑定本地 TCP 监听端口及跨目录树访问，Desktop 代理汇报的单测通过无法替代宿主机完整集成测试与人工 Code Review。
5. **模型配额与服务端路由波动风险**：网页端与桌面端均受账号订阅等级、动态日或周滑动配额及地区可用性策略约束，服务端可能静默降级至轻量模型。请持续核对响应中的 `model_actual` 遥测字段。
6. **数据隐私与代码出境红线**：所有提交至 Cloud 通道或 `Gemini.app` 的提示词与代码片段均会传输至 Google 远程服务器。严禁投喂私钥、API Token、`.env` 密钥文件、客户个人身份信息（PII）或受保密及合规约束的企业机密数据。
7. **MIT 开源免责声明（AS-IS）**：本项目仅用于个人技术学习与工程工作流研究，依据 [MIT License](./LICENSE) 按“原样（AS-IS）”提供，不附带任何明示或暗示担保。项目作者、贡献者及上游维护者均不对因使用本软件导致的账号受限、数据丢失、合规违约或业务中断承担任何责任。
