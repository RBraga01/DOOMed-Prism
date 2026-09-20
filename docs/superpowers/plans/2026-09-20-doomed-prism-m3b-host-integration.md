# M3b Host Integration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Construct and drive `VoiceWorker`/`RavenSpokenFireSource` (shipped in M3b) from the running DOOMed Prism application, with one shared microphone/backend, one background thread doing one capture-and-transcribe per cycle, fire given precedence over command, and a full suspend/resume/close lifecycle tied to the host's existing show/hide/IPC-disconnect/shutdown events.

**Architecture:** A new `VoiceHostSession` (in `pewpew.voice`, Qt-free) owns the one real `AudioSource`/`AsrBackend` and a single daemon thread. Every loop pass captures and transcribes once, then tries the result against `RavenSpokenFireSource.check_result` (fire precedence) and, only if not consumed, `VoiceWorker.dispatch_result`. Two thread-safe, non-blocking queues carry results to the Qt main thread: a bounded `RouterCall` queue (drained into `InputPipeline`'s private `ActionRouter` via a new `voice_commands` constructor parameter) and a 1-slot coalescing fire-edge queue (fed to `InputPipeline`'s existing `spoken_fire` parameter). An epoch counter discards any capture whose result returns after a `suspend()`/`resume()`/`close()` happened mid-flight, since the in-flight network call itself cannot be cancelled.

**Tech Stack:** Python 3.10+, stdlib `threading`/`queue` only (no new dependency), pytest, the existing `pewpew.voice`/`pewpew.input` packages.

**Spec:** `docs/superpowers/specs/2026-09-05-doomed-prism-milestone-3-design.md`, ruling R16 (read the ruling in full — it is the authoritative, twice-reviewed design this plan implements; the revision note at its top explains why the first draft was replaced).

## Global Constraints

- `VoiceWorker.record_and_dispatch(now)` and `RavenSpokenFireSource.record_and_check(now)` must keep behaving exactly as they do today — every existing test in `tests/test_voice_worker.py` and `tests/test_voice_fire_source.py` must keep passing unmodified. The capture/dispatch split is purely additive (new methods alongside the existing ones).
- `listen_window_s` defaults to `0.0` on both `VoiceWorker` and `RavenSpokenFireSource` (fully backward-compatible, no real wait unless a caller asks for one).
- `ActionRouter`'s public interface and every existing `InputPipeline` method (`tick`, `toggle_pause`, `release_all`, `_guarded_send`) keep their current behavior unchanged. `InputPipeline` gains exactly one new optional constructor parameter, `voice_commands`, plus a few lines in `tick()` that drain it — nothing else about `InputPipeline` changes.
- `pewpew.voice` stays free of any Qt/PySide6 import — `VoiceHostSession` and its helpers live there with zero UI-framework coupling.
- One physical microphone owner, one background thread, one capture-and-transcribe per cycle. Fire is checked first every cycle; command is only tried when fire did not consume the result. No second thread, no lock — a single thread is the only mic owner by construction.
- The session lifecycle (created → running → suspended → closed), the epoch mechanism, the two independent per-path (fire/command) failure counters, and the non-blocking/coalescing queue semantics are load-bearing requirements from R16's review — do not simplify them away.
- Publication safety: `python scripts/check_publication_safety.py --root .` and `--root . --history` must exit 0 after every task. No credentials, no Raven Framework source, no audio/model files ever committed.
- Validation doc is `docs/validation/milestone-3b-host-integration.md` — a short doc (environment/build, spoken command, expected vs. observed action, approximate latency if easy to measure, PASS/FAIL, limitations), not a new milestone checklist/result pair. It must not claim the Prism hardware/performance gate (still PENDING per R15) is closed.

## File Structure

- **Modify** `src/pewpew/voice/worker.py` — add `VoiceWorker.dispatch_result(result: AsrResult) -> None` (the existing match/dispatch logic, now callable directly with an already-captured result); `record_and_dispatch` becomes a thin wrapper around a new capture step plus `dispatch_result`. Add `listen_window_s`/`sleep` constructor parameters.
- **Modify** `src/pewpew/voice/fire_source.py` — add `RavenSpokenFireSource.check_result(result: AsrResult, now: float) -> bool` (the existing match/cooldown/edge logic, returning whether it consumed the result); `record_and_check` becomes a thin wrapper. Add `listen_window_s`/`sleep` constructor parameters.
- **Create** `src/pewpew/voice/host_session.py` — `RouterCall`, the internal router-proxy and fire-edge queue adapters, and `VoiceHostSession` (lifecycle, epoch, the single shared capture-and-dispatch cycle, per-path failure counters).
- **Modify** `src/pewpew/input/pipeline.py` — `InputPipeline` gains `voice_commands: VoiceCommandSource | None = None`; `tick()` drains it.
- **Modify** `src/pewpew/host_widget.py` — `DoomHostWidget` constructs `VoiceHostSession` (not started) before `InputPipeline`, wires both, starts/resumes once ready, suspends on hide/IPC-disconnect/engine-end, closes first in `cleanup()`. Gains an injected `voice_session`/`voice_session_factory` parameter for tests.
- **Create** `docs/validation/milestone-3b-host-integration.md` — the short validation doc.
- **Tests:** `tests/test_voice_worker.py`, `tests/test_voice_fire_source.py` (extended, existing tests untouched), `tests/test_voice_host_session.py` (new), `tests/test_input_pipeline.py` (extended), `tests/test_host_widget_qt.py` (extended), `tests/test_validation_docs_host_integration.py` (new, light).

---

### Task 1: Capture/dispatch split and listen-window fix on `VoiceWorker` and `RavenSpokenFireSource`

**Files:**
- Modify: `src/pewpew/voice/worker.py`
- Modify: `src/pewpew/voice/fire_source.py`
- Test: `tests/test_voice_worker.py`
- Test: `tests/test_voice_fire_source.py`

**Interfaces:**
- Consumes: `pewpew.voice.asr.AsrResult`/`AsrStatus` (unchanged), `pewpew.voice.grammar.match_command`/`_PULSE_ACTIONS` (unchanged), `pewpew.voice.audio.AudioSource` protocol (unchanged).
- Produces: `VoiceWorker.dispatch_result(result: AsrResult) -> None` — classify-and-route an already-captured result, no audio/backend call of its own. `RavenSpokenFireSource.check_result(result: AsrResult, now: float) -> bool` — classify-and-cooldown-check an already-captured result, returns `True` exactly when it set the fire edge (consumed the result). Later tasks (`VoiceHostSession`) call these two methods directly, never `record_and_dispatch`/`record_and_check`.

- [ ] **Step 1: Write the failing tests for `VoiceWorker.dispatch_result`**

Add to `tests/test_voice_worker.py`:

