---
name: gemini-subagent
version: 5.0.0
description: Unified dual-channel app subagent routing and 4+4 concurrent orchestration skill for gemini-subagent (Cloud Web 4 Neon Max / Carbon reasoning + macOS Gemini.app zero-popup local execution). Ready for Antigravity, Claude Code, and Codex.
---

# gemini-subagent Dual-Channel Subagent Orchestration Skill (v5.0.0)

Use this skill when delegating deep reasoning, architecture/security audits, or isolated local disk edits and unit tests through `gemini-subagent` across Cloud and Desktop (`app 子代理`) channels.

## 1. Dual-Channel Routing Table

Select the execution channel strictly by task nature before dispatching:

| Task Nature | Target Channel | Default Cap (`single_account`) | Dual-Account Cap (`dual_account`) | Primary Runtime / Model |
| :--- | :--- | :--- | :--- | :--- |
| Deep reasoning, architecture design, spec/PR audit, multi-doc synthesis (read-only) | `cloud` | `<= 2` (shared total `<= 3`) | `<= 4` | Gemini Web (`4 Neon Max` / `Carbon`) |
| Local code edits, refactoring, docs/config generation, isolated unit tests (`pytest` / `vitest` / `cargo test`) | `desktop` (`app 子代理`) | `<= 2` (shared total `<= 3`) | `<= 4` | macOS `Gemini.app` (Seatbelt sandbox) |
| Local TCP server binding, DB integration tests, `git push`, credential operations, final merge gate | `host` (self) | N/A | N/A | Do NOT delegate to `desktop`; execute on host |

> **Account Safety Default (Fail-Closed)**: Assume Web and Desktop share the **same Google account** unless explicitly verified otherwise. Keep combined in-flight concurrency `<= 3` (`single_account`, stagger `1.5s / 3.0s`) to stay safely below Google rate-limit/risk-control thresholds. Unlock `4+4` ONLY via `--account-topology dual_account` with distinct account hashes. Any `429`/`8`/`1030`/`1037`/`1087`/`RESOURCE_EXHAUSTED` signal immediately throttles concurrency to `1`.

## 2. Mandatory Safety Redlines (Abort Immediately on Violation)

1. **Zero Nesting (防套娃红线)**: Never instruct any `cloud` or `desktop` subagent to invoke `gemini-subagent`, `geminidock`, `agx`, `gemini-app-run`, or any recursive MCP subagent. Every delegated worker is strictly a leaf executor.
2. **Strict Directory Isolation (目录隔离红线)**:
   - Never mount `$HOME`, `/`, `/Applications`, `/tmp`, or iCloud / Dropbox / NAS sync folders for `desktop` tasks.
   - Every `desktop` task MUST target a Git-tracked project subdirectory.
   - When dispatching concurrent `desktop` (`app 子代理`) tasks, enforce strictly disjoint file leases inside the mounted repository (validated automatically by `LeaseConflictDetector`) or use independent `git clone` directories (avoid `git worktree` whose `.git` file points outside the macOS Seatbelt mount tree). Concurrent writes to overlapping paths are strictly prohibited.
3. **Zero Secret Exfiltration (隐私与密钥红线)**: Never include `.env` files, private keys, API tokens, `cookie.txt`, real usernames/emails, or customer PII in prompts or mounted task briefs.
4. **Model Fidelity Gate (`model_actual`)**: Always inspect `model_actual` in Cloud responses. If a silent downgrade occurs on a critical audit task, report the mismatch explicitly instead of treating the output as full-strength verification.

## 3. Standard 4+4 Hybrid Orchestration Workflow

### Step 1: Pre-Flight Auth & Health Check
Connect your browser (Google Chrome default, Ego Lite recommended, or `--clipboard` on any OS/browser) and verify diagnostics before batch dispatch:
```bash
gemini-subagent login
gemini-subagent doctor --json
```

### Step 2: Bind Workspace & Isolate Concurrent Desktop Slots
Bind your repository once via `gemini-subagent bind-folder --dir /path/to/your-project` (interactive guided binding). For concurrent Desktop edits, split work into **disjoint file leases** inside the same mounted repository (enforced by `LeaseConflictDetector`) or use self-contained `git clone --local` directories so macOS Seatbelt never hits an out-of-tree `.git` pointer.

### Step 3: Dispatch Up to 4 Cloud + 4 Desktop Tasks
- Provide self-contained briefs with exact file leases, acceptance commands, and explicit non-overlap rules.
- Keep `cloud` tasks strictly read-only.
- Keep `desktop` tasks scoped to their assigned worktree and `.venv`.

```bash
# Default single-account safe mode (clamped automatically to <=3 total in-flight)
gemini-subagent fanout \
  --spec ./tasks_manifest.json \
  --account-topology single_account \
  --policy wave_schedule \
  --repo /path/to/your-project \
  --json
```

### Step 4: Host Verification & Merge Gate
Once `kqueue` wakeup signals completion:
1. Inspect `git status` and `git diff` in each worktree on the host.
2. Run host-level integration tests (including TCP-bound services or cross-module builds blocked by Seatbelt).
3. Merge verified commits into the target branch and remove temporary worktrees (`git worktree remove`).

## 4. Fallback & Recovery Protocol

- **Cloud `1061` / Auth Error**: Allow one automatic Chrome/Ego/CDP self-heal retry. If it persists, halt Cloud dispatch and run `gemini-subagent login` (default Chrome, `--browser ego` for Ego Lite, `--launch-chrome-cdp` on Windows Chrome v20, or `--clipboard` from any browser) to refresh `$HOME/.config/gemini-subagent/cookie.txt` (`chmod 600`).
- **Desktop Seatbelt Boundary Error**: If a test fails with `Operation not permitted` (local TCP bind or out-of-tree access), stop retrying in `desktop`, pull the diff back, and complete verification on the host.
- **Desktop Zero-Focus-Steal Reuse & Bulk Cleanup**: Completed Desktop slots return immediately to the reusable idle pool (`RESERVE_SECONDS = 0`, 60s non-blocking soft cooldown) so normal `dispatch_mode=reuse` runs with **0ms foreground/keyboard focus steal**. Evicted overflow slots are automatically deleted from `Gemini.app` in the background (`GEMINI_APP_RUN_AUTO_DELETE_EXCESS=1`), and you can bulk-delete today's non-reused/throwaway automated conversations anytime via `gemini-subagent cleanup --today --keep 4 --json` (or `--keep 0` to clear all idle tracked slots while strictly protecting active busy tasks and personal human chats).
- **Desktop AX Timeout (macOS Only)**: Restart the AX helper daemon (`pkill -f "gemini-ax-helper daemon"` then re-run `gemini-subagent doctor --deep`); on Windows/Linux (`ERR_DESKTOP_MACOS_ONLY`), route read-only work to `cloud` and execute local edits on host.
