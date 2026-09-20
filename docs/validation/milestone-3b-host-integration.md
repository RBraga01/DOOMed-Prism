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
