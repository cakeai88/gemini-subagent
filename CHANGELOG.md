# Changelog

All notable changes to `gemini-subagent` are documented in this file.

## [1.2.0] - 2026-12-14

### Added
- **Sub-Second Pure-HTTP Web Batch Delete (`batchexecute` RPC `GzXR5e`) & Anti-Memory-Bloat**:
  - Added zero-dependency pure-Python HTTP batch conversation deletion (`src/gemini_subagent/cloud/batch_delete.py`: `batch_delete_conversations_http`, `ThreadPoolExecutor` concurrent `GzXR5e`, deleting 13+ conversations in ~1.0s with zero GUI, zero browser popup, and zero focus steal; syncs immediately to `Gemini.app` and works cross-platform on macOS/Windows/Linux).
  - Added single-sweep macOS AX fallback (`native/macos/ax_helper.swift`: `delete-conv` / `delete-convs`) with built-in running-task protection (`isSidebarItemBusyOrNeedsAttention` + `stop_button` check) when no Web cookie is present.
  - Added `gemini-app-run cleanup-convs --today --keep 4` and unified CLI `gemini-subagent cleanup --today --keep 4` (supports `--date YYYY-MM-DD`, `--all-tracked`, `--dir`, `--keep N`, `--authuser N`, `--ax-only`, `--dry-run`, `--json`), strictly scoped to agent-tracked conversations (`tasks/*.json` + `conv_pool.json` + `_pending_delete_ids`) so personal human chats and active running tasks are never touched.
- **Automatic Overflow Eviction Drain (`GEMINI_APP_RUN_AUTO_DELETE_EXCESS=1`)**:
  - `prune_idle_pool_entries()` now records evicted excess slots into `_pending_delete_ids` instead of abandoning zombie conversations in `Gemini.app`, and `release_pool_lease()` automatically drains them via pure HTTP `GzXR5e` (~1s) so `Gemini.app` sidebar and RAM stay permanently bounded.

## [1.1.0] - 2026-12-14

### Added
- **Multi-Account Isolation & Explicit Profile Routing**:
  - Desktop conversation pool strictly isolates slots by `user_alias` (`classify_pool_slots`, `prune_idle_pool_entries`), preventing cross-account slot collisions when switching Google accounts in `Gemini.app`.
  - Cloud `gemini-subagent login --authuser <N>` explicitly binds Web RPC routing (`/u/<N>/_/BardChatUi`) and persists `authuser` + `rpc_prefix` atomically (with full stale-token clearing on account change). This is strictly an explicit user-selected browser profile routing option, not unattended rotation or risk-control evasion.
  - `gemini-subagent doctor --json` detects same-account Cloud/Desktop topology (`SAME_ACCOUNT_DETECTED`) and enforces the conservative single-account safety cap (`<= 3` in-flight).
- **AI-Adaptive Workspace Binding & Universal Volume Detection**:
  - Added `gemini-subagent bind-folder --dir <path>` and `connect-folder --guided` (clipboard + 0.5s silent polling) plus `suggest_bind_root()` (safe workspace parent vs single project, never `$HOME`).
  - macOS native `URLResourceKey.volumeIsLocalKey == false` detection allows local external SSDs while warning only on SMB/NFS/AFP network shares (hard block opt-in via `GEMINI_SUBAGENT_BLOCK_NETWORK_MOUNTS=1`).
- **Onboarding & CLI Ergonomics**:
  - Added `gemini-subagent --version`, `gemini-subagent mcp-config`, `gemini-subagent login --launch-chrome-cdp --wait`, and `gemini-subagent login --stdin`.
  - MCP stdio server redirects accidental stdout logs to `stderr` so JSON-RPC streams remain 0-byte clean.

### Changed (Behavioral Changes & Upgrade Notes)
- **Zero-Focus-Steal Desktop Pool Reuse (`RESERVE_SECONDS = 0`, `SOFT_RESERVE_SECONDS = 60`)**:
  - Completed Desktop slots now return to the reusable idle pool immediately instead of locking for 2 hours, eliminating repeated `prepare-pool` (`ConnectedFolderNSMenu` Layer-101) focus steals.
  - A non-blocking 60-second soft-cooldown tie-breaker (`(in_soft_cooldown, turns, last_used_ts)`) still sorts just-finished slots behind older idle slots to protect immediate follow-ups without ever blocking reuse or triggering folder popups. Set `GEMINI_APP_RUN_RESERVE_SEC=<seconds>` to restore hard reservation if desired.
- **No Silent `--allow-folder-menu` Escalation**:
  - Retry paths (`code == 14` and `dispatch_new_conversation_locked`) now reuse another healthy idle slot silently by default rather than popping `ConnectedFolderNSMenu`. Pass `--allow-folder-menu` explicitly if you want automatic popup slot creation.
- **Native Prompt-Level Auto-Naming**:
  - Removed all automatic GUI `rename-conv` mouse/menu operations; conversations now name themselves natively via prompt headers (`任务主题：<title>` / `[TASK <id> | <title>]`).

### Fixed
- **macOS AX Traversal Speed & Focus Guard (`native/macos/ax_helper.swift`)**:
  - Added `skipRoles: ["AXOutline"]` pruning so right-pane composer/menu/chip lookups skip 300+ sidebar rows (dropping reuse dispatch latency from ~18–28s down to ~5–6s).
  - Fixed `reuse` path `skipPostWait` confirmation (verifies submission and retries once instead of ignoring `verifySubmitted`).
  - Added multi-step sidebar top scan (`0.0`, `0.25`) for preferred slots, double-checked `stale_preferred_conv_ids` pruning (immediate for `turns == 0`, 2-miss threshold for proven `turns >= 1` slots), `ensureMainWindow` `-g -j` + previous-app restoration, and localized `Pro`/`思考` model alias matching.
- **Cross-Platform Error Consistency**:
  - `SubagentRouter` now emits `ERR_DESKTOP_MACOS_ONLY` consistently on Windows/Linux when Desktop channel is requested on non-macOS hosts.

### Security
- Atomic `0600` temp-file `os.open` + `os.replace` writes for Cloud cookies and `session_state.json` (plus Windows `icacls` `%USERNAME%` ACL hardening) and `cookie_fingerprint` change detection.

## [1.0.0] - 2026-12-14

### Added
- Initial public release of `gemini-subagent`: dual-channel Cloud Web (`4 Neon Max` / `Carbon`) + macOS `Gemini.app` Desktop engine, Chrome-first cross-platform login, `SubagentRouter` + `LeaseConflictDetector` + `SynergyPipeline`, unified MCP server, `doctor`, and `install.sh` / `install.ps1`.
