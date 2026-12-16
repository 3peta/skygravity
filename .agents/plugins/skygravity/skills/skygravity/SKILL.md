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
- **`sky_stop`**: Instantly halt active SkyGravity automation and release physical inputs.

## Field Best Practices

- **Reduce `sky_observe` context size**: On large web pages, pass `interactive_only=True` or `filter_text="..."` / `max_nodes=80` to `sky_observe` to prevent context offloading while keeping all `#e_...` SceneGraph IDs active.
- **Current-tab browser navigation**: Use `navigate "https://..."` in `sky_act` instead of `open_app` to navigate inside the current browser tab without spawning duplicate tabs.
- **Prevent focus stealing in `drive` mode**: Always pass `expected_app="chrome"` (or the target app/window via `expected_window="..."`) to `sky_act` when using `mode="drive"` so human focus is never stolen if the user switches windows.
- **Cursorless Tier 0.5 CDP execution**: Launch Chrome/Edge with `--remote-debugging-port=9222` when possible so DOM reads, `navigate`, clicks, and CJK text fills run 100% cursorlessly via Tier 0.5 CDP.