```python
def test_dispatch_result_matches_and_routes_without_its_own_capture() -> None:
    router, sent = _router()
    worker = VoiceWorker(FakeAudioSource(b"unused"), FakeAsrBackend(), router)

    worker.dispatch_result(AsrResult(AsrStatus.TRANSCRIPT, "pause"))

    assert sent == [Message.discrete(int(Action.PAUSE))]


def test_record_and_dispatch_still_captures_then_delegates_to_dispatch_result() -> None:
    router, sent = _router()
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pause")])
    audio = FakeAudioSource(b"clip")
    worker = VoiceWorker(audio, backend, router)

    worker.record_and_dispatch(0.0)

    assert sent == [Message.discrete(int(Action.PAUSE))]
    assert audio.started is True and audio.stopped is True
    assert backend.calls == [b"clip"]


def test_dispatch_result_disabled_is_a_noop() -> None:
    router, sent = _router()
    worker = VoiceWorker(FakeAudioSource(b"unused"), FakeAsrBackend(), router)
    worker.disabled = True

    worker.dispatch_result(AsrResult(AsrStatus.TRANSCRIPT, "pause"))

    assert sent == []


def test_dispatch_result_isolates_a_matching_crash() -> None:
    router, sent = _router()
    worker = VoiceWorker(FakeAudioSource(b"unused"), FakeAsrBackend(), router)
    worker._router = None  # forces an AttributeError inside dispatch_result's own try

    worker.dispatch_result(AsrResult(AsrStatus.TRANSCRIPT, "pause"))  # must not raise

    assert worker.disabled is True


def test_listen_window_waits_between_start_and_stop_when_positive() -> None:
    waits: list[float] = []
    router, sent = _router()
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pause")])
    worker = VoiceWorker(
        FakeAudioSource(b"clip"), backend, router,
        listen_window_s=3.0, sleep=waits.append,
    )

    worker.record_and_dispatch(0.0)

    assert waits == [3.0]


def test_listen_window_zero_default_never_sleeps() -> None:
    waits: list[float] = []
    router, sent = _router()
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pause")])
    worker = VoiceWorker(FakeAudioSource(b"clip"), backend, router, sleep=waits.append)

    worker.record_and_dispatch(0.0)

    assert waits == []
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_voice_worker.py -v`
Expected: FAIL — `dispatch_result` doesn't exist yet, `listen_window_s`/`sleep` aren't accepted parameters yet.

- [ ] **Step 3: Implement the split in `src/pewpew/voice/worker.py`**

Replace the file's contents with:

```python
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
```

- [ ] **Step 4: Run the tests to verify `VoiceWorker`'s pass**

Run: `python -m pytest tests/test_voice_worker.py -v`
Expected: PASS — all tests, including every pre-existing one.

- [ ] **Step 5: Write the failing tests for `RavenSpokenFireSource.check_result`**

Add to `tests/test_voice_fire_source.py` (the file's existing top-level import line already reads `from pewpew.voice.asr import AsrResult, AsrStatus, FakeAsrBackend` — confirm it, don't duplicate it):

```python
def test_check_result_sets_the_edge_and_reports_consumed_without_its_own_capture() -> None:
    source = RavenSpokenFireSource(FakeAsrBackend(), FakeAudioSource(b"unused"))

    consumed = source.check_result(AsrResult(AsrStatus.TRANSCRIPT, "pew pew"), 0.0)

    assert consumed is True
    assert source.spoken_fire_edge() is True


def test_check_result_returns_false_and_does_not_set_the_edge_for_a_non_match() -> None:
    source = RavenSpokenFireSource(FakeAsrBackend(), FakeAudioSource(b"unused"))

    consumed = source.check_result(AsrResult(AsrStatus.TRANSCRIPT, "pause"), 0.0)

    assert consumed is False
    assert source.spoken_fire_edge() is False


def test_check_result_respects_the_cooldown_and_reports_not_consumed() -> None:
    source = RavenSpokenFireSource(FakeAsrBackend(), FakeAudioSource(b"unused"), cooldown_s=1.0)
    assert source.check_result(AsrResult(AsrStatus.TRANSCRIPT, "pew pew"), 0.0) is True
    source.spoken_fire_edge()

    consumed = source.check_result(AsrResult(AsrStatus.TRANSCRIPT, "pew pew"), 0.5)

    assert consumed is False
    assert source.spoken_fire_edge() is False


def test_check_result_disabled_returns_false() -> None:
    source = RavenSpokenFireSource(FakeAsrBackend(), FakeAudioSource(b"unused"))
    source.disabled = True

    consumed = source.check_result(AsrResult(AsrStatus.TRANSCRIPT, "pew pew"), 0.0)

    assert consumed is False
    assert source.spoken_fire_edge() is False


def test_check_result_isolates_a_matching_crash() -> None:
    source = RavenSpokenFireSource(FakeAsrBackend(), FakeAudioSource(b"unused"))
    source._cooldown_s = "not a number"  # forces a TypeError inside check_result's own try

    consumed = source.check_result(AsrResult(AsrStatus.TRANSCRIPT, "pew pew"), 0.0)

    assert consumed is False
    assert source.disabled is True


def test_record_and_check_still_captures_then_delegates_to_check_result() -> None:
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pew pew")])
    audio = FakeAudioSource(b"clip")
    source = RavenSpokenFireSource(backend, audio)

    source.record_and_check(0.0)

    assert source.spoken_fire_edge() is True
    assert audio.started is True and audio.stopped is True
    assert backend.calls == [b"clip"]


def test_fire_listen_window_waits_between_start_and_stop_when_positive() -> None:
    waits: list[float] = []
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pew pew")])
    source = RavenSpokenFireSource(
        backend, FakeAudioSource(b"clip"), listen_window_s=3.0, sleep=waits.append,
    )

    source.record_and_check(0.0)

    assert waits == [3.0]


def test_fire_listen_window_zero_default_never_sleeps() -> None:
    waits: list[float] = []
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pew pew")])
    source = RavenSpokenFireSource(backend, FakeAudioSource(b"clip"), sleep=waits.append)

    source.record_and_check(0.0)

    assert waits == []
```

- [ ] **Step 6: Run the tests to verify they fail**

Run: `python -m pytest tests/test_voice_fire_source.py -v`
Expected: FAIL — `check_result` doesn't exist yet, `listen_window_s`/`sleep` aren't accepted parameters yet.

- [ ] **Step 7: Implement the split in `src/pewpew/voice/fire_source.py`**

Replace the file's contents with:

```python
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
```

- [ ] **Step 8: Run the tests to verify they pass**

Run: `python -m pytest tests/test_voice_fire_source.py -v`
Expected: PASS — all tests, including every pre-existing one.

- [ ] **Step 9: Run the full suite and publication safety**

Run: `python -m pytest -q && python scripts/check_publication_safety.py --root . && python scripts/check_publication_safety.py --root . --history`
Expected: all green, both scans exit 0.

- [ ] **Step 10: Commit**

```bash
git add src/pewpew/voice/worker.py src/pewpew/voice/fire_source.py tests/test_voice_worker.py tests/test_voice_fire_source.py
git commit -m "feat(voice): split capture from classify/dispatch on VoiceWorker and RavenSpokenFireSource"
```

---

### Task 2: `RouterCall` and the thread-safe queue adapters

**Files:**
- Create: `src/pewpew/voice/host_session.py`
- Test: `tests/test_voice_host_session.py`

