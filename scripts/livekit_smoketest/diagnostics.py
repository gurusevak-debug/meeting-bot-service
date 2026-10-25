"""Level meters (shared with the bot: bots/livekit_bridge/levels.py) and the verdict block.

All levels are for int16 PCM and are reported in dBFS (0 dBFS = full scale, -inf = digital
silence). "Audible" means a chunk's RMS is at least AUDIBLE_RMS (about -44 dBFS).
"""

from __future__ import annotations

import _repo_path  # noqa: F401  (makes bots.livekit_bridge importable)
from bots.livekit_bridge.levels import (  # noqa: F401  (re-exported for the smoke scripts)
    AUDIBLE_RMS, NEAR_SILENT_PEAK, SPEECH_MIN_AUDIBLE_CHUNKS, LevelMeter, dbfs,
)

Verdict = tuple[str, bool | None, str]  # (question, yes/no/None=n/a, evidence)


def print_verdict(rows: list[Verdict]) -> None:
    print("\n==== VERDICT ====")
    for question, ok, evidence in rows:
        answer = "n/a" if ok is None else ("yes" if ok else "NO")
        print(f"  {question:<46}{answer:<5}{evidence}")
