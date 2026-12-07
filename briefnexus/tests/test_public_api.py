"""公开接口快照测试：__all__ 里的符号名与签名一旦变化就必须显式确认。

为什么库自己要有这个测试：
    "BF 更新不破坏消费者" 不能靠口头承诺。消费者（如 RC）依赖的是 __all__ 里的
    符号与签名；这两个东西被改动而没人注意时，坏掉的是别人的生产环境。
    这里把接口冻结成一份基线文件，改动必须同时改基线 + 升版本号，否则测试红。

怎么处理一次有意的接口变更：
    1. 想清楚是哪种变更
         加符号          → minor（2.1.0 → 2.2.0）
         删/改名/改签名  → major（2.x → 3.0.0），且旧符号保留一个版本做弃用
    2. 改代码
    3. 重新生成基线：
         python -m briefnexus.tests.test_public_api --update
    4. 改 pyproject 的 version + 写 CHANGELOG.md
    5. 跑全量测试，提交时把基线一起带上

基线文件：briefnexus/tests/api_snapshot.json（要进版本库）
"""
from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

import briefnexus

SNAPSHOT_PATH = Path(__file__).with_name("api_snapshot.json")


def _describe(obj) -> dict:
    """把一个公开符号压成可比较的描述。"""
    if inspect.isclass(obj):
        kind = "class"
        try:
            sig = str(inspect.signature(obj.__init__))
        except (TypeError, ValueError):      # 内建/C 扩展类拿不到签名
            sig = "<no signature>"
    elif callable(obj):
        kind = "function"
        try:
            sig = str(inspect.signature(obj))
        except (TypeError, ValueError):
            sig = "<no signature>"
    else:
        kind = "value"
        sig = ""
    return {"kind": kind, "signature": sig}


def build_snapshot() -> dict:
    """当前接口快照：{符号名: {kind, signature}}，按名字排序保证可 diff。"""
    snap = {}
    for name in sorted(briefnexus.__all__):
        snap[name] = _describe(getattr(briefnexus, name))
    return snap


def _load_baseline() -> dict:
    if not SNAPSHOT_PATH.exists():
        return {}
    return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))


def test_every_public_name_is_importable():
    """__all__ 里写的每个名字都必须真的能从顶层取到。"""
    broken = []
    for name in briefnexus.__all__:
        try:
            getattr(briefnexus, name)
        except Exception as exc:
            broken.append(f"{name}: {exc}")
    assert not broken, "__all__ 里有取不到的名字：\n" + "\n".join(broken)


def test_public_api_matches_snapshot():
    """接口与基线一致：改名/删符号/改签名都会在这里红。"""
    baseline = _load_baseline()
    current = build_snapshot()

    added = sorted(set(current) - set(baseline))
    removed = sorted(set(baseline) - set(current))
    changed = sorted(
        name for name in set(current) & set(baseline)
        if current[name] != baseline[name]
    )

    problems = []
    if added:
        problems.append(f"新增符号（minor 变更，需改 version + 重生成基线）: {added}")
    if removed:
        problems.append(f"删除符号（major 变更，需先弃用）: {removed}")
    if changed:
        detail = [
            f"  {n}: {baseline[n]} -> {current[n]}" for n in changed
        ]
        problems.append("签名变化（major 变更，需先弃用）:\n" + "\n".join(detail))

    assert not problems, "\n".join(
        ["公开接口与基线不一致：", *problems,
         "",
         "确认是有意变更后执行：",
         "  python -m briefnexus.tests.test_public_api --update",
         "并同步 pyproject 的 version 与 CHANGELOG.md"]
    )


def update_snapshot() -> None:
    """重新生成基线（供 --update 使用，测试内部不调用）。"""
    SNAPSHOT_PATH.write_text(
        json.dumps(build_snapshot(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    if "--update" in sys.argv:
        update_snapshot()
        print(f"已更新接口基线：{SNAPSHOT_PATH}（记得改 version + CHANGELOG）")
    else:
        print("用法：python -m briefnexus.tests.test_public_api --update")
