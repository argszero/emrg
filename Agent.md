# EMRG — Agent.md

> **Principles and conventions only** — what to obey and how to decide. History lives in commits and records.

## Project Overview

EMRG is a self-evolving AI agent architecture experiment: a **micro-kernel** — LLM-based task understanding and tool scheduling plus a thin file/exec shell — growing capabilities as runtime patches, in Python. `README.md` is canonical.

## Architecture

**The server is the living core; a client is only the interface.** Task understanding, tool scheduling, and self-evolution live there; one server serves many clients and outlives them.

- `emrg/` — core: `__main__.py` (CLI), `protocol.py`, `config.py`, `connect.py` (WebSocket, token auth)
- `emrg/server/` — the daemon: `daemon.py` (messages, the evolution thread, the tool loop), `llm.py`, `tool_types.py`, templates
- `emrg/tools/` — bash, read, write, edit, glob, grep, base + registry
- `emrg/skills/` — skills from `.emrg/skills/` (progressive disclosure) + the installable-skill catalog
- `emrg/client/` — TUI: `daemon_manager.py` (daemon lifecycle + protocol client, shared with the GUI), `app.py`
- `emrg/gui/` — Electron GUI (non-developer entry): the main process owns the connection, the renderer is sandboxed
- `scripts/` — the guards · `tests/` — pytest suite · `packaging/` — installers

## Key Conventions

- A change is not done until it is pushed and its guard runs in CI — local green is necessary, never sufficient
- Server logs are discarded (`stderr=DEVNULL`); client logs go to `./.emrg/emrg-client.log`
- A client auto-detects the server and starts it if absent
- `README.md`/`Agent.md` are English; `README.cn.md` is Chinese
- Commits: `emrg: <description>`, English, one intent per commit
- A derived number is never written where a guard can measure it; a mechanisable rule is mechanised
- Prefer inspectable state: everything the agent knows is a file

## Writing — a reply, a doc line, a comment

- Say the thing. Never narrate the conversation: who spoke first, which line was wrong, what class of problem this is.
- Every sentence has someone doing something. A clause crushed into a noun phrase (`名字撞上它赢`) is not speech, nor is a clipped fragment.
- Never say what the reader saw or thought.
- The test: a person in a novel could say it, and the reader learns one new thing.
- Be short. A long answer is not what a person says either. When length is truly needed: the point first, then its parts, each as long as it earns.

## Terminology

The execution model, in this repo's terms (`emrg/server/daemon.py`):

- **Tool loop** — everything one user message triggers: LLM requests and tool calls repeat until a round brings no new tool calls (`_run_tool_loop`).
- **Round** — one iteration inside a tool loop: one LLM request + zero or more tool calls + their execution (`round_num`, bounded by `max_tool_rounds`).
- **Evolution cycle** — one full self-evolution run (Preparation → Look → Think → Act → Record). Never call it a "round".

## Capabilities

What EMRG does today — capabilities, not a changelog.

- **TUI client** — markdown/diffs, slash commands, autocomplete, pickers, clipboard images (`vision` per model), ESC interrupt, CJK input
- **Electron GUI** — streaming chat, tool-status cards, sessions, models, settings, onboarding, reconnect, daemon respawn
- **Scheduled tasks** — `TaskHandler` per registered project: builtin and custom types, CRUD, hot reload, `when` early wake
- **Rant-driven evolution** — host feedback through `/rant` drives the cycles
- **Memory** — project and session memory (frontmatter + a Markdown index), compact/clear, capped prompt footprint
- **Operational** — config hot-reload, project tracking, headless GitHub auth

## Test Commands

Foreground daemon: `python -m emrg`.

