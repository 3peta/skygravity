"""Deterministic line-command parser for SkyGravity (`click #e_id`, `click @"label"`, `fill #e_id "text"`, etc.)."""

from __future__ import annotations

import re
import shlex
from typing import Sequence

from .contracts import Command, DRAW_VERBS

_ID_TOKEN = re.compile(r"^#([A-Za-z0-9_.:-]+)$")
_QUERY_TOKEN = re.compile(r'^@(.+)$')

VERB_ALIASES: dict[str, str] = {
    "tap": "click",
    "left_click": "click",
    "double_click": "double",
    "dblclick": "double",
    "hover": "move",
    "set_value": "fill",
    "input": "fill",
    "key": "press",
    "hotkey": "press",
    "open": "open_app",
    "sleep": "wait",
    "open_tab": "new_tab",
    "tab_new": "new_tab",
    "select_tab": "switch_tab",
    "tab": "switch_tab",
    "tab_close": "close_tab",
    "tabs": "list_tabs",
}


class CommandParseError(ValueError):
    """Raised when a command line violates the SkyGravity action grammar."""


def _parse_target(token: str) -> tuple[str | None, str | None]:
    """Parse `#e_id` (stable SceneGraph node ID) or `@"Search button"` / `@Search`."""
    token = token.strip()
    m_id = _ID_TOKEN.match(token)
    if m_id:
        return (m_id.group(1), None)
    if token.startswith("@"):
        inner = token[1:].strip()
        if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in {'"', "'"}:
            inner = inner[1:-1]
        if not inner:
            raise CommandParseError("Empty @target description")
        return (None, inner)
    raise CommandParseError(
        f"Target {token!r} must be a stable SceneGraph ID (#e_...) or semantic query (@\"...\"); raw pixel coordinates are forbidden"
    )


