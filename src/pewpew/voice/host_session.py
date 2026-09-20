"""VoiceHostSession: the single background thread that owns the real
microphone and ASR backend, and the thread-safe handoff to the Qt main
thread. See spec R16 (docs/superpowers/specs/2026-09-05-doomed-prism-
milestone-3-design.md) -- this module is Qt-free by design.
"""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pewpew.input.actions import Action
from pewpew.voice.asr import AsrBackend
from pewpew.voice.audio import AudioSource
from pewpew.voice.fire_source import RavenSpokenFireSource
from pewpew.voice.worker import VoiceWorker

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

    Each entry is stamped with the epoch live at the moment it was queued
    (self.epoch, a plain int VoiceHostSession keeps in sync with its own
    _epoch -- see _set_epoch). drain() runs on the Qt thread, after the
    fact, and discards any entry whose stamp no longer matches: that is
    the epoch mechanism's real enforcement point, not the write itself,
    so no lock is needed -- a bare int attribute read/write is atomic
    under the GIL. See spec R16 and the final whole-branch review's Fix 2
    (supersedes I1 and the parked Task-3 finding).

    Precise guarantee, not an overclaim: a suspend() landing between
    _run_once's epoch check and this proxy's own write can, in one narrow
    interleaving, still write an entry that an IMMEDIATE bare drain() would
    fail to catch (the write picks up whatever epoch happens to be live at
    that instant). The entry is guaranteed filtered once ANY further
    lifecycle transition (resume(), another suspend(), close()) has bumped
    the epoch again before the next real drain() -- which every actual
    DoomHostWidget call site ensures, directly or via the _on_tick
    re-affirming-suspend hardening for the one pathway (_on_ipc_disconnect)
    that does not otherwise stop ticking before the next resume().
    """

    def __init__(self, maxsize: int = _ROUTER_QUEUE_MAXSIZE) -> None:
        self._queue: queue.Queue[tuple[int, RouterCall]] = queue.Queue(maxsize=maxsize)
        self.epoch = 0

    def pulse(self, action: Action) -> None:
        self._put(RouterCall("pulse", action))

    def discrete(self, action: Action) -> None:
        self._put(RouterCall("discrete", action))

    def _put(self, call: RouterCall) -> None:
        try:
            self._queue.put_nowait((self.epoch, call))
        except queue.Full:
            # A full queue means the Qt tick isn't draining -- a deeper
            # problem than voice. Drop rather than block the capture thread
            # or grow without bound.
            pass

    def drain(self) -> list[RouterCall]:
        calls: list[RouterCall] = []
        while True:
            try:
                stamped_epoch, call = self._queue.get_nowait()
            except queue.Empty:
                break
            if stamped_epoch == self.epoch:
                calls.append(call)
            # else: produced under a superseded epoch -- discard, not requeue.
        return calls

    def clear(self) -> None:
        self.drain()


class _QueuedFireEdge:
    """Fed by VoiceHostSession's background thread; polled from the Qt main
    thread as InputPipeline's spoken_fire= source. 1-slot, non-blocking,
    coalescing -- a second edge before the first is drained changes nothing
    observable, so it's simply dropped rather than queued or blocking.

    Stamped with self.epoch the same way _QueuedRouterProxy is -- see that
    class's docstring for the mechanism.
    """

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[int, bool]] = queue.Queue(maxsize=1)
        self.epoch = 0

    def set(self) -> None:
        try:
            self._queue.put_nowait((self.epoch, True))
        except queue.Full:
            pass

    def spoken_fire_edge(self) -> bool:
        try:
            stamped_epoch, _ = self._queue.get_nowait()
        except queue.Empty:
            return False
        return stamped_epoch == self.epoch

    def clear(self) -> None:
        try:
            self._queue.get_nowait()
        except queue.Empty:
            pass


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

    def _set_epoch(self, value: int) -> None:
        # The single place self._epoch, self._router_proxy.epoch and
        # self._fire_edge.epoch are written, so the three copies can never
        # drift out of sync.
        self._epoch = value
        self._router_proxy.epoch = value
        self._fire_edge.epoch = value

    def start(self) -> None:
        if self._closed:
            raise RuntimeError("VoiceHostSession is closed and cannot be restarted")
        if self._thread is not None:
            return
        self._set_epoch(self._epoch + 1)
        self._suspended.clear()
        self._stop_event.clear()
        self._thread = self._thread_factory(self._loop)
        self._thread.start()

    def suspend(self) -> None:
        self._suspended.set()
        self._set_epoch(self._epoch + 1)
        self._router_proxy.clear()
        self._fire_edge.clear()

    def resume(self) -> None:
        if self._closed:
            raise RuntimeError("VoiceHostSession is closed and cannot be resumed")
        self._set_epoch(self._epoch + 1)
        self._suspended.clear()

    def close(self, timeout_s: float = _DEFAULT_CLOSE_TIMEOUT_S) -> None:
        self._closed = True
        self._suspended.set()
        self._set_epoch(self._epoch + 1)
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
            epoch = self._epoch  # snapshot FIRST: see I1 in the final review --
            # suspend()/close() bump the epoch only after setting the suspended
            # flag, so a snapshot taken before the flag check is race-free in
            # both interleavings; taken after it, a suspend() landing in the
            # gap would be captured post-bump, defeating the discard below.
            if self._suspended.is_set() or self.disabled:
                self._stop_event.wait(_IDLE_POLL_S)
                continue
            self._run_once(epoch_at_start=epoch)

    def _run_once(self, now: float | None = None, *, epoch_at_start: int | None = None) -> None:
        now = self._clock() if now is None else now
        if epoch_at_start is None:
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
            return  # suspend/resume/close happened before or during capture -- discard, not a failure
        # Pin both queues to the epoch THIS cycle was produced under. A
        # suspend() landing between here and the actual queue writes inside
        # check_result/dispatch_result below (the narrower, previously-parked
        # gap) will still bump self._epoch and re-stamp the proxies via
        # _set_epoch -- but re-affirming epoch_at_start here first means any
        # write that manages to land before that bump is stamped correctly
        # stale, not with whatever epoch happens to be live at that instant.
        # Either way, drain()/spoken_fire_edge() reject it once epoch has
        # moved on -- no lock, no reach into VoiceWorker/RavenSpokenFireSource.
        self._router_proxy.epoch = epoch_at_start
        self._fire_edge.epoch = epoch_at_start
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
