"""Speculative utterance buffer preventing mid-sentence premature mutating actions."""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field

from skygravity.core.contracts import Command

ABORT_WORDS_RE = re.compile(
    r"(?:"
    r"\b(?:wait|hold\s+on|stop|cancel|never\s*mind|no,?\s+don['’]?t)\b"
    r"|(?:待って|ストップ|やめて|キャンセル|やっぱりやめ)"
    r")",
    re.IGNORECASE,
)


@dataclass(slots=True)
class UtteranceSpeculativeBuffer:
    """Buffers mutating actions until clause pause / utterance finalization or aborts on self-correction."""

    clause_pause_s: float = 0.32
    active_speech: bool = False
    partial_text: str = ""
    last_update_t: float = 0.0
    finalized: bool = False
    aborted: bool = False
    deferred_queue: list[Command] = field(default_factory=list)

    def _now(self, now: float | None) -> float:
        return time.monotonic() if now is None else float(now)

    def _is_ready(self, ts: float) -> bool:
        if self.finalized:
            return True
        if self.active_speech:
            return False
        return (ts - self.last_update_t) >= self.clause_pause_s

    def on_vad_activity(self, active: bool, now: float | None = None) -> None:
        """Update voice activity detector state and timestamp."""
        ts = self._now(now)
        self.active_speech = bool(active)
        self.last_update_t = ts

    def on_transcript(self, text: str, final: bool, now: float | None = None) -> bool:
        """Ingest a partial or final transcript; return False if an abort phrase is detected."""
        ts = self._now(now)
        self.partial_text = text
        self.last_update_t = ts
        self.finalized = bool(final)

        if self.aborted or (text and ABORT_WORDS_RE.search(text)):
            self.aborted = True
            self.deferred_queue.clear()
            return False

        return True

    def partition_commands(
        self,
        commands: Sequence[Command],
        now: float | None = None,
    ) -> tuple[list[Command], list[Command]]:
        """Partition commands into (immediate, deferred) based on live speech state."""
        ts = self._now(now)
        if self.aborted:
            self.deferred_queue.clear()
            return ([], [])

        if self._is_ready(ts):
            immediate = list(self.deferred_queue) + list(commands)
            self.deferred_queue.clear()
            return (immediate, [])

        immediate: list[Command] = []
        deferred: list[Command] = []
        for cmd in commands:
            if cmd.is_read_only_or_prep():
                immediate.append(cmd)
            else:
                self.deferred_queue.append(cmd)
                deferred.append(cmd)
        return (immediate, deferred)

    def flush_ready(self, now: float | None = None) -> list[Command]:
        """Pop and return deferred commands once clause pause or finalization is satisfied."""
        ts = self._now(now)
        if self.aborted:
            self.deferred_queue.clear()
            return []
        if not self._is_ready(ts):
            return []
        ready = list(self.deferred_queue)
        self.deferred_queue.clear()
        return ready

    def reset(self) -> None:
        """Reset all utterance tracking state for a new turn."""
        self.active_speech = False
        self.partial_text = ""
        self.last_update_t = 0.0
        self.finalized = False
        self.aborted = False
        self.deferred_queue.clear()