def _split_tokens(line: str) -> list[str]:
    """Split command preserving `@"quoted target"` as a single token."""
    # Convert @"..." into "@..." temporarily or parse via shlex with quotes preserved
    lexer = shlex.shlex(line, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError as exc:
        raise CommandParseError(f"Malformed quotes in command {line!r}: {exc}") from exc


def parse_command_line(line: str) -> Command:
    """Parse a single SkyGravity DSL command line into a validated Command.

    Supported examples:
      - `click #e_save`
      - `click @"Save button"`
      - `double #e_file`
      - `focus #e_title`
      - `fill #e_title "Hello world"`
      - `type "Hello world"`
      - `press cmd+s` / `press enter`
      - `scroll #e_list 0 -5`
      - `wait 300`
      - `open_app "Calculator"`
      - `navigate "https://example.com"`
      - `new_tab "https://example.com"` / `new_tab --bg "https://example.com"`
      - `switch_tab tab_id` / `switch_tab @"GitHub"`
      - `close_tab` / `close_tab tab_id`
      - `list_tabs`
      - `circle #e_pub 32`
      - `label #e_pub "Click here to publish"`
      - `step 1 #e_title "Enter title"`
      - `clear`
      - `say "Ready"`
    """
    cleaned = (line or "").strip()
    if not cleaned:
        raise CommandParseError("Empty command line")
    # Strip optional markdown list prefix if emitted by a model (`- click #e_1`)
    cleaned = re.sub(r"^(?:[-*•]+\s+|\d+[.)]\s+)", "", cleaned).strip()
    if cleaned.startswith("`") and cleaned.endswith("`") and len(cleaned) > 2:
        cleaned = cleaned[1:-1].strip()

    tokens = _split_tokens(cleaned)
    if not tokens:
        raise CommandParseError("Empty command line")

    raw_verb = tokens[0].lower()
    verb = VERB_ALIASES.get(raw_verb, raw_verb)
    rest = tokens[1:]

    if verb in {"clear", "list_tabs"}:
        return Command(verb=verb, raw=cleaned)

    if verb == "new_tab":
        background = False
        url_parts: list[str] = []
        for tok in rest:
            if tok in {"--bg", "--background"}:
                background = True
            else:
                url_parts.append(tok)
        url_arg = " ".join(url_parts).strip()
        meta = {"background": True} if background else {}
        return Command(verb="new_tab", text=url_arg or None, raw=cleaned, meta=meta)

    if verb == "switch_tab":
        if not rest:
            raise CommandParseError('switch_tab requires a tab_id, index, or @"query"')
        ref = " ".join(rest).strip()
        if ref.startswith("@"):
            inner = ref[1:].strip()
            if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in {'"', "'"}:
                inner = inner[1:-1]
            if not inner:
                raise CommandParseError("Empty @query for switch_tab")
            return Command(verb="switch_tab", target_query=inner, text=inner, raw=cleaned)
        if ref.startswith("#"):
            ref = ref[1:]
        return Command(verb="switch_tab", text=ref, raw=cleaned)

    if verb == "close_tab":
        if not rest:
            return Command(verb="close_tab", raw=cleaned)
        ref = " ".join(rest).strip()
        if ref.startswith("@"):
            inner = ref[1:].strip()
            if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in {'"', "'"}:
                inner = inner[1:-1]
            if not inner:
                raise CommandParseError("Empty @query for close_tab")
            return Command(verb="close_tab", target_query=inner, text=inner, raw=cleaned)
        if ref.startswith("#"):
            ref = ref[1:]
        return Command(verb="close_tab", text=ref, raw=cleaned)

    if verb in {"click", "double", "move", "focus"}:
        if len(rest) != 1:
            raise CommandParseError(f"{verb} requires exactly 1 target (#id or @\"query\"), got {len(rest)}")
        tid, tq = _parse_target(rest[0])
        return Command(verb=verb, target_id=tid, target_query=tq, raw=cleaned)

    if verb == "fill":
        if len(rest) < 2:
            raise CommandParseError('fill requires target and text: fill #id "text"')
        tid, tq = _parse_target(rest[0])
        text = " ".join(rest[1:])
        return Command(verb="fill", target_id=tid, target_query=tq, text=text, raw=cleaned)

    if verb in {"type", "say", "open_app", "navigate"}:
        if not rest:
            raise CommandParseError(f"{verb} requires a text argument")
        return Command(verb=verb, text=" ".join(rest), raw=cleaned)

    if verb == "press":
        if len(rest) != 1:
            raise CommandParseError("press requires a key or chord (e.g. 'press enter' or 'press ctrl+s')")
        keys = tuple(k.strip().lower() for k in rest[0].split("+") if k.strip())
        if not keys:
            raise CommandParseError("press received empty key specification")
        return Command(verb="press", keys=keys, raw=cleaned)

    if verb == "scroll":
        if len(rest) == 2:
            try:
                return Command(verb="scroll", dx=int(rest[0]), dy=int(rest[1]), raw=cleaned)
            except ValueError as exc:
                raise CommandParseError("scroll dx dy must be integers") from exc
        if len(rest) == 3:
            tid, tq = _parse_target(rest[0])
            try:
                return Command(
                    verb="scroll",
                    target_id=tid,
                    target_query=tq,
                    dx=int(rest[1]),
                    dy=int(rest[2]),
                    raw=cleaned,
                )
            except ValueError as exc:
                raise CommandParseError("scroll dx dy must be integers") from exc
        raise CommandParseError("scroll syntax: scroll [#id|@\"query\"] <dx> <dy>")

    if verb == "wait":
        if len(rest) != 1:
            raise CommandParseError("wait syntax: wait <milliseconds>")
        try:
            ms = max(0, min(10_000, int(rest[0])))
        except ValueError as exc:
            raise CommandParseError("wait milliseconds must be an integer") from exc
        return Command(verb="wait", ttl_ms=ms, raw=cleaned)

    if verb == "circle":
        if len(rest) not in {1, 2}:
            raise CommandParseError("circle syntax: circle <#id|@\"query\"> [radius]")
        tid, tq = _parse_target(rest[0])
        try:
            radius = int(rest[1]) if len(rest) == 2 else 28
        except ValueError as exc:
            raise CommandParseError("circle radius must be an integer") from exc
        return Command(verb="circle", target_id=tid, target_query=tq, radius=max(8, min(400, radius)), raw=cleaned)

    if verb == "box":
        if len(rest) != 1:
            raise CommandParseError("box syntax: box <#id|@\"query\">")
        tid, tq = _parse_target(rest[0])
        return Command(verb="box", target_id=tid, target_query=tq, raw=cleaned)

    if verb == "label":
        if len(rest) < 2:
            raise CommandParseError('label syntax: label <#id|@"query"> "text"')
        tid, tq = _parse_target(rest[0])
        return Command(verb="label", target_id=tid, target_query=tq, text=" ".join(rest[1:]), raw=cleaned)

    if verb == "step":
        if len(rest) < 3:
            raise CommandParseError('step syntax: step <num> <#id|@"query"> "text"')
        try:
            num = int(rest[0])
        except ValueError as exc:
            raise CommandParseError("step number must be an integer") from exc
        tid, tq = _parse_target(rest[1])
        return Command(verb="step", step_num=num, target_id=tid, target_query=tq, text=" ".join(rest[2:]), raw=cleaned)

    if verb in DRAW_VERBS:
        raise CommandParseError(f"Unsupported draw syntax for {verb}")

    raise CommandParseError(f"Unknown command verb: {raw_verb!r}")


def parse_command_batch(lines: Sequence[str] | str, max_commands: int = 12) -> list[Command]:
    """Validate all non-empty lines; reject a batch that exceeds `max_commands`."""
    if not isinstance(lines, Sequence):
        raise CommandParseError("Commands must be supplied as text or a list of text lines")
    raw_lines = lines.splitlines() if isinstance(lines, str) else lines
    out: list[Command] = []
    for raw in raw_lines:
        if not isinstance(raw, str):
            raise CommandParseError("Each command line must be text")
        if not raw.strip():
            continue
        if len(out) >= max_commands:
            raise CommandParseError(f"Command batch exceeds {max_commands} commands; split it into smaller batches")
        out.append(parse_command_line(raw))
    return out
