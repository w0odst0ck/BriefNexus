"""持久化去重存储 — 跨天跨运行的标题 MD5 跟踪。

存储格式: ``{ "md5_hex": "first_seen_date", ... }``

存储路径完全由调用方决定：
  - ``store_path=None`` → 纯内存模式，进程退出即丢，不写任何文件；
  - ``store_path="..."`` → 持久化到该路径（目录不存在会自动创建）。

清理：自动清理超过 ``max_days`` 的旧记录。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("briefnexus.dedup")

CST = timezone(timedelta(hours=8))
MAX_DAYS = 30  # 保留 30 天去重历史


class DedupStore:
    """跨天去重存储。

    Args:
        store_path: 持久化文件路径。``None`` 时只在内存中去重，不落盘。
        max_days: 去重历史保留天数。
    """

    def __init__(self, store_path: str | None = None, max_days: int = MAX_DAYS):
        self.store_path = store_path
        self.max_days = max_days
        self._data: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        """从文件加载去重记录；内存模式直接跳过。"""
        if self.store_path is None:
            return
        if os.path.exists(self.store_path):
            try:
                with open(self.store_path, encoding="utf-8") as f:
                    loaded = json.load(f)
                # 顶层必须是 dict，且值必须是字符串（日期）。
                # `{"abc": 123}` 能过 dict 校验，但 cleanup() 里 `v >= cutoff_str`
                # 会 TypeError，属于隐性数据损坏。
                if not isinstance(loaded, dict):
                    raise TypeError(f"顶层不是对象（{type(loaded).__name__}）")
                bad = [k for k, v in loaded.items() if not isinstance(v, str)]
                if bad:
                    raise TypeError(f"{len(bad)} 条记录的日期不是字符串")
                self._data = loaded
            except (OSError, json.JSONDecodeError, TypeError, ValueError) as e:
                logger.warning("去重存储加载失败，重置: %s", e)
                self._data = {}

    def save(self) -> None:
        """持久化到文件；内存模式为空操作。"""
        if self.store_path is None:
            return
        parent = os.path.dirname(os.path.abspath(self.store_path))
        os.makedirs(parent, exist_ok=True)
        with open(self.store_path, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)

    def is_seen(self, title: str) -> bool:
        """检查标题是否已被采集过"""
        key = self._md5(title)
        return key in self._data

    def mark_seen(self, title: str, date: str | None = None) -> None:
        """标记标题为已采集"""
        key = self._md5(title)
        if key not in self._data:
            self._data[key] = date or datetime.now(CST).strftime("%Y-%m-%d")

    def mark_seen_batch(self, titles: list[str], date: str | None = None) -> None:
        """批量标记"""
        today = date or datetime.now(CST).strftime("%Y-%m-%d")
        for t in titles:
            self.mark_seen(t, today)

    def filter_new(self, titles: list[str]) -> list[str]:
        """返回不在去重存储中的新标题"""
        return [t for t in titles if not self.is_seen(t)]

    def cleanup(self) -> None:
        """清理超过 max_days 的旧记录"""
        cutoff = datetime.now(CST) - timedelta(days=self.max_days)
        cutoff_str = cutoff.strftime("%Y-%m-%d")
        before = len(self._data)
        self._data = {
            k: v for k, v in self._data.items()
            if v >= cutoff_str
        }
        after = len(self._data)
        if before != after:
            logger.info("去重存储清理: %d → %d 条 (保留 %d 天)", before, after, self.max_days)

    @staticmethod
    def _md5(text: str) -> str:
        return hashlib.md5(text.encode("utf-8")).hexdigest()
