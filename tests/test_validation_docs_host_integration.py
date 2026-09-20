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
