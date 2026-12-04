"""ProxyPool 地区标签测试：过滤、无匹配、未打标签、旧用法兼容、环境变量。"""
from __future__ import annotations

from briefnexus.antiblock import ProxyPool

CN_A = "http://127.0.0.1:7001"
CN_B = "http://127.0.0.1:7002"
JP = "http://127.0.0.1:7003"


def _clear_proxy_env(monkeypatch) -> None:
    for name in (
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "BN_PROXY_REGIONS",
    ):
        monkeypatch.delenv(name, raising=False)


def test_pick_region_only_returns_matching_proxy():
    pool = ProxyPool(
        proxies=[JP, CN_A, CN_B],
        regions={CN_A: "CN", CN_B: "CN", JP: "JP"},
    )

    assert {pool.pick("CN") for _ in range(10)} == {CN_A, CN_B}
    assert pool.pick("JP") == JP


def test_pick_region_without_match_returns_none():
    pool = ProxyPool(proxies=[JP], regions={JP: "JP"})
    assert pool.pick("CN") is None
    assert pool.pick("US") is None


def test_untagged_proxy_never_matches_region_request():
    pool = ProxyPool(proxies=[JP])
    assert pool.pick("CN") is None
    # 但不约束地区时仍可用（旧行为）。
    assert pool.pick() == JP


def test_regions_constructor_registers_unknown_proxy():
    pool = ProxyPool(regions={JP: "JP"})
    assert pool.pick("JP") == JP
    assert pool.stats()[JP]["region"] == "JP"


def test_set_region_adds_changes_and_clears_tag():
    pool = ProxyPool(proxies=[CN_A])
    assert pool.pick("CN") is None

    pool.set_region(CN_A, "CN")
    assert pool.pick("CN") == CN_A
    assert pool.stats()[CN_A]["region"] == "CN"

    pool.set_region(CN_A, None)
    assert pool.pick("CN") is None
    assert pool.pick() == CN_A


def test_set_region_registers_unknown_proxy():
    pool = ProxyPool()
    pool.set_region(JP, "JP")
    assert pool.pick("JP") == JP


def test_cooled_down_region_does_not_fall_back_to_other_region():
    pool = ProxyPool(
        proxies=[CN_A, JP],
        regions={CN_A: "CN", JP: "JP"},
        cooldown=60.0,
        fail_threshold=3,
    )
    for _ in range(3):
        pool.report_fail(CN_A)

    assert pool.pick("CN") is None
    assert pool.pick("JP") == JP


def test_old_usage_without_regions_is_unchanged():
    pool = ProxyPool(proxies=[CN_A, JP])
    assert {pool.pick() for _ in range(6)} == {CN_A, JP}
    assert pool.stats()[CN_A]["region"] is None

    # 位置参数（cooldown / fail_threshold）仍按旧顺序绑定。
    positional = ProxyPool([CN_A], 60.0, 3)
    for _ in range(3):
        positional.report_fail(CN_A)
    assert positional.pick() is None


def test_from_env_reads_region_map(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", CN_A)
    monkeypatch.setenv("BN_PROXY_REGIONS", f"{CN_A}=JP, http://ignored:1 = CN")

    pool = ProxyPool.from_env()

    assert pool.pick("JP") == CN_A
    assert pool.pick("CN") is None
    # 只给地区、不在代理环境变量里的 URL 不被加进池子。
    assert "http://ignored:1" not in pool.stats()


def test_from_env_without_region_map_leaves_untagged(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", CN_A)

    pool = ProxyPool.from_env()
    assert pool.stats()[CN_A]["region"] is None
    assert pool.pick() == CN_A


def test_from_env_ignores_malformed_region_entries(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", CN_A)
    monkeypatch.setenv("BN_PROXY_REGIONS", "garbage,,=CN,http://x:1=")

    pool = ProxyPool.from_env()
    assert pool.stats()[CN_A]["region"] is None
    assert pool.pick("CN") is None
