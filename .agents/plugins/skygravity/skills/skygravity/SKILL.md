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

- **`sky_observe`**: Capture the current desktop UI hierarchy (or a specific background CDP tab via `tab_id`), compute semantic SceneGraph nodes (`#e_...`), and take a perceptual snapshot.
- **`sky_diff`**: Compare the latest SceneGraph revision against the previous revision (or per-tab deltas via `tab_id`).
- **`sky_act`**: Execute atomic or multi-step actions (click, type, scroll, fill, navigate) targeting stable `#e_...` element IDs, or target a background CDP tab via `tab_id`.
- **`sky_tabs`**: List, open, close, or run concurrent parallel workflows (`action="batch_parallel"`) across background CDP browser tabs without stealing OS focus.
- **`sky_guide`**: Provide interactive voice/visual guidance and highlights without mutating state.
- **`sky_check`**: Perform closed-loop verification (JSON delta or perceptual pixel diff) after action execution.
- **`sky_stop`**: Instantly halt active SkyGravity automation and release physical inputs.

## Field Best Practices

- **Reduce `sky_observe` context size**: On large web pages, pass `interactive_only=True` or `filter_text="..."` / `max_nodes=80` to `sky_observe` to prevent context offloading while keeping all `#e_...` SceneGraph IDs active.
- **Current-tab browser navigation**: Use `navigate "https://..."` in `sky_act` instead of `open_app` to navigate inside the current browser tab without spawning duplicate tabs.
- **Parallel background CDP tabs**: Use `sky_tabs` (`list`, `open`, `close`, `batch_parallel`) or pass `tab_id` to `sky_observe` / `sky_diff` / `sky_act` to operate on multiple background tabs concurrently via isolated `TabSession`s and full `SafetyGate` checks without stealing active focus.
- **Prevent focus stealing in `drive` mode**: Always pass `expected_app="chrome"` (or the target app/window via `expected_window="..."`) to `sky_act` when using `mode="drive"` so human focus is never stolen if the user switches windows.
- **Cursorless Tier 0.5 CDP execution**: Launch Chrome/Edge with `--remote-debugging-port=9222` when possible so DOM reads, `navigate`, clicks, and CJK text fills run 100% cursorlessly via Tier 0.5 CDP.

