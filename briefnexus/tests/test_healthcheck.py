"""healthcheck.check_collectors 单测 — stub 采集器，不发起任何真实网络请求。

覆盖: 全 ok / 单源异常不中断其它源 / 硬超时不挂死 / domain 过滤透传 /
      on_progress 回调 / interval 间隔 / render 会话选择 /
      config 透传与默认配置 / 参数校验 / 不写任何文件。
"""
import os
import tempfile
import time
import unittest
from unittest import mock

import requests

from briefnexus import healthcheck
from briefnexus.core.base import BaseCollector, NewsItem
from briefnexus.core.render import RenderAwareSession


class OkStub(BaseCollector):
    """正常采集器: 返回 2 条"""

    source_name = "stub_ok"
    display_name = "Stub OK"
    domains = ["stub"]

    def crawl(self, sess):
        return [NewsItem(title=f"stub item {i}", url=f"http://stub/{i}") for i in range(2)]


class FailStub(BaseCollector):
    """异常采集器: crawl 抛任意异常"""

    source_name = "stub_fail"
    display_name = "Stub Fail"
    domains = ["stub"]

    def crawl(self, sess):
        raise RuntimeError("stub boom")


class TimeoutStub(BaseCollector):
    """超时采集器: 挂起远超过时值，由外层硬超时兜底"""

    source_name = "stub_timeout"
    display_name = "Stub Timeout"
    domains = ["stub"]

    def crawl(self, sess):
        time.sleep(30)


class _RecStub(BaseCollector):
    """记录收到的会话，用于验证 render 选择"""

    source_name = "stub_rec"
    display_name = "Stub Rec"
    domains = ["stub"]

    def __init__(self):
        super().__init__(max_age=7)
        self.seen = None

    def crawl(self, sess):
        self.seen = sess
        return []


def _patch_registry(instances):
    """patch 注册表两个入口，让 check_collectors 只看到 stub（不碰真实注册表/网络）"""
    classes = {inst.source_name: type(inst) for inst in instances}
    return (
        mock.patch("briefnexus.healthcheck.get_collector_classes", return_value=classes),
        mock.patch("briefnexus.healthcheck.instantiate_collectors", return_value=instances),
    )


