"""浏览器指纹伪装：一套「四维自洽」的身份 + 16 项运行时特征修复。

用途：
    ``render_worker.py`` 里的 ``browser.new_context()`` 是默认配置，默认配置的
    Chromium headless 会同时暴露 ``navigator.webdriver=true``、空 plugins、
    软件渲染 WebGL、UTC 时区、en-US 语言等特征。风控不是「见 headless 就杀」，
    而是「见到一堆默认特征同时出现就杀」。所以这里不做「完美伪装」，只把默认
    露馅点改回真实桌面浏览器的常见值。

设计依据（知识库 17 号「四层检测体系」）：
    - 特征层（②）是环境问题，requests 打不了；上 Playwright 之后必须把指纹
      修到自洽，否则等于白上。
    - **伪装的关键是一致性**：UA 说 Windows、platform 报 Linux、时区 UTC、
      语言 en-US —— 单看每项都「正常」，合起来就自相矛盾。因此四个维度
      （UA / platform / 时区 / 语言）必须出自同一份 profile，不能各写各的。

用法::

    from briefnexus.antiblock import StealthProfile, apply_context_options, apply_stealth

    profile = StealthProfile.windows_zh()
    browser = p.chromium.launch(headless=True, args=apply_launch_args())
    context = browser.new_context(**apply_context_options(profile))
    page = context.new_page()
    apply_stealth(page, profile)      # 必须在 page.goto() 之前
    page.goto(url)

设计取舍：
    - 不依赖 ``playwright-stealth``，也不 import playwright：本模块只产出 JS 字符串
      与 context/launch 参数，不碰渲染器实现，保持「可注入、可单测」。
    - Canvas 噪声用 profile 的固定 seed 做**确定性**扰动，不是 ``Math.random()``。
      同一 profile 在同一页面里多次 ``toDataURL`` 结果必须一致；否则刷新一次指纹
      就变，比不伪装还显眼。不同 profile（不同 session）seed 不同，canvas 哈希
      才不同。
    - 不追求「完美值」：plugins 给 4 个常见 PDF/Native Client 插件，硬件并发给
      4/8/12/16 这些常见档位。过于整齐（比如 32 核 + 空插件）反而突出。
    - ``STEALTH_JS`` 是模板（内含 ``__BF_PROFILE_JSON__`` / ``__BF_SEED__`` 占位符），
      真正注入前必须经 :func:`build_stealth_js` 填值；直接注入模板会得到带占位符
      的坏 JS。
"""
from __future__ import annotations

import json
import random
import secrets
from dataclasses import dataclass, field

from briefnexus.antiblock.useragent import UserAgentPool

# Chrome 主版本集中在这里：UA 与 Client Hints 由 useragent.hints_for() 从同一串
# UA 解析，改版本时只需改这里，不会出现「UA 131、hints 说 128」的自相矛盾。
_CHROME = "131.0.0.0"

# 常见桌面 GPU 字符串。真实浏览器报的是 ANGLE 包装后的字符串，直接报
# "Intel" / "NVIDIA" 反而像脚本拼的。
_GPU_INTEL_WIN = (
    "Google Inc. (Intel)",
    "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)",
)
_GPU_APPLE = (
    "Google Inc. (Apple)",
    "ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)",
)
_GPU_INTEL_LINUX = (
    "Google Inc. (Intel)",
    "ANGLE (Intel, Mesa Intel(R) UHD Graphics 620 (KBL GT2), OpenGL 4.6)",
)