**Interfaces:**
- Consumes: `pewpew.input.actions.Action` (unchanged).
- Produces: `RouterCall` (frozen dataclass: `kind: Literal["pulse", "discrete"]`, `action: Action`). `_QueuedRouterProxy` — `.pulse(action)`/`.discrete(action)` (the only two methods `VoiceWorker` calls on its `router` parameter — confirmed by reading `dispatch_result` in Task 1), `.drain() -> list[RouterCall]`, `.clear() -> None`. `_QueuedFireEdge` — `.set() -> None`, `.spoken_fire_edge() -> bool` (satisfies `pewpew.input.fire.SpokenFireSource`'s protocol), `.clear() -> None`. Task 3 (`VoiceHostSession`) constructs and uses both; later tasks never touch them directly.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_voice_host_session.py`:

```python
from __future__ import annotations

import queue

from pewpew.input.actions import Action
from pewpew.voice.host_session import RouterCall, _QueuedFireEdge, _QueuedRouterProxy


def test_router_proxy_records_pulse_and_discrete_as_router_calls() -> None:
    proxy = _QueuedRouterProxy()

    proxy.pulse(Action.FIRE)
    proxy.discrete(Action.PAUSE)

    assert proxy.drain() == [
        RouterCall("pulse", Action.FIRE),
        RouterCall("discrete", Action.PAUSE),
    ]


def test_router_proxy_drain_empties_the_queue() -> None:
    proxy = _QueuedRouterProxy()
    proxy.pulse(Action.FIRE)

    first = proxy.drain()
    second = proxy.drain()

    assert first == [RouterCall("pulse", Action.FIRE)]
    assert second == []


def test_router_proxy_is_bounded_and_drops_on_full_without_blocking_or_raising() -> None:
    proxy = _QueuedRouterProxy(maxsize=2)
    proxy.pulse(Action.FIRE)
    proxy.pulse(Action.FIRE)

    proxy.pulse(Action.USE)  # must not block or raise -- silently dropped

    assert len(proxy.drain()) == 2


def test_router_proxy_clear_discards_everything() -> None:
    proxy = _QueuedRouterProxy()
    proxy.pulse(Action.FIRE)
    proxy.discrete(Action.PAUSE)

    proxy.clear()

    assert proxy.drain() == []


def test_fire_edge_reports_false_when_never_set() -> None:
    edge = _QueuedFireEdge()

    assert edge.spoken_fire_edge() is False


def test_fire_edge_reports_true_once_then_false() -> None:
    edge = _QueuedFireEdge()
    edge.set()

    assert edge.spoken_fire_edge() is True
    assert edge.spoken_fire_edge() is False


def test_fire_edge_coalesces_a_second_set_before_drain_without_blocking_or_raising() -> None:
    edge = _QueuedFireEdge()
    edge.set()

    edge.set()  # must not block or raise -- a pending edge already means "fire is due"

    assert edge.spoken_fire_edge() is True
    assert edge.spoken_fire_edge() is False


def test_fire_edge_clear_discards_a_pending_edge() -> None:
    edge = _QueuedFireEdge()
    edge.set()

    edge.clear()

    assert edge.spoken_fire_edge() is False
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_voice_host_session.py -v`
Expected: FAIL — `pewpew.voice.host_session` doesn't exist yet.

- [ ] **Step 3: Create `src/pewpew/voice/host_session.py`**

```python
"""VoiceHostSession: the single background thread that owns the real
microphone and ASR backend, and the thread-safe handoff to the Qt main
thread. See spec R16 (docs/superpowers/specs/2026-09-05-doomed-prism-
milestone-3-design.md) -- this module is Qt-free by design.
"""

from __future__ import annotations

import queue
from dataclasses import dataclass
from typing import Literal

from pewpew.input.actions import Action

_ROUTER_QUEUE_MAXSIZE = 8


@dataclass(frozen=True)
class RouterCall:
    kind: Literal["pulse", "discrete"]
    action: Action


class _QueuedRouterProxy:
    """Given to VoiceWorker in place of the real ActionRouter -- records
    calls as RouterCalls on a bounded, non-blocking queue instead of
    dispatching immediately. Drained by VoiceHostSession.drain_commands(),
    which InputPipeline.tick() replays onto the real, private ActionRouter.
    """

    def __init__(self, maxsize: int = _ROUTER_QUEUE_MAXSIZE) -> None:
        self._queue: queue.Queue[RouterCall] = queue.Queue(maxsize=maxsize)

    def pulse(self, action: Action) -> None:
        self._put(RouterCall("pulse", action))

    def discrete(self, action: Action) -> None:
        self._put(RouterCall("discrete", action))

    def _put(self, call: RouterCall) -> None:
        try:
            self._queue.put_nowait(call)
        except queue.Full:
            # A full queue means the Qt tick isn't draining -- a deeper
            # problem than voice. Drop rather than block the capture thread
            # or grow without bound.
            pass

    def drain(self) -> list[RouterCall]:
        calls: list[RouterCall] = []
        while True:
            try:
                calls.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return calls

    def clear(self) -> None:
        self.drain()


class _QueuedFireEdge:
    """Fed by VoiceHostSession's background thread; polled from the Qt main
    thread as InputPipeline's spoken_fire= source. 1-slot, non-blocking,
    coalescing -- a second edge before the first is drained changes nothing
    observable, so it's simply dropped rather than queued or blocking.
    """

    def __init__(self) -> None:
        self._queue: queue.Queue[bool] = queue.Queue(maxsize=1)

    def set(self) -> None:
        try:
            self._queue.put_nowait(True)
        except queue.Full:
            pass

    def spoken_fire_edge(self) -> bool:
        try:
            return self._queue.get_nowait()
        except queue.Empty:
            return False

    def clear(self) -> None:
        try:
            self._queue.get_nowait()
        except queue.Empty:
            pass
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_voice_host_session.py -v`
Expected: PASS — all 8 tests.

- [ ] **Step 5: Run the full suite and publication safety**

Run: `python -m pytest -q && python scripts/check_publication_safety.py --root . && python scripts/check_publication_safety.py --root . --history`
Expected: all green, both scans exit 0.

- [ ] **Step 6: Commit**

```bash
git add src/pewpew/voice/host_session.py tests/test_voice_host_session.py
git commit -m "feat(voice): RouterCall and the thread-safe queue adapters for VoiceHostSession"
```

---

### Task 3: `VoiceHostSession` — lifecycle, epoch, shared capture cycle, per-path failure counters

**Files:**
- Modify: `src/pewpew/voice/host_session.py`
- Test: `tests/test_voice_host_session.py`

**Interfaces:**
- Consumes: `RouterCall`/`_QueuedRouterProxy`/`_QueuedFireEdge` (Task 2), `VoiceWorker.dispatch_result`/`RavenSpokenFireSource.check_result` (Task 1), `pewpew.voice.asr.AsrBackend`, `pewpew.voice.audio.AudioSource`.
- Produces: `VoiceHostSession(audio, backend, *, fire_cooldown_s=1.0, listen_window_s=3.0, clock=time.monotonic, sleep=time.sleep, thread_factory=...)`. Public surface: `start()`, `suspend()`, `resume()`, `close(timeout_s=6.0)`, `spoken_fire_edge() -> bool` (satisfies `SpokenFireSource`), `drain_commands() -> list[RouterCall]`, `disabled: bool`. Test-only surface: `_run_once(now=None)`. Task 5 (`DoomHostWidget`) constructs one instance and drives its lifecycle; `InputPipeline` (Task 4) only ever calls `spoken_fire_edge()`/`drain_commands()`.

Note on why `VoiceWorker`/`RavenSpokenFireSource` are still constructed with the real `audio`/`backend` even though `VoiceHostSession` never calls their `record_and_dispatch`/`record_and_check` wrappers: those two instances still need their own internal state (cooldown timestamp, the `disabled` flag, the consecutive-`LOCAL_ERROR` counter) to live somewhere, and constructing them normally is the simplest way to get that — `VoiceHostSession`'s own loop calls `dispatch_result`/`check_result` directly against a result it captured itself, bypassing their capture step entirely.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_voice_host_session.py` (new imports: `import threading`, `import time`, `from pewpew.voice.asr import AsrResult, AsrStatus, FakeAsrBackend`, `from pewpew.voice.audio import FakeAudioSource`, `from pewpew.voice.host_session import VoiceHostSession`):

```python
def test_run_once_captures_and_transcribes_exactly_once_per_cycle() -> None:
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pause")])
    audio = FakeAudioSource(b"clip")
    session = VoiceHostSession(audio, backend, sleep=lambda s: None)

    session._run_once(0.0)

    assert backend.calls == [b"clip"]  # one capture, one transcribe -- not two


def test_run_once_dispatches_a_command_the_old_design_would_have_lost() -> None:
    # A phrase that would have been captured by a fire-only cycle under the
    # superseded alternating-cycles design is no longer lost: the one shared
    # result is tried against the command grammar too.
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pause")])
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)

    session._run_once(0.0)

    from pewpew.input.actions import Action
    from pewpew.voice.host_session import RouterCall
    assert session.drain_commands() == [RouterCall("discrete", Action.PAUSE)]


def test_run_once_gives_fire_precedence_over_command() -> None:
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pew pew")])
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)

    session._run_once(0.0)

    assert session.spoken_fire_edge() is True
    assert session.drain_commands() == []  # never tried as a command


def test_run_once_tries_command_only_when_fire_did_not_consume_the_result() -> None:
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "weapon one")])
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)

    session._run_once(0.0)

    from pewpew.input.actions import Action
    from pewpew.voice.host_session import RouterCall
    assert session.spoken_fire_edge() is False
    assert session.drain_commands() == [RouterCall("pulse", Action.WEAPON_1)]


def test_suspend_clears_both_queues_immediately() -> None:
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pause")])
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)
    session._run_once(0.0)
    assert session.drain_commands() != []  # sanity: something was queued

    backend2 = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pause")])
    session2 = VoiceHostSession(FakeAudioSource(b"clip"), backend2, sleep=lambda s: None)
    session2._run_once(0.0)
    session2.suspend()

    assert session2.drain_commands() == []
    assert session2.spoken_fire_edge() is False


def test_a_capture_that_spans_a_suspend_is_discarded_not_dispatched() -> None:
    # sleep() runs between audio.start() and audio.stop(), inside the capture
    # step -- the exact injection point to simulate a suspend() landing while
    # a capture is already in flight, before its result is ever known.
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pause")])
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend)

    def sleep_then_suspend(_seconds: float) -> None:
        session.suspend()

    session._sleep = sleep_then_suspend
    session._listen_window_s = 3.0

    session._run_once(0.0)

    assert session.drain_commands() == []
    assert session.spoken_fire_edge() is False


def test_resume_after_suspend_allows_a_fresh_cycle_to_dispatch() -> None:
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pause")])
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)
    session.suspend()
    session.resume()

    session._run_once(0.0)

    from pewpew.input.actions import Action
    from pewpew.voice.host_session import RouterCall
    assert session.drain_commands() == [RouterCall("discrete", Action.PAUSE)]


def test_fire_path_failures_do_not_reset_the_command_path_counter() -> None:
    # The superseded shared-counter design let frequent fire successes reset
    # the counter moments before a persistently failing command step, making
    # that threshold practically unreachable -- this proves the fix.
    from pewpew.voice.host_session import _FAILURE_DISABLE_THRESHOLD

    class _CommandAlwaysRaisesBackend:
        def transcribe(self, wav_bytes: bytes) -> AsrResult:
            return AsrResult(AsrStatus.TRANSCRIPT, "pause")

    session = VoiceHostSession(
        FakeAudioSource(b"clip"), _CommandAlwaysRaisesBackend(), sleep=lambda s: None,
    )
    session._worker.dispatch_result = lambda result: (_ for _ in ()).throw(RuntimeError("boom"))

    for _ in range(_FAILURE_DISABLE_THRESHOLD - 1):
        session._run_once(0.0)
        assert session.disabled is False  # fire keeps succeeding every cycle throughout

    session._run_once(0.0)

    assert session.disabled is True


def test_command_path_success_does_not_reset_the_fire_path_counter() -> None:
    from pewpew.voice.host_session import _FAILURE_DISABLE_THRESHOLD

    backend = FakeAsrBackend(
        [AsrResult(AsrStatus.TRANSCRIPT, "pause")] * _FAILURE_DISABLE_THRESHOLD
    )
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)
    session._fire.check_result = lambda result, now: (_ for _ in ()).throw(RuntimeError("boom"))

    for _ in range(_FAILURE_DISABLE_THRESHOLD - 1):
        session._run_once(0.0)
        assert session.disabled is False  # command keeps succeeding every cycle throughout

    session._run_once(0.0)

    assert session.disabled is True


def test_a_capture_failure_counts_against_both_paths() -> None:
    from pewpew.voice.host_session import _FAILURE_DISABLE_THRESHOLD

    class _RaisingBackend:
        def transcribe(self, wav_bytes: bytes) -> AsrResult:
            raise RuntimeError("boom")

    session = VoiceHostSession(FakeAudioSource(b"clip"), _RaisingBackend(), sleep=lambda s: None)

    for _ in range(_FAILURE_DISABLE_THRESHOLD - 1):
        session._run_once(0.0)

    assert session.disabled is False
    session._run_once(0.0)
    assert session.disabled is True


def test_a_real_thread_can_be_started_and_closed() -> None:
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pause")] * 50)
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)

    session.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not session.drain_commands():
        time.sleep(0.01)
    session.close(timeout_s=2.0)


def test_close_returns_within_its_bounded_timeout_while_the_backend_is_blocked() -> None:
    class _BlockingBackend:
        def __init__(self) -> None:
            self.entered = threading.Event()
            self._release = threading.Event()

        def transcribe(self, wav_bytes: bytes) -> AsrResult:
            self.entered.set()
            self._release.wait()
            return AsrResult(AsrStatus.TRANSCRIPT, "pause")

        def release(self) -> None:
            self._release.set()

    backend = _BlockingBackend()
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)
    session.start()
    assert backend.entered.wait(timeout=2.0), "thread never reached the blocked transcribe() call"

    started = time.monotonic()
    session.close(timeout_s=0.3)
    elapsed = time.monotonic() - started

    assert elapsed < 2.0  # close() returned long before the backend was ever released
    backend.release()  # let the real thread finish so the test process can exit cleanly


def test_a_late_result_after_close_is_discarded_and_never_enqueued() -> None:
    class _BlockingBackend:
        def __init__(self) -> None:
            self.entered = threading.Event()
            self._release = threading.Event()

        def transcribe(self, wav_bytes: bytes) -> AsrResult:
            self.entered.set()
            self._release.wait()
            return AsrResult(AsrStatus.TRANSCRIPT, "pause")

        def release(self) -> None:
            self._release.set()

    backend = _BlockingBackend()
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)
    session.start()
    assert backend.entered.wait(timeout=2.0)
    session.close(timeout_s=0.3)

    backend.release()  # the blocked call finally completes, long after the epoch moved on
    time.sleep(0.3)  # give the (already-stopped, but still finishing) thread a moment

    assert session.drain_commands() == []
    assert session.spoken_fire_edge() is False


def test_constructing_a_session_never_starts_a_thread() -> None:
    session = VoiceHostSession(FakeAudioSource(b"clip"), FakeAsrBackend())
    assert session._thread is None
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_voice_host_session.py -v`
Expected: FAIL — `VoiceHostSession` doesn't exist yet.

- [ ] **Step 3: Implement `VoiceHostSession`**

Append to `src/pewpew/voice/host_session.py` (after the existing `RouterCall`/`_QueuedRouterProxy`/`_QueuedFireEdge` code from Task 2 — add the new imports at the top of the file alongside the existing ones):

```python
import threading
import time
from collections.abc import Callable

from pewpew.voice.asr import AsrBackend
from pewpew.voice.audio import AudioSource
from pewpew.voice.fire_source import RavenSpokenFireSource
from pewpew.voice.worker import VoiceWorker

# Matches VoiceWorker's own _LOCAL_ERROR_DISABLE_THRESHOLD precedent exactly.
_FAILURE_DISABLE_THRESHOLD = 5
# How long the background thread sleeps between checks while suspended or
# disabled, so it stays responsive to close() without busy-spinning.
_IDLE_POLL_S = 0.1
_DEFAULT_CLOSE_TIMEOUT_S = 6.0
_DEFAULT_LISTEN_WINDOW_S = 3.0
_DEFAULT_FIRE_COOLDOWN_S = 1.0


def _default_thread_factory(target: Callable[[], None]) -> threading.Thread:
    return threading.Thread(target=target, daemon=True)


class VoiceHostSession:
    """Owns the one real AudioSource/AsrBackend and the single background
    thread that captures, transcribes, and classifies against both the fire
    keyword and the command grammar from the same result. See spec R16.
    """

    def __init__(
        self,
        audio: AudioSource,
        backend: AsrBackend,
        *,
        fire_cooldown_s: float = _DEFAULT_FIRE_COOLDOWN_S,
        listen_window_s: float = _DEFAULT_LISTEN_WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        thread_factory: Callable[[Callable[[], None]], threading.Thread] = _default_thread_factory,
    ) -> None:
        self._audio = audio
        self._backend = backend
        self._listen_window_s = listen_window_s
        self._clock = clock
        self._sleep = sleep
        self._thread_factory = thread_factory

        self._router_proxy = _QueuedRouterProxy()
        self._fire_edge = _QueuedFireEdge()
        self._fire = RavenSpokenFireSource(backend, audio, cooldown_s=fire_cooldown_s)
        self._worker = VoiceWorker(audio, backend, self._router_proxy)

        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._suspended = threading.Event()
        self._suspended.set()  # created: not capturing until start()
        self._epoch = 0
        self._closed = False
        self.disabled = False
        self._failures = {"fire": 0, "command": 0}

    # -- lifecycle --

    def start(self) -> None:
        if self._closed:
            raise RuntimeError("VoiceHostSession is closed and cannot be restarted")
        if self._thread is not None:
            return
        self._epoch += 1
        self._suspended.clear()
        self._stop_event.clear()
        self._thread = self._thread_factory(self._loop)
        self._thread.start()

    def suspend(self) -> None:
        self._suspended.set()
        self._epoch += 1
        self._router_proxy.clear()
        self._fire_edge.clear()

    def resume(self) -> None:
        if self._closed:
            raise RuntimeError("VoiceHostSession is closed and cannot be resumed")
        self._epoch += 1
        self._suspended.clear()

    def close(self, timeout_s: float = _DEFAULT_CLOSE_TIMEOUT_S) -> None:
        self._closed = True
        self._suspended.set()
        self._epoch += 1
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)

    # -- consumed from the Qt main thread --

    def spoken_fire_edge(self) -> bool:
        return self._fire_edge.spoken_fire_edge()

    def drain_commands(self) -> list[RouterCall]:
        return self._router_proxy.drain()

    # -- background thread --

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            if self._suspended.is_set() or self.disabled:
                self._stop_event.wait(_IDLE_POLL_S)
                continue
            self._run_once()

    def _run_once(self, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        epoch_at_start = self._epoch
        try:
            self._audio.start()
            if self._listen_window_s > 0:
                self._sleep(self._listen_window_s)
            clip = self._audio.stop()
            result = self._backend.transcribe(clip)
        except Exception:
            self._on_failure("fire")
            self._on_failure("command")
            return
        if epoch_at_start != self._epoch:
            return  # suspend/resume/close happened mid-capture -- discard, not a failure
        consumed = False
        try:
            consumed = self._fire.check_result(result, now)
            self._on_success("fire")
        except Exception:
            self._on_failure("fire")
        if not consumed:
            try:
                self._worker.dispatch_result(result)
                self._on_success("command")
            except Exception:
                self._on_failure("command")
        if self._fire.spoken_fire_edge():
            self._fire_edge.set()

    def _on_failure(self, path: str) -> None:
        self._failures[path] += 1
        if self._failures[path] >= _FAILURE_DISABLE_THRESHOLD:
            self.disabled = True

    def _on_success(self, path: str) -> None:
        self._failures[path] = 0
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_voice_host_session.py -v`
Expected: PASS — all tests from Task 2 and Task 3.

- [ ] **Step 5: Run the full suite and publication safety**

Run: `python -m pytest -q && python scripts/check_publication_safety.py --root . && python scripts/check_publication_safety.py --root . --history`
Expected: all green, both scans exit 0.

- [ ] **Step 6: Commit**

```bash
git add src/pewpew/voice/host_session.py tests/test_voice_host_session.py
git commit -m "feat(voice): VoiceHostSession -- lifecycle, epoch, shared capture cycle"
```

---

### Task 4: `InputPipeline` gains `voice_commands`, drained each tick

**Files:**
- Modify: `src/pewpew/input/pipeline.py`
- Test: `tests/test_input_pipeline.py`

**Interfaces:**
- Consumes: `pewpew.voice.host_session.RouterCall` (Task 2) — but only structurally (a `kind`/`action` pair); this task does not import `pewpew.voice` at all, to keep `pewpew.input` free of a dependency on `pewpew.voice` (matches how `spoken_fire` already only depends on `pewpew.input.fire.SpokenFireSource`'s protocol, not on any concrete voice class). Define a small local `VoiceCommandSource` protocol instead.
- Produces: `InputPipeline(..., voice_commands: VoiceCommandSource | None = None)`. `tick()` drains it and replays each call onto the existing private `self._router`. No other `InputPipeline` method changes.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_input_pipeline.py` (the file already imports `Message`/`MessageType` from `pewpew.ipc.protocol`):

```python
from pewpew.input.actions import Action
from pewpew.input.pipeline import RouterCall


class _FakeVoiceCommandSource:
    def __init__(self) -> None:
        self._pending: list[RouterCall] = []

    def queue(self, call: RouterCall) -> None:
        self._pending.append(call)

    def drain_commands(self) -> list[RouterCall]:
        pending, self._pending = self._pending, []
        return pending


def test_voice_commands_source_drains_a_discrete_call_onto_the_router() -> None:
    voice = _FakeVoiceCommandSource()
    voice.queue(RouterCall("discrete", Action.PAUSE))
    pipe, sent = _pipe([InputSample((320, 240), False, False, False)], voice_commands=voice)

    pipe.tick(now=0.0)

    assert Message.discrete(int(Action.PAUSE)) in sent


def test_voice_commands_source_drains_a_pulse_call_onto_the_router() -> None:
    voice = _FakeVoiceCommandSource()
    voice.queue(RouterCall("pulse", Action.USE))
    pipe, sent = _pipe([InputSample((320, 240), False, False, False)], voice_commands=voice)

    pipe.tick(now=0.0)

    assert Message.pulse(int(Action.USE)) in sent


def test_no_voice_commands_source_is_a_noop() -> None:
    pipe, sent = _pipe([InputSample((320, 240), False, False, False)])
    pipe.tick(now=0.0)  # must not raise with voice_commands left at its default None
    assert sent == []


def test_multiple_queued_calls_all_drain_in_order() -> None:
    voice = _FakeVoiceCommandSource()
    voice.queue(RouterCall("discrete", Action.MENU_UP))
    voice.queue(RouterCall("discrete", Action.MENU_CONFIRM))
    pipe, sent = _pipe([InputSample((320, 240), False, False, False)], voice_commands=voice)

    pipe.tick(now=0.0)

    assert sent == [
        Message.discrete(int(Action.MENU_UP)),
        Message.discrete(int(Action.MENU_CONFIRM)),
    ]
```

Update `_pipe`'s signature at the top of `tests/test_input_pipeline.py` to accept and forward the new parameter:

```python
def _pipe(samples, *, spoken_fire=None, surface=None, voice_commands=None):
    src = FakeInputSource(list(samples))
    sent: list[Message] = []
    return (
        InputPipeline(
            src, sent.append, spoken_fire=spoken_fire, surface=surface,
            voice_commands=voice_commands,
        ),
        sent,
    )
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_input_pipeline.py -v`
Expected: FAIL — `InputPipeline` doesn't accept `voice_commands` yet, `RouterCall` isn't importable from `pewpew.input.pipeline` yet.

- [ ] **Step 3: Implement in `src/pewpew/input/pipeline.py`**

Replace the file's contents with:

```python
"""The single unit that wires source -> gaze -> fire -> router -> IPC send."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from pewpew.input.actions import Action, ActionRouter
from pewpew.input.fire import FireArbiter, NullSpokenFireSource, SpokenFireSource
from pewpew.input.gaze import GazeStick, GazeVectorFilter
from pewpew.input.source import InputSource
from pewpew.ipc.protocol import Message


@dataclass(frozen=True)
class RouterCall:
    """Structurally identical to pewpew.voice.host_session.RouterCall --
    defined here too so pewpew.input never depends on pewpew.voice, the same
    way SpokenFireSource is a protocol rather than a concrete voice import.
    """

    kind: Literal["pulse", "discrete"]
    action: Action


class VoiceCommandSource(Protocol):
    def drain_commands(self) -> list[RouterCall]: ...


class InputPipeline:
    def __init__(
        self,
        source: InputSource,
        send: Callable[[Message], None],
        *,
        surface: tuple[int, int] | None = None,
        spoken_fire: SpokenFireSource | None = None,
        voice_commands: VoiceCommandSource | None = None,
    ) -> None:
        self._source = source
        if surface is None:
            widget = source.widget
            surface = (widget.width(), widget.height())
        self._stick = GazeStick(*surface)
        self._filter = GazeVectorFilter()
        self._fire = FireArbiter()
        self._router = ActionRouter(self._guarded_send)
        self._send = send
        self._spoken = spoken_fire or NullSpokenFireSource()
        self._voice_commands = voice_commands
        self.paused = False

    def _guarded_send(self, message: Message) -> None:
        try:
            self._send(message)
        except OSError:
            pass  # a dead peer is handled by the host's disconnect path

    def tick(self, now: float) -> None:
        sample = self._source.sample(now)
        vec = (
            self._stick.resolve(*sample.gaze_xy)
            if sample.gaze_xy is not None
            else (0.0, 0.0)
        )
        self._router.set_held(self._filter.update(vec, now))
        if sample.activation_edge:
            self._fire.deliberate_action()
        if self._spoken.spoken_fire_edge() or sample.debug_fire_edge:
            self._fire.spoken_fire()
        if self._fire.poll(now):
            self._router.pulse(Action.FIRE)
        if sample.pause_edge:
            self.toggle_pause()
        if self._voice_commands is not None:
            for call in self._voice_commands.drain_commands():
                if call.kind == "pulse":
                    self._router.pulse(call.action)
                else:
                    self._router.discrete(call.action)

    def toggle_pause(self) -> None:
        self._router.discrete(Action.PAUSE)
        self.paused = not self.paused

    def release_all(self) -> None:
        self._filter.reset()
        self._fire.reset()
        self._router.release_all()
        self.paused = False
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python -m pytest tests/test_input_pipeline.py -v`
Expected: PASS — all tests, including every pre-existing one.

- [ ] **Step 5: Confirm `pewpew.voice.host_session.RouterCall` and `pewpew.input.pipeline.RouterCall` stay structurally interchangeable**

Add to `tests/test_voice_host_session.py`:

```python
def test_voice_router_call_matches_the_pipeline_protocol_shape() -> None:
    from pewpew.input.pipeline import RouterCall as PipelineRouterCall
    from pewpew.voice.host_session import RouterCall as VoiceRouterCall
    from pewpew.input.actions import Action

    voice_call = VoiceRouterCall("discrete", Action.PAUSE)
    pipeline_call = PipelineRouterCall(voice_call.kind, voice_call.action)

    assert pipeline_call == PipelineRouterCall("discrete", Action.PAUSE)
```

Run: `python -m pytest tests/test_voice_host_session.py -v`
Expected: PASS.

- [ ] **Step 6: Run the full suite and publication safety**

Run: `python -m pytest -q && python scripts/check_publication_safety.py --root . && python scripts/check_publication_safety.py --root . --history`
Expected: all green, both scans exit 0.

- [ ] **Step 7: Commit**

```bash
git add src/pewpew/input/pipeline.py tests/test_input_pipeline.py tests/test_voice_host_session.py
git commit -m "feat(input): InputPipeline drains voice_commands each tick"
```

---

### Task 5: Wire `VoiceHostSession` into `DoomHostWidget`

**Files:**
- Modify: `src/pewpew/host_widget.py`
- Test: `tests/test_host_widget_qt.py`

**Interfaces:**
- Consumes: `VoiceHostSession` (Task 3), `InputPipeline(..., spoken_fire=, voice_commands=)` (Task 4).
- Produces: `DoomHostWidget(..., voice_session=None, voice_session_factory=None)` — both optional, injected, matching the existing `ipc_server`/`input_pipeline` pattern exactly. No other constructor parameter changes.

**Read first:** the full current `src/pewpew/host_widget.py` and `tests/test_host_widget_qt.py` — this task edits an already-large, already-well-tested file in place. Every existing test in `test_host_widget_qt.py` must keep passing unmodified; run the full file after every step, not just the new tests.

**Important, non-obvious consequence to understand before starting:** most existing tests use the `_host(qtbot, engine=..., reader=...)` fixture, which does *not* inject `input_pipeline`. After this task, those tests will construct a *real* `VoiceHostSession` (with a real, but lazy and safe, `RavenMicrophoneSource`/`RavenAiHelperBackend`) on `host.show()`, exactly as they already construct a real `IpcServer()` today when `ipc_server` isn't injected either. This is safe and intentional, not a bug to work around: `VoiceHostSession.start()` is only ever called once the IPC connection actually completes (`_ipc_ever_connected` flips `True`), and in these fake-`_Engine`-backed tests no real child ever connects, so `is_connected` never becomes `True` and the background thread never starts. `VoiceHostSession.close()` on a never-started session is a safe no-op (confirmed in Task 3). Tests using `_ipc_host(qtbot, ...)` inject `input_pipeline` directly, so no real `VoiceHostSession` is ever constructed there at all — `self._voice_session` stays `None`, and every voice-related line added in this task becomes a no-op guarded by `if self._voice_session is not None`.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_host_widget_qt.py`:

```python
class _FakeVoiceSession:
    def __init__(self) -> None:
        self.start_calls = 0
        self.suspend_calls = 0
        self.resume_calls = 0
        self.close_calls = 0

    def start(self) -> None:
        self.start_calls += 1

    def suspend(self) -> None:
        self.suspend_calls += 1

    def resume(self) -> None:
        self.resume_calls += 1

    def close(self, timeout_s: float = 6.0) -> None:
        self.close_calls += 1

    def spoken_fire_edge(self) -> bool:
        return False

    def drain_commands(self) -> list:
        return []


def _voice_ipc_host(qtbot, *, engine=None, reader=None, server=None, voice_session=None):
    """Like _ipc_host, but with a REAL InputPipeline (not the _Pipeline fake)
    wired to an injected fake voice session -- so tick()/showEvent/hideEvent
    exercise the actual wiring this task adds, not a stand-in."""
    engine = engine or _Engine()
    engine.start = lambda *, ipc_address=None: setattr(engine, "ipc_arg", ipc_address) or 8128
    reader = reader or _Reader()
    server = server or _Server()
    voice_session = voice_session or _FakeVoiceSession()
    config = SimpleNamespace(viewport_width=640, viewport_height=480)
    host = DoomHostWidget(
        config, engine=engine, frame_reader=reader,
        ipc_server=server, voice_session=voice_session,
    )
    qtbot.addWidget(host)
    return host, engine, reader, server, voice_session


def test_voice_session_starts_once_ipc_first_connects(qtbot) -> None:
    host, engine, reader, server, voice = _voice_ipc_host(qtbot)
    host.show()
    assert voice.start_calls == 0  # not yet -- server.is_connected is still False

    server.is_connected = True
    reader.try_open()
    reader.set_frame(counter=1, byte=0x20)
    host._on_tick()

    assert voice.start_calls == 1

    host._on_tick()  # a later tick with is_connected still True must not re-start
    assert voice.start_calls == 1


def test_voice_session_suspends_on_hide_and_resumes_on_reshow(qtbot) -> None:
    host, _, _, _, voice = _voice_ipc_host(qtbot)
    host.show()

    host.hide()
    assert voice.suspend_calls == 1

    host.show()
    assert voice.resume_calls == 1


def test_voice_session_suspends_on_ipc_disconnect(qtbot) -> None:
    host, _, _, _, voice = _voice_ipc_host(qtbot)
    host.show()

    host._on_ipc_disconnect()

    assert voice.suspend_calls == 1


def test_voice_session_suspends_when_the_engine_dies(qtbot) -> None:
    reader = _Reader()
    host, engine, reader, _, voice = _voice_ipc_host(qtbot, reader=reader)
    host.show()
    reader.try_open()
    reader.set_frame(counter=1, byte=0x20)
    engine._return = 0  # child has exited

    host._on_tick()

    assert voice.suspend_calls == 1


def test_cleanup_closes_voice_before_pipeline_server_reader_engine(qtbot) -> None:
    order: list[str] = []
    engine = _Engine()
    engine.stop = lambda: order.append("engine")  # type: ignore[assignment]
    reader = _Reader()
    reader.close = lambda: order.append("reader")  # type: ignore[assignment]
    server = _Server()
    server.close = lambda: order.append("server")  # type: ignore[assignment]
    voice = _FakeVoiceSession()
    voice.close = lambda timeout_s=6.0: order.append("voice")  # type: ignore[assignment]
    host, _, _, _, _ = _voice_ipc_host(
        qtbot, engine=engine, reader=reader, server=server, voice_session=voice,
    )
    host.show()

    host.cleanup()

    assert order[0] == "voice"
    assert order == ["voice", "server", "reader", "engine"]


def test_a_host_without_an_injected_input_pipeline_constructs_a_real_voice_session_lazily(qtbot) -> None:
    """Confirms the consequence documented at the top of this task: a real
    VoiceHostSession is constructed (safe, lazy) but its thread never starts
    when no real IPC connection ever completes."""
    host = _host(qtbot)
    host.show()
    assert host._voice_session is not None
    host._on_tick()  # server.is_connected is False (no real child connected)
    assert host._voice_session._thread is None
    host.cleanup()  # must not raise
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python -m pytest tests/test_host_widget_qt.py -v`
Expected: FAIL — `DoomHostWidget` doesn't accept `voice_session` yet, `host._voice_session` doesn't exist yet.

- [ ] **Step 3: Add the voice imports**

Modify `src/pewpew/host_widget.py`: inside the existing `try:` block that imports `InputPipeline`/`SimulatorInputSource`/`IpcServer` (around the module's top, guarding the optional Qt dependency), add:

```python
    from pewpew.voice.audio import RavenMicrophoneSource
    from pewpew.voice.host_session import VoiceHostSession
    from pewpew.voice.raven_backend import RavenAiHelperBackend
```

alongside the existing `from pewpew.input.pipeline import InputPipeline` line in that same block.

- [ ] **Step 4: Add the constructor parameters**

Modify `DoomHostWidget.__init__`'s signature (currently ending `..., ipc_server: "IpcServer | None" = None, input_pipeline: "InputPipeline | None" = None,) -> None:`) to add two more keyword parameters:

```python
            ipc_server: "IpcServer | None" = None,
            input_pipeline: "InputPipeline | None" = None,
            voice_session: "VoiceHostSession | None" = None,
            voice_session_factory: Callable[[], "VoiceHostSession"] | None = None,
        ) -> None:
```

and inside the body, alongside the existing `self._injected_pipeline = input_pipeline` / `self._pipeline: "InputPipeline | None" = input_pipeline` lines, add:

```python
            self._injected_voice_session = voice_session
            self._voice_session_factory = voice_session_factory
            self._voice_session: "VoiceHostSession | None" = voice_session
```

- [ ] **Step 5: Add the lazy real-session factory method**

Add a new method to `DoomHostWidget` (near `_new_engine`, its existing sibling static factory):

```python
        def _new_voice_session(self) -> "VoiceHostSession":
            if self._voice_session_factory is not None:
                return self._voice_session_factory()
            audio = RavenMicrophoneSource()
            backend = RavenAiHelperBackend()
            return VoiceHostSession(audio, backend)
```

- [ ] **Step 6: Construct the session before the pipeline in `showEvent`'s first-run branch**

Modify the line
```python
                self._pipeline = self._injected_pipeline or InputPipeline(
                    SimulatorInputSource(self.viewport),
                    self._server.send,
                    surface=(self.viewport.width(), self.viewport.height()),
                )
```
to:
```python
                if self._injected_pipeline is not None:
                    self._pipeline = self._injected_pipeline
                else:
                    self._voice_session = self._injected_voice_session or self._new_voice_session()
                    self._pipeline = InputPipeline(
                        SimulatorInputSource(self.viewport),
                        self._server.send,
                        surface=(self.viewport.width(), self.viewport.height()),
                        spoken_fire=self._voice_session,
                        voice_commands=self._voice_session,
                    )
```

- [ ] **Step 7: Resume on re-show**

Modify `showEvent`'s re-show branch (`if self._started:`) from:
```python
            if self._started:
                if self._pipeline is not None and self._pipeline.paused:
                    self._pipeline.toggle_pause()
                if self._pipeline is not None:
                    self._pipeline.release_all()
                self._sync_pause_overlay()
                self._timer.start()
                return
```
to:
```python
            if self._started:
                if self._pipeline is not None and self._pipeline.paused:
                    self._pipeline.toggle_pause()
                if self._pipeline is not None:
                    self._pipeline.release_all()
                if self._voice_session is not None:
                    self._voice_session.resume()
                self._sync_pause_overlay()
                self._timer.start()
                return
```

- [ ] **Step 8: Suspend on hide**

Modify `hideEvent` from:
```python
            was_paused = self._pipeline.paused if self._pipeline is not None else False
            if self._pipeline is not None:
                self._pipeline.release_all()
            if self._pipeline is not None and not was_paused:
                self.toggle_pause()
```
to:
```python
            was_paused = self._pipeline.paused if self._pipeline is not None else False
            if self._pipeline is not None:
                self._pipeline.release_all()
            if self._voice_session is not None:
                self._voice_session.suspend()
            if self._pipeline is not None and not was_paused:
                self.toggle_pause()
```

- [ ] **Step 9: Start the session once IPC first connects, suspend on engine death**

Modify `_on_tick`'s opening lines from:
```python
        def _on_tick(self) -> None:
            if self._server is not None:
                self._server.poll()
                if self._server.is_connected:
                    self._ipc_ever_connected = True
```
to:
```python
        def _on_tick(self) -> None:
            if self._server is not None:
                self._server.poll()
                if self._server.is_connected and not self._ipc_ever_connected:
                    self._ipc_ever_connected = True
                    if self._voice_session is not None:
                        self._voice_session.start()
```

Modify the engine-death block near the end of `_on_tick`, from:
```python
            if self._engine.poll() is not None:
                self._timer.stop()
                # §4 step 10: the child is gone -- nothing to send, socket is gone.
                if self._pipeline is not None:
                    self._pipeline.release_all()
                if self._server is not None:
                    self._server.close()
```
to:
```python
            if self._engine.poll() is not None:
                self._timer.stop()
                # §4 step 10: the child is gone -- nothing to send, socket is gone.
                if self._pipeline is not None:
                    self._pipeline.release_all()
                if self._voice_session is not None:
                    self._voice_session.suspend()
                if self._server is not None:
                    self._server.close()
```

- [ ] **Step 10: Suspend on IPC disconnect**

Modify `_on_ipc_disconnect` from:
```python
        def _on_ipc_disconnect(self) -> None:
            if self._pipeline is not None:
                self._pipeline.release_all()
            if self._server is not None:
                self._server.close()
```
to:
```python
        def _on_ipc_disconnect(self) -> None:
            if self._pipeline is not None:
                self._pipeline.release_all()
            if self._voice_session is not None:
                self._voice_session.suspend()
            if self._server is not None:
                self._server.close()
```

- [ ] **Step 11: Close the voice session first in `cleanup()`**

Modify `cleanup()`'s opening, from:
```python
        def cleanup(self) -> None:
            self._shutdown_requested = True
            self._timer.stop()
            errors: list[Exception] = []
            if self._pipeline is not None:
```
to:
```python
        def cleanup(self) -> None:
            self._shutdown_requested = True
            self._timer.stop()
            errors: list[Exception] = []
            if self._voice_session is not None:
                try:
                    self._voice_session.close()
                except Exception as error:  # noqa: BLE001 - retried on next call
                    errors.append(error)
                else:
                    self._voice_session = None
            if self._pipeline is not None:
```
(the rest of `cleanup()` — pipeline/server/reader/engine — is unchanged, and now runs strictly after the new voice block).

- [ ] **Step 12: Run the tests to verify they pass**

Run: `python -m pytest tests/test_host_widget_qt.py -v`
Expected: PASS — every new test, and every pre-existing test, unmodified.

- [ ] **Step 13: Run the full suite and publication safety**

Run: `python -m pytest -q && python scripts/check_publication_safety.py --root . && python scripts/check_publication_safety.py --root . --history`
Expected: all green, both scans exit 0.

- [ ] **Step 14: Commit**

```bash
git add src/pewpew/host_widget.py tests/test_host_widget_qt.py
git commit -m "feat(host): wire VoiceHostSession into DoomHostWidget's lifecycle"
```

---

### Task 6: Validation doc

**Files:**
- Create: `docs/validation/milestone-3b-host-integration.md`
- Test: `tests/test_validation_docs_host_integration.py`

**Interfaces:**
- Consumes: nothing (documentation only).
- Produces: the record a person fills in after the manual Simulator run described in R16's Validation section.

- [ ] **Step 1: Write the failing test**

Create `tests/test_validation_docs_host_integration.py`:

```python
"""Static contracts for the M3b host-integration validation record."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "validation" / "milestone-3b-host-integration.md"


def _text() -> str:
    return DOC.read_text(encoding="utf-8")


def test_doc_names_the_full_end_to_end_path() -> None:
    text = _text()
    for piece in (
        "RavenMicrophoneSource", "RavenAiHelperBackend", "VoiceWorker",
        "RouterCall", "InputPipeline", "ActionRouter",
    ):
        assert piece in text, f"missing {piece} in the end-to-end path description"


def test_doc_does_not_close_the_prism_hardware_performance_gate() -> None:
    text = _text()
    assert "PENDING" in text
    assert "hardware" in text.lower() and "performance" in text.lower()
    assert "does not close" in text.lower() or "not claimed" in text.lower()


def test_doc_has_a_result_field_that_never_hardcodes_a_pass() -> None:
    text = _text()
    assert "PASS/FAIL" in text or ("PASS" in text and "FAIL" in text)
    assert "Result" in text or "result" in text


def test_doc_records_the_hide_reshow_lifecycle_check() -> None:
    text = _text()
    assert "hide" in text.lower() and ("reshow" in text.lower() or "re-show" in text.lower())
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `python -m pytest tests/test_validation_docs_host_integration.py -v`
Expected: FAIL — the doc file doesn't exist yet.

- [ ] **Step 3: Write `docs/validation/milestone-3b-host-integration.md`**

```markdown
# M3b host integration — validation record

Spec: `docs/superpowers/specs/2026-09-05-doomed-prism-milestone-3-design.md`,
ruling R16. This is a short validation record, not a new milestone
checklist/result pair — M3b's own software gate (`docs/validation/
milestone-3b-checklist.md` / `-result.md`) already closed; this records the
first end-to-end confirmation of the full path R16 wires together:

```
Simulator microphone -> RavenMicrophoneSource -> RavenAiHelperBackend
  -> transcript -> VoiceWorker -> RouterCall -> InputPipeline
  -> ActionRouter -> IPC -> DOOM
```

**Does not close the Prism hardware/performance gate.** That gate (real
mic entitlement, measured ASR latency/accuracy, "pew pew" false-positive/
negative rate, CPU/RAM/thermal on real hardware) stays **PENDING** per R15
— this is a Simulator-microphone validation only, and no claim here is
about physical Prism hardware.

## Environment / build

- Date (UTC): _fill in_
- Tester: _fill in_
- OS / Python version: _fill in_
- Repository commit under test: _fill in_
- `DOOMED_PRISM_OPENAI_KEY` present (yes/no, never the value itself): _fill in_

## Spoken-command checks

One row per phrase actually tried. Add rows as needed.

| Spoken phrase | Expected `Action` | Observed engine response | Approx. latency (speech end -> engine response, if easy to measure) | Result |
| --- | --- | --- | --- | --- |
| "pew pew" | `FIRE` (via `RavenSpokenFireSource`, fire precedence) | _fill in_ | _fill in_ | PASS/FAIL |
| "pause" | `PAUSE` (discrete) | _fill in_ | _fill in_ | PASS/FAIL |
| "weapon one" | `WEAPON_1` (pulse) | _fill in_ | _fill in_ | PASS/FAIL |
| "use" | `USE` (pulse) | _fill in_ | _fill in_ | PASS/FAIL |

## Lifecycle check

- Hide the host while voice is active, then re-show it. Confirm no stale
  voice result from before the hide is replayed once shown again (the
  suspend/resume/epoch mechanism this ruling adds): _fill in_

## Limitations

- Simulator microphone only — no real Prism hardware entitlement exercised.
- Latency figures, if recorded, are informal manual timing, not the
  instrumented measurement the hardware/performance gate requires.
- _fill in anything else observed._

## Result

**Result:** PENDING — fill in after a manual run.
```

- [ ] **Step 4: Run the test to verify it passes**

Run: `python -m pytest tests/test_validation_docs_host_integration.py -v`
Expected: PASS.

- [ ] **Step 5: Run the full suite and publication safety**

Run: `python -m pytest -q && python scripts/check_publication_safety.py --root . && python scripts/check_publication_safety.py --root . --history`
Expected: all green, both scans exit 0.

- [ ] **Step 6: Commit**

```bash
git add docs/validation/milestone-3b-host-integration.md tests/test_validation_docs_host_integration.py
git commit -m "docs(validation): M3b host-integration end-to-end validation record"
```

---

## Self-Review Notes

**Spec coverage against R16:** shared capture/dispatch (Task 1 split + Task 3's `_run_once`) — covered. Session lifecycle created/running/suspended/closed + epoch discard (Task 3) — covered. Per-path failure counters (Task 3) — covered. Router-proxy/fire-edge queues, non-blocking/coalescing (Task 2) — covered. `InputPipeline.voice_commands`, `ActionRouter` stays private (Task 4) — covered. Startup ordering (session constructed-but-not-started before pipeline; started only once IPC connects) and shutdown ordering (voice closed first in `cleanup()`) (Task 5) — covered. `RavenAiHelperBackend`/`RavenMicrophoneSource` laziness distinction — reflected in Task 3's note on why both are constructed unconditionally. `DoomHostWidget` injection seam — Task 5, Steps 4-5. Named validation doc, not a new milestone pair, explicit non-closure of the Prism hardware/performance gate — Task 6.

**Backward compatibility:** every pre-existing test in `test_voice_worker.py`, `test_voice_fire_source.py`, `test_input_pipeline.py`, and `test_host_widget_qt.py` is preserved unmodified across all six tasks — confirmed by construction (each task only adds new methods/parameters with safe defaults, never changes an existing method's signature or behavior).

**Type consistency:** `RouterCall` is defined twice by design (`pewpew.voice.host_session.RouterCall` and `pewpew.input.pipeline.RouterCall`), deliberately structurally identical (`kind: Literal["pulse", "discrete"]`, `action: Action`) rather than importing one from the other, so `pewpew.input` never depends on `pewpew.voice` — Task 4 includes a direct test (`test_voice_router_call_matches_the_pipeline_protocol_shape`) proving the two stay interchangeable. `VoiceHostSession.spoken_fire_edge()`/`drain_commands()` (Task 3) match exactly what `InputPipeline`'s `spoken_fire`/`voice_commands` parameters expect (Task 4) and what `DoomHostWidget` wires them to (Task 5) — verified by the `_FakeVoiceSession` test double in Task 5 implementing the identical four-method surface.

