from __future__ import annotations

import queue
import threading
import time

from pewpew.input.actions import Action
from pewpew.voice.asr import AsrResult, AsrStatus, FakeAsrBackend
from pewpew.voice.audio import FakeAudioSource
from pewpew.voice.host_session import RouterCall, VoiceHostSession, _QueuedFireEdge, _QueuedRouterProxy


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
    # I3: "pew pew" isn't in the command grammar's _PHRASES at all, so
    # asserting drain_commands() == [] is satisfied whether or not
    # dispatch_result was actually skipped -- vacuous. Spy on the
    # collaborator directly instead: this fails immediately if the
    # `if not consumed:` guard in _run_once were ever removed.
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pew pew")])
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)
    calls = []
    session._worker.dispatch_result = calls.append

    session._run_once(0.0)

    assert session.spoken_fire_edge() is True
    assert calls == []  # fails immediately if `if not consumed:` were removed


def test_run_once_dispatches_the_same_result_object_when_fire_does_not_consume_it() -> None:
    # The symmetric positive case, and the revision note's core requirement:
    # the SAME AsrResult object tried against fire is what reaches the
    # command grammar -- not a re-capture.
    result = AsrResult(AsrStatus.TRANSCRIPT, "weapon one")
    backend = FakeAsrBackend([result])
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)
    calls = []
    session._worker.dispatch_result = calls.append

    session._run_once(0.0)

    assert calls == [result]  # the SAME object, not a re-capture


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


def test_a_suspend_landing_between_the_suspended_check_and_the_epoch_snapshot_still_discards() -> None:
    # I1: the old _loop read self._suspended.is_set() BEFORE snapshotting
    # self._epoch, so a suspend() landing entirely in that gap produced a
    # capture performed while suspended but delivered with a matching
    # (post-bump) epoch -- the discard check never fired. This replicates
    # one iteration of the reordered _loop body directly (snapshot first,
    # per Fix 2's step 4), with a fake _suspended whose is_set() triggers
    # suspend() as a side effect on its way to returning False -- the exact
    # interleaving the old ordering was vulnerable to.
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "pause")])
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)

    class _SuspendsDuringTheCheck:
        def is_set(self) -> bool:
            session.suspend()
            return False

        def set(self) -> None:
            pass  # suspend() itself calls self._suspended.set()

    session._suspended = _SuspendsDuringTheCheck()  # type: ignore[assignment]

    epoch = session._epoch  # the reordered _loop snapshots FIRST, before the check
    assert not (session._suspended.is_set() or session.disabled)
    session._run_once(epoch_at_start=epoch)

    assert session.drain_commands() == []
    assert session.spoken_fire_edge() is False


def test_a_suspend_landing_between_the_epoch_check_and_the_queue_write_is_filtered_at_drain() -> None:
    # The narrower, previously-parked Task-3 gap: even with a correctly
    # snapshotted epoch_at_start, suspend() can still land between
    # _run_once's post-transcribe epoch check and the actual queue write
    # inside dispatch_result. The entry gets written -- stamped with
    # whatever epoch is live at that instant -- but it can never outrun a
    # session that has since moved on: resume() (which does NOT clear the
    # queues -- M1 was deliberately skipped as redundant) bumps the epoch
    # again, and the stale stamp fails to match at the next real drain()
    # exactly the way it would after a real hide/re-show cycle, where ticks
    # (and therefore drains) don't resume until resume() has already run.
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "weapon one")])
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)
    original_dispatch = session._worker.dispatch_result

    def suspend_lands_before_the_enqueue(result) -> None:
        session.suspend()  # after the epoch check (already passed), before the write
        original_dispatch(result)

    session._worker.dispatch_result = suspend_lands_before_the_enqueue  # type: ignore[assignment]

    session._run_once(0.0)
    session.resume()  # the next real lifecycle step in any hide/re-show cycle

    assert session.drain_commands() == []
    assert session.spoken_fire_edge() is False


def test_a_suspend_then_resume_landing_before_the_enqueue_still_discards() -> None:
    # The bug this guards: the old design let _run_once's own "pin" get
    # overwritten by a concurrent suspend()+resume() pair landing between
    # the epoch check and the actual queue write, so a pre-hide command
    # could be stamped with the POST-resume epoch and pass as fresh. Fixed
    # by splitting the old shared `epoch` attribute into a producer-owned
    # producer_epoch (written only by _run_once) and a consumer-owned
    # current_epoch (written only by _set_epoch) -- see _QueuedRouterProxy's
    # docstring.
    backend = FakeAsrBackend([AsrResult(AsrStatus.TRANSCRIPT, "weapon one")])
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)
    original_dispatch = session._worker.dispatch_result

    def suspend_then_resume_before_the_enqueue(result) -> None:
        session.suspend()
        session.resume()
        original_dispatch(result)

    session._worker.dispatch_result = suspend_then_resume_before_the_enqueue  # type: ignore[assignment]

    session._run_once(0.0)

    assert session.drain_commands() == []
    assert session.spoken_fire_edge() is False


def test_lifecycle_transitions_keep_the_proxy_and_fire_edge_epochs_in_sync() -> None:
    session = VoiceHostSession(FakeAudioSource(b"clip"), FakeAsrBackend(), sleep=lambda s: None)

    def _synced() -> bool:
        return (
            session._epoch
            == session._router_proxy.current_epoch
            == session._fire_edge.current_epoch
        )

    assert _synced()
    session.start()
    assert _synced() and session._epoch == 1
    session.suspend()
    assert _synced() and session._epoch == 2
    session.resume()
    assert _synced() and session._epoch == 3
    session.close()
    assert _synced() and session._epoch == 4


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


def test_a_terminal_command_worker_disables_the_session_and_stops_further_captures() -> None:
    from pewpew.voice.worker import _LOCAL_ERROR_DISABLE_THRESHOLD

    backend = FakeAsrBackend(
        [AsrResult(AsrStatus.LOCAL_ERROR)] * (_LOCAL_ERROR_DISABLE_THRESHOLD + 2)
    )
    session = VoiceHostSession(FakeAudioSource(b"clip"), backend, sleep=lambda s: None)

    for _ in range(_LOCAL_ERROR_DISABLE_THRESHOLD):
        session._run_once(0.0)

    assert session._worker.disabled is True
    assert session.disabled is True
    calls_before = len(backend.calls)

    # Prove captures actually stop, not just that a flag flips: start the
    # real background thread now that the session is already disabled (the
    # backend still has 2 scripted results left, so if _loop's disabled
    # guard were missing or the flag never propagated, the thread would
    # capture again and consume them). Matches the style of
    # test_a_real_thread_can_be_started_and_closed.
    session.start()
    time.sleep(0.3)  # several _IDLE_POLL_S ticks' worth of opportunity to (wrongly) capture
    session.close(timeout_s=2.0)

    assert len(backend.calls) == calls_before  # no further capture happened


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


def test_voice_router_call_matches_the_pipeline_protocol_shape() -> None:
    from pewpew.input.pipeline import RouterCall as PipelineRouterCall
    from pewpew.voice.host_session import RouterCall as VoiceRouterCall
    from pewpew.input.actions import Action

    voice_call = VoiceRouterCall("discrete", Action.PAUSE)
    pipeline_call = PipelineRouterCall(voice_call.kind, voice_call.action)

    assert pipeline_call == PipelineRouterCall("discrete", Action.PAUSE)
