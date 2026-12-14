# 风险提示、安全硬化手册与免责声明（Risk & Security Policy）

本文档完整披露 `gemini-subagent` 在协议合规、凭据保护、macOS 系统权限、沙箱边界与数据隐私方面的 7 大类真实风险，并提供可直接落地的安全硬化基线与应急处置流程。

## 一、7 大类核心风险披露

### 1. 非官方协议、ToS 与账号限流封禁风险
- **机制事实**：Cloud 通道基于 Gemini 网页版非公开接口协议，Desktop 通道基于 macOS Accessibility（AX）辅助功能对 `Gemini.app` 执行无焦点自动化操作。二者均不属于 Google 官方开发者 API，无 SLA 或接口稳定性承诺。
- **真实风险**：前端页面改版、协议字段变更或客户端 UI 树调整随时可能导致功能失效；高并发或异常调用模式可能触发风控限流、强制人机验证、功能降级乃至 Google 账号永久封禁。
- **使用红线**：严禁用于商业 API 转售、批量刷量、恶意爬虫或生产核心业务的无人值守自动化。**公开默认模式（`single_account`，Web 与桌面端共用同一 Google 账号）强制将双通道合并在途并发硬钳位在 `<= 3`（单通道 `<= 2`，错峰间隔 `1.5s/3.0s`）**；仅当 Web 与桌面端确认为两个完全独立的 Google 账号时，才允许显式启用 `dual_account` 扩展至最高 `4+4`（且任一单账号始终 `<= 4`）。一旦触发 `429`、`8`、`1030`、`1037`、`1087` 或 `RESOURCE_EXHAUSTED`，引擎将自动将并发压降至 `1` 并强制冷却。

### 2. Cookie、会话状态与钥匙串凭据安全风险
- **机制事实**：`cookie.txt`、`session_state.json` 与 `session.env` 包含高权限 Google 登录态凭证（例如 `__Secure-1PSID`）。任何读取到这些文件的本地进程或第三方均可在会话有效期内冒充您的身份。
- **真实风险**：文件权限配置过宽、误提交至 Git 仓库或泄露至终端日志与 Issue 截图，将直接导致账号接管与个人数据泄露。
- **使用红线**：仅在个人独占且开启 FileVault 全盘加密的受信任物理机上保存凭据或启用 Chrome CDP 读取功能，严禁在多人共享主机、CI 公共节点或未加密网络磁盘上存放 Cookie。

### 3. macOS TCC 权限与自动确认命令执行风险（严禁挂载 `$HOME` / NAS）
- **机制事实**：为终端或守护进程授予 macOS 辅助功能（TCC）权限并开启 Desktop 通道工具自动确认后，`Gemini.app` 子代理可在挂载目录内自主改写文件并执行 Shell 命令。
- **真实风险**：提示词注入、模型幻觉或路径错误可能导致挂载目录内的重要文件被误删、覆写或引入隐蔽后门。
- **使用红线**：**绝对禁止挂载 `$HOME` 用户根目录、系统根目录 `/`、`/Applications`、`/Volumes` 以及 iCloud Drive、Dropbox、OneDrive、NAS 等任何同步网盘或共享存储。**

### 4. Seatbelt 沙箱物理边界与验收责任
- **机制事实**：`Gemini.app` 运行在 macOS Seatbelt 沙箱下，天然禁止绑定本地 TCP 监听端口（无法启动本地 HTTP 服务或数据库实例），且禁止越过挂载目录树访问外部文件。
- **真实风险**：Desktop 代理汇报的“单测通过”仅覆盖沙箱内隔离测试，无法发现网络联调、数据库迁移、跨仓库依赖或真实宿主环境下的回归缺陷。
- **使用红线**：Desktop 通道产生的所有改动必须视为待审草案，合并前必须经人工 `git diff` 审查与宿主机完整测试门禁终验。

### 5. 模型配额与服务端路由波动风险
- **机制事实**：Cloud 与 Desktop 通道分别受限于账号订阅等级、动态日或周滑动额度及地区可用性策略。
- **真实风险**：高峰期或接近配额上限时，服务端可能在无报错情况下静默切换至轻量模型或压缩思考长度，导致架构审查或代码修改质量下降。
- **使用红线**：每次关键推理后必须检查响应元数据中的 `model_actual` 字段；发现静默降级时应立即降频、暂停任务或切换至官方付费 Gemini API / Vertex AI。

