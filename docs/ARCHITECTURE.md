# gemini-subagent 双通道零损架构与 100x 优化原理

本文档系统阐述 `gemini-subagent` 的分层架构、双上游无损兼容边界以及 8 项核心底层优化的工程实现原理。

## 1. 设计目标与架构分层

`gemini-subagent` 解决的核心痛点是“云端高算力思考”与“本机安全写盘执行”割裂的问题。整体采用四层解耦设计：

1. **宿主接入层（Host Interface）**：向 Antigravity、Claude Code、Codex、Cursor 提供统一 CLI（`gemini-subagent`）与单入口 MCP Server，屏蔽底层双通道差异。
2. **统一路由与并发控制层（Router & 4+4 Scheduler）**：基于任务意图（只读推理 vs 本地写盘）、通道健康度与配额遥测，将任务分桶调度至最多 4 路 Cloud 并发与最多 4 路 Desktop 并发。
3. **Cloud 通道引擎（源自 `xsser/agx` 并重构）**：负责 Gemini Web 协议通信、持久 HTTP/2 连接复用、进程内异步调度、`1061` Ego / Chrome CDP 会话自愈与 `model_actual` 遥测提取。
4. **Desktop 通道引擎（源自 `hejingzhouai/geminidock` 并重构）**：负责 macOS `Gemini.app` 无焦点后台任务派发，由常驻 Swift UDS AX Daemon、`kqueue` 完成事件监听与 Seatbelt `.venv` 自愈模块组成。

## 2. 双上游 100% 无损继承边界

为确保现有用户零迁移成本且可随时无痛回退，`gemini-subagent` 严格遵守以下兼容契约：

- **对 `xsser/agx` 的无损继承**：保留原始 Web Agent 请求协议结构、Cookie 字段语义、模型档位别名及 CLI / MCP / Vertex 兼容接口约定；所有性能优化均封装在传输池、Worker 生命周期与会话自愈层内部，不破坏原有调用参数。
- **对 `hejingzhouai/geminidock` 的无损继承**：保留 macOS `Gemini.app` 任务模式挂载语义、任务目录状态契约（`brief.md` / `result.md` / `DONE` 标记）与零弹窗后台交互流程；通过 UDS 守护进程与 `kqueue` 替换原有冷启动与轮询实现。

## 3. 100 倍级底层优化机制详解

### 3.1 Cloud 通道优化

1. **持久 HTTP/2 连接池（Connection Pool）**
   - 上游短连接模式下，每次子进程调用都需要重新完成 DNS 解析、TCP 三次握手与 TLS 1.3 协商。
   - `gemini-subagent` 在常驻进程内维护复用型 HTTP/2 连接池，支持多路复用与连接保活，显著压缩高频批处理场景下的网络建连耗时。
2. **进程内常驻异步 Worker（In-Process Async Worker）**
   - 避免每次调用反复 `fork/exec` Python 解释器与重新解析配置文件，将派发开销从百毫秒级冷启动压缩至进程内异步协程切换。
3. **`1061` Ego 异常与 Chrome CDP 会话自愈**
   - 当网页端返回会话失效或 `1061` 异常时，自愈链路自动触发令牌刷新或本机受控 Chrome CDP Cookie 同步，并在加锁后原子更新本地凭据文件，避免并发请求雪崩。
4. **`model_actual` 真实模型保真遥测**
   - 在响应解析阶段强制提取服务端实际执行的模型标识并输出为 `model_actual`。当服务端因配额压力发生静默降级时，路由层立即记录告警并上报宿主，防止将轻量模型结果误判为高强度审计结论。

### 3.2 Desktop 通道优化

1. **常驻 Swift UDS AX 守护进程（`native/macos/gemini-ax-helper`）**
   - 上游按次拉起脚本查询 macOS Accessibility（AX）UI 树会产生重复进程启动与全树遍历开销。
   - `gemini-subagent` 将 AX 交互下沉为 `swiftc -O` 编译的常驻原生守护进程，通过 Unix Domain Socket（UDS）接收控制面指令，并缓存定向窗口与关键控件引用，以增量探针取代盲目全树扫描。
2. **内核级 `kqueue` 事件唤醒**
   - 取消固定周期 `sleep` 忙轮询，改用 BSD / macOS 原生 `kqueue` 监听任务目录与结果文件变更事件。任务落盘后由内核即时唤醒调度器，消除尾部空等与无效 CPU 唤醒。
3. **4+4 分桶信号量与目录防踩踏隔离**
   - 调度器为 Cloud 与 Desktop 分别维护独立信号量（默认上限各 4 路），并对 Desktop 通道执行强制路径校验：拒绝 `$HOME`、`/` 与共享网盘挂载，同时阻止两个并发 Desktop 任务写入同一目录，要求多路并发必须绑定独立 `git worktree`。
4. **Seatbelt `.venv` 隔离环境自愈**
   - macOS Seatbelt 沙箱对系统 Python 路径与外部目录存在严格限制。Desktop 通道在派发前检测挂载仓库内的 `.venv` 完整性并按需修复隔离路径，同时在遇到沙箱物理边界（如本地 TCP 端口绑定受限）时立即透出明确边界错误，交由宿主环境接管终验。

## 4. 故障回落与可观测性

- **Cloud 限流或鉴权失败**：触发一次自动会话自愈与指数退避；仍失败时显式返回错误码与修复指引，绝不静默伪造成功输出。
- **Desktop 沙箱越界或 AX 超时**：遇到 `Operation not permitted`（如绑定端口或越界读盘）立即终止沙箱重试并回落宿主执行；AX 无响应时允许单次 `gemini-subagent daemon restart` 自恢复。
- **基准验证闭环**：所有性能改动均通过 `benchmarks/bench_100x.py` 在目标宿主机独立压测并生成可追溯 JSON 报告，再注入 `README.md` 与 `README.en.md` 锚点区。