@dataclass
class StealthProfile:
    """一套自洽的伪装身份（四维一致：UA / platform / 时区 / 语言）。

    字段全部来自同一份 blueprint，构造完成后不再单独改某一项 —— 单独改一项正是
    「UA 是 Windows 却报 MacIntel」这类指纹矛盾的来源。
    """

    user_agent: str
    platform: str  # "Win32" | "MacIntel" | "Linux x86_64"
    timezone_id: str  # "Asia/Shanghai" | "America/New_York" ...
    locale: str  # "zh-CN" | "en-US"
    languages: list[str]  # navigator.languages，必须与 locale 一致
    screen: tuple[int, int]  # 物理屏幕逻辑分辨率
    viewport: tuple[int, int]  # 内容区尺寸，必须 <= screen
    device_scale_factor: float
    hardware_concurrency: int  # navigator.hardwareConcurrency（常见 4/8/12/16）
    device_memory: int  # navigator.deviceMemory（GB，4/8/16）
    # 以下两项不在任务书的最小字段表里，但 WebGL 伪装需要「与平台匹配的 GPU」：
    # Windows 报 Apple M1 同样是自相矛盾。
    gpu_vendor: str = _GPU_INTEL_WIN[0]
    gpu_renderer: str = _GPU_INTEL_WIN[1]
    # Canvas 噪声 seed：每个 profile 实例固定，实例之间随机。
    # 固定的是「同一 session 内一致」，随机的是「不同 session 不同」。
    seed: int = field(default_factory=lambda: secrets.randbits(32))

    @property
    def screen_avail_height(self) -> int:
        """可用屏幕高度（扣掉任务栏/菜单栏），与平台习惯一致。

        真实桌面里 ``screen.availHeight != screen.height``；两者相等反而是
        无边距无任务栏的「虚拟屏」特征。
        """
        height = self.screen[1]
        if self.platform == "Win32":
            return height - 40  # Windows 任务栏
        if self.platform == "MacIntel":
            return height - 25  # macOS 菜单栏
        return height - 27  # 常见 Linux 面板

    @classmethod
    def windows_zh(cls) -> StealthProfile:
        """Windows 10/11 + 简体中文 + 上海时区（国内站点最常见的组合）。"""
        return _profile_from_blueprint(_BLUEPRINTS[0])

    @classmethod
    def macos_en(cls) -> StealthProfile:
        """macOS + 英文 + 纽约时区（海外站点常见的组合）。"""
        return _profile_from_blueprint(_BLUEPRINTS[2])

    @classmethod
    def random(cls) -> StealthProfile:
        """随机但自洽：整条 blueprint 一起选，绝不让 UA 与 platform 各选各的。"""
        blueprint = random.choice(_BLUEPRINTS)
        viewport = random.choice(blueprint["viewports"])
        hardware, memory = random.choice(_HW_MEMORY_PAIRS)
        return _profile_from_blueprint(
            blueprint,
            viewport=viewport,
            hardware_concurrency=hardware,
            device_memory=memory,
        )


# 每条 blueprint 内的所有字段都互相匹配：UA 的系统 ↔ platform ↔ GPU ↔ 时区/语言。
# random() 只在这几条完整身份之间挑，不做字段级随机，避免拼出不存在的机器。
_BLUEPRINTS: list[dict] = [
    {
        "user_agents": [
            (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) Chrome/{_CHROME} Safari/537.36"
            )
        ],
        "platform": "Win32",
        "timezone_id": "Asia/Shanghai",
        "locale": "zh-CN",
        "languages": ["zh-CN", "zh", "en"],
        "screen": (1920, 1080),
        "viewports": [(1920, 969), (1536, 864), (1366, 728)],
        "device_scale_factor": 1.0,
        "hardware_concurrency": 8,
        "device_memory": 8,
        "gpu": _GPU_INTEL_WIN,
    },
    {
        "user_agents": [
            (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) Chrome/{_CHROME} Safari/537.36"
            )
        ],
        "platform": "Win32",
        "timezone_id": "America/Los_Angeles",
        "locale": "en-US",
        "languages": ["en-US", "en"],
        "screen": (1920, 1080),
        "viewports": [(1920, 969), (1536, 864)],
        "device_scale_factor": 1.0,
        "hardware_concurrency": 8,
        "device_memory": 8,
        "gpu": _GPU_INTEL_WIN,
    },
    {
        "user_agents": [
            (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) Chrome/{_CHROME} Safari/537.36"
            )
        ],
        "platform": "MacIntel",
        "timezone_id": "America/New_York",
        "locale": "en-US",
        "languages": ["en-US", "en"],
        "screen": (2560, 1440),
        "viewports": [(1440, 900), (1728, 1117)],
        "device_scale_factor": 2.0,
        "hardware_concurrency": 8,
        "device_memory": 8,
        "gpu": _GPU_APPLE,
    },
    {
        "user_agents": [
            (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) Chrome/{_CHROME} Safari/537.36"
            )
        ],
        "platform": "Linux x86_64",
        "timezone_id": "Asia/Shanghai",
        "locale": "zh-CN",
        "languages": ["zh-CN", "zh", "en"],
        "screen": (1920, 1080),
        "viewports": [(1920, 969), (1366, 728)],
        "device_scale_factor": 1.0,
        "hardware_concurrency": 4,
        "device_memory": 8,
        "gpu": _GPU_INTEL_LINUX,
    },
]

