"""探活判定与双边防抖测试（对应 19-credential-management.md 三要素）。

不联网、不起浏览器：只测判定规则与 streak 语义。
"""
from __future__ import annotations

from briefnexus.antiblock.credstate import CredState
from briefnexus.antiblock.probe import (
    ProbeDebounce,
    ProbeVerdict,
    classify_probe_response,
    run_due_probes,
)

# ---------------------------------------------------------------- 判定 --


def test_403_429_401_are_blocked():
    for status in (401, 403, 429):
        assert classify_probe_response(status=status) is ProbeVerdict.BLOCKED


def test_network_error_is_its_own_verdict():
    """网络异常不能算凭证死——否则一次抖动就暂停采集。"""
    assert classify_probe_response(error=TimeoutError("boom")) is ProbeVerdict.NETWORK_ERROR


def test_login_redirect_detected():
    assert classify_probe_response(status=302) is ProbeVerdict.LOGIN_REQUIRED
    assert classify_probe_response(status=200, final_url="https://x.com/login?from=1") is ProbeVerdict.LOGIN_REQUIRED


def test_login_json_body_detected():
    v = classify_probe_response(status=200, body='{"code": 1001, "msg": "请先登录"}')
    assert v is ProbeVerdict.LOGIN_REQUIRED


def test_captcha_detected():
    assert classify_probe_response(status=200, body="请完成验证码") is ProbeVerdict.CAPTCHA


def test_custom_markers_are_appended_not_replacing():
    v = classify_probe_response(status=200, body="请扫码", login_markers=("请扫码",))
    assert v is ProbeVerdict.LOGIN_REQUIRED


def test_normal_page_is_ok():
    assert classify_probe_response(status=200, body="<html>用户中心</html>") is ProbeVerdict.OK


def test_unknown_status_not_treated_as_ok():
    assert classify_probe_response(status=500) is ProbeVerdict.BLOCKED


# ---------------------------------------------------------------- 防抖 --


def test_first_failure_degrades_to_suspect_immediately():
    """首见异常就该降半速（SUSPECT 最值钱），但还不判死。"""
    d = ProbeDebounce()
    r = d.record(ProbeVerdict.LOGIN_REQUIRED)
    assert r.state is CredState.SUSPECT
    assert r.changed


def test_three_consecutive_failures_dead():
    d = ProbeDebounce()
    d.record(ProbeVerdict.LOGIN_REQUIRED)
    d.record(ProbeVerdict.LOGIN_REQUIRED)
    r = d.record(ProbeVerdict.LOGIN_REQUIRED)
    assert r.state is CredState.DEAD


def test_single_success_does_not_restore():
    """单次成功不恢复——刚恢复就全速等于重登+高频双信号。"""
    d = ProbeDebounce()
    for _ in range(3):
        d.record(ProbeVerdict.BLOCKED)
    assert d.state is CredState.DEAD
    r = d.record(ProbeVerdict.OK)
    assert r.state is CredState.DEAD          # 一次不够


def test_fail_streak_resets_on_success():
    d = ProbeDebounce()
    d.record(ProbeVerdict.BLOCKED)
    d.record(ProbeVerdict.OK)
    assert d.fail_streak == 0


def test_network_error_does_not_count_as_failure():
    d = ProbeDebounce()
    for _ in range(5):
        r = d.record(ProbeVerdict.NETWORK_ERROR)
    assert r.state is CredState.ACTIVE
    assert d.fail_streak == 0


def test_history_is_bounded():
    d = ProbeDebounce()
    for _ in range(150):
        d.record(ProbeVerdict.NETWORK_ERROR)
    assert len(d.history) <= 100


def test_invalid_threshold_rejected():
    import pytest
    with pytest.raises(ValueError):
        ProbeDebounce(fail_threshold=0)


# ---------------------------------------------------------------- 编排 --


def test_run_due_probes_only_due_ones_in_order():
    calls = []
    out = run_due_probes([30, 10, 60], elapsed_s=45, probe_fn=lambda: calls.append(1) or "ok")
    assert [off for off, _ in out] == [10, 30]
    assert len(calls) == 2


def test_run_due_probes_swallows_exception():
    def boom():
        raise RuntimeError("network down")
    out = run_due_probes([5], elapsed_s=10, probe_fn=boom)
    assert isinstance(out[0][1], RuntimeError)     # 异常被当作结果返回，不抛出
