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
                if call.action is Action.PAUSE and call.kind == "discrete":
                    # A voice PAUSE must flip self.paused too, or hideEvent's
                    # stale read of it sends a second DISCRETE PAUSE that
                    # un-pauses the game while the host is hidden. Every
                    # other producer of Action.PAUSE already goes through
                    # toggle_pause() (see sample.pause_edge above); a voice
                    # PAUSE is not an exception to that rule.
                    self.toggle_pause()
                elif call.kind == "pulse":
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
