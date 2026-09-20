"""Real PySide6 + pytest-qt coverage for the framebuffer-painting host."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

try:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QApplication, QWidget
except ModuleNotFoundError as error:
    raise RuntimeError("PySide6 is required by the project's dev test extra") from error
except ImportError as error:
    if "libEGL.so.1" not in str(error):
        raise
    pytest.skip(
        "PySide6 cannot initialize because this platform lacks libEGL.so.1",
        allow_module_level=True,
    )

from pewpew.framebuffer import STRIDE, SLOT_BYTES, Frame, FrameSegmentError
from pewpew.host_widget import DoomHostWidget
from pewpew.input.pipeline import InputPipeline
from pewpew.ipc.protocol import Message


class _Engine:
    def __init__(self) -> None:
        self.start_calls = 0
        self.stop_calls = 0
        self._return: int | None = None
        self.frame_segment_name = "doomed-prism-fb-test-0"

    def start(self, *, ipc_address: str | None = None) -> int:
        self.start_calls += 1
        self.ipc_arg = ipc_address
        return 8128

    def stop(self) -> None:
        self.stop_calls += 1

    def poll(self) -> int | None:
        return self._return


class _Reader:
    def __init__(self) -> None:
        self.available = True
        self.raise_on_open: Exception | None = None
        self.is_open = False
        self.close_calls = 0
        self._frame: Frame | None = None

    def try_open(self) -> bool:
        if self.raise_on_open is not None:
            raise self.raise_on_open
        if not self.available:
            return False
        self.is_open = True
        return True

    def set_frame(self, counter: int, byte: int) -> None:
        pixels = bytes([byte, byte, byte, 0xFF]) * (SLOT_BYTES // 4)
        self._frame = Frame(640, 480, STRIDE, 0x16362004, counter, memoryview(pixels))

    def latest(self) -> Frame | None:
        return self._frame if self.is_open else None

    def close(self) -> None:
        self.close_calls += 1
        self.is_open = False


def _host(qtbot, engine=None, reader=None) -> DoomHostWidget:
    engine = engine or _Engine()
    reader = reader or _Reader()
    config = SimpleNamespace(viewport_width=640, viewport_height=480)
    host = DoomHostWidget(config, engine=engine, frame_reader=reader)
    qtbot.addWidget(host)
    return host


def test_geometry_is_the_unpainted_640_square_with_a_640x480_viewport(qtbot) -> None:
    host = _host(qtbot)
    assert host.size().toTuple() == (640, 640)
    assert isinstance(host.viewport, QWidget)
    assert host.viewport.objectName() == "viewport"
    assert host.viewport.geometry().getRect() == (0, 80, 640, 480)
    assert not host.autoFillBackground()
    assert host.testAttribute(Qt.WA_NoSystemBackground)


def test_grab_captures_the_live_frame_pixels_inside_the_viewport(qtbot) -> None:
    """The Milestone 1 failure fixed: QWidget.grab() now contains DOOM pixels."""
    reader = _Reader()
    host = _host(qtbot, reader=reader)
    host.show()
    reader.try_open()
    reader.set_frame(counter=1, byte=0x40)
    host._on_tick()

    image = host.viewport.grab().toImage()
    sample = QColor(image.pixel(320, 240))
    assert (sample.red(), sample.green(), sample.blue()) == (0x40, 0x40, 0x40)


def test_no_frame_produces_no_repaint_and_paints_safely(qtbot) -> None:
    reader = _Reader()
    host = _host(qtbot, reader=reader)
    host.show()
    reader.try_open()  # open, but no frame set

    updates: list[int] = []
    host.viewport.update = lambda *a: updates.append(1)  # type: ignore[assignment]
    host._on_tick()

    assert updates == []
    host.viewport.grab()  # a no-frame paintEvent must not raise


def test_tick_repaints_only_when_the_counter_advances(qtbot) -> None:
    reader = _Reader()
    host = _host(qtbot, reader=reader)
    host.show()
    reader.try_open()
    reader.set_frame(counter=7, byte=0x10)

    updates: list[int] = []
    host.viewport.update = lambda *a: updates.append(1)  # type: ignore[assignment]
    host._on_tick()
    host._on_tick()

    assert updates == [1]


def test_invalid_segment_raises_and_cleans_up(qtbot) -> None:
    engine = _Engine()
    reader = _Reader()
    reader.raise_on_open = FrameSegmentError("bad header")
    host = _host(qtbot, engine=engine, reader=reader)
    host.show()

    with pytest.raises(RuntimeError, match="frame segment is invalid"):
        host._on_tick()
    assert engine.stop_calls == 1
    assert reader.close_calls == 1


def test_missing_segment_past_deadline_raises(qtbot) -> None:
    engine = _Engine()
    reader = _Reader()
    reader.available = False
    clock_values = iter([0.0, 100.0])  # showEvent sets deadline=10.0; tick sees 100.0
    config = SimpleNamespace(viewport_width=640, viewport_height=480)
    host = DoomHostWidget(
        config, engine=engine, frame_reader=reader, clock=lambda: next(clock_values)
    )
    qtbot.addWidget(host)
    host.show()

    with pytest.raises(RuntimeError, match="did not export frames"):
        host._on_tick()
    assert engine.stop_calls == 1


def test_open_segment_with_no_frame_past_deadline_raises(qtbot) -> None:
    """Spec §7: an opened-but-silent segment must still time out, not hang."""
    engine = _Engine()
    reader = _Reader()
    reader.is_open = True  # segment already open, but no frame was ever published
    clock_values = iter([0.0, 100.0])  # showEvent sets deadline=10.0; tick sees 100.0
    config = SimpleNamespace(viewport_width=640, viewport_height=480)
    host = DoomHostWidget(
        config, engine=engine, frame_reader=reader, clock=lambda: next(clock_values)
    )
    qtbot.addWidget(host)
    host.show()

    with pytest.raises(RuntimeError, match="did not export frames"):
        host._on_tick()
    assert engine.stop_calls == 1


def test_cleanup_closes_reader_before_stopping_engine(qtbot) -> None:
    order: list[str] = []
    engine = _Engine()
    engine.stop = lambda: order.append("engine")  # type: ignore[assignment]
    reader = _Reader()
    reader.close = lambda: order.append("reader")  # type: ignore[assignment]
    host = _host(qtbot, engine=engine, reader=reader)

    host.cleanup()
    host.cleanup()

    assert order == ["reader", "engine"]


def test_cleanup_retries_each_transiently_failed_operation(qtbot) -> None:
    """Catches cleanup marking a failed reader-close or engine-stop as complete."""
    engine = _Engine()
    reader = _Reader()

    close_calls: list[int] = []

    def failing_close() -> None:
        close_calls.append(len(close_calls) + 1)
        if len(close_calls) == 1:
            raise OSError("temporary reader-close failure")
        reader.is_open = False

    reader.close = failing_close  # type: ignore[assignment]
    host = _host(qtbot, engine=engine, reader=reader)

    with pytest.raises(OSError, match="temporary reader-close failure"):
        host.cleanup()
    # engine.stop() must still have been attempted even though reader.close() raised first
    assert engine.stop_calls == 1
    assert close_calls == [1]

    host.cleanup()  # retry: reader.close() succeeds this time; engine already stopped, not retried
    assert close_calls == [1, 2]
    assert engine.stop_calls == 1


def test_about_to_quit_and_close_event_both_run_cleanup(qtbot) -> None:
    engine = _Engine()
    host = _host(qtbot, engine=engine)
    QApplication.instance().aboutToQuit.emit()
    assert engine.stop_calls == 1

    engine2 = _Engine()
    host2 = _host(qtbot, engine=engine2)
    host2.close()
    assert engine2.stop_calls == 1


def test_showevent_passes_the_viewport_surface_explicitly_to_the_pipeline(qtbot, monkeypatch) -> None:
    """Finding-1 host-layer guard: showEvent must construct InputPipeline with an
    EXPLICIT surface kwarg, not rely on the surface=None fallback."""
    import functools
    captured: dict = {}
    real_init = InputPipeline.__init__

    @functools.wraps(real_init)
    def spy_init(self, source, send, *, surface=None, spoken_fire=None, voice_commands=None):
        captured["surface"] = surface
        real_init(
            self, source, send,
            surface=surface, spoken_fire=spoken_fire, voice_commands=voice_commands,
        )

    monkeypatch.setattr("pewpew.host_widget.InputPipeline.__init__", spy_init)
    try:
        engine = _Engine()
        engine.start = lambda *, ipc_address=None: 8128
        config = SimpleNamespace(viewport_width=640, viewport_height=480)
        host = DoomHostWidget(config, engine=engine, frame_reader=_Reader(), ipc_server=_Server())
        qtbot.addWidget(host)
        host.show()   # showEvent runs synchronously and builds the real pipeline
        assert captured["surface"] == (640, 480)   # explicit, not None
        assert host._pipeline._stick._cx == 320 and host._pipeline._stick._cy == 240
        host.cleanup()
    finally:
        monkeypatch.undo()


class _Server:
    def __init__(self) -> None:
        self.started = False
        self.closed = 0
        self.sent: list = []
        self.is_connected = False
        self.protocol_mismatch = False
        self.on_disconnect = lambda: None
        self.poll_calls = 0

    def start(self) -> str:
        self.started = True
        return "127.0.0.1:0"

    def poll(self) -> None:
        self.poll_calls += 1

    def send(self, message) -> None:
        self.sent.append(message)

    def close(self) -> None:
        self.closed += 1


class _Pipeline:
    def __init__(self) -> None:
        self.ticks = 0
        self.releases = 0
        self.paused = False

    def tick(self, now: float) -> None:
        self.ticks += 1

    def release_all(self) -> None:
        self.releases += 1
        self.paused = False

    def toggle_pause(self) -> None:
        self.paused = not self.paused


def _ipc_host(qtbot, *, engine=None, reader=None, server=None, pipeline=None):
    engine = engine or _Engine()
    engine.start = lambda *, ipc_address=None: setattr(engine, "ipc_arg", ipc_address) or 8128
    reader = reader or _Reader()
    server = server or _Server()
    pipeline = pipeline or _Pipeline()
    config = SimpleNamespace(viewport_width=640, viewport_height=480)
    host = DoomHostWidget(
        config, engine=engine, frame_reader=reader,
        ipc_server=server, input_pipeline=pipeline,
    )
    qtbot.addWidget(host)
    return host, engine, reader, server, pipeline


def test_showevent_starts_server_before_engine_and_passes_the_address(qtbot) -> None:
    order: list[str] = []
    host, engine, _, server, _ = _ipc_host(qtbot)
    server.start = lambda: order.append("server") or "127.0.0.1:0"
    engine.start = lambda *, ipc_address=None: order.append(f"engine:{ipc_address}") or 8128
    host.show()
    assert order == ["server", "engine:127.0.0.1:0"]


def test_on_tick_polls_the_server_before_any_early_return(qtbot) -> None:
    reader = _Reader()
    reader.available = False  # forces the "waiting for segment" early return
    host, _, _, server, _ = _ipc_host(qtbot, reader=reader)
    host.show()
    host._on_tick()
    assert server.poll_calls >= 1


def test_ipc_disconnect_releases_all_and_closes_without_pause(qtbot) -> None:
    host, _, _, server, pipeline = _ipc_host(qtbot)
    host.show()
    host._on_ipc_disconnect()
    assert server.closed == 1
    assert pipeline.releases == 1
    assert not any(getattr(m, "code", None) == 20 for m in server.sent)


def test_protocol_mismatch_raises_after_cleanup(qtbot) -> None:
    # No frame is set: the mismatch check runs before the M2 frame-wait guard.
    host, engine, _, server, _ = _ipc_host(qtbot)
    server.protocol_mismatch = True
    host.show()
    with pytest.raises(RuntimeError, match="input protocol mismatch"):
        host._on_tick()
    assert engine.stop_calls == 1


def test_no_ipc_connection_past_deadline_raises(qtbot) -> None:
    reader = _Reader()
    now = [0.0]  # showEvent arms both deadlines from now[0]; the tick reads a later value
    host, engine, _, server, _ = _ipc_host(qtbot, reader=reader)
    host._clock = lambda: now[0]  # type: ignore[assignment]
    host.show()                    # _deadline = 10.0, _ipc_deadline = 10.0
    reader.try_open()
    reader.set_frame(counter=1, byte=0x20)  # frames flowing, but IPC never connects
    now[0] = 100.0                 # well past _ipc_deadline
    with pytest.raises(RuntimeError, match="engine did not connect input"):
        host._on_tick()
    assert engine.stop_calls == 1


def test_normal_disconnect_after_play_does_not_raise_handshake_timeout(qtbot) -> None:
    """Spec §12: the 'engine did not connect input' guard is for a child that

    NEVER completes HELLO. A normal DOOM quit after >10 s of play (socket EOF,
    is_connected -> False) must fall straight through, not raise.
    """
    reader = _Reader()
    now = [0.0]
    host, engine, _, server, _ = _ipc_host(qtbot, reader=reader)
    host._clock = lambda: now[0]  # type: ignore[assignment]
    host.show()                    # arms _ipc_deadline = 10.0
    reader.try_open()
    reader.set_frame(counter=1, byte=0x20)
    server.is_connected = True
    host._on_tick()                # latch: _ipc_ever_connected = True
    assert host._ipc_ever_connected is True
    server.is_connected = False    # child quit -> socket EOF, never nulled
    now[0] = 100.0                  # well past _ipc_deadline
    host._on_tick()                # must NOT raise
    assert engine.stop_calls == 0


def test_hideevent_does_not_resume_an_already_paused_game(qtbot) -> None:
    """I4: concealing a paused game must not send a second DISCRETE PAUSE."""
    host, _, _, server, pipeline = _ipc_host(qtbot)
    real_toggle = pipeline.toggle_pause
    pipeline.toggle_pause = (  # type: ignore[assignment]
        lambda: server.sent.append(Message.discrete(20)) or real_toggle()
    )
    host.show()
    pipeline.toggle_pause()  # game is now "paused" (one DISCRETE PAUSE)
    before = sum(1 for m in server.sent if getattr(m, "code", None) == 20)
    host.hide()
    after = sum(1 for m in server.sent if getattr(m, "code", None) == 20)
    assert after == before          # the hide sent NO new DISCRETE PAUSE
    assert pipeline.paused is False  # released, not toggled back on


def test_hideevent_pauses_a_running_game_exactly_once(qtbot) -> None:
    host, _, _, server, pipeline = _ipc_host(qtbot)
    real_toggle = pipeline.toggle_pause
    pipeline.toggle_pause = (  # type: ignore[assignment]
        lambda: server.sent.append(Message.discrete(20)) or real_toggle()
    )
    host.show()
    host.hide()
    assert sum(1 for m in server.sent if getattr(m, "code", None) == 20) == 1


def test_child_death_in_tick_releases_all_and_closes_the_server(qtbot) -> None:
    """§4 step 10 completeness: engine.poll() not None -> release_all + server.close."""
    reader = _Reader()
    host, engine, _, server, pipeline = _ipc_host(qtbot, reader=reader)
    host.show()
    reader.try_open()
    reader.set_frame(counter=3, byte=0x30)
    engine._return = 0  # child has exited
    host._on_tick()
    assert pipeline.releases >= 1
    assert server.closed == 1


def test_pause_overlay_visibility_follows_pipeline_paused(qtbot) -> None:
    host, _, _, _, pipeline = _ipc_host(qtbot)
    host.show()
    overlay = host.findChild(QWidget, "pause_overlay")
    assert overlay is not None
    pipeline.paused = True
    host._on_tick()  # _sync_pause_overlay runs before the frame-wait early return
    assert overlay.isVisibleTo(host) is True


def test_pause_overlay_paints_without_crashing_after_event_processing(qtbot) -> None:
    """Regression: the overlay paintEvent segfaulted under a headless xvfb backing
    store when QPainter(self) handed back an inactive painter (Linux CI, PySide6 6.11)."""
    host, _, _, _, pipeline = _ipc_host(qtbot)
    host.show()
    pipeline.paused = True
    host._on_tick()  # makes the overlay visible -> queues a paint event
    qtbot.wait(20)  # flush the event loop -> paintEvent runs on the real backing store
    overlay = host.findChild(QWidget, "pause_overlay")
    overlay.grab()  # force a synchronous repaint; must not crash or raise


def test_hideevent_releases_all_pauses_and_shows_overlay(qtbot) -> None:
    host, _, _, _, pipeline = _ipc_host(qtbot)
    host.show()
    host.hide()
    assert pipeline.releases >= 1
    assert pipeline.paused is True
    # host is hidden, so isVisible() is False; isVisibleTo(host) reflects the overlay's own flag
    assert host.findChild(QWidget, "pause_overlay").isVisibleTo(host) is True


def test_showevent_after_start_unpauses_and_hides_overlay(qtbot) -> None:
    host, _, _, _, pipeline = _ipc_host(qtbot)
    host.show()
    host.hide()          # -> paused
    host.show()           # restart branch
    assert pipeline.paused is False
    assert host.findChild(QWidget, "pause_overlay").isVisibleTo(host) is False


def test_cleanup_order_includes_pipeline_release_and_server_close(qtbot) -> None:
    order: list[str] = []
    host, engine, reader, server, pipeline = _ipc_host(qtbot)
    pipeline.release_all = lambda: order.append("release")  # type: ignore[assignment]
    server.close = lambda: order.append("server")           # type: ignore[assignment]
    reader.close = lambda: order.append("reader")           # type: ignore[assignment]
    engine.stop = lambda: order.append("engine")            # type: ignore[assignment]
    host.cleanup()
    assert order == ["release", "server", "reader", "engine"]
    host.cleanup()  # idempotent: pipeline and server are None now, nothing re-runs
    assert order == ["release", "server", "reader", "engine"]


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
    # I2: resume() is gated on the IPC connection actually being up (Fix 3),
    # so this real-world path -- host shown, IPC connected, hide, re-show --
    # must set server.is_connected True for resume() to fire at all.
    host, _, _, server, voice = _voice_ipc_host(qtbot)
    server.is_connected = True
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


def test_reshow_after_ipc_disconnect_does_not_resume_voice(qtbot) -> None:
    """I2: after _on_ipc_disconnect (which suspends voice and closes the
    server, but neither sets _shutdown_requested nor clears _started), a
    subsequent hide -> re-show must NOT resume voice -- the connection it
    would resume against is already dead, so resuming would leave the
    microphone and cloud ASR running indefinitely with every result
    silently discarded."""
    host, _, _, server, voice = _voice_ipc_host(qtbot)
    server.is_connected = True
    host.show()

    # In the real IpcServer, the socket-level disconnect flips is_connected
    # to False before on_disconnect (-> _on_ipc_disconnect) ever fires --
    # the fake server doesn't do that automatically, so it's set explicitly
    # here to match.
    server.is_connected = False
    host._on_ipc_disconnect()
    host.hide()
    host.show()

    assert voice.resume_calls == 0


def test_on_tick_re_affirms_suspend_every_tick_while_disconnected(qtbot) -> None:
    """Final-review re-review hardening: _on_ipc_disconnect() suspends voice
    once but does not stop the timer, so ticks (and drains) continue against
    a dead link. A suspend() landing mid-capture can, in one narrow
    interleaving, leave one queue entry that an immediate drain wouldn't
    filter (see host_session.py's epoch-stamping docstring) -- re-affirming
    suspend() every tick while disconnected bumps the epoch again before any
    drain, shrinking exposure to at most one tick instead of until the next
    manual hide/show."""
    reader = _Reader()
    host, _, reader, server, voice = _voice_ipc_host(qtbot, reader=reader)
    server.is_connected = True
    host.show()
    reader.try_open()
    reader.set_frame(counter=1, byte=0x20)
    host._on_tick()  # latches _ipc_ever_connected = True

    server.is_connected = False
    host._on_ipc_disconnect()
    before = voice.suspend_calls
    host._on_tick()
    host._on_tick()

    assert voice.suspend_calls == before + 2  # once per tick while disconnected


def test_voice_session_suspends_when_the_engine_dies(qtbot) -> None:
    reader = _Reader()
    host, engine, reader, _, voice = _voice_ipc_host(qtbot, reader=reader)
    host.show()
    reader.try_open()
    reader.set_frame(counter=1, byte=0x20)
    engine._return = 0  # child has exited

    host._on_tick()

    assert voice.suspend_calls == 1


def test_voice_pause_then_hide_sends_no_second_discrete_pause(qtbot) -> None:
    """C1: a voice-drained PAUSE must flip InputPipeline.paused (via
    toggle_pause()), so hideEvent's already-paused branch is taken and no
    second DISCRETE PAUSE reaches the wire -- the exact inversion the final
    whole-branch review traced end to end."""
    from pewpew.input.actions import Action
    from pewpew.voice.host_session import RouterCall

    reader = _Reader()
    host, engine, reader, server, voice = _voice_ipc_host(qtbot, reader=reader)
    host.show()
    reader.try_open()
    reader.set_frame(counter=1, byte=0x20)
    server.is_connected = True
    host._on_tick()  # latches _ipc_ever_connected, starts the voice session

    voice.drain_commands = lambda: [RouterCall("discrete", Action.PAUSE)]
    host._on_tick()  # pipeline.tick() drains the voice PAUSE
    voice.drain_commands = lambda: []  # don't re-queue it on later ticks

    assert host._pipeline.paused is True
    pause_count_before = sum(1 for m in server.sent if getattr(m, "code", None) == 20)

    host.hide()

    pause_count_after = sum(1 for m in server.sent if getattr(m, "code", None) == 20)
    assert pause_count_after == pause_count_before  # hide sent NO new DISCRETE PAUSE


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
