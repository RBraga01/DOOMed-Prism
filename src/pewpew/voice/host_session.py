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