### 6. 数据隐私与代码出境红线
- **机制事实**：经由 Cloud 通道或本地 `Gemini.app` 发送的所有提示词、源码片段与文档上下文均会传输至 Google 远程服务器进行推理。
- **真实风险**：向消费级账号发送未脱敏的企业机密代码或客户数据，将造成商业机密泄露与数据合规违约。
- **使用红线**：严禁投喂私钥（`.pem`、`id_rsa`）、API Token、`.env` 密钥文件、数据库转储、客户个人身份信息（PII）以及受法律法规或保密协议（NDA）约束的敏感数据。

### 7. MIT 开源免责声明（AS-IS）
本项目仅面向个人技术研究与工程效率探索，严格依据 [MIT License](../LICENSE) 按“原样（AS-IS）”分发，不提供任何明示或暗示担保。在适用法律允许的最大范围内，本项目作者、贡献者及上游项目（`xsser/agx`、`hejingzhouai/geminidock`）维护者均不对因使用或无法使用本软件引发的任何账号受限、配额损失、数据损毁、隐私泄露、合规处罚或业务中断承担法律或经济责任。

---

## 二、安全硬化操作手册

### 1. 凭据目录与 `0600` 权限基线

部署完成后立即锁定配置目录与 Cookie 文件权限：

```bash
mkdir -p "$HOME/.config/gemini-subagent"
chmod 700 "$HOME/.config/gemini-subagent"
chmod 600 "$HOME/.config/gemini-subagent/cookie.txt"
```

使用以下命令核查权限是否达标（应输出 `600`）：

```bash
stat -f "%Lp" "$HOME/.config/gemini-subagent/cookie.txt"
```

### 2. 防误挂载禁止清单（Mount Blocklist）

派发任何 Desktop 任务前，逐项核对目标路径：

| 路径类别 | 示例 | 是否允许挂载 | 安全替代方案 |
| :--- | :--- | :--- | :--- |
| 用户主目录 | `$HOME` | 严禁 | 挂载具体子项目 `/path/to/your-project` |
| 系统与卷根目录 | `/`、`/Applications`、`/Volumes` | 严禁 | 仅挂载受 Git 管控的单一代码仓库 |
| 云盘与共享存储 | iCloud Drive、Dropbox、NAS 挂载点 | 严禁 | 克隆到本地非同步目录后再派发 |
| 并发共享同一工作区 | 多路任务指向同一文件 | 严禁 | 使用前缀树互斥文件租约（同仓分片）或独立 `git clone`（避开 `git worktree` `.git` 外链触发 macOS Seatbelt 拦截） |
| 无版本控制目录 | 未初始化 Git 的散落文件夹 | 严禁 | 先执行 `git init` 并创建初始快照提交 |

### 3. 推荐的 `git worktree` 隔离工作流

```bash
# 为每路并发 Desktop 任务创建独立分支与工作树
git worktree add /path/to/your-project/worktrees/slot-1 -b subagent/slot-1
git worktree add /path/to/your-project/worktrees/slot-2 -b subagent/slot-2

# 验收完成后在宿主审查差异并清理临时工作树
git -C /path/to/your-project/worktrees/slot-1 diff
git worktree remove /path/to/your-project/worktrees/slot-1
```

---

## 三、Cookie 泄露与异常写盘应急处置清单

一旦怀疑 Cookie 泄露、发现异常账号活动或 Desktop 代理出现非预期改盘，请立即按顺序止损：

1. **强制终止全部本地守护进程与任务**：
   ```bash
   gemini-subagent daemon stop --force
   ```
2. **立即作废 Google 会话并清理本地凭据**：
   - 登录 Google 账号安全中心，退出当前设备会话并撤销可疑登录态。
   - 彻底删除本地凭据文件：
     ```bash
     rm -f "$HOME/.config/gemini-subagent/cookie.txt" \
           "$HOME/.config/gemini-subagent/session_state.json" \
           "$HOME/.config/gemini-subagent/session.env"
     ```
   - 若曾误提交至 Git 仓库，立即使用 `git filter-repo` 清除历史记录并轮换全部受影响凭证。
3. **撤销 macOS 辅助功能（TCC）授权**：
   - 打开“系统设置” -> “隐私与安全性” -> “辅助功能”，取消勾选或移除对应终端与 `gemini-ax-helper`。
4. **回滚项目工作区改动**：
   ```bash
   git -C /path/to/your-project status
   git -C /path/to/your-project checkout -- .
   ```
   对于临时并发工作树，核对无保留价值后直接执行 `git worktree remove --force <worktree-path>`。
