"""凭证池（P1-b）测试：LRU 轮换 + 健康度筛选。

覆盖蓝图 H2 的两条分工：
  - LRU 管「用谁」：连续 pick 雨露均沾，闲置的排最前
  - 健康度管「排除谁」：只按状态跳过，不做积分排序

外加池的边界：幂等 add、remove 返回值、peek_all 副本、
usable_count / __len__、空 ID 校验、report 拼错 ID 的 KeyError。
"""

from __future__ import annotations

import pytest

from briefnexus.antiblock import CredentialPool, CredState

# 蓝图里「全部不可用」的非可 pick 状态
_UNUSABLE = [CredState.DEAD, CredState.RENEWING, CredState.ABANDON]


def _pool(*ids: str) -> CredentialPool:
    """建一个装好若干 ID 的池（未 report → 默认 ACTIVE）。"""
    pool = CredentialPool()
    for cred_id in ids:
        pool.add(cred_id)
    return pool


# ----------------------------------------------------------------------
# 1. 池空 pick → None
# ----------------------------------------------------------------------


def test_pick_empty_pool_returns_none():
    pool = CredentialPool()
    assert len(pool) == 0
    assert pool.pick() is None


# ----------------------------------------------------------------------
# 2. 全部不可用 → None（DEAD 为主，另覆盖 RENEWING / ABANDON）
# ----------------------------------------------------------------------


def test_pick_all_dead_returns_none():
    pool = _pool("a", "b", "c")
    for cred_id in ("a", "b", "c"):
        pool.report(cred_id, CredState.DEAD)
    assert pool.pick() is None


@pytest.mark.parametrize("state", _UNUSABLE)
def test_pick_all_unusable_returns_none(state):
    pool = _pool("a", "b", "c")
    for cred_id in ("a", "b", "c"):
        pool.report(cred_id, state)
    assert pool.usable_count() == 0
    assert pool.pick() is None


# ----------------------------------------------------------------------
# 3. 新加 3 个未 report → 状态视为 ACTIVE（默认可用）
# ----------------------------------------------------------------------


def test_new_ids_default_active():
    pool = _pool("a", "b", "c")
    assert pool.peek_all() == [
        ("a", CredState.ACTIVE),
        ("b", CredState.ACTIVE),
        ("c", CredState.ACTIVE),
    ]
    assert pool.usable_count() == 3


# ----------------------------------------------------------------------
# 4. pick 后再 pick → 轮到下一个（LRU 推进）
# ----------------------------------------------------------------------


def test_pick_advances_lru():
    pool = _pool("a", "b", "c")
    assert pool.pick() == "a"
    assert pool.pick() == "b"
    assert pool.pick() == "c"
    # 一轮之后回到队首
    assert pool.pick() == "a"


# ----------------------------------------------------------------------
# 5. 唯一可用凭证连续 pick → 同一个（无可轮换时重复用）
# ----------------------------------------------------------------------


def test_single_usable_repeats():
    pool = _pool("a", "b")
    pool.report("b", CredState.DEAD)
    assert [pool.pick() for _ in range(3)] == ["a", "a", "a"]


# ----------------------------------------------------------------------
# 6. SUSPECT 可被选中（不排除），但排序照 LRU
# ----------------------------------------------------------------------


def test_suspect_is_pickable_and_keeps_lru_order():
    pool = _pool("a", "b", "c")
    pool.report("a", CredState.SUSPECT)
    # 筛选器不是排序器：SUSPECT 不会因此沉底，仍按 LRU 第一个被挑走
    assert pool.pick() == "a"
    assert pool.pick() == "b"
    assert pool.pick() == "c"


# ----------------------------------------------------------------------
# 7. report 不存在的 ID → KeyError
# ----------------------------------------------------------------------


def test_report_unknown_id_raises_keyerror():
    pool = _pool("a")
    with pytest.raises(KeyError):
        pool.report("typo-id", CredState.DEAD)
    # 抛错不得污染池
    assert pool.peek_all() == [("a", CredState.ACTIVE)]


# ----------------------------------------------------------------------
# 8. add 重复 ID → 幂等，LRU 位次不变
# ----------------------------------------------------------------------


def test_add_duplicate_is_idempotent_and_keeps_position():
    pool = _pool("a", "b", "c")
    assert pool.pick() == "a"  # a 移到 MRU，当前序：b, c, a
    pool.add("a")
    assert len(pool) == 3
    # 位次不变：a 仍在队尾，下一个该 b
    assert [cred_id for cred_id, _ in pool.peek_all()] == ["b", "c", "a"]
    assert pool.pick() == "b"


