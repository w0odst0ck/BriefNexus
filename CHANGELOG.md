# Changelog

> 版本策略见 [VERSIONING.md](VERSIONING.md)：**小改动只加 patch，一个月最多发一次 minor。**

## 2.5.2

修复 `plan_spread` 的任务聚集：原先从当天第一个候选时刻开始顺次分配，
任务数远少于候选数时（常见情况）全部挤在窗口开头——实测 12 个任务落在
08:04–15:32，16 点后完全空档，失去了摊平的意义。改为按等距抽样从候选时刻里
铺满整个窗口再分配，同样 12 个任务覆盖 08:20–22:22。新增两个回归测试锁定窗口跨度。

## 2.5.1

新增 `CDPDriver.connect(port)`：连到已在运行的浏览器，而不是每次新起进程。
配套场景是常驻浏览器——登录态在用户已登录的窗口里，采集只连不重启。

## 2.5.0 ~ 2.1.0（同一天连发，反面教材）

这一天五个 minor 本该合并成一个。按新策略应对应：

| 实际发布 | 本应 |
|---|---|
| 2.5.0 探活判定 + 防抖 | 合并进下次 minor（2.6.0） |
| 2.4.0 最小 CDP 驱动 | 同上 |
| 2.3.0 clearance + 浏览器下载 | 同上 |
| 2.2.0 补导出 | patch |
| 2.1.0 反爬原语进 __all__ | patch |


## 2.5.0

补齐探活设计的「怎么判」与执行闭环（设计依据：凭证管理手册的三要素）：

- `classify_probe_response` / `ProbeVerdict`：按响应特征判读（正常 / 需登录 / 验证码 / 被拦 / 网络异常），不看状态码；站点特定 marker 由调用方传。
- `ProbeDebounce`：双边防抖——连续 N 次异常才判死、N 次正常才回活；网络异常不计入判死；首见异常先降 SUSPECT（半速），累计到阈值才 DEAD。
- `run_due_probes`：按 probe_schedule 的到期点执行探活，单点异常不炸穿调用方。

至此探活三要素在库内齐了：发什么（应用层）/ 多久发（probe_schedule + probe_key）/ 怎么判（本版）。

## 2.4.0

新增最小 CDP 驱动 `CDPDriver`：只发 `Page.navigate` / `Runtime.evaluate`，
不 enable 任何 CDP 域、不订阅事件、启动参数里没有 `--enable-automation`。

为什么需要它（实测）：某些站点会检测 CDP 域被启用（Playwright 一 attach 就 enable 
Runtime/Network/Log/DOM），并把页面导航到 `about:blank`，表现为白屏。
同一浏览器、同一 IP，换成不 enable 域的最小客户端即可正常渲染。

同时导出 `find_chrome`（自动找 Chrome/Chromium）与 `CDPResult`；
新增依赖 `websockets`（只用作命令传输）。

## 2.3.0

新增两个能力，用来对付「浏览器才能过、HTTP 客户端过不了」的站点：

- `Clearance`（`ensure_clearance` / `probe_clearance`）：浏览器过一次挑战，导出 cookie + UA 供复用；
  内置探活纪律——先复用缓存（1 次探活），失效才开浏览器（再 1 次确认），合计 ≤2 次目标请求。
- `browser_download`（`browser_download_all`）：挑战、链接生成、落盘全在同一个浏览器上下文完成，
  支持「点击按钮触发下载」（托管站的典型形态），大文件直接写盘。
- `PersistentBrowser` 增加 `accept_downloads` 参数。

为什么两条路都给：实测 Cloudflare 会把 clearance 绑在浏览器指纹上——同一个 cookie 交给 
requests/aria2 仍然被拦。所以浏览器下载是主路径，clearance 只在「同浏览器上下文」里有效。

## 2.2.0

补全反爬相关的公开导出（此前文档示例里用到、但导入会失败）：

- `StealthProfile`、`apply_stealth` — 浏览器指纹伪装
- `attach_probe_throttle`、`probe_key` — 探活通道独立节流
- `SpreadTask`、`SpreadSlot`、`plan_spread`、`slots_for_hour` — 把采集摊开在一天里

## 2.1.0

新增可从包根导入的反爬原语（此前只能从子模块导入）：

- 节流与退让：`Throttle`
- 记忆：`AntiblockMemory`、`attach_memory`
- 凭证：`CredentialPool`、`CredState`、`next_state`、`speed_of`、`state_from_memory`
- 会话与浏览器：`PersistentBrowser`、`PageResult`、`ensure_display`
- 探活：`probe_key`
- 诊断：`BlockLayer`、`diagnose_response`、`diagnose_html`、`diagnose_exception`

`__all__` 现在是公开接口的唯一清单，由快照测试锁定。

## 2.0.0

- 新增声明式采集器：用 `API_SPEC` 描述接口即可，无需写解析
- 新增反爬工具集：按域名隔离的节流、惩罚倍率持久化、凭证池、常驻会话池、探活通道隔离、四层拦截诊断
- 新增 CDP 渲染（`[render]` 可选依赖）与正文抽取（`[extract]` 可选依赖）
- 采集器目录支持递归扫描：一源一目录，`_` 前缀目录不参与挂载