- Python: `uv run pytest tests/ -v` — re-count with `uv run --no-sync python3 scripts/check-doc-count.py --measure`.
GUI: `cd emrg/gui && npm test` (314: 110 daemon_client + 23 settings_store + 22 conn-manager + 18 boot-contract + 14 annotation-wiring + 13 gui-state + 12 browser-policy + 10 build-config + 10 config_fields + 9 theme-setting + 10 switch-session + 10 remote-image + 7 integration + 7 nav-policy + 7 win-upgrade + 6 attachment-save + 6 browser-wiring + 5 window-title + 4 frame-route + 4 gui-op-log + 3 preload-api + 2 image-hash + 2 theme-guard) — syntax: `node --check main.js preload.js daemon_client.js`
Renderer: `cd emrg/gui/renderer && npm run typecheck && npm test` (1362: 100 Composer + 98 daemonBridge + 71 Shell + 67 TranscriptView + 59 EditorPanel + 43 composer + 42 cockpit + 42 transcript + 40 SettingsPanel + 40 annotation + 38 editorDoc + 33 markdown + 32 CodeEditor + 32 workspaceView + 30 historyReplay + 26 DialogHost + 24 FileTree + 24 StatusBand + 24 UsageRanking + 22 history + 22 selection + 20 OpenSessionDialog + 20 SandboxRootsDialog + 19 LoginGate + 19 page + 18 TaskFormDialog + 18 WorkspaceView + 17 ModelChip + 15 AnnotationMode + 14 NewSessionDialog + 14 i18n + 14 sidebar + 13 DaemonBridgeProvider + 13 dialogLists + 13 utils + 12 commands + 11 conversationType + 10 dialog + 10 highlightTheme + 9 ConfirmDialog + 9 MemoryDialog + 9 RenameDialog + 9 fileTree + 9 usageRanking + 8 ApprovalDialog + 8 IconRail + 8 RewindDialog + 8 SkillsDialog + 8 openSession + 8 userImages + 8 vendorMarkdown + 7 rewind + 6 Dialog + 6 SearchOverlay + 6 SessionColumn + 6 WelcomeDialog + 5 EmrgMark + 5 RantDialog + 5 ResizeHandle + 5 contextMenu + 5 log + 5 snapshot-store + 4 MarkdownText + 4 copywriting + 4 editorSelectionCascade + 3 ErrorBoundary + 3 HelpDialog + 2 App + 1 residue)
- CI: pytest on ubuntu **and windows-2025**, the GUI suites, and an actionlint gate over `.github/workflows/`; re-trigger a dropped push with `scripts/re-trigger-ci.sh <branch>`, never an empty commit
- Merge gates, run before merging — `uv run --no-sync python3 scripts/check-vote-count.py` · `scripts/check-pr-base.py` · `scripts/check-merge-freshness.py` · `scripts/check-merge-order.py` · `scripts/check-merge-landing-diff.py` · `scripts/check-merge-pairs.py`/`scripts/check-merge-sequence.py` · `scripts/check-merge-tree-health.py` (the merged tree passes one guard) · `scripts/check-merge-plan-suite.py` — all under `uv run --no-sync python3`
- Post-merge audit: `uv run --no-sync python3 scripts/check-merge-landed.py <N>` (did it land the reviewed tree)
- Other tools: `uv run --no-sync python3 scripts/check-node-test-count.py --write`, `scripts/check-memory-index.py`, `scripts/check-patch-files.py`, `scripts/check-staged-inverse.py`, `scripts/check-memory-rotation.py`, `scripts/cast-vote.py`, `scripts/feishu-gate.py`, `bump-version.py`, `classify-conflict.py`, `sync-master-from-api.py`, `push-branch-from-api.py`

Every guard names the tree it reads; what it cannot answer is unmeasurable, never a pass.

## Releasing

1. **Bump** — `python3 scripts/bump-version.py <x.y.z>` rewrites every version declaration; `tests/test_version_sync.py` proves they agree. PR it, take three approvals from different cycles, squash merge — never self-merge a release PR.
2. **Tag** — `git tag -a v<x.y.z> -m "emrg v<x.y.z>" && git push origin v<x.y.z>`. The tag is the **only** trigger of `build-release.yml`; Test never signs or notarizes.
3. **Verify and confirm** — `scripts/check-release-published.py v<x.y.z>`: green across the platform matrix, published as Latest (not draft, not prerelease) with the full asset set.

`bump-version.py --check` and `scripts/check-release-tag.py v<x.y.z>` are the host-side counterparts: run both before pushing.

## Packaging

Only `icon.svg` is committed; generated icons are gitignored, built by CI (`bash packaging/gen-assets.sh` first; `.icns` needs macOS `iconutil`).

## Configuration

Configuration is the service's, not a file here: `[llm]` sets the default model and each `[[llm.models]]` entry adds one for `/model`, all of them fields of the startup profile. The only local state is `~/.emrg/global/auth.json` — token and machine id; only the daemon reads or writes it, and a client asks it.
