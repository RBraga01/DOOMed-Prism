"""Qt host that paints external Doom frames from shared memory into a viewport."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Protocol

from pewpew.config import RuntimeConfig
from pewpew.engine import DoomProcess
from pewpew.framebuffer import Frame, FrameReader, FrameSegmentError
from pewpew.ipc.protocol import IPC_HANDSHAKE_TIMEOUT_S


class _Engine(Protocol):
    def start(self, *, ipc_address: str | None = None) -> int: ...

    def stop(self) -> None: ...

    def poll(self) -> int | None: ...

    @property
    def frame_segment_name(self) -> str | None: ...


class _Reader(Protocol):
    is_open: bool

    def try_open(self) -> bool: ...

    def latest(self) -> Frame | None: ...

    def close(self) -> None: ...


try:  # Keep non-desktop commands importable without the optional Qt dependency.
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import (
        QCloseEvent,
        QHideEvent,
        QImage,
        QPainter,
        QShowEvent,
    )
    from PySide6.QtWidgets import QApplication, QLabel, QWidget

    from pewpew.input.pipeline import InputPipeline
    from pewpew.input.simulator_source import SimulatorInputSource
    from pewpew.ipc.server import IpcServer
    from pewpew.voice.audio import RavenMicrophoneSource
    from pewpew.voice.host_session import VoiceHostSession
    from pewpew.voice.raven_backend import RavenAiHelperBackend
except ImportError as _qt_import_error:  # pragma: no cover - depends on local extras

    class DoomHostWidget:
        """Explain the missing optional Qt dependency at desktop-host creation."""

        def __init__(
            self, *_: object, _error: ImportError = _qt_import_error, **__: object
        ) -> None:
            raise RuntimeError(
                "the desktop host requires the PySide6 Raven extra"
            ) from _error

else:

    class _DoomViewport(QWidget):
        """A transparent 640x480 widget that blits the newest shared-memory frame."""

        def __init__(self, parent: QWidget) -> None:
            super().__init__(parent)
            self.setAttribute(Qt.WA_NoSystemBackground, True)
            self.setAttribute(Qt.WA_OpaquePaintEvent, False)
            self._reader: _Reader | None = None

        def set_reader(self, reader: _Reader | None) -> None:
            self._reader = reader

        def paintEvent(self, event: object) -> None:
            del event
            reader = self._reader
            frame = reader.latest() if reader is not None else None
            if frame is None:
                return
            image = QImage(
                frame.buffer,
                frame.width,
                frame.height,
                frame.stride,
                QImage.Format_RGB32,
            )
            painter = QPainter(self)
            painter.drawImage(self.rect(), image)
            painter.end()

    class _PauseOverlay(QLabel):
        """A translucent child that shows PAUSED over the viewport while input is held.

        A style-sheeted QLabel, not a custom-paintEvent widget: alpha-blending a
        fillRect against a child widget's own backing store segfaults under a
        headless xvfb server (PySide6 6.11). Qt renders a QLabel's background and
        text through the style system, which is headless-safe.
        """

        _STYLE = (
            "background-color: rgba(0, 0, 0, 153);"
            "color: rgb(102, 255, 153);"
            "font-size: 48px;"
            "font-weight: bold;"
        )

        def __init__(self, parent: QWidget) -> None:
            super().__init__("PAUSED", parent)
            self.setObjectName("pause_overlay")
            self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            self.setAttribute(Qt.WA_StyledBackground, True)
            self.setAlignment(Qt.AlignCenter)
            self.setStyleSheet(self._STYLE)
            self.setGeometry(parent.viewport.geometry())
            self.setVisible(False)

    class DoomHostWidget(QWidget):
        """A transparent 640x640 surface painting Doom frames into its viewport."""

        _HOST_WIDTH = 640
        _HOST_HEIGHT = 640
        _REPAINT_INTERVAL_MS = 16
        _SEGMENT_OPEN_TIMEOUT_S = 10.0

        def __init__(
            self,
            config: RuntimeConfig | None = None,
            *,
            engine: _Engine | None = None,
            frame_reader: _Reader | None = None,
            frame_reader_factory: Callable[[str], _Reader] = FrameReader,
            clock: Callable[[], float] = time.monotonic,
            ipc_server: "IpcServer | None" = None,
            input_pipeline: "InputPipeline | None" = None,
            voice_session: "VoiceHostSession | None" = None,
            voice_session_factory: Callable[[], "VoiceHostSession"] | None = None,
        ) -> None:
            super().__init__()
            self._config = config
            self._engine = engine if engine is not None else self._new_engine(config)
            self._reader = frame_reader
            self._reader_factory = frame_reader_factory
            self._clock = clock
            self._started = False
            self._shutdown_requested = False
            self._deadline = 0.0
            self._last_counter: int | None = None
            self._seen_frame = False
            self._injected_server = ipc_server
            self._injected_pipeline = input_pipeline
            self._server: "IpcServer | None" = ipc_server
            self._pipeline: "InputPipeline | None" = input_pipeline
            self._ipc_deadline: float = 0.0
            self._ipc_ever_connected = False
            self._injected_voice_session = voice_session
            self._voice_session_factory = voice_session_factory
            self._voice_session: "VoiceHostSession | None" = voice_session

            self.setFixedSize(self._HOST_WIDTH, self._HOST_HEIGHT)
            self.setAutoFillBackground(False)
            self.setAttribute(Qt.WA_NoSystemBackground, True)
            self.setAttribute(Qt.WA_OpaquePaintEvent, False)

            self.viewport = _DoomViewport(self)
            self.viewport.setObjectName("viewport")
            self.viewport.setGeometry(0, 80, 640, 480)
            if self._reader is not None:
                self.viewport.set_reader(self._reader)

            self._pause_overlay = _PauseOverlay(self)

            self._timer = QTimer(self)
            self._timer.setInterval(self._REPAINT_INTERVAL_MS)
            self._timer.timeout.connect(self._on_tick)

            application = QApplication.instance()
            if application is not None:
                application.aboutToQuit.connect(self.cleanup)

        def showEvent(self, event: QShowEvent) -> None:
            super().showEvent(event)
            if self._shutdown_requested:
                return
            if self._started:
                if self._pipeline is not None and self._pipeline.paused:
                    self._pipeline.toggle_pause()
                if self._pipeline is not None:
                    self._pipeline.release_all()
                if (
                    self._voice_session is not None
                    and self._server is not None
                    and self._server.is_connected
                ):
                    self._voice_session.resume()
                self._sync_pause_overlay()
                self._timer.start()
                return
            if self._config is None and self._engine is None:
                return
            self._started = True
            try:
                now = self._clock()
                self._deadline = now + self._SEGMENT_OPEN_TIMEOUT_S
                self._ipc_deadline = now + IPC_HANDSHAKE_TIMEOUT_S
                self._server = self._injected_server or IpcServer()
                self._server.on_disconnect = self._on_ipc_disconnect
                addr = self._server.start()
                self._engine.start(ipc_address=addr)
                if self._reader is None:
                    name = self._engine.frame_segment_name
                    self._reader = self._reader_factory(name)
                    self.viewport.set_reader(self._reader)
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
                self._timer.start()
            except BaseException:
                self._cleanup_after_startup_failure()
                raise

        def hideEvent(self, event: QHideEvent) -> None:
            super().hideEvent(event)
            self._timer.stop()
            if self._shutdown_requested or not self._started:
                return
            # Capture the pause state BEFORE release_all() clears it, so an
            # already-paused game is not resumed by a second DISCRETE PAUSE.
            was_paused = self._pipeline.paused if self._pipeline is not None else False
            if self._pipeline is not None:
                self._pipeline.release_all()
            if self._voice_session is not None:
                self._voice_session.suspend()
            if self._pipeline is not None and not was_paused:
                self._pipeline.toggle_pause()
            self._sync_pause_overlay()

        def closeEvent(self, event: QCloseEvent) -> None:
            self.cleanup()
            event.accept()

        def _on_tick(self) -> None:
            if self._server is not None:
                self._server.poll()
                if self._server.is_connected and not self._ipc_ever_connected:
                    self._ipc_ever_connected = True
                    if self._voice_session is not None:
                        self._voice_session.start()
            self._sync_pause_overlay()
            if self._server is not None and self._server.protocol_mismatch:
                self._cleanup_after_startup_failure()
                raise RuntimeError("input protocol mismatch")
            reader = self._reader
            if reader is None:
                return
            if not reader.is_open:
                try:
                    opened = reader.try_open()
                except FrameSegmentError as error:
                    self._cleanup_after_startup_failure()
                    raise RuntimeError("frame segment is invalid") from error
                if not opened:
                    if self._engine.poll() is not None or self._clock() > self._deadline:
                        self._cleanup_after_startup_failure()
                        raise RuntimeError("engine did not export frames")
                    return
            frame = reader.latest()
            if frame is not None:
                self._seen_frame = True
            elif not self._seen_frame:
                if self._engine.poll() is not None or self._clock() > self._deadline:
                    self._cleanup_after_startup_failure()
                    raise RuntimeError("engine did not export frames")
                return
            if (
                self._voice_session is not None
                and self._server is not None
                and self._ipc_ever_connected
                and not self._server.is_connected
            ):
                # Final-review re-review hardening: _on_ipc_disconnect() already
                # suspends voice, but does not stop this timer (the engine child
                # may still be alive, and other _on_tick checks below still need
                # to run). A suspend() landing mid-capture can, in one narrow
                # interleaving, leave a queue entry stamped with an epoch that
                # only a LATER epoch bump invalidates (see host_session.py's
                # epoch-stamping docstring) -- hideEvent/engine-death close that
                # window by halting ticks entirely until the next resume();
                # since this path keeps ticking, re-affirming suspend() here
                # every tick while disconnected bumps the epoch again before
                # any drain below, shrinking the exposure to at most one tick
                # (~16ms) instead of "until the user manually hides and re-shows".
                self._voice_session.suspend()
            if self._pipeline is not None:
                self._pipeline.tick(self._clock())
            if (
                self._server is not None
                and not self._server.is_connected
                and not self._ipc_ever_connected
                and self._seen_frame
                and self._clock() > self._ipc_deadline
            ):
                self._cleanup_after_startup_failure()
                raise RuntimeError("engine did not connect input")
            counter = frame.counter if frame is not None else None
            if counter != self._last_counter:
                self._last_counter = counter
                self.viewport.update()
            if self._engine.poll() is not None:
                self._timer.stop()
                # §4 step 10: the child is gone — nothing to send, socket is gone.
                if self._pipeline is not None:
                    self._pipeline.release_all()
                if self._voice_session is not None:
                    self._voice_session.suspend()
                if self._server is not None:
                    self._server.close()

        def _on_ipc_disconnect(self) -> None:
            if self._pipeline is not None:
                self._pipeline.release_all()
            if self._voice_session is not None:
                self._voice_session.suspend()
            if self._server is not None:
                self._server.close()

        def _sync_pause_overlay(self) -> None:
            self._pause_overlay.setVisible(
                self._pipeline.paused if self._pipeline is not None else False
            )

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
                try:
                    self._pipeline.release_all()
                except Exception as error:  # noqa: BLE001 - retried on next call
                    errors.append(error)
                else:
                    self._pipeline = None
            if self._server is not None:
                try:
                    self._server.close()
                except Exception as error:  # noqa: BLE001 - retried on next call
                    errors.append(error)
                else:
                    self._server = None
            if self._reader is not None:
                try:
                    self._reader.close()
                except Exception as error:  # noqa: BLE001 - retried on next call
                    errors.append(error)
                else:
                    self._reader = None
                    self.viewport.set_reader(None)
            if self._engine is not None:
                try:
                    self._engine.stop()
                except Exception as error:  # noqa: BLE001 - retried on next call
                    errors.append(error)
                else:
                    self._engine = None
            if errors:
                raise errors[0]

        def _cleanup_after_startup_failure(self) -> None:
            try:
                self.cleanup()
            except Exception:  # noqa: BLE001 - do not mask the original failure
                pass

        @staticmethod
        def _new_engine(config: RuntimeConfig | None) -> _Engine | None:
            if config is None:
                return None
            return DoomProcess(config)

        def _new_voice_session(self) -> "VoiceHostSession":
            if self._voice_session_factory is not None:
                return self._voice_session_factory()
            audio = RavenMicrophoneSource()
            backend = RavenAiHelperBackend()
            return VoiceHostSession(audio, backend)
