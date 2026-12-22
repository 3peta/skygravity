# SkyGravity Operational Guardrails (AGENTS.md)

- Prefer Tier 0 direct CLI/API tools over GUI clicks whenever a direct tool exists.
- Prefer `background` mode over `drive` mode so the user's physical cursor and keyboard are untouched.
- Launch Chrome/Edge with `--remote-debugging-port=9222` when possible for 100% cursorless Tier 0.5 CDP DOM execution.
- Use `sky_observe(interactive_only=True)` or `filter_text="..."` / `max_nodes=80` on large web pages to avoid context offloading.
- Use `navigate "https://..."` instead of `open_app` to navigate in the current browser tab without spawning duplicate tabs.
- Pass `expected_app` / `expected_window` to `sky_act` whenever using `mode="drive"` so human focus is never stolen if the user switches windows.
- Act via stable `SceneGraph` `#e_...` IDs obtained from `sky_observe` or `sky_diff`.
- Never attempt to bypass human confirmation gates or safety checks.
- Verify actions using closed-loop checks (`sky_check`) before declaring success.
- Choose web research mode deliberately: use batched `sky_board` (`slots[]` / `cards[]`) for visual parallel multi-source research (keeping unused slots blue `STANDBY`), and silent `sky_batch` / `sky_feed` for quick headless lookups.
- Keep `thought_line` bubbles concise (<=28 chars) and strictly grounded in facts/numbers actually read from the page—never fabricate findings.
