"""stealth 指纹伪装测试 —— 不依赖 playwright、不联网。

覆盖任务书验收点：四维一致性、随机 profile 自洽、context/launch 参数、
STEALTH_JS 的 16 个检测点、Canvas 噪声 seed 来自 profile。
"""
from __future__ import annotations

import dataclasses
import re

import pytest

from briefnexus.antiblock import (
    STEALTH_JS,
    StealthProfile,
    apply_context_options,
    apply_launch_args,
    apply_stealth,
    build_stealth_js,
)

# UA 里的操作系统 → navigator.platform 唯一正确值。
_EXPECTED_PLATFORM = {
    "windows": "Win32",
    "macos": "MacIntel",
    "linux": "Linux x86_64",
}

# locale 与 timezone 必须成对出现，否则就是「语言说中文、时区在纽约」的矛盾。
_ALLOWED_TIMEZONES = {
    "zh-CN": {"Asia/Shanghai", "Asia/Hong_Kong", "Asia/Taipei"},
    "en-US": {"America/New_York", "America/Los_Angeles", "America/Chicago"},
}

_ALLOWED_HW = {4, 8, 12, 16}
_ALLOWED_MEMORY = {4, 8, 16}


def _ua_os(user_agent: str) -> str:
    if "Windows" in user_agent:
        return "windows"
    if "Macintosh" in user_agent or "Mac OS X" in user_agent:
        return "macos"
    assert "Linux" in user_agent or "X11" in user_agent
    return "linux"


def _assert_self_consistent(profile: StealthProfile) -> None:
    """四维一致 + 各字段都在「真实桌面机」的合理范围里。"""
    os_name = _ua_os(profile.user_agent)
    assert profile.platform == _EXPECTED_PLATFORM[os_name], "UA 系统与 platform 不一致"

    assert profile.locale in _ALLOWED_TIMEZONES
    assert profile.timezone_id in _ALLOWED_TIMEZONES[profile.locale], "语言与时区不匹配"

    assert profile.languages, "languages 不能为空"
    assert profile.languages[0] == profile.locale
    assert all(isinstance(language, str) and language for language in profile.languages)

    assert profile.screen[0] > 0 and profile.screen[1] > 0
    assert 0 < profile.viewport[0] <= profile.screen[0]
    assert 0 < profile.viewport[1] <= profile.screen[1]
    assert 0 < profile.screen_avail_height <= profile.screen[1]

    assert profile.device_scale_factor > 0
    assert profile.hardware_concurrency in _ALLOWED_HW
    assert profile.device_memory in _ALLOWED_MEMORY

    assert profile.gpu_vendor and profile.gpu_renderer
    assert isinstance(profile.seed, int) and 0 <= profile.seed < 2**32


# ---------------------------------------------------------------------------
# Profile：四维一致
# ---------------------------------------------------------------------------


def test_windows_zh_is_consistent():
    profile = StealthProfile.windows_zh()

    assert "Windows" in profile.user_agent
    assert profile.platform == "Win32"
    assert profile.timezone_id == "Asia/Shanghai"
    assert profile.locale == "zh-CN"
    assert profile.languages[0] == "zh-CN"
    _assert_self_consistent(profile)


def test_macos_en_is_consistent():
    profile = StealthProfile.macos_en()

    assert "Macintosh" in profile.user_agent
    assert profile.platform == "MacIntel"
    assert profile.timezone_id == "America/New_York"
    assert profile.locale == "en-US"
    _assert_self_consistent(profile)


def test_random_profiles_are_self_consistent():
    """10 次随机必须每次都自洽（不能 UA 是 Windows 却给 MacIntel）。"""
    for _ in range(10):
        _assert_self_consistent(StealthProfile.random())


def test_screen_avail_height_is_not_full_screen():
    """真实桌面有任务栏/菜单栏，availHeight 必须小于 height。"""
    for profile in (StealthProfile.windows_zh(), StealthProfile.macos_en()):
        assert profile.screen_avail_height < profile.screen[1]


# ---------------------------------------------------------------------------
# context / launch 参数
# ---------------------------------------------------------------------------


def test_apply_context_options_has_required_keys():
    profile = StealthProfile.windows_zh()
    options = apply_context_options(profile)

    for key in ("user_agent", "locale", "timezone_id", "viewport"):
        assert key in options

    assert options["user_agent"] == profile.user_agent
    assert options["locale"] == profile.locale
    assert options["timezone_id"] == profile.timezone_id
    assert options["viewport"] == {
        "width": profile.viewport[0],
        "height": profile.viewport[1],
    }
    assert options["screen"] == {
        "width": profile.screen[0],
        "height": profile.screen[1],
    }
    assert options["device_scale_factor"] == profile.device_scale_factor


