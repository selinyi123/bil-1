"""粉丝数多线路容灾 / 关注分区 / 清理（clear_follows）测试。"""
from __future__ import annotations

import time

from src.bilibili_client import BilibiliClient
from src.clear_follows import _item_dynamic_id, _item_pub_ts, clear_follows


# ---------------------------------------------------------------------------
# 粉丝数多线路：card 线路失败时回落 relation/stat
# ---------------------------------------------------------------------------

def test_get_user_followers_falls_back_to_stat(monkeypatch) -> None:
    calls: list[str] = []

    def fake_request_json(self, url, **kwargs):
        if "web-interface/card" in url:
            calls.append("card")
            raise RuntimeError("boom")
        calls.append("stat")
        return {"data": {"follower": 42}}

    monkeypatch.setattr(BilibiliClient, "request_json", fake_request_json)
    client = BilibiliClient.__new__(BilibiliClient)
    assert client.get_user_followers(1) == 42
    assert calls == ["card", "stat"]


def test_get_user_followers_keeps_zero_and_stops_at_first_valid_line(monkeypatch) -> None:
    client = BilibiliClient.__new__(BilibiliClient)
    calls = []

    def reply(url, **kwargs):
        calls.append(url)
        return {"data": {"card": {"fans": "0"}, "follower": 42}}

    monkeypatch.setattr(client, "request_json", reply)
    assert client.get_user_followers(1) == 0
    assert len(calls) == 1
    monkeypatch.setattr(client, "request_json", lambda *a, **kw: {"data": {"follower": 0}})
    assert client.get_user_followers(1) == 0


def test_get_user_followers_returns_none_when_all_lines_fail(monkeypatch) -> None:
    monkeypatch.setattr(BilibiliClient, "request_json", lambda self, url, **kw: {"data": {}})
    client = BilibiliClient.__new__(BilibiliClient)
    assert client.get_user_followers(1) is None


# ---------------------------------------------------------------------------
# 清理
# ---------------------------------------------------------------------------

def _space_item(
    dynamic_id: str,
    pub_ts: int,
    type_: int = 1,
    rid: str | None = None,
    author_mid: int | None = None,
) -> dict:
    """构造新版 polymer space feed item。

    - dynamic_id: 转发动态自身 id（id_str，删除接口用）
    - rid: 转发所指向的源动态 id（归属台账用）
    - author_mid: 源动态作者 mid（白名单保护用）
    """
    desc: dict = {"type": type_}
    if rid is not None:
        desc["rid"] = str(rid)
    origin: dict = {}
    if author_mid is not None:
        origin = {"modules": [{"module_author": {"mid": author_mid}}]}
    return {
        "id_str": dynamic_id,
        "modules": {
            "module_author": {"pub_ts": pub_ts},
            "module_dynamic": {"desc": desc, "origin": origin},
        },
    }


def test_item_extractors() -> None:
    assert _item_dynamic_id(_space_item("123", 1000)) == "123"
    assert _item_pub_ts(_space_item("123", 1000)) == 1000
    assert _item_pub_ts({"modules": [{"module_author": {"pub_ts": 2000}}]}) == 2000
    assert _item_pub_ts({"modules": {}}) == 0


def test_item_source_extractors() -> None:
    from src.clear_follows import _item_source_author, _item_source_ids

    # 新版 polymer：desc.rid = 源动态 id；origin 内作者 mid
    item = _space_item("FWD1", 1000, rid="SRC1", author_mid=888)
    assert _item_source_ids(item) == {"SRC1"}
    assert _item_source_author(item) == ("888", "")
    # 旧版 feed 结构：item.orig.id_str / item.orig.uid
    legacy = {"id_str": "FWD2", "orig": {"id_str": "SRC2", "uid": 999}}
    assert _item_source_ids(legacy) == {"SRC2"}
    assert _item_source_author(legacy) == ("999", "")
    # 取不到源 id → 空串（触发归属跳过）
    assert _item_source_ids({"id_str": "X"}) == set()


