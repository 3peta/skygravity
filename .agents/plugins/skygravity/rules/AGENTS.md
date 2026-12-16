# SkyGravity Operational Guardrails (AGENTS.md)

- Prefer Tier 0 direct CLI/API tools over GUI clicks whenever a direct tool exists.
- Prefer `background` mode over `drive` mode so the user's physical cursor and keyboard are untouched.
- Act via stable `SceneGraph` `#e_...` IDs obtained from `sky_observe` or `sky_diff`.
- Never attempt to bypass human confirmation gates or safety checks.
- Verify actions using closed-loop checks (`sky_check`) before declaring success.
