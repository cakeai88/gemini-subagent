# gemini-subagent

> **A unified dual-channel engine that fuses cloud deep reasoning (Web `4 Neon Max` / `Carbon`) with local zero-popup execution (macOS `Gemini.app` disk writes & unit tests), while maintaining 100% lossless compatibility with both MIT upstream projects.**

[中文文档](./README.md) | [Architecture & 100x Optimizations](./docs/ARCHITECTURE.md) | [Risk & Security Policy](./docs/RISK_AND_SECURITY.md) | [Third-Party Notices](./THIRD_PARTY_NOTICES.md) | [Skill v5.0.0 Spec](./skills/gemini-subagent/SKILL.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Desktop Channel](https://img.shields.io/badge/Desktop%20Channel-macOS%20Apple%20Silicon-black.svg)](#quick-start)
[![Built on agx + geminidock](https://img.shields.io/badge/Built%20on-agx%20%2B%20geminidock-green.svg)](#upstream-credits--lineage)

## Core Value & Dual-Channel Design

`gemini-subagent` provides a single CLI, unified MCP Server, and account-aware risk-control scheduler (default **Single-Account Safe Mode**: `Cloud + Desktop <= 3` combined; opt-in verified **Dual-Account Mode**: up to `4+4`) for Antigravity, Claude Code, Codex, and Cursor:

- **Cloud Channel (Web Deep Reasoning Engine)**: Handles read-only reasoning, architecture audits, long-context spec reviews, and complex planning on Gemini Web (`4 Neon Max` / `Carbon`) with zero local disk side effects.
- **Desktop Channel (macOS Zero-Popup Local Executor)**: Handles code edits, directory refactoring, file generation, and isolated unit tests inside macOS `Gemini.app` background task mode without stealing window focus.
- **100% Lossless Upstream Compatibility**: Preserves `agx` Cloud parameter semantics and `geminidock` Desktop task directory semantics so you can invoke either channel directly or roll back to upstream tools at any time.

## Architecture Topology

See [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) for protocol details and process lifecycle diagrams.

```mermaid
flowchart LR
    subgraph Host["Host Orchestrators"]
        H1["Antigravity / Codex"]
        H2["Claude Code / Cursor"]
    end

    subgraph Subagent["gemini-subagent Unified Router (CLI / MCP / Account Guard)"]
        R1["Task Router (Intent & Lease Trie)"]
        R2["AccountConcurrencyGuard (Default <=3 / Dual 4+4)"]
        R3["Telemetry (model_actual & 429 Cooldown)"]
    end

    subgraph Cloud["Cloud Channel (Web Reasoning Engine)"]
        C1["HTTP/2 Connection Pool"]
        C2["In-Process Async Worker"]
        C3["1061 Ego / Chrome CDP Self-Heal"]
        C4["Gemini Web (4 Neon Max / Carbon)"]
    end

    subgraph Desktop["Desktop Channel (macOS Zero-Popup Executor)"]
        D1["Swift UDS AX Daemon"]
        D2["kqueue Event Wakeup"]
        D3["Seatbelt .venv Self-Heal"]
        D4["macOS Gemini.app (Disk & Pytest)"]
    end

    H1 --> R1
    H2 --> R1
    R1 --> R2
    R2 -->|"Deep Reasoning & Audit (Single<=2 / Dual<=4)"| C1
    R2 -->|"Disk Edits & Local Tests (Single<=2 / Dual<=4)"| D1

    C1 --> C2 --> C4
    C2 -.->|"1061 Session Recovery"| C3
    C3 -.-> C1

    D1 --> D2 --> D4
    D4 -.->|"Sandbox Env Recovery"| D3
    D3 -.-> D4

    C4 -.->|"Rate-Limit Fallback"| R2
    D4 -.->|"Sandbox Boundary Handoff"| R3
    C4 --> R3
    D4 --> R3
```

## Upstream Credits & Lineage

`gemini-subagent` is built directly upon two outstanding MIT-licensed open-source projects. Both verbatim upstream MIT licenses and copyright notices are preserved in [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md) and [`LICENSE`](./LICENSE):

| Upstream Project | License | Original Upstream Contributions (Preserved 100%) | `gemini-subagent` Additions & 100x-Class Refactors |
| :--- | :--- | :--- | :--- |
| **[`xsser/agx`](https://github.com/xsser/agx)** | MIT | Pioneered the Gemini Web Agent protocol bridge across CLI, MCP Server, Vertex-compatible gateway, and TUI. | Added persistent HTTP/2 connection pooling and an in-process async worker; rebuilt `1061` Ego / Chrome CDP session self-healing; enforced `model_actual` telemetry to catch silent downgrades. |
| **[`hejingzhouai/geminidock`](https://github.com/hejingzhouai/geminidock)** | MIT | Pioneered zero-popup background task dispatch for macOS `Gemini.app` via Accessibility (AX) CLI and MCP subagents. | Replaced cold-start scripts with a resident Swift Unix Domain Socket (UDS) AX Daemon + single-pass `batch-status`; replaced fixed sleep polling with kernel `kqueue` event wakeup; added zero-mouse prompt-level auto-naming (eliminating placeholder init titles with zero menu/focus stealing), unified slot classification, full-path `--model Neon` locking, Seatbelt `.venv` self-healing, and cross-channel single-account concurrency caps. |

## Optimization Matrix (Honest & Reproducible)

The table below separates verified architectural mechanisms from host-measured benchmark numbers. **All quantitative metrics are populated exclusively by running `benchmarks/bench_100x.py` locally; no fabricated numbers are published.**

<!-- BENCHMARK_TABLE_START -->
> **Measured Host Fingerprint**: `Darwin 27.2.0` / `arm64` (Apple Silicon 10 cores) / Python `3.11.18` / `benchmarks/bench_100x.py` full offline mode, plus live compiled Swift `gemini-ax-helper daemon` UDS measurement.

| Dimension | Upstream Baseline (`agx` / `geminidock`) | `gemini-subagent` Implementation | Local Host Measurement (Baseline -> Optimized / Speedup) |
| :--- | :--- | :--- | :--- |
| **Cloud Task Dispatch** | Cold `subprocess.Popen(python)` `_mcp-worker` per task. | In-process `CloudWorkerPool` (with `SUBAGENT_CLOUD_ISOLATED_WORKER=1` fallback). | `19.569 ms` -> `0.0102 ms` (**`1918.5x`** mean / **`2930.9x`** P50) |
| **Cloud Control-Plane Pool** | Fresh short-lived subprocess connection per RPC. | Persistent `httpx` HTTP/2 Keep-Alive pool (lossless `curl` fallback). | `30.590 ms` -> `0.3199 ms` (**`95.6x`** mean / **`101.2x`** P50) |
| **Cloud 8-Way 1061 Singleflight** | 8 concurrent tasks trigger 8 duplicate browser refreshes. | Cross-process `fcntl.flock` + `10s` atomic disk cache (`8 -> 1` refresh). | `686.950 ms` -> `80.0000 ms` (**`-87.5%`** total I/O / **`8.6x`**) |
| **Desktop Status IPC (8 tasks)** | 8 cold helper subprocesses scanning AX tree repeatedly. | Resident Swift UDS AX Daemon + single-pass `batch-status` (lossless CLI fallback). | Synthetic IPC: `158.055 ms` -> `0.0298 ms` (**`5303.9x`**); live Swift UDS `ping` **`0.43 ms`**, 59-conv single-pass `714 ms` |
| **Desktop Completion Wakeup** | Fixed `sleep(1.0s)` polling on `result.md`. | macOS kernel `select.kqueue()` (`EVFILT_VNODE`) instant wakeup. | `916.905 ms` -> `0.0069 ms` (**`132884.8x`** mean) |
| **Single-Account Risk Cap** | Separate channels with no shared account-level in-flight cap. | Fail-closed `single_account` default (`Cloud + Desktop <= 3`, per-channel `<= 2`, stagger `1.5s/3.0s`); auto-throttles to `1` on `429`/`8`/`1030`/`1037`/`1087`; verified `dual_account` unlocks up to `4+4`. | Unit-verified: attempted 4+4 burst under default mode strictly clamped to peak `<= 3` |
| **Zero-Mouse Prompt-Level Titles** | Pre-warmed slots send generic init prompts and dispatch prompts omit task titles, flooding the sidebar with identical init names. | Fixed at the prompt source: dispatches prepend `任务主题：<brief.md H1>` and pool slots prepend `<dir> 后台任务槽 #N` so Gemini auto-titles natively; **zero automatic GUI `rename-conv`, zero menu popups, zero mouse/focus stealing**. | Eliminates init-title spam with 0 mouse/focus interruptions; unit-locked against regressions |
| **Model Fidelity & Seatbelt Heal** | No `model_actual` guard; external `.venv` symlinks fail with `exit 126`. | Enforces `model_actual` downgrade guard on Cloud, full-path `--model Neon` on Desktop, and automated `.venv/_python` self-containment. | Full test suite **`75/75`** passing (`0 failed`, including multi-account pool isolation, AI-adaptive folder binding, atomic `0600`, MCP stdout shield, and cross-platform simulations) |
<!-- BENCHMARK_TABLE_END -->

Reproduce all benchmarks offline on your own host:

```bash
PYTHONPATH=src python3 benchmarks/bench_100x.py --json-out benchmarks/results.json --markdown benchmarks/results.md
```

## Platform & Browser Compatibility Matrix

| OS | Supported Channels | One-Click Installer | Default Browser Auth Flow |
| :--- | :--- | :--- | :--- |
| **macOS (Primary Full Edition)** | **Cloud + Desktop Dual-Channel** (full `Gemini.app` disk edits, pytest, Swift UDS AX Daemon, and `kqueue`) | `bash install.sh` | **Google Chrome first by default** (plus OS default Chromium / Brave / Arc / Edge via zero-config Keychain WAL); also supports & recommends **Ego Lite** (built-in CDP, no Keychain prompts); Safari / Firefox users can use `--clipboard` |
| **Windows (Cloud-Only)** | **Cloud Channel + Unified Router / MCP / CLI** (Desktop requires macOS; cleanly reports `ERR_DESKTOP_MACOS_ONLY`) | `powershell -ExecutionPolicy Bypass -File .\install.ps1` | Auto-detects **Google Chrome** / Edge / Brave: because Windows Chrome v127+ enforces App-Bound Encryption, provides `gemini-subagent login --launch-chrome-cdp` (isolated debug window) and `--clipboard` (`Copy as cURL (cmd)` supported) |
| **Linux (Cloud-Only)** | **Cloud Channel + Unified Router / MCP / CLI** | `bash install.sh` | Auto-detects Google Chrome / Chromium / Brave / Edge (`secret-tool` / WAL), `--cdp-port`, or `--clipboard` |

> **Automatic Guidance When Chrome or Ego Lite Is Missing**: If a fresh machine has neither Google Chrome (nor any supported Chromium browser) nor Ego Lite installed (for example, Safari-only macOS or Firefox-only Linux), `install.sh` / `install.ps1` and `gemini-subagent login` automatically display actionable instructions: install **Google Chrome** (`brew install --cask google-chrome` / `winget install --id Google.Chrome -e` / `https://www.google.com/chrome/`), optionally install **Ego Lite** (recommended for smooth AI-agent persistent sessions), or use the zero-install fallback `gemini-subagent login --clipboard` (`Copy as cURL` from any browser).

## Quick Start

### 1. Clone & One-Click Install

```bash
# macOS / Linux
git clone https://github.com/cakeai88/gemini-subagent.git
cd gemini-subagent
bash install.sh
```

Windows PowerShell (Cloud-only mode):

```powershell
git clone https://github.com/cakeai88/gemini-subagent.git
cd gemini-subagent
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

`install.sh` auto-discovers Python 3.11+ (PATH, Homebrew, Framework, pyenv), creates `.venv`, installs `gemini-subagent`, compiles and links `gemini-ax-helper` on macOS when `swiftc` is present (gracefully keeping Cloud ready if Xcode CLT is missing), installs the optional `agx-ego-login` alias only when Ego Lite is detected, and prints a live browser detection report.

### 2. Connect Your Browser (Chrome Default, Ego Lite Recommended, Clipboard Universal)

```bash
# Default auto mode: OS default Chromium / Google Chrome first -> Ego Lite CDP -> Generic CDP
gemini-subagent login

# Explicitly connect via recommended Ego Lite browser
gemini-subagent login --browser ego

# Windows Chrome v20 recommended: launch isolated Chrome CDP window and auto-capture on sign-in, or import via clipboard/stdin
gemini-subagent login --launch-chrome-cdp --wait
gemini-subagent login --clipboard
cat curl.txt | gemini-subagent login --stdin

# Generate ready-to-paste MCP client JSON with resolved absolute binary path
gemini-subagent mcp-config --client cursor
gemini-subagent mcp-config --client claude-code

# macOS multi-account & multi-project adaptive folder binding (auto-suggests safe parent workspace root, copies path to clipboard, polls silently; local external SSDs under /Volumes/* allowed, SMB/NFS network mounts warned, optional GEMINI_SUBAGENT_BLOCK_NETWORK_MOUNTS=1 hard gate)
gemini-subagent bind-folder --dir /path/to/your-project

# Inspect detected browsers & login strategy without touching credentials
gemini-subagent login --detect-only
```

### 3. Environment Diagnostics

```bash
gemini-subagent doctor
```

Checks Cloud credentials & connection pool, local browser ecosystem (Chrome / Ego Lite / missing-browser download guidance), macOS `Gemini.app` & Swift UDS AX Daemon status (cleanly labeled Cloud-only on Windows/Linux), event-wakeup backend (`kqueue` / `epoll`), and Git working tree cleanliness (`--deep`).

### 4. Unified MCP Configuration (Claude Code / Cursor / Codex / Antigravity)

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

### 5. Account-Safe Hybrid Concurrency Example (Default `<= 3` / Opt-In Dual `4+4`)

> **Account Safety Default**: Most open-source users sign into Web and Desktop with the **same Google account**. By default, `AccountConcurrencyGuard` enforces `single_account` fail-closed caps (`Cloud + Desktop <= 3` total in-flight, per-channel `<= 2`, launch stagger `1.5s / 3.0s`) to prevent triggering Google rate limits (`429`/`1030`/`1037`/`1087`). Only unlock `4+4` via `--account-topology dual_account` with distinct verified account hashes when Web and Desktop genuinely use separate Google accounts.

```bash
# Default single-account safe mode (clamped automatically to <=3 total in-flight)
gemini-subagent fanout \
  --spec ./tasks_manifest.json \
  --account-topology single_account \
  --policy wave_schedule \
  --repo /path/to/your-project \
  --json

# Opt-in dual-account mode (up to 4+4 only when Web and Desktop use distinct Google accounts)
gemini-subagent fanout \
  --spec ./tasks_4plus4.json \
  --account-topology dual_account \
  --cloud-max 4 --desktop-max 4 \
  --cloud-account-hash "<16-char-web-account-sha256>" \
  --desktop-account-hash "<16-char-desktop-account-sha256>" \
  --policy wave_schedule \
  --repo /path/to/your-project \
  --json
```

### 6. One-Line Uninstall & Rollback

```bash
pkill -f "gemini-ax-helper daemon" 2>/dev/null || true; rm -f "$HOME/.local/bin/gemini-subagent" "$HOME/.local/bin/gemini-ax-helper" "$HOME/.local/bin/agx-ego-login" native/macos/gemini-ax-helper
```

To roll back to upstream `agx` or `geminidock`, re-enable your previous MCP server entry. `gemini-subagent` never modifies upstream directories or user repositories.

## Risk Notice & Security Disclaimer

> **Warning: Read all 7 risk categories below and the full hardening guide in [`docs/RISK_AND_SECURITY.md`](./docs/RISK_AND_SECURITY.md) before installing or running `gemini-subagent`. Continued use constitutes full acceptance of these risks.**

1. **Unofficial Protocol, ToS & Account Restriction Risk**: Both the Cloud Web protocol bridge and macOS AX UI automation are unofficial and unsupported by Google. Frontend updates, client changes, or aggressive concurrency can cause immediate breakage, rate limits, CAPTCHA challenges, or account suspension. Never use for abuse, commercial resale, or unattended production pipelines.
2. **Cookie & Keychain Credential Security**: `cookie.txt` and session files grant full access to your Google session. Keep permissions locked to `0600`, never commit to Git or paste into logs, and enable Chrome CDP extraction only on trusted, encrypted, single-user machines.
3. **macOS TCC & Auto-Approved Command Execution (Never Mount `$HOME` / NAS)**: Granting Accessibility (TCC) with auto-approval enables the Desktop agent to edit files and run shell commands inside the mounted directory. **Never mount `$HOME`, `/`, `/Applications`, iCloud Drive, Dropbox, or NAS shares.** Mount only a single Git-tracked project directory or dedicated `git worktree`.
4. **Seatbelt Sandbox Boundaries & Host Verification**: macOS Seatbelt blocks local TCP port binding and out-of-tree access. Desktop test results never replace full host integration testing and human code review.
5. **Quota & Silent Routing Drift**: Both channels remain subject to Google account subscription tiers, rolling daily/weekly quotas, and regional policies. Always inspect `model_actual` telemetry to detect silent model downgrades.
6. **Data Privacy & Code Exfiltration**: Prompts and mounted code snippets are sent to Google servers. Never submit private keys, API tokens, `.env` files, customer PII, or confidential regulated data.
7. **MIT AS-IS Disclaimer**: Provided strictly for personal engineering research under the [MIT License](./LICENSE) "AS IS" without warranty of any kind. Neither the authors, contributors, nor upstream maintainers bear liability for account restrictions, data loss, compliance breaches, or service disruption.