def _confirm(client, **options):
    plans = []
    preview = clear_follows(client, on_plan=plans.append, **options)
    assert preview["blocked_reason"] == ""
    plan, = plans
    return clear_follows(client, dry_run=False, plan=plan, **options)


def test_clear_follows_skips_original_dynamics(seed_cleanup_ownership) -> None:
    """原创动态（desc.type != 1）即使超期也绝不删除。"""
    now = int(time.time())
    seed_cleanup_ownership("100000000000000001")

    class FakeClient:
        login_uid = 42

        def get_my_space_feed(self, offset=""):
            return {
                "items": [
                    _space_item("200000000000000001", now - 40 * 86400, rid="100000000000000001"),        # Binggo 转发 → 删
                    _space_item("300000000000000001", now - 40 * 86400, type_=2),           # 原创 → 跳过
                    _space_item("300000000000000002", now - 40 * 86400, type_=0),          # 未知类型 → 跳过
                ],
                "has_more": False,
            }

        def delete_dynamic(self, dynamic_id):
            deleted.append(dynamic_id)
            return True

        def get_relation_tags(self):
            return []

    deleted: list[str] = []
    result = _confirm(FakeClient(), max_days=30)
    assert result["deleted"] == 1
    # 删除的是转发动态自身 id，而非源 id
    assert deleted == ["200000000000000001"]
    assert result["skipped"] == 2


def test_clear_follows_ownership_uses_source_id_not_forward_id(seed_cleanup_ownership) -> None:
    """归属校验必须用源动态 id（desc.rid）匹配台账：转发 id 在台账但源 id 不在 → 不删。"""
    now = int(time.time())
    seed_cleanup_ownership("100000000000000002")

    class FakeClient:
        login_uid = 42

        def get_my_space_feed(self, offset=""):
            return {
                "items": [
                    # 台账里的源与本条转发不一致
                    _space_item("200000000000000002", now - 400 * 86400, rid="100000000000000003"),
                    # 源 id 匹配台账 → 删（转发 id 不在台账也无妨）
                    _space_item("200000000000000003", now - 400 * 86400, rid="100000000000000002"),
                ],
                "has_more": False,
            }

        def delete_dynamic(self, dynamic_id):
            deleted.append(dynamic_id)
            return True

        def get_relation_tags(self):
            return []

    deleted: list[str] = []
    result = _confirm(FakeClient(), max_days=30)
    assert deleted == ["200000000000000003"]
    assert result["deleted"] == 1
    assert result["skipped_unowned"] == 1


def test_clear_follows_never_deletes_unowned_reposts(seed_cleanup_ownership) -> None:
    """核心不变量：非 Binggo 创建的转发（含用户手动转发）绝不删除。"""
    now = int(time.time())

    class FakeClient:
        login_uid = 42

        def get_my_space_feed(self, offset=""):
            return {"items": [_space_item("200000000000000004", now - 400 * 86400, rid="100000000000000004")], "has_more": False}

        def delete_dynamic(self, dynamic_id):
            raise AssertionError("非归属动态不应调用 delete_dynamic")

        def get_relation_tags(self):
            return []

    result = _confirm(FakeClient(), max_days=30)
    assert result["deleted"] == 0
    assert result["skipped_unowned"] == 1


def test_clear_follows_whitelist_protects_deletion(seed_cleanup_ownership) -> None:
    """白名单作者的超期转发同样不删除（白名单同时保护删除与取关，按源作者匹配）。"""
    now = int(time.time())
    seed_cleanup_ownership("100000000000000005")

    class FakeClient:
        login_uid = 42

        def get_my_space_feed(self, offset=""):
            return {
                "items": [_space_item("200000000000000005", now - 400 * 86400, rid="100000000000000005", author_mid=888)],
                "has_more": False,
            }

        def delete_dynamic(self, dynamic_id):
            raise AssertionError("白名单作者动态不应删除")

        def get_relation_tags(self):
            return []

    result = _confirm(FakeClient(), max_days=30, white_list="888")
    assert result["deleted"] == 0
    assert result["skipped_whitelist"] == 1


