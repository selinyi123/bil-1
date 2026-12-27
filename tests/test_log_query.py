from __future__ import annotations

import json

import pytest

from src.log_query import clamp_limit, query_log_lines


def test_clamp_limit() -> None:
    assert clamp_limit(None) == 200
    assert clamp_limit(10) == 10
    with pytest.raises(ValueError):
        clamp_limit(0)
    with pytest.raises(ValueError):
        clamp_limit(501)


def test_tail_retains_records_exactly_at_the_byte_boundary(isolated_home):
    from src.log_query import _read_tail_text

    path = isolated_home / "data" / "rotated.log"
    path.write_bytes(b"before\nrow1\nrow2\n")
    assert _read_tail_text(path, max_bytes=10) == "row1\nrow2\n"
    assert _read_tail_text(path, max_bytes=9) == "row2\n"
    assert _read_tail_text(path, max_bytes=2) == ""


def test_recent_logs_stop_at_limit_and_keep_order_across_rotation(isolated_home, monkeypatch):
    from src import log_query

    path = isolated_home / "data" / "events.log"
    backup = path.with_suffix(".log.1")
    backup.write_text('\n'.join(json.dumps({"job_id": 5, "msg": f"row {i}"}) for i in range(6)), encoding="utf-8")
    path.write_text('{"job_id":5,"msg":"row 6"}\n{"job_id":9,"msg":"other"}\nbroken\n', encoding="utf-8")
    monkeypatch.setattr(log_query, "log_file", lambda: path)
    redacted = []
    redact = log_query.redact_obj

    def track(row):
        redacted.append(row["msg"])
        return redact(row)

    monkeypatch.setattr(log_query, "redact_obj", track)
    result = query_log_lines(job_id=5, limit=3)
    assert [row["msg"] for row in result["lines"]] == ["row 4", "row 5", "row 6"]
    assert len(redacted) == 3
    backup.write_text('{"job_id":5,"msg":"old"}\n', encoding="utf-8")
    assert [row["msg"] for row in query_log_lines(limit=2)["lines"]] == ["row 6", "other"]


def test_query_filters_job_id(isolated_home, monkeypatch) -> None:
    log_path = isolated_home / "data" / "logs" / "binggo.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"v": 1, "job_id": 1, "msg": "a"},
        {"v": 1, "job_id": 2, "msg": "b"},
        {"v": 1, "job_id": 1, "msg": "c"},
        "not-json-line",
        {"v": 1, "msg": "no-job"},
    ]
    lines = []
    for row in rows:
        if isinstance(row, dict):
            lines.append(json.dumps(row, ensure_ascii=False))
        else:
            lines.append(row)
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    monkeypatch.setattr("src.log_query.log_file", lambda: log_path)
    monkeypatch.setattr("src.log_query.log_dir", lambda: log_path.parent)

    payload = query_log_lines(job_id=1, limit=10)
    assert payload["count"] == 2
    assert [item["msg"] for item in payload["lines"]] == ["a", "c"]

    leak_path = isolated_home / "data" / "logs" / "binggo.log"
    leak_path.write_text(
        '{"v":1,"job_id":1,"msg":"x SESSDATA=plain-secret"}\n',
        encoding="utf-8",
    )
    leaked = query_log_lines(job_id=1, limit=10)
    assert "plain-secret" not in str(leaked["lines"])

    empty = query_log_lines(job_id=9, limit=10)
    assert empty["count"] == 0
    assert empty["lines"] == []
