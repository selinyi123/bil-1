"""维护脚本预览不得改变本地数据，--apply 不允许前缀缩写。"""
import json
import sqlite3
import sys
from contextlib import nullcontext

import pytest
from sqlmodel import select

from scripts import maintain_local_activities as maintain, purge_all_dead_links as purge
from scripts import rebuild_all_activity_details as rebuild, rollback_ds_containers as rollback
from src.activity_store import known_activity_ids, replace_all_activities
from src.db.engine import db_path
from src.db.models import SourceCheckpointRow
from src.db.session import session_scope


@pytest.mark.parametrize("script", [purge, maintain, rebuild, rollback])
def test_require_full_apply_flag(isolated_home, script, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["cmd", "--app"])
    with pytest.raises(SystemExit) as exc:
        script.main()
    assert exc.value.code == 2


def test_apply_rejects_future_database_before_probing(isolated_home, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["cmd", "--apply"])
    monkeypatch.setattr(purge, "collect_all_local_dynamic_ids", lambda: pytest.fail("wrong schema"))
    with sqlite3.connect(db_path()) as conn:
        conn.execute("UPDATE schema_meta SET version=123456")
    conn.close()
    with pytest.raises(SystemExit) as exc:
        purge.main()
    assert exc.value.code == 2


@pytest.mark.parametrize("script", [purge, maintain])
def test_purge_preview_then_apply(isolated_home, monkeypatch, capsys, script):
    replace_all_activities([{"dynamic_id": did, "lottery_type": "互动抽奖"} for did in ("1", "2")])
    monkeypatch.setattr(script, "BilibiliClient", nullcontext)
    monkeypatch.setattr(script, "partition_alive_dynamic_ids", lambda *args: (["1"], ["2"]))
    monkeypatch.setattr(purge, "refresh_local_activity_statuses", lambda: {})
    opts = ["--skip-enrich"] if script is maintain else []
    for args in ([], ["--dry-run"], ["--apply"]):
        monkeypatch.setattr(sys, "argv", ["cmd", *opts, *args])
        assert script.main() == 0
        result = json.loads(capsys.readouterr().out)
        assert result["target_ids"] == ["2"]
        assert result["dry_run"] == ("--apply" not in args)
        assert known_activity_ids() == ({"1", "2"} if result["dry_run"] else {"1"})


def test_rebuild_preview_does_not_start_mutating_enrichment(isolated_home, monkeypatch, capsys):
    replace_all_activities([{"dynamic_id": "123", "lottery_type": "互动抽奖"}])
    monkeypatch.setattr(rebuild, "_enrich_one", lambda *a, **kw: pytest.fail("may purge data"))
    monkeypatch.setattr(sys, "argv", ["cmd"])
    assert rebuild.main() == 0
    assert json.loads(capsys.readouterr().out)["target_ids"] == ["123"]


def test_rollback_all_or_nothing(isolated_home, monkeypatch, capsys):
    class Probe:
        def get_json(self, *a, **kw):
            return {"data": {"list": {"vlist": [{}, {"bvid": "BV2"}]}}}

        def get_recent_articles(self, mid, limit):
            return [{}, {"id": mid}]

        def get_article_detail(self, cv_id):
            return {"opus": {"opus_id": str(cv_id + 1)}}

    def saved():
        with session_scope() as session:
            return {r.source_id: r.container_id for r in session.exec(select(SourceCheckpointRow))}

    monkeypatch.setattr(rollback, "BilibiliClient", lambda: nullcontext(Probe()))
    monkeypatch.setattr(sys, "argv", ["cmd"])
    rollback.main()
    assert saved() == {}
    assert "DS-7" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["cmd", "--apply"])
    with monkeypatch.context() as m:
        m.setattr(Probe, "get_article_detail", lambda *args: {})
        with pytest.raises(RuntimeError):
            rollback.main()
        assert saved() == {}
    rollback.main()
    assert len(saved()) == 7 and saved()["DS-1"] == "BV2"
