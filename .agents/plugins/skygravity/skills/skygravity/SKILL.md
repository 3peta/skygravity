---
name: skygravity
description: Gemini 4 Live + UI Scene Graph desktop companion and MCP server for macOS, Windows, and Omarchy Linux.
---

# SkyGravity Skill

SkyGravity is a Gemini 4 Live and UI Scene Graph desktop companion and MCP server that provides reliable OS automation, visual perception, and voice-guided assistance across macOS, Windows, and Omarchy Linux. It uses `gemini-decision-2` as the default zero-output-token decision model.

## Quick Start & Diagnostics

Run diagnostics to ensure OS accessibility permissions and API configuration are correct:
```bash
skygravity doctor --json
```

Print MCP server configuration:
```bash
skygravity mcp --print-config
```

## Core Tools & Commands

- **`sky_observe`**: Capture the current desktop UI hierarchy, compute semantic SceneGraph nodes (`#e_...`), and take a perceptual snapshot.
- **`sky_diff`**: Compare the latest SceneGraph revision against the previous revision to track UI mutations and dirty rects.
- **`sky_act`**: Execute atomic or multi-step actions (click, type, scroll, fill, navigate) targeting stable `#e_...` element IDs.
- **`sky_guide`**: Provide interactive voice/visual guidance and highlights without mutating state.
- **`sky_check`**: Perform closed-loop verification (JSON delta or perceptual pixel diff) after action execution.
- **`sky_triage`**: Pre-flight 0ms System-1 intuition check + optional fast decider routing (`single_tab` / `batch_tabs` / `multi_agent`).
- **`sky_tabs`**: Manage concurrent Chromium browser tabs and exclusive worker tab leases via CDP.
- **`sky_batch`**: Run independent read/action jobs silently in isolated temporary background tabs on managed headless Chromium.
- **`sky_feed`**: Read deduplicated visible labels across up to 8 URLs with cursor-based deltas, quotas, and confirmation gates.
- **`sky_board`**: Drive the v0.3 6-Pane Live Research Board (fixed 6 slots: blue `STANDBY` for unused, live headless Chromium streams + AI cursors + grounded `thought_line` bubbles on Slots 1–5, Lead synthesis board on Slot 6). Batch `slots[]` and `cards[]` to minimize round-trips and tokens.
- **`sky_stop`**: Instantly halt active SkyGravity automation and release physical inputs.

## Autonomous Web Research Mode Selection

Choose the right web research path automatically based on the user's goal:
- **Visual parallel research (`sky_board`)**: Use when comparing multiple sources interactively or when the user wants to watch progress. Open one batched `sky_board(action="start", query=..., slots=[...])` call to launch active workers (leaving unused slots in calm blue `STANDBY`) and one batched `sky_board(action="report", cards=[...], table_headers=..., table_rows=..., confirm_state="done")` call for Slot 6 synthesis.
- **Silent low-token lookup (`sky_batch` / `sky_feed`)**: Use for quick background label checks, polling feeds, or headless tasks where visual progress is unnecessary.

## Field Best Practices

- **Reduce `sky_observe` context size**: On large web pages, pass `interactive_only=True` or `filter_text="..."` / `max_nodes=80` to `sky_observe` to prevent context offloading while keeping all `#e_...` SceneGraph IDs active.
- **Current-tab browser navigation**: Use `navigate "https://..."` in `sky_act` instead of `open_app` to navigate inside the current browser tab without spawning duplicate tabs.
- **Prevent focus stealing in `drive` mode**: Always pass `expected_app="chrome"` (or the target app/window via `expected_window="..."`) to `sky_act` when using `mode="drive"` so human focus is never stolen if the user switches windows.
- **Cursorless Tier 0.5 CDP execution**: Launch Chrome/Edge with `--remote-debugging-port=9222` when possible so DOM reads, `navigate`, clicks, and CJK text fills run 100% cursorlessly via Tier 0.5 CDP.
