"""Assemble Deepgram transcript events into complete caller turns.

Deepgram sends interim results, then ``is_final`` segments; ``speech_final`` marks the
endpoint (pause detected). One spoken turn can contain several ``is_final`` segments,
so segments are accumulated and committed together on ``speech_final``.
``UtteranceEnd`` is the fallback when no ``speech_final`` arrives (noisy audio).
After a commit the buffer is empty, so a later duplicate endpoint commits nothing.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class AssemblerOutput:
    caption: str | None = None      # live caption (interim, not committed)
    utterance: str | None = None    # complete caller turn to answer


class UtteranceAssembler:
    def __init__(self, max_chars: int = 600) -> None:
        self._parts: list[str] = []
        self._pending_interim = ""
        self._max = max_chars

    @property
    def has_pending(self) -> bool:
        return bool(self._parts or self._pending_interim)

    def on_transcript(self, text: str, *, is_final: bool, speech_final: bool) -> AssemblerOutput:
        t = (text or "").strip()
        if not is_final:
            self._pending_interim = t
            caption = " ".join([*self._parts, t]).strip()
            return AssemblerOutput(caption=caption or None)
        self._pending_interim = ""
        if t:
            self._parts.append(t)
        joined = " ".join(self._parts)
        if speech_final or len(joined) >= self._max:
            return AssemblerOutput(caption=joined or None, utterance=self._commit())
        return AssemblerOutput(caption=joined or None)

    def on_utterance_end(self) -> str | None:
        # Words still only interim: the final segment is on its way; do not cut it off.
        if self._pending_interim:
            return None
        return self._commit()

    def reset(self) -> None:
        self._parts.clear()
        self._pending_interim = ""

    def _commit(self) -> str | None:
        text = " ".join(self._parts).strip()[: self._max]
        self._parts.clear()
        return text or None