class CheckCollectorsTest(unittest.TestCase):

    def test_all_ok(self):
        instances = [OkStub(), OkStub(), OkStub()]
        p_classes, p_inst = _patch_registry(instances)
        with p_classes, p_inst:
            results = healthcheck.check_collectors(timeout=5, interval=0, config={})

        self.assertEqual(len(results), 3)
        self.assertTrue(all(r.status == "ok" for r in results))
        self.assertTrue(all(r.items == 2 for r in results))
        self.assertTrue(all(r.error is None for r in results))
        self.assertTrue(all(r.domains == "stub" for r in results))
        self.assertTrue(all(r.duration >= 0 for r in results))

    def test_failed_source_does_not_abort_others(self):
        instances = [OkStub(), FailStub(), TimeoutStub()]
        p_classes, p_inst = _patch_registry(instances)
        with p_classes, p_inst:
            results = healthcheck.check_collectors(
                timeout=1, interval=0, config={}
            )

        self.assertEqual(len(results), 3)
        self.assertEqual([r.status for r in results], ["ok", "failed", "failed"])
        self.assertEqual(results[1].error, "RuntimeError: stub boom")
        self.assertIn("TimeoutError", results[2].error)

    def test_timeout_marks_failed_without_hang(self):
        instances = [TimeoutStub()]
        p_classes, p_inst = _patch_registry(instances)
        with p_classes, p_inst:
            t0 = time.monotonic()
            results = healthcheck.check_collectors(timeout=1, interval=0, config={})
            elapsed = time.monotonic() - t0

        self.assertEqual(results[0].status, "failed")
        self.assertLess(elapsed, 5)  # 1s 硬超时兜底，远小于 stub 的 30s
        self.assertIn("TimeoutError", results[0].error)

    def test_session_build_failure_marks_only_that_source(self):
        instances = [OkStub(), OkStub()]
        p_classes, p_inst = _patch_registry(instances)
        real_make = healthcheck._make_session
        calls = {"n": 0}

        def flaky(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("session boom")
            return real_make(**kwargs)

        with p_classes, p_inst, mock.patch(
            "briefnexus.healthcheck._make_session", side_effect=flaky
        ):
            results = healthcheck.check_collectors(timeout=5, interval=0, config={})

        self.assertEqual([r.status for r in results], ["failed", "ok"])
        self.assertEqual(results[0].error, "RuntimeError: session boom")

    def test_domain_filter_passed_through(self):
        instances = [OkStub()]
        classes = {inst.source_name: type(inst) for inst in instances}
        with mock.patch(
            "briefnexus.healthcheck.get_collector_classes", return_value=classes
        ) as m_classes, mock.patch(
            "briefnexus.healthcheck.instantiate_collectors", return_value=instances
        ) as m_inst:
            results = healthcheck.check_collectors(
                domain="finance", timeout=5, interval=0, config={}
            )

        self.assertEqual(len(results), 1)
        # 过滤逻辑在 registry 内部；此处验证透传
        self.assertEqual(m_classes.call_args.kwargs.get("domains"), "finance")
        self.assertEqual(m_inst.call_args.kwargs.get("domains"), "finance")

    def test_config_is_passed_through(self):
        cfg = {"sources": {"stub_ok": {"enabled": True}}}
        instances = [OkStub()]
        classes = {inst.source_name: type(inst) for inst in instances}
        with mock.patch(
            "briefnexus.healthcheck.get_collector_classes", return_value=classes
        ) as m_classes, mock.patch(
            "briefnexus.healthcheck.instantiate_collectors", return_value=instances
        ) as m_inst:
            healthcheck.check_collectors(timeout=5, interval=0, config=cfg)

        self.assertIs(m_classes.call_args.args[0], cfg)
        self.assertIs(m_inst.call_args.args[0], cfg)

    def test_config_none_loads_default(self):
        instances = [OkStub()]
        default_cfg = {"sources": {"stub_ok": {"enabled": True}}}
        classes = {inst.source_name: type(inst) for inst in instances}
        with mock.patch(
            "briefnexus.healthcheck._load_default_config", return_value=default_cfg
        ) as m_default, mock.patch(
            "briefnexus.healthcheck.get_collector_classes", return_value=classes
        ) as m_classes, mock.patch(
            "briefnexus.healthcheck.instantiate_collectors", return_value=instances
        ):
            healthcheck.check_collectors(timeout=5, interval=0)

        m_default.assert_called_once_with()
        self.assertIs(m_classes.call_args.args[0], default_cfg)

    def test_on_progress_called_once_per_result(self):
        instances = [OkStub(), FailStub()]
        p_classes, p_inst = _patch_registry(instances)
        seen = []
        with p_classes, p_inst:
            results = healthcheck.check_collectors(
                timeout=5, interval=0, config={}, on_progress=seen.append
            )

        self.assertEqual(len(seen), 2)
        self.assertEqual(seen, results)

    def test_interval_sleeps_between_sources(self):
        instances = [OkStub(), OkStub(), OkStub()]
        p_classes, p_inst = _patch_registry(instances)
        with p_classes, p_inst, mock.patch(
            "briefnexus.healthcheck.time.sleep"
        ) as m_sleep:
            healthcheck.check_collectors(timeout=5, interval=0.4, config={})

        # 3 个源 → 2 次间隔（最后一个源之后不 sleep）
        self.assertEqual(m_sleep.call_count, 2)

    def test_no_interval_does_not_sleep(self):
        instances = [OkStub(), OkStub()]
        p_classes, p_inst = _patch_registry(instances)
        with p_classes, p_inst, mock.patch(
            "briefnexus.healthcheck.time.sleep"
        ) as m_sleep:
            healthcheck.check_collectors(timeout=5, interval=0, config={})

        m_sleep.assert_not_called()

    def test_render_true_wraps_session(self):
        collector = _RecStub()
        p_classes, p_inst = _patch_registry([collector])
        with p_classes, p_inst:
            results = healthcheck.check_collectors(
                timeout=5, interval=0, config={}, render=True
            )

        self.assertEqual(results[0].status, "ok")
        self.assertIsInstance(collector.seen, RenderAwareSession)
        self.assertIsInstance(collector.seen._session, requests.Session)

    def test_render_false_uses_plain_session(self):
        collector = _RecStub()
        p_classes, p_inst = _patch_registry([collector])
        with p_classes, p_inst:
            healthcheck.check_collectors(
                timeout=5, interval=0, config={}, render=False
            )

        self.assertIsInstance(collector.seen, requests.Session)
        self.assertNotIsInstance(collector.seen, RenderAwareSession)

    def test_invalid_timeout_raises(self):
        with self.assertRaises(ValueError):
            healthcheck.check_collectors(timeout=0, interval=0, config={})

    def test_invalid_interval_raises(self):
        with self.assertRaises(ValueError):
            healthcheck.check_collectors(timeout=1, interval=-0.1, config={})

    def test_no_collectors_returns_empty(self):
        with mock.patch(
            "briefnexus.healthcheck.get_collector_classes", return_value={}
        ), mock.patch(
            "briefnexus.healthcheck.instantiate_collectors", return_value=[]
        ):
            results = healthcheck.check_collectors(timeout=5, interval=0, config={})

        self.assertEqual(results, [])

    def test_writes_no_files(self):
        instances = [OkStub(), FailStub()]
        p_classes, p_inst = _patch_registry(instances)
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            try:
                os.chdir(tmp)
                with p_classes, p_inst:
                    healthcheck.check_collectors(timeout=5, interval=0, config={})
                self.assertEqual(os.listdir(tmp), [])
            finally:
                os.chdir(cwd)

    def test_check_result_defaults(self):
        r = healthcheck.CheckResult("src")
        self.assertEqual(r.source, "src")
        self.assertEqual(r.display_name, "")
        self.assertEqual(r.domains, "")
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.items, 0)
        self.assertEqual(r.duration, 0.0)
        self.assertIsNone(r.error)


if __name__ == "__main__":
    unittest.main()

def test_keyboard_interrupt_not_swallowed(monkeypatch):
    """Ctrl-C 不能被 _crawl_once 吞掉（BaseException → Exception 的原因）。

    采集器内部抛 KeyboardInterrupt 时，巡检不该把它记成「该源 failed」，
    而应该让它照常向上传播，否则用户没法中断。
    """
    from briefnexus import healthcheck

    class _Collector:
        source_name = "boom"
        display_name = "Boom"
        domains = ["test"]

        def crawl(self, sess):
            raise KeyboardInterrupt

    # daemon 线程里的 KeyboardInterrupt 不会传回主线程，但至少要确认
    # 实现用的是 except Exception（而不是 BaseException）——直接查源码语义：
    import inspect

    src = inspect.getsource(healthcheck._crawl_once)
    assert "except Exception" in src
    assert "except BaseException" not in src

    # 普通异常仍然被记为 failed（行为未回退）
    class _Boom(_Collector):
        def crawl(self, sess):
            raise ValueError("boom")

    items, err = healthcheck._crawl_once(_Boom(), object(), 5.0)
    assert items is None and "ValueError" in err
