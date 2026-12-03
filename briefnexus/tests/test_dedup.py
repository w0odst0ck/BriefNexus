"""去重存储测试 — 内存模式 / 持久化 / 清理 / CLI 环境变量接线。"""
import contextlib
import io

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


# ---------- CLI 接线：路径来自 BN_DEDUP_PATH ----------

class _FakeCollector:
    source_name = "stub"
    display_name = "stub"

    def crawl(self, sess):
        return []


class _FakeDedup:
    def __init__(self, store_path=None, max_days=30):
        self.store_path = store_path

    def filter_new(self, titles):
        return titles

    def mark_seen_batch(self, titles, date=None):
        pass

    def save(self):
        pass

    def cleanup(self):
        pass


def _run_cli_with_env(monkeypatch, tmp_path, env_value):
    from briefnexus import cli

    captured = {}

    def fake_dedup(store_path=None, max_days=30):
        captured["path"] = store_path
        return _FakeDedup(store_path, max_days)

    monkeypatch.setattr(cli, "DedupStore", fake_dedup)
    monkeypatch.setattr(cli, "_load_config", lambda *a, **k: {})
    monkeypatch.setattr(cli, "instantiate_collectors", lambda *a, **k: [_FakeCollector()])
    monkeypatch.setattr(cli, "classify", lambda items: None)
    monkeypatch.setattr(cli, "build_report", lambda *a, **k: "{}")
    monkeypatch.setattr(cli, "time", type("T", (), {"sleep": staticmethod(lambda s: None)}))

    if env_value is None:
        monkeypatch.delenv("BN_DEDUP_PATH", raising=False)
    else:
        monkeypatch.setenv("BN_DEDUP_PATH", env_value)

    with contextlib.redirect_stdout(io.StringIO()):
        cli.cmd_run(output_dir=str(tmp_path))

    return captured


def test_cli_reads_dedup_path_from_env(monkeypatch, tmp_path):
    target = str(tmp_path / "dedup.json")
    captured = _run_cli_with_env(monkeypatch, tmp_path, target)
    assert captured["path"] == target


def test_cli_defaults_to_memory_when_env_unset(monkeypatch, tmp_path):
    captured = _run_cli_with_env(monkeypatch, tmp_path, None)
    assert captured["path"] is None