def test_clear_follows_max_days_floor(seed_cleanup_ownership) -> None:
    """max_days<=0 时回落到 1 天，绝不触发全量删除。"""
    now = int(time.time())
    seed_cleanup_ownership("100000000000000006")

    class FakeClient:
        login_uid = 42

        def get_my_space_feed(self, offset=""):
            return {"items": [_space_item("200000000000000006", now - 2 * 86400, rid="100000000000000006")], "has_more": False}

        def delete_dynamic(self, dynamic_id):
            return True

        def get_relation_tags(self):
            return []

    result = _confirm(FakeClient(), max_days=0)
    # 2 天 > 1 天下限 → 仍删；重点是不抛错且不会因 0/负数放大范围
    assert result["deleted"] == 1
    seed_cleanup_ownership("100000000000000006")
    result = _confirm(FakeClient(), max_days=-5)
    assert result["deleted"] == 1
    # 非法字符串回落默认 30 天 → 2 天的动态不删
    seed_cleanup_ownership("100000000000000006")
    result = _confirm(FakeClient(), max_days="abc")
    assert result["deleted"] == 0


def test_clear_follows_deletes_expired_and_unfollows(seed_cleanup_ownership) -> None:
    now = int(time.time())
    seed_cleanup_ownership("100000000000000007", "100000000000000008", members=[101, 102, 103])

    class FakeClient:
        login_uid = 42

        def get_my_space_feed(self, offset=""):
            if offset == "":
                return {
                    "items": [
                        _space_item("200000000000000007", now - 31 * 86400, rid="100000000000000007", author_mid=88),  # 超期 → 删
                        _space_item("200000000000000009", now - 1 * 86400, rid="100000000000000009"),   # 未超期 → 留
                        _space_item("200000000000000008", now - 40 * 86400, rid="100000000000000008", author_mid=89),  # 超期 → 删
                    ],
                    "has_more": False,
                }
            return None

        def delete_dynamic(self, dynamic_id):
            deleted.append(dynamic_id)
            return True

        def get_relation_tags(self):
            return [{"tagid": 7, "name": "抽奖临时关注"}]

        def get_partition_members(self, tagid, pn=1, ps=50):
            if pn == 1:
                return [{"mid": uid} for uid in (101, 102, 103)]
            return []

        def cancel_attention(self, uid):
            unfollowed.append(uid)
            return True

    deleted: list[str] = []
    unfollowed: list[int] = []
    client = FakeClient()
    result = _confirm(client, max_days=30, white_list="102")
    assert result["deleted"] == 2
    assert sorted(deleted) == ["200000000000000007", "200000000000000008"]
    assert result["unfollowed"] == 2
    assert sorted(unfollowed) == [101, 103]  # 102 在白名单
    assert result["scanned"] == 3


def test_clear_follows_dry_run_does_not_call_api(seed_cleanup_ownership) -> None:
    now = int(time.time())
    seed_cleanup_ownership("100000000000000006", members=[101])

    class FakeClient:
        login_uid = 42

        def get_my_space_feed(self, offset=""):
            return {"items": [_space_item("200000000000000006", now - 31 * 86400, rid="100000000000000006")], "has_more": False}

        def delete_dynamic(self, dynamic_id):
            raise AssertionError("dry_run 不应调用 delete_dynamic")

        def get_relation_tags(self):
            return [{"tagid": 7, "name": "抽奖临时关注"}]

        def get_partition_members(self, tagid, pn=1, ps=50):
            return [{"mid": 101}]

        def cancel_attention(self, uid):
            raise AssertionError("dry_run 不应调用 cancel_attention")

    result = clear_follows(FakeClient(), max_days=30, dry_run=True)
    assert result["deleted"] == 1
    assert result["unfollowed"] == 1


