"""The "pew pew" fire path (spec R13's keyword, R7's SpokenFireSource
protocol). Backed by an AsrBackend today (spec R15) -- nothing here is
Raven-specific beyond the backend object it's handed, so a future dedicated
low-latency detector is a swap at the call site, not a change to this class.
A crash anywhere in record_and_check's cycle disables voice fire only --
mirrors VoiceWorker's crash-isolation shape so a real AudioSource/backend
failure (e.g. RavenMicrophoneSource.start() without Raven app entitlement)
cannot take gaze/click input down with it.

record_and_check(now) does its own capture and transcribe, then delegates
to check_result -- kept exactly as this class has always behaved. check_
result(result, now) is the classify/cooldown/edge half on its own, with no
audio/backend call of its own, returning whether it consumed the result as
a fire trigger -- spec R16's VoiceHostSession calls this directly against
an already-captured, already-shared AsrResult and uses the return value for
fire precedence: only when this returns False does the same result get
tried against the command grammar.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from pewpew.voice.asr import AsrBackend, AsrResult, AsrStatus
from pewpew.voice.audio import AudioSource

_PEW_PEW = "pew pew"


class RavenSpokenFireSource:
    def __init__(
        self,
        backend: AsrBackend,
        audio: AudioSource,
        *,
        cooldown_s: float = 1.0,
        listen_window_s: float = 0.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._backend = backend
        self._audio = audio
        self._cooldown_s = cooldown_s
        self._listen_window_s = listen_window_s
        self._sleep = sleep
        self._edge = False
        self._last_fire: float | None = None
        self.disabled = False

    def record_and_check(self, now: float) -> None:
        if self.disabled:
            return
        try:
            self._audio.start()
            if self._listen_window_s > 0:
                self._sleep(self._listen_window_s)
            clip = self._audio.stop()
            result = self._backend.transcribe(clip)
        except Exception:
            self.disabled = True
            self._edge = False
            return
        self.check_result(result, now)

    def check_result(self, result: AsrResult, now: float) -> bool:
        if self.disabled:
            return False
        try:
            if result.status is not AsrStatus.TRANSCRIPT:
                return False
            if result.text.strip().lower() != _PEW_PEW:
                return False
            if self._last_fire is not None and now - self._last_fire < self._cooldown_s:
                return False
            self._last_fire = now
            self._edge = True
            return True
        except Exception:
            self.disabled = True
            self._edge = False
            return False

    def spoken_fire_edge(self) -> bool:
        if self.disabled:
            return False
        edge = self._edge
        self._edge = False
        return edge
