"""Owns the audio/backend/grammar cycle and feeds Action into the existing,
unmodified ActionRouter. A crash anywhere in this cycle disables voice only
-- click, gaze, and Enter/P pause are never touched (mirrors the
crash-isolation shape in src/pewpew/host_widget.py). Fire is deliberately
not handled here -- see src/pewpew/voice/fire_source.py's integration note.

record_and_dispatch(now) does its own capture (audio.start/stop) and
transcribe, then delegates to dispatch_result -- kept exactly as VoiceWorker
has always behaved, for any caller that wants a single self-contained call.
dispatch_result(result) is the classify-and-route half on its own, with no
audio/backend call of its own -- spec R16's VoiceHostSession calls this
directly against an already-captured, already-shared AsrResult, so a single
microphone recording can be tried against both the fire keyword and the
command grammar without capturing or transcribing twice.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from pewpew.input.actions import ActionRouter
from pewpew.voice.asr import AsrBackend, AsrResult, AsrStatus
from pewpew.voice.audio import AudioSource
from pewpew.voice.grammar import _PULSE_ACTIONS, match_command

# A misconfigured/broken backend (missing API key, raven_framework import
# failure) latches AsrStatus.LOCAL_ERROR forever -- see raven_backend.py's
# tri-state boundary (spec R15). That's indistinguishable from a quiet room
# to match_command (both resolve to "no command"), so this worker tracks
# *consecutive* LOCAL_ERROR cycles itself and disables rather than silently
# no-opping forever. Any TRANSCRIPT or EMPTY_OR_FAILURE result resets the
# counter -- only a stuck run of LOCAL_ERROR indicates a misconfiguration
# rather than one-off flakiness.
_LOCAL_ERROR_DISABLE_THRESHOLD = 5


class VoiceWorker:
    def __init__(
        self,
        audio: AudioSource,
        backend: AsrBackend,
        router: ActionRouter,
        *,
        listen_window_s: float = 0.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._audio = audio
        self._backend = backend
        self._router = router
        self._listen_window_s = listen_window_s
        self._sleep = sleep
        self.disabled = False
        self._consecutive_local_errors = 0

    def record_and_dispatch(self, now: float) -> None:
        # `now` is accepted and unused -- kept for signature symmetry with
        # RavenSpokenFireSource.record_and_check(now), per the plan (both are
        # driven from the same host tick).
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
            return
        self.dispatch_result(result)

    def dispatch_result(self, result: AsrResult) -> None:
        if self.disabled:
            return
        try:
            if result.status is AsrStatus.LOCAL_ERROR:
                self._consecutive_local_errors += 1
                if self._consecutive_local_errors >= _LOCAL_ERROR_DISABLE_THRESHOLD:
                    self.disabled = True
                return
            self._consecutive_local_errors = 0
            action = match_command(result)
            if action is not None:
                if action in _PULSE_ACTIONS:
                    self._router.pulse(action)
                else:
                    self._router.discrete(action)
        except Exception:
            self.disabled = True