# ---------------------------------------------------------------------------
# 关注分区
# ---------------------------------------------------------------------------
def test_ensure_participate_partition_finds_existing(monkeypatch) -> None:
    from src.lottery_actions import _ensure_participate_partition

    class FakeClient:
        def get_relation_tags(self):
            return [{"tagid": 3, "name": "其他"}, {"tagid": 9, "name": "抽奖临时关注"}]

        def create_relation_tag(self, name):
            raise AssertionError("已存在时不应创建")

    assert _ensure_participate_partition(FakeClient(), "抽奖临时关注") == 9


def test_ensure_participate_partition_creates_missing(monkeypatch) -> None:
    from src.lottery_actions import _ensure_participate_partition

    class FakeClient:
        def get_relation_tags(self):
            return []

        def create_relation_tag(self, name):
            return 42

    assert _ensure_participate_partition(FakeClient(), "抽奖临时关注") == 42


def test_owned_repost_excludes_already_reposted(isolated_home) -> None:
    """ownership 台账排除"已转发，跳过"：用户手动转发过的活动不得被 cleanup 删除。

    只有 repost detail 不含"已转发"（Binggo 真实创建了转发）才纳入可删除集合。
    """
    from sqlmodel import select

    from src.db.models import CleanupOwnershipRow, ParticipationActionRow, SchemaMeta
    from src.db.schema import init_db
    from src.db.session import session_scope

    with session_scope() as session:
        session.get(SchemaMeta, 1).version = 4
        session.add(
            ParticipationActionRow(
                uid="u1",
                recorded_at=1,
                dynamic_id="SRC-NEW",
                lottery_type="转发抽奖",
                status="joined",
                message="",
                action_text="",
                actions_json='[{"action":"repost","ok":true,"detail":"转发内容"}]',
                context_snapshot_json="{}",
            )
        )
        session.add(
            ParticipationActionRow(
                uid="u1",
                recorded_at=2,
                dynamic_id="SRC-MANUAL",
                lottery_type="转发抽奖",
                status="joined",
                message="",
                action_text="",
                actions_json='[{"action":"repost","ok":true,"detail":"已转发，跳过"}]',
                context_snapshot_json="{}",
            )
        )
    init_db()
    with session_scope() as session:
        rows = session.exec(select(CleanupOwnershipRow).where(CleanupOwnershipRow.uid == "u1"))
        assert [(r.kind, r.target_id, r.dynamic_id) for r in rows] == [("legacy_repost", "SRC-NEW", "SRC-NEW")]


def test_owned_repost_exact_created_id_matches_feed_id(isolated_home) -> None:
    """exact ownership：repost API 返回的 created_dynamic_id 精确匹配 feed 转发自身 id。

    只有记录在 extra.created_dynamic_id 中的转发才可删；同源的其他转发（如
    用户手动转发的另一条）不删。
    """
    from sqlmodel import select

    from src.db.models import CleanupOwnershipRow, ParticipationActionRow, SchemaMeta
    from src.db.schema import init_db
    from src.db.session import session_scope

    with session_scope() as session:
        session.get(SchemaMeta, 1).version = 4
        session.add(
            ParticipationActionRow(
                uid="u1",
                recorded_at=1,
                dynamic_id="SRC-X",
                lottery_type="转发抽奖",
                status="joined",
                message="",
                action_text="",
                actions_json=(
                    '[{"action":"repost","ok":true,"detail":"转发内容",'
                    '"extra":{"created_dynamic_id":"CREATED-1"}}]'
                ),
                context_snapshot_json="{}",
            )
        )
    init_db()
    with session_scope() as session:
        rows = session.exec(select(CleanupOwnershipRow).where(CleanupOwnershipRow.uid == "u1"))
        assert [(r.kind, r.target_id, r.dynamic_id) for r in rows] == [("repost", "CREATED-1", "SRC-X")]