def test_add_duplicate_does_not_reset_state():
    pool = _pool("a")
    pool.report("a", CredState.SUSPECT)
    pool.add("a")
    assert pool.peek_all() == [("a", CredState.SUSPECT)]


# ----------------------------------------------------------------------
# 9. remove 存在/不存在 返回值
# ----------------------------------------------------------------------


def test_remove_returns_true_when_present():
    pool = _pool("a", "b")
    assert pool.remove("a") is True
    assert len(pool) == 1
    assert pool.peek_all() == [("b", CredState.ACTIVE)]


def test_remove_returns_false_when_absent():
    pool = _pool("a")
    assert pool.remove("nope") is False
    assert len(pool) == 1


# ----------------------------------------------------------------------
# 10. peek_all 是副本（改返回值不影响池）
# ----------------------------------------------------------------------


def test_peek_all_returns_copy():
    pool = _pool("a", "b")
    view = pool.peek_all()
    view.append(("c", CredState.ACTIVE))
    view.clear()
    assert pool.peek_all() == [
        ("a", CredState.ACTIVE),
        ("b", CredState.ACTIVE),
    ]
    assert len(pool) == 2


# ----------------------------------------------------------------------
# 11. usable_count 随 report 变化
# ----------------------------------------------------------------------


def test_usable_count_tracks_report():
    pool = _pool("a", "b", "c")
    assert pool.usable_count() == 3
    pool.report("a", CredState.DEAD)
    assert pool.usable_count() == 2
    pool.report("a", CredState.ACTIVE)  # 刷新成功 → 回到可用
    assert pool.usable_count() == 3
    pool.report("b", CredState.SUSPECT)  # SUSPECT 仍可用
    assert pool.usable_count() == 3
    pool.report("b", CredState.RENEWING)
    assert pool.usable_count() == 2
    pool.report("c", CredState.ABANDON)
    assert pool.usable_count() == 1


# ----------------------------------------------------------------------
# 12. 蓝图语义专项：3 个全健康，连续 pick 4 次 → 1→2→3→1
# ----------------------------------------------------------------------


def test_blueprint_round_robin_when_all_healthy():
    pool = _pool("boss-account-1", "boss-account-2", "boss-account-3")
    picks = [pool.pick() for _ in range(4)]
    assert picks == [
        "boss-account-1",
        "boss-account-2",
        "boss-account-3",
        "boss-account-1",
    ]
    # 雨露均沾：4 次里每个凭证都被用到
    assert set(picks) == {
        "boss-account-1",
        "boss-account-2",
        "boss-account-3",
    }


# ----------------------------------------------------------------------
# 13. 闲置治理专项：最久没用的排最前（哪怕它是 SUSPECT）
# ----------------------------------------------------------------------


def test_idle_credential_keeps_top_priority():
    pool = _pool("a", "b", "c")
    # A 挂起（被健康度筛掉，不上报 SUSPECT 之前先排除），B/C 顶班
    pool.report("a", CredState.DEAD)
    for _ in range(3):
        assert pool.pick() == "b"
        assert pool.pick() == "c"
    # A 长时间闲置，但从来没被 pick 过 → 仍是 LRU 队首（最久没用）
    assert pool.peek_all()[0][0] == "a"
    # 上报 SUSPECT 后可挑，且因为最久没用而被优先后用上
    pool.report("a", CredState.SUSPECT)
    assert pool.peek_all()[0][0] == "a"
    assert pool.pick() == "a"


# ----------------------------------------------------------------------
# 14. __len__ 含不可用凭证
# ----------------------------------------------------------------------


def test_len_includes_unusable():
    pool = _pool("a", "b", "c")
    pool.report("a", CredState.DEAD)
    pool.report("b", CredState.ABANDON)
    pool.report("c", CredState.RENEWING)
    assert pool.usable_count() == 0
    assert len(pool) == 3


# ----------------------------------------------------------------------
# 15. 空字符串 add → ValueError
# ----------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "   ", "\t\n"])
def test_add_empty_id_raises_valueerror(bad):
    pool = CredentialPool()
    with pytest.raises(ValueError):
        pool.add(bad)
    assert len(pool) == 0


# ----------------------------------------------------------------------
# 边界补充：report 不是「使用」、状态排除只认枚举
# ----------------------------------------------------------------------


def test_report_does_not_change_lru_position():
    pool = _pool("a", "b", "c")
    pool.report("c", CredState.SUSPECT)
    assert [cred_id for cred_id, _ in pool.peek_all()] == ["a", "b", "c"]
    assert pool.pick() == "a"


def test_removed_id_is_no_longer_pickable():
    pool = _pool("a")
    assert pool.remove("a") is True
    assert pool.pick() is None
    with pytest.raises(KeyError):
        pool.report("a", CredState.ACTIVE)