def test_context_headers_match_user_agent():
    """Client Hints / Accept-Language 必须与 UA、languages 同源。"""
    profile = StealthProfile.windows_zh()
    headers = apply_context_options(profile)["extra_http_headers"]

    major = re.search(r"Chrome/(\d+)", profile.user_agent).group(1)
    assert f'v="{major}"' in headers["sec-ch-ua"]
    assert headers["sec-ch-ua-platform"] == '"Windows"'
    assert headers["Accept-Language"].startswith(profile.locale)


def test_apply_launch_args_contains_automation_override():
    args = apply_launch_args()

    assert "--disable-blink-features=AutomationControlled" in args
    # 返回副本：调用方改列表不能污染模块状态。
    args.append("--evil-flag")
    assert "--evil-flag" not in apply_launch_args()


# ---------------------------------------------------------------------------
# STEALTH_JS：16 个检测点
# ---------------------------------------------------------------------------

# (检测点编号, 说明, 必须出现的关键字)
_STEALTH_POINTS = [
    (1, "navigator.webdriver", ["navigator.webdriver", "delete navProto.webdriver"]),
    (2, "navigator.plugins", ["PluginArray", "PDF Viewer", "navigator.plugins"]),
    (3, "navigator.mimeTypes", ["MimeTypeArray", "mimeTypes", "application/pdf"]),
    (4, "navigator.languages", ["navigator.languages", "P.languages"]),
    (5, "navigator.platform", ["navigator.platform", "P.platform"]),
    (6, "hardwareConcurrency", ["hardwareConcurrency"]),
    (7, "deviceMemory", ["deviceMemory"]),
    (8, "permissions.query", ["Permissions.prototype.query", "notifications"]),
    (9, "WebGL getParameter", ["getParameter", "UNMASKED_RENDERER_WEBGL", "37446"]),
    (10, "Canvas 2D getImageData", ["CanvasRenderingContext2D", "getImageData"]),
    (11, "canvas.toDataURL", ["toDataURL", "HTMLCanvasElement"]),
    (12, "chrome.runtime", ["chrome.runtime", "chromeObject.runtime"]),
    (
        13,
        "chrome.app/csi/loadTimes",
        ["chrome.app", "chromeObject.app", "chromeObject.csi", "chromeObject.loadTimes"],
    ),
    (14, "navigator.maxTouchPoints", ["maxTouchPoints"]),
    (15, "screen 尺寸", ["availHeight", "outerWidth", "devicePixelRatio"]),
    (16, "Intl timeZone", ["Intl.DateTimeFormat", "timeZone", "P.timezone_id"]),
]


@pytest.mark.parametrize(
    ("point", "label", "keywords"),
    _STEALTH_POINTS,
    ids=[f"{point}-{label}" for point, label, _ in _STEALTH_POINTS],
)
def test_stealth_js_covers_detection_point(point, label, keywords):
    for keyword in keywords:
        assert keyword in STEALTH_JS, f"检测点 {point}（{label}）缺少关键字 {keyword!r}"


def test_stealth_js_canvas_noise_is_seeded_from_profile():
    """不同 profile → 不同 JS；同一 profile → 同一 JS（噪声稳定可复现）。"""
    profile = StealthProfile.windows_zh()
    script = build_stealth_js(profile)

    # 模板占位符必须被填掉，否则注入的是坏 JS。
    assert "__BF_PROFILE_JSON__" not in script
    assert "__BF_SEED__" not in script
    assert str(profile.seed) in script
    assert profile.user_agent in script
    assert "Asia/Shanghai" in script

    # 同一 profile 反复构建结果一致（同一 session 内 canvas 指纹不能变）。
    assert build_stealth_js(profile) == script

    # 只改 seed：噪声变了，其余身份不变。
    shifted = dataclasses.replace(profile, seed=(profile.seed + 1) % (2**32))
    assert build_stealth_js(shifted) != script
    assert str(shifted.seed) in build_stealth_js(shifted)

    # 不同 blueprint 的 JS 也必须不同。
    assert build_stealth_js(StealthProfile.macos_en()) != script


def test_build_stealth_js_rejects_non_profile():
    with pytest.raises(TypeError):
        build_stealth_js("not-a-profile")


# ---------------------------------------------------------------------------
# apply_stealth 注入时机 / duck typing
# ---------------------------------------------------------------------------


class _FakePage:
    """只实现 add_init_script 的最小 Page 桩。"""

    def __init__(self):
        self.scripts: list[str] = []

    def add_init_script(self, *, script=None):
        self.scripts.append(script)


def test_apply_stealth_injects_profile_script():
    profile = StealthProfile.windows_zh()
    page = _FakePage()

    assert apply_stealth(page, profile) is None
    assert page.scripts == [build_stealth_js(profile)]


def test_apply_stealth_requires_real_page_and_profile():
    page = _FakePage()

    with pytest.raises(TypeError):
        apply_stealth(None, StealthProfile.windows_zh())
    with pytest.raises(TypeError):
        apply_stealth(object(), StealthProfile.windows_zh())
    with pytest.raises(TypeError):
        apply_stealth(page, "not-a-profile")