# 硬件并发与内存的常见搭配。随机时成对取，避免拼出「16 核 4G 内存」这种
# 只会出现在虚拟机/容器里的组合（那本身就是一条可疑特征）。
_HW_MEMORY_PAIRS: tuple[tuple[int, int], ...] = (
    (4, 4),
    (4, 8),
    (8, 8),
    (8, 16),
    (12, 16),
    (16, 16),
)


def _profile_from_blueprint(
    blueprint: dict,
    viewport: tuple[int, int] | None = None,
    hardware_concurrency: int | None = None,
    device_memory: int | None = None,
) -> StealthProfile:
    """用一条完整 blueprint 构造 profile；只允许改「不影响身份一致性」的项。

    viewport / 核数 / 内存可以在常见档位里浮动，UA、platform、时区、语言、
    GPU 永远来自同一条 blueprint。seed 每个实例独立随机：同一个 ``windows_zh()``
    在两个 session 里应有不同的 canvas 哈希，否则多账号一眼就能串起来。
    """
    gpu_vendor, gpu_renderer = blueprint["gpu"]
    return StealthProfile(
        user_agent=blueprint["user_agents"][0],
        platform=blueprint["platform"],
        timezone_id=blueprint["timezone_id"],
        locale=blueprint["locale"],
        languages=list(blueprint["languages"]),
        screen=tuple(blueprint["screen"]),
        viewport=tuple(viewport or blueprint["viewports"][0]),
        device_scale_factor=blueprint["device_scale_factor"],
        # 显式 None 才回落默认；0 是非法值但必须原样传给下游校验，
        # 不能用 `or`（否则 0 被静默替换成默认值，错误被掩盖）
        hardware_concurrency=(
            blueprint["hardware_concurrency"] if hardware_concurrency is None else hardware_concurrency
        ),
        device_memory=(
            blueprint["device_memory"] if device_memory is None else device_memory
        ),
        gpu_vendor=gpu_vendor,
        gpu_renderer=gpu_renderer,
    )


def _accept_language(languages: list[str]) -> str:
    """把 navigator.languages 转成 Accept-Language，保持两者一致。

    请求头说 en-US、navigator.languages 说 zh-CN 是经典破绽，所以两者从同一个
    列表生成。
    """
    parts: list[str] = []
    for index, language in enumerate(languages):
        if index == 0:
            parts.append(language)
        else:
            quality = max(0.1, 1.0 - index * 0.1)
            parts.append(f"{language};q={quality:.1f}")
    return ",".join(parts)


def apply_context_options(profile: StealthProfile) -> dict:
    """产出 ``browser.new_context()`` 要用的参数。

    ``locale`` / ``timezone_id`` / ``viewport`` / ``screen`` 交给浏览器引擎自己
    生效（比 JS 事后改更可信：JS 改出来的值和 ``Date`` 的真实偏移可能对不上）。
    ``extra_http_headers`` 复用 UA 推导出的 Client Hints，保证 UA 与
    Sec-Ch-Ua 版本严格一致。
    """
    headers = UserAgentPool.hints_for(profile.user_agent)
    headers["Accept-Language"] = _accept_language(profile.languages)
    return {
        "user_agent": profile.user_agent,
        "locale": profile.locale,
        "timezone_id": profile.timezone_id,
        "viewport": {"width": profile.viewport[0], "height": profile.viewport[1]},
        "screen": {"width": profile.screen[0], "height": profile.screen[1]},
        "device_scale_factor": profile.device_scale_factor,
        "is_mobile": False,
        "has_touch": False,
        "color_scheme": "light",
        "extra_http_headers": headers,
    }


# launch 参数只放「启动时就该关掉」的东西。刻意不加 ``--disable-gpu``：
# 那会把 WebGL 降成软件渲染，正好制造第 2 个露馅点。
_LAUNCH_ARGS = [
    # 干掉 Chromium 自己加的 --enable-automation（navigator.webdriver 的来源之一）
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-infobars",
    # 后台标签页节流会让计时类行为检测出现异常间隔，一并关掉
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    # 容器里 /dev/shm 太小会让页面随机崩，和反爬无关但影响稳定性
    "--disable-dev-shm-usage",
    "--force-color-profile=srgb",
]


