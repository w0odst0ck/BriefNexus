"""凭证池原语：LRU 轮换 + 健康度筛选（纯内存，无持久化）。

设计依据（蓝图 H2）：
  - LRU 管「用谁」——雨露均沾，治闲置风险（闲置即风险）
  - 健康度管「排除谁」——DEAD/RENEWING/ABANDON 跳过；SUSPECT 仍可选
    （濒死还能用，降速是调用方拿 speed_of 自己处理的事）
  - 筛选器不是排序器：不做健康度积分排序，只按状态排除

池只管 ID 与状态映射，**不存凭证本体**（cookie 在应用层的 credentials
体系）——这是 BF 只做库的边界：池是通用原语，不关心凭证长什么样。
"""

from __future__ import annotations

import threading
from collections import OrderedDict

from briefnexus.antiblock.credstate import CredState

# 可被 pick 的状态（其余一律跳过）
_PICKABLE = frozenset({CredState.ACTIVE, CredState.SUSPECT})


class CredentialPool:
    """ID 池：LRU 轮换 + 健康度筛选。

    用法::

        pool = CredentialPool()
        pool.add("boss-account-1")
        pool.add("boss-account-2")
        pool.report("boss-account-1", CredState.SUSPECT)

        pool.pick()   # → "boss-account-2"（1 号被健康度筛掉）
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        """空池起步；内部 OrderedDict 保插入序 + LRU 序。

        内部加锁（与 Throttle/AntiblockMemory 一致）：多线程采集里
        pick/report 并发调用不会踩坏 OrderedDict。
        """
        self._ids: OrderedDict[str, CredState] = OrderedDict()

    def add(self, cred_id: str) -> None:
        with self._lock:
            """加入池。已存在的 ID 幂等（不重复、不清 LRU 位次）。
            空字符串 → ValueError。"""
            if not isinstance(cred_id, str) or not cred_id.strip():
                raise ValueError("cred_id 不能为空字符串")
            if cred_id in self._ids:
                return
            # 新凭证默认可用；状态由 report 更新。
            self._ids[cred_id] = CredState.ACTIVE

    def remove(self, cred_id: str) -> bool:
        with self._lock:
            """移出池。返回是否真的移了（不存在 → False）。"""
            if cred_id in self._ids:
                del self._ids[cred_id]
                return True
            return False

    def report(self, cred_id: str, state: CredState) -> None:
        with self._lock:
            """上报该凭证当前状态（健康度数据源）。
            不在池里的 ID → KeyError（防止拼错 ID 静默失效）。"""
            if cred_id not in self._ids:
                raise KeyError(cred_id)
            if not isinstance(state, CredState):
                raise TypeError("state 必须是 CredState")
            # 只更新健康度，不动 LRU 位次——上报不是「使用」。
            self._ids[cred_id] = state

    def pick(self) -> str | None:
        with self._lock:
            """挑下一个可用凭证：LRU + 健康度筛选。

            语义（蓝图 H2 原话的落地）：
            1. 按最近最少使用序遍历
            2. 跳过不可用状态（非 ACTIVE/SUSPECT）
            3. 挑中的 ID **移到 MRU 位**（刚用过 → 最不优先）
            4. 全部不可用 / 池空 → None（调用方决定等待/告警）

            SUSPECT 可被挑到（濒死还能用，降频是调用方拿
            speed_of(SUSPECT) 自己处理的事——池不管速度）。
            """
            for cred_id, state in self._ids.items():
                if state in _PICKABLE:
                    # 刚用过 → 移到 MRU 位（队尾），下一轮最后才轮到它。
                    self._ids.move_to_end(cred_id)
                    return cred_id
            return None

    def peek_all(self) -> list[tuple[str, CredState]]:
        with self._lock:
            """只读视图：[(cred_id, state), ...] 按 LRU 序。
            诊断用；返回副本，改它不影响池。"""
            return list(self._ids.items())

    def usable_count(self) -> int:
        with self._lock:
            """当前可 pick 的数量（ACTIVE+SUSPECT 的个数）。"""
            return sum(1 for state in self._ids.values() if state in _PICKABLE)

    def __len__(self) -> int:
        with self._lock:
            """池内 ID 总数（含不可用的）。"""
            return len(self._ids)
