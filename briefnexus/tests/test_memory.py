"""AntiblockMemory 测试：持久化、损坏容错、事件上限、Throttle 联动。"""
from __future__ import annotations

import json
import threading

import pytest

from briefnexus.antiblock import AntiblockMemory, Throttle, attach_memory


def test_pure_memory_mode_writes_nothing(tmp_path):
    """path=None → 纯内存：save() 也不应产生任何文件。"""
    memory = AntiblockMemory(single_strike_mode=True)
    memory.penalize("example.com")
    memory.record_risk("example.com", {"layer": "request", "status": 429})
    memory.save()

    assert memory.get_state("example.com")["penalty"] == 2.0
    assert list(tmp_path.iterdir()) == []


def test_penalty_survives_restart(tmp_path):
    """penalize → 落盘 → 重新构造（模拟重启）后倍率保留。"""
    path = tmp_path / "nested" / "antiblock.json"
    memory = AntiblockMemory(str(path), single_strike_mode=True)
    memory.penalize("example.com")
    memory.record_risk("example.com", {"layer": "request", "status": 429})
    assert path.exists()

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert payload["keys"]["example.com"]["penalty"] == 2.0
    assert payload["keys"]["example.com"]["risk_events"]

    restarted = AntiblockMemory(str(path), single_strike_mode=True)
    state = restarted.get_state("example.com")
    assert state["penalty"] == 2.0
    assert state["last_risk_at"] is not None

    # 显式 load() 同样能恢复（构造期自动 load 之外的路径）。
    restarted = AntiblockMemory(str(path), auto_save=False, single_strike_mode=True)
    restarted.penalize("other.com")  # 仅内存，不落盘
    restarted.load()
    assert restarted.get_state("other.com") == {}
    assert restarted.get_state("example.com")["penalty"] == 2.0


def test_corrupt_file_loads_as_empty(tmp_path):
    """损坏文件 → load 不抛异常、状态为空；之后还能正常写。"""
    path = tmp_path / "broken.json"
    path.write_text("{ this is not json", encoding="utf-8")

    memory = AntiblockMemory(str(path), single_strike_mode=True)
    assert memory.get_state("example.com") == {}

    memory.load()
    assert memory.get_state("example.com") == {}

    memory.penalize("example.com")
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 1


def test_missing_file_loads_as_empty(tmp_path):
    memory = AntiblockMemory(str(tmp_path / "does-not-exist.json"), single_strike_mode=True)
    assert memory.get_state("any") == {}
    memory.load()
    assert memory.get_state("any") == {}


def test_events_are_capped_dropping_oldest(tmp_path):
    memory = AntiblockMemory(
        str(tmp_path / "m.json"), max_events_per_key=3, single_strike_mode=True
    )
    for index in range(5):
        memory.record_risk("k", {"note": f"e{index}"})

    notes = [event["note"] for event in memory.get_state("k")["risk_events"]]
    assert notes == ["e2", "e3", "e4"]


def test_events_stored_verbatim_and_interval_learned():
    memory = AntiblockMemory(single_strike_mode=True)
    event = {"layer": "request", "status": 429, "nested": {"a": 1}, "interval": 87.5}
    memory.record_risk("k", event)

    state = memory.get_state("k")
    assert state["risk_events"][0] == event
    assert state["learned_interval"] == 87.5
    assert state["last_risk_at"] is not None
    # 原事件不能被内部改写。
    assert "interval" in event


def test_record_risk_requires_dict():
    with pytest.raises(TypeError):
        AntiblockMemory(single_strike_mode=True).record_risk("k", ["not", "a", "dict"])


def test_get_state_returns_isolated_copy():
    memory = AntiblockMemory(single_strike_mode=True)
    memory.record_risk("k", {"note": "x"})
    snapshot = memory.get_state("k")
    snapshot["penalty"] = 999.0
    snapshot["risk_events"].append({"note": "injected"})

    assert memory.get_state("k")["penalty"] == 1.0
    assert len(memory.get_state("k")["risk_events"]) == 1


def test_auto_save_false_defers_write(tmp_path):
    path = tmp_path / "m.json"
    memory = AntiblockMemory(str(path), auto_save=False, single_strike_mode=True)
    memory.penalize("k")
    assert not path.exists()

    memory.save()
    assert path.exists()
    assert AntiblockMemory(str(path), single_strike_mode=True).get_state("k")["penalty"] == 2.0


def test_penalty_and_reward_direction():
    memory = AntiblockMemory(single_strike_mode=True)
    assert memory.penalize("k") == 2.0
    assert memory.penalize("k", 3.0) == 6.0
    assert memory.reward("k") == 3.0
    assert memory.reward("k") == 1.5
    assert memory.reward("k") == 1.0
    assert memory.reward("k") == 1.0
    assert memory.get_state("k")["success_streak"] == 4

    for _ in range(10):
        memory.penalize("k")
    assert memory.get_state("k")["penalty"] == 16.0  # 有上限，不无限膨胀


