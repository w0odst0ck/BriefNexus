"""去重存储测试 — 内存模式 / 持久化 / 清理 / 路径由调用方决定（不读环境变量）。"""
from briefnexus.core.dedup import DedupStore

# ---------- 内存模式 ----------

def test_memory_mode_is_default_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = DedupStore()

    assert store.store_path is None
    assert store.is_seen("标题") is False

    store.mark_seen("标题")
    store.save()                      # 内存模式 save() 必须是空操作

    assert store.is_seen("标题") is True
    assert list(tmp_path.iterdir()) == []


def test_memory_mode_dedup_logic_still_works():
    store = DedupStore()
    assert store.filter_new(["a", "b"]) == ["a", "b"]

    store.mark_seen_batch(["a", "b"])
    assert store.filter_new(["a", "b", "c"]) == ["c"]
    assert store.is_seen("a") is True


# ---------- 持久化模式 ----------

def test_persist_roundtrip(tmp_path):
    path = tmp_path / "nested" / ".dedup_store.json"
    store = DedupStore(str(path))
    store.mark_seen("持久化标题", "2026-01-01")
    store.save()

    assert path.exists()

    reloaded = DedupStore(str(path))
    assert reloaded.store_path == str(path)
    assert reloaded.is_seen("持久化标题") is True
    assert reloaded.is_seen("别的标题") is False

    # 内存模式不会读到磁盘上的记录
    assert DedupStore().is_seen("持久化标题") is False


def test_cleanup_removes_old_entries():
    store = DedupStore()              # 内存模式，覆盖逻辑即可
    store.mark_seen("old", "2000-01-01")
    store.mark_seen("fresh", "2999-01-01")

    store.cleanup()

    assert store.is_seen("old") is False
    assert store.is_seen("fresh") is True


# ---------- 库不读环境变量：路径完全由调用方决定 ----------

def test_store_path_not_read_from_env(monkeypatch, tmp_path):
    """DedupStore 自己不解析 BN_DEDUP_PATH —— 接线留给调用方。"""
    monkeypatch.setenv("BN_DEDUP_PATH", str(tmp_path / "dedup.json"))
    store = DedupStore()

    assert store.store_path is None
    assert store.is_seen("标题") is False

    store.mark_seen("标题")
    store.save()                    # 内存模式 save() 仍是空操作
    assert list(tmp_path.iterdir()) == []
