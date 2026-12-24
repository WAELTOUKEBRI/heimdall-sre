"""The console's copy of the results: complete when it fits, the oldest runs left out when not."""

import json

from report import console_document


def run(n: int, version: str | None = "0.3.2") -> dict:
    record = {"scenario": "bad-image", "started_at": f"2026-12-22T{n:02d}:00:00+00:00", "score": {}}
    if version:
        record["heimdall"] = version
    return record


def test_everything_fits():
    doc = json.loads(console_document([run(1, None), run(2)], {"bad-image": "text"}))
    assert [r["heimdall"] for r in doc["runs"]] == ["0.3.0", "0.3.2"]  # unversioned runs were 0.3.0
    assert doc["scenarios"] == {"bad-image": "text"} and doc["dropped_runs"] == 0


def test_oldest_runs_left_out_to_fit():
    runs = [run(n) | {"padding": "x" * 1000} for n in range(20)]
    text = console_document(runs, {}, max_bytes=8_000)
    doc = json.loads(text)
    assert len(text.encode()) <= 8_000
    assert doc["dropped_runs"] > 0
    assert doc["runs"][-1]["started_at"] == runs[-1]["started_at"]  # the newest are kept
    assert len(doc["runs"]) + doc["dropped_runs"] == 20
