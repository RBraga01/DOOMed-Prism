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