def test_memory_is_thread_safe():
    memory = AntiblockMemory(max_events_per_key=50, single_strike_mode=True)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            for _ in range(10):
                memory.record_risk("k", {"thread": index})
                memory.reward("k")
        except BaseException as exc:  # 线程异常不会自动冒泡
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert len(memory.get_state("k")["risk_events"]) == 50
    assert memory.get_state("k")["success_streak"] == 100


def test_throttle_without_memory_keeps_old_behaviour():
    """不挂 memory 时，penalize/reward 行为与旧版一致。"""
    throttle = Throttle(min_interval=0.0)

    assert throttle.penalize("k") == 2.0
    assert throttle.penalize("k") == 4.0
    assert throttle.reward("k") == 2.0
    assert throttle.reward("k") == 1.0


def test_attach_memory_syncs_penalize_and_reward():
    memory = AntiblockMemory(single_strike_mode=True)
    throttle = Throttle(min_interval=0.0)
    attach_memory(throttle, memory)

    assert throttle.penalize("k") == 2.0
    assert memory.get_state("k")["penalty"] == 2.0
    assert memory.get_state("k")["success_streak"] == 0

    assert throttle.penalize("k") == 4.0
    assert memory.get_state("k")["penalty"] == 4.0

    assert throttle.reward("k") == 2.0
    assert memory.get_state("k")["penalty"] == 2.0
    assert memory.get_state("k")["success_streak"] == 1


def test_throttle_constructor_seeds_learned_penalty():
    """重启后挂载：throttle 直接继承上次的惩罚倍率，而不是从 1.0 开始。"""
    memory = AntiblockMemory(single_strike_mode=True)
    memory.penalize("k")  # 2.0
    memory.penalize("k")  # 4.0

    throttle = Throttle(min_interval=0.0, memory=memory)
    assert throttle.penalty_of("k") == 4.0

    # 继续惩罚时以 memory 为准，不重复乘（4 * 2 = 8，不是 4 * 2 * 2）。
    assert throttle.penalize("k") == 8.0
    assert memory.get_state("k")["penalty"] == 8.0


def test_attached_memory_persists_across_restart(tmp_path):
    path = tmp_path / "m.json"
    memory = AntiblockMemory(str(path), single_strike_mode=True)
    throttle = Throttle(min_interval=0.0, memory=memory)
    throttle.penalize("example.com")

    restarted = AntiblockMemory(str(path), single_strike_mode=True)
    assert restarted.get_state("example.com")["penalty"] == 2.0


def test_record_risk_rejects_non_serializable_event(tmp_path):
    """不可 JSON 化的 event 必须在入口拒收，不能拖死后续 save/autosave。"""
    from briefnexus.antiblock import AntiblockMemory

    mem = AntiblockMemory(path=str(tmp_path / "m.json"), single_strike_mode=True)
    import datetime as _dt

    with pytest.raises(ValueError, match="不可 JSON 序列化"):
        mem.record_risk("k", {"ts": _dt.datetime.now(tz=_dt.timezone.utc)})   # datetime 不可序列化

    # 拒收后内存仍干净，可正常使用
    mem.penalize("k")
    mem.save()
    assert mem.get_state("k")["penalty"] == 2.0


def test_autosave_swallows_serialization_failure(tmp_path):
    """绕过 record_risk 直接塞坏值时，autosave 也不炸（显式 save 才抛）。"""
    from briefnexus.antiblock import AntiblockMemory

    mem = AntiblockMemory(path=str(tmp_path / "m.json"), single_strike_mode=True)
    with mem._lock:
        mem._keys["k"] = {"penalty": 2.0, "success_streak": 0,
                            "learned_interval": None, "last_risk_at": None,
                            "risk_events": [{"bad": object()}]}
    # autosave 路径：吞掉 TypeError
    mem._autosave_locked()
    # 显式 save 才抛
    with pytest.raises(TypeError):
        mem.save()


def test_forget_autosave_no_deadlock(tmp_path):
    """forget 走 auto_save 分支不得死锁（普通 Lock 不可重入）。

    历史 bug：forget 持锁后调 save()（save 又拿同一把锁）→ 死锁挂死。
    修复后持锁路径改用 _save_locked。
    """
    import threading

    from briefnexus.antiblock import AntiblockMemory

    mem = AntiblockMemory(path=str(tmp_path / "m.json"))
    mem.penalize("k")
    mem.save()

    done = threading.Event()
    err: list = []

    def _forget():
        try:
            assert mem.forget("k") is True
            assert mem.forget_many(["k", "nope"]) == 0
            done.set()
        except Exception as e:
            err.append(e)
            done.set()

    t = threading.Thread(target=_forget, daemon=True)
    t.start()
    t.join(timeout=5)          # 死锁时 5 秒内完不成
    assert done.is_set(), "forget 死锁（auto_save 分支重入锁挂死）"
    assert not err
    # 落盘后 k 确实没了
    disk = json.loads((tmp_path / "m.json").read_text(encoding="utf-8"))
    assert "k" not in disk["keys"]