def apply_launch_args() -> list[str]:
    """产出 ``browser_type.launch()`` 要用的反检测参数（返回副本，防误改）。"""
    return list(_LAUNCH_ARGS)


# 注入脚本模板。所有 profile 相关的值都走占位符，由 build_stealth_js() 替换；
# 这里不用 str.format，因为 JS 里全是花括号，格式化会把代码吃掉。
STEALTH_JS = r"""
(() => {
  'use strict';

  const P = __BF_PROFILE_JSON__;
  const SEED = __BF_SEED__;

  // 固定种子的伪随机（mulberry32）。绝不能用 Math.random：那样每次刷新 canvas
  // 哈希都变，反而比「默认 headless」更异常。同一 profile 的所有扰动都基于它。
  const mulberry32 = (seed) => {
    let a = seed | 0;
    return () => {
      a = (a + 0x6D2B79F5) | 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  };

  const define = (target, prop, getter) => {
    try {
      Object.defineProperty(target, prop, {
        get: getter, configurable: true, enumerable: true,
      });
    } catch (e) { /* 老浏览器/冻结属性：跳过，别把页面搞崩 */ }
  };

  // 把普通对象伪装成 Array-like 接口对象（PluginArray / MimeTypeArray），
  // 使 instanceof 与 length/item/namedItem 都看起来正常。
  const makeArrayLike = (ctorName, entries) => {
    let target = {};
    try { target = Object.create(window[ctorName].prototype); } catch (e) {}
    for (let i = 0; i < entries.length; i += 1) target[i] = entries[i];
    define(target, 'length', () => entries.length);
    target.item = (index) => target[index] || null;
    target.namedItem = (name) => {
      for (let i = 0; i < entries.length; i += 1) {
        const entry = target[i];
        if (!entry) continue;
        if (entry.name === name || entry.type === name) return entry;
      }
      return null;
    };
    return target;
  };

  const navProto = Navigator.prototype;

  // 1. navigator.webdriver：自动化标志。删掉原型链上的属性，让 "in" 检查也落空；
  //    删不掉时退化为 getter 返回 undefined（同样为假值）。
  try {
    const descriptor = Object.getOwnPropertyDescriptor(navProto, 'webdriver');
    if (!descriptor || descriptor.configurable) delete navProto.webdriver;
  } catch (e) {}
  try { delete navigator.webdriver; } catch (e) {}
  if (navigator.webdriver) {
    define(navProto, 'webdriver', () => undefined);
  }

  // 2 + 3. navigator.plugins / navigator.mimeTypes：真实 Chrome 桌面版不会是
  //        空数组。给 4 个常见插件（3 个 PDF 查看器 + Native Client），
  //        不追求「插件很多」。
  const plugins = [
    { name: 'PDF Viewer', filename: 'internal-pdf-viewer',
      description: 'Portable Document Format', length: 2 },
    { name: 'Chrome PDF Viewer', filename: 'internal-pdf-viewer',
      description: 'Portable Document Format', length: 2 },
    { name: 'Chromium PDF Viewer', filename: 'internal-pdf-viewer',
      description: 'Portable Document Format', length: 2 },
    { name: 'Native Client', filename: 'internal-nacl-plugin',
      description: 'Native Client Executable', length: 2 },
  ];
  const pluginList = makeArrayLike('PluginArray', plugins);
  pluginList.refresh = () => undefined;

  const mimeEntries = [
    { type: 'application/pdf', description: 'Portable Document Format',
      suffixes: 'pdf', enabledPlugin: pluginList[0] },
    { type: 'text/pdf', description: 'Portable Document Format',
      suffixes: 'pdf', enabledPlugin: pluginList[1] },
    { type: 'application/x-nacl', description: 'Native Client Executable',
      suffixes: 'nacl', enabledPlugin: pluginList[3] },
    { type: 'application/x-pnacl', description: 'Portable Native Client Executable',
      suffixes: 'nacl', enabledPlugin: pluginList[3] },
  ];
  const mimeList = makeArrayLike('MimeTypeArray', mimeEntries);

  define(navProto, 'plugins', () => pluginList);
  define(navProto, 'mimeTypes', () => mimeList);

  // 4. navigator.languages / language：与 profile.locale 一致，同时保证
  //    Accept-Language 也是从同一列表生成的（见 apply_context_options）。
  //    真实 Navigator.languages 每次返回同一个冻结数组，这里也缓存 + 冻结，
  //    否则 navigator.languages === navigator.languages 会是 false。
  const LANGUAGES = Object.freeze(P.languages.slice());
  define(navProto, 'languages', () => LANGUAGES);
  define(navProto, 'language', () => P.locale);

  // 5. navigator.platform：必须与 UA 里的系统一致。UA Windows 却报
  //    "Linux x86_64" 是最常被拿来直接判死的组合。
  define(navProto, 'platform', () => P.platform);

  // 6. navigator.hardwareConcurrency：常见 4/8/12/16，容器里默认值往往偏小。
  define(navProto, 'hardwareConcurrency', () => P.hardware_concurrency);

  // 7. navigator.deviceMemory：常见 4/8/16 GB。
  define(navProto, 'deviceMemory', () => P.device_memory);

  // 14. navigator.maxTouchPoints：桌面机为 0；移动端才 >0。
  define(navProto, 'maxTouchPoints', () => 0);

  // 8. navigator.permissions.query：headless 下 notifications 常返回 'denied'，
  //    而 Notification.permission 又是 'default'，两者不一致本身就是特征。
  //    这里统一成 'prompt'，并把 Notification.permission 对齐。
  const fakePermissionStatus = (state) => ({
    state,
    onchange: null,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    dispatchEvent: () => true,
  });
  try {
    const originalQuery = Permissions.prototype.query;
    Permissions.prototype.query = function () {
      try {
        const params = arguments[0];
        if (params && params.name === 'notifications') {
          return Promise.resolve(fakePermissionStatus('prompt'));
        }
      } catch (e) {}
      return originalQuery.apply(this, arguments);
    };
  } catch (e) {}
  try {
    if (typeof Notification !== 'undefined') {
      define(Notification, 'permission', () => 'default');
    }
  } catch (e) {}

  // 9. WebGLRenderingContext.getParameter：无 GPU 的 headless 会报
  //    "Google SwiftShader" / "ANGLE (Google, Vulkan ... SwiftShader)"，一眼假。
  //    覆盖 VENDOR/RENDERER 与 UNMASKED_*（含 WEBGL2），返回常见真机字符串，
  //    例如 ANGLE (Intel, Intel(R) UHD Graphics 630, ...)。
  const GPU = { vendor: P.gpu_vendor, renderer: P.gpu_renderer };
  const patchWebGL = (proto) => {
    if (!proto || !proto.getParameter) return;
    const originalGetParameter = proto.getParameter;
    proto.getParameter = function (parameter) {
      if (parameter === 37445) return GPU.vendor;   // UNMASKED_VENDOR_WEBGL
      if (parameter === 37446) return GPU.renderer; // UNMASKED_RENDERER_WEBGL
      if (parameter === 7936) return 'WebKit';      // VENDOR
      if (parameter === 7937) return 'WebKit WebGL'; // RENDERER
      return originalGetParameter.apply(this, arguments);
    };
    const originalGetExtension = proto.getExtension;
    if (originalGetExtension) {
      // 缓存返回的假扩展对象：真实浏览器里同一 extension 返回同一引用，
      // 每次新建对象会让 `gl.getExtension(x) === gl.getExtension(x)` 为 false（可检测）
      let fakeDebugExt = null;
      proto.getExtension = function (name) {
        const extension = originalGetExtension.apply(this, arguments);
        if (!extension && name === 'WEBGL_debug_renderer_info') {
          if (!fakeDebugExt) {
            fakeDebugExt = { UNMASKED_VENDOR_WEBGL: 37445, UNMASKED_RENDERER_WEBGL: 37446 };
          }
          return fakeDebugExt;
        }
        return extension;
      };
    }
  };
  patchWebGL(window.WebGLRenderingContext && WebGLRenderingContext.prototype);
  patchWebGL(window.WebGL2RenderingContext && WebGL2RenderingContext.prototype);

  // 10 + 11. Canvas 噪声：对像素做 ±1 的确定性扰动。
  //   - seed 来自 profile，同一 profile 每次调用结果一致（刷新不变）；
  //   - 不同 profile seed 不同，canvas 哈希不同；
  //   - 只改 RGB、不动 alpha，避免肉眼可见的半透明噪点；
  //   - getImageData 改的是返回的副本，不污染画布本身；
  //   - toDataURL 先画到临时 canvas 再加噪，原画布保持不变。
  const NOISE = (() => {
    const random = mulberry32(SEED ^ 0x9E3779B9);
    const table = new Int8Array(256);
    for (let i = 0; i < table.length; i += 1) {
      table[i] = Math.floor(random() * 3) - 1; // -1 / 0 / +1
    }
    return table;
  })();
  const addCanvasNoise = (image) => {
    const data = image.data;
    for (let i = 0; i < data.length; i += 1) {
      if ((i & 3) === 3) continue; // alpha 通道不动
      data[i] = (data[i] + NOISE[(i + SEED) & 255] + 256) & 255;
    }
    return image;
  };

  const originalGetImageData = CanvasRenderingContext2D.prototype.getImageData;
  CanvasRenderingContext2D.prototype.getImageData = function () {
    const image = originalGetImageData.apply(this, arguments);
    try {
      return addCanvasNoise(image);
    } catch (e) {
      return image;
    }
  };

  const originalToDataURL = HTMLCanvasElement.prototype.toDataURL;
  HTMLCanvasElement.prototype.toDataURL = function () {
    try {
      const width = this.width;
      const height = this.height;
      if (!width || !height) return originalToDataURL.apply(this, arguments);
      const copy = document.createElement('canvas');
      copy.width = width;
      copy.height = height;
      const context = copy.getContext('2d');
      if (!context) return originalToDataURL.apply(this, arguments);
      context.drawImage(this, 0, 0);
      const image = originalGetImageData.call(context, 0, 0, width, height);
      addCanvasNoise(image);
      context.putImageData(image, 0, 0);
      return originalToDataURL.apply(copy, arguments);
    } catch (e) {
      return originalToDataURL.apply(this, arguments);
    }
  };

  // 12 + 13. chrome.runtime / chrome.app / chrome.csi / chrome.loadTimes：
  //   headless 默认没有 window.chrome，而真实 Chrome 页面一定有这几个对象。
  //   runtime.id 在普通网页里本来就是 undefined，所以不要伪造一个假 id。
  try {
    const chromeObject = window.chrome || (window.chrome = {});
    if (!chromeObject.runtime) {
      chromeObject.runtime = {
        id: undefined,
        connect: () => null,
        sendMessage: () => undefined,
      };
    }
    if (!chromeObject.app) {
      chromeObject.app = {
        isInstalled: false,
        InstallState: {
          DISABLED: 'disabled',
          INSTALLED: 'installed',
          NOT_INSTALLED: 'not_installed',
        },
        RunningState: {
          CANNOT_RUN: 'cannot_run',
          READY_TO_RUN: 'ready_to_run',
          RUNNING: 'running',
        },
        getDetails: () => null,
        getIsInstalled: () => false,
      };
    }
    if (!chromeObject.csi) {
      chromeObject.csi = () => ({
        onloadT: Date.now(),
        startE: Date.now(),
        pageT: performance.now(),
        tran: 15,
      });
    }
    if (!chromeObject.loadTimes) {
      chromeObject.loadTimes = () => ({
        commitLoadTime: Date.now() / 1000,
        connectionInfo: 'h2',
        finishDocumentLoadTime: Date.now() / 1000,
        finishLoadTime: Date.now() / 1000,
        firstPaintTime: Date.now() / 1000,
        firstPaintAfterLoadTime: 0,
        navigationType: 'Other',
        npnNegotiatedProtocol: 'h2',
        requestTime: Date.now() / 1000 - 0.2,
        startLoadTime: Date.now() / 1000 - 0.3,
        wasAlternateProtocolAvailable: false,
        wasFetchedViaSpdy: true,
        wasNpnNegotiated: true,
      });
    }
  } catch (e) {}

  // 15. 屏幕尺寸：headless 的 screen 常与 viewport 完全相等。真实桌面里
  //     screen.width / screen.height 与 availWidth / availHeight 不同
  //     （availHeight 扣掉任务栏/菜单栏），outerHeight > innerHeight。
  const screenProto = Screen.prototype;
  define(screenProto, 'width', () => P.screen[0]);
  define(screenProto, 'height', () => P.screen[1]);
  define(screenProto, 'availWidth', () => P.screen[0]);
  define(screenProto, 'availHeight', () => P.screen_avail_height);
  define(screenProto, 'colorDepth', () => 24);
  define(screenProto, 'pixelDepth', () => 24);
  define(window, 'devicePixelRatio', () => P.device_scale_factor);
  define(window, 'outerWidth', () => P.screen[0]);
  define(window, 'outerHeight', () => P.screen[1]);

  // 16. Intl.DateTimeFormat().resolvedOptions().timeZone：时区默认 UTC 是
  //     headless 的典型特征。context 已传 timezone_id，这里再兜一层，
  //     防止调用方忘了 apply_context_options。
  try {
    const OriginalDateTimeFormat = Intl.DateTimeFormat;
    const patchInstance = (instance) => {
      const originalResolvedOptions = instance.resolvedOptions.bind(instance);
      instance.resolvedOptions = function () {
        const resolved = originalResolvedOptions();
        try {
          resolved.timeZone = P.timezone_id;
          resolved.locale = P.locale;
        } catch (e) {}
        return resolved;
      };
      return instance;
    };
    // 构造函数与可调用两种形态都要透传：
    //   new Intl.DateTimeFormat(...)  → 实例原型必须是 new.target.prototype
    //   Intl.DateTimeFormat(...)      → 无 new 时同样返回实例
    const PatchedDateTimeFormat = function () {
      const instance = Reflect.construct(
        OriginalDateTimeFormat, arguments, new.target || OriginalDateTimeFormat
      );
      return patchInstance(instance);
    };
    PatchedDateTimeFormat.prototype = OriginalDateTimeFormat.prototype;
    PatchedDateTimeFormat.supportedLocalesOf =
      OriginalDateTimeFormat.supportedLocalesOf;
    // 带 locale 的子类构造器（如 Intl.DateTimeFormat('zh-CN')）也挂上补丁，
    // 否则从子类实例读 resolvedOptions 仍然是原时区。
    Object.defineProperty(PatchedDateTimeFormat, 'length',
      { value: OriginalDateTimeFormat.length });
    Object.defineProperty(PatchedDateTimeFormat, 'name',
      { value: OriginalDateTimeFormat.name });
    Intl.DateTimeFormat = PatchedDateTimeFormat;
  } catch (e) {}
})();
"""


def build_stealth_js(profile: StealthProfile) -> str:
    """把 profile 值填进 :data:`STEALTH_JS` 模板，得到可直接注入的脚本。

    注入前必须经过这一步：模板里的 ``__BF_PROFILE_JSON__`` / ``__BF_SEED__``
    不是合法 JS。seed 只来自 profile，所以「同一 profile → 同一段 JS」，
    「不同 profile → 不同噪声」，可稳定复现。
    """
    if not isinstance(profile, StealthProfile):
        raise TypeError("build_stealth_js 需要 StealthProfile 实例")
    payload = {
        "user_agent": profile.user_agent,
        "platform": profile.platform,
        "timezone_id": profile.timezone_id,
        "locale": profile.locale,
        "languages": list(profile.languages),
        "screen": list(profile.screen),
        "viewport": list(profile.viewport),
        "device_scale_factor": profile.device_scale_factor,
        "hardware_concurrency": profile.hardware_concurrency,
        "device_memory": profile.device_memory,
        "gpu_vendor": profile.gpu_vendor,
        "gpu_renderer": profile.gpu_renderer,
        "screen_avail_height": profile.screen_avail_height,
    }
    # ensure_ascii=False 让中文 locale/描述在脚本里保持可读；add_init_script
    # 不是 <script> 内联，不存在 </script> 截断问题。
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return STEALTH_JS.replace("__BF_PROFILE_JSON__", encoded).replace(
        "__BF_SEED__", str(int(profile.seed))
    )


def apply_stealth(page, profile: StealthProfile) -> None:
    """给 playwright Page 注入反检测脚本。

    **必须在 ``page.goto()`` 之前调用**：``add_init_script`` 只对之后创建的
    文档生效，页面已经加载完再注入，指纹早被读走了。

    不 import playwright（可选依赖），所以这里按 duck typing 检查
    ``add_init_script``，sync/async API 的 Page 都能用。
    """
    if not isinstance(profile, StealthProfile):
        raise TypeError("apply_stealth 需要 StealthProfile 实例")
    add_init_script = getattr(page, "add_init_script", None)
    if not callable(add_init_script):
        raise TypeError(
            "apply_stealth 需要 playwright Page（缺少 add_init_script）；"
            "若是自定义渲染器，请调用 build_stealth_js() 自行注入"
        )
    add_init_script(script=build_stealth_js(profile))
