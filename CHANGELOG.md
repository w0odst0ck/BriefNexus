# CHANGELOG

版本规则：语义化版本。**加符号 = minor；删/改名/改签名 = major + 弃用过渡。**

接口的权威定义是 `briefnexus/__init__.py` 的 `__all__`；它被 `briefnexus/tests/test_public_api.py`
的快照基线锁住，改动必须同时升版本并更新基线。

## 未发布（仓库层面）

- 定位收窄为反爬标准库：服务端（FastAPI 任务队列/调度器/HTTP API/Docker）移入 archive/，
  不再维护、不进 PyPI 包。包内容与 2.1.0 一致，无需升版本。
- README 重写为库的使用文档；接口稳定性规则写在 __all__ 与 test_public_api.py 里。

## 2.1.0

公开接口收口（**纯新增，无破坏**）：

- 反爬原语正式进入公开接口：`Throttle`、`AntiblockMemory`、`attach_memory`、
  `CredentialPool`、`CredState`、`next_state`、`speed_of`、`state_from_memory`、
  `probe_key`、`PersistentBrowser`、`PageResult`、`ensure_display`、`BlockLayer`、
  `diagnose_response`、`diagnose_html`、`diagnose_exception`
  - 此前这些只存在于 `briefnexus.antiblock`，用得到但从未承诺稳定；
    消费者必须知道子模块路径，等于把内部结构当接口用
  - 现在统一 `from briefnexus import Throttle`，惰性导入（不装 playwright 也能 import 包根）
- 新增接口快照测试 `test_public_api.py` + 基线 `api_snapshot.json`：
  符号名或签名一变，CI 就红，迫使改动走版本流程

保持不变：`APICollector`、`BaseCollector`、`CST`、`NewsItem`、`RenderExecutor`、
`RenderResult`、`fetch`、`Client`、`register`、`get_collector_classes`、`instantiate_collectors`

## 2.0.0

首个 PyPI 发布版本。

- 库/服务分层：只留「库 + 服务」，应用层（站点知识、凭证存储、CLI、控制台）归使用方
- 反爬工具集：节流（按域名隔离 + 429 退让）、记忆（惩罚倍率落盘）、凭证池（LRU + 健康度）、
  常驻会话池、探活通道隔离、四层诊断
- `load_extra_collectors` 支持递归扫描：一源一目录，`_` 前缀目录（如 `_tools/`）跳过
- 声明式采集器：`API_SPEC` 描述接口，不需要写解析代码
- CDP 渲染 + 正文抽取（可选依赖）

## 2.0.0 之前

- `v1` / `extension-v0.2.0`：早期形态，包名曾为 `intel`（2.0.0 起改为 `briefnexus`，
  未保留兼容 shim——这是一次破坏性变更，当时没有消费者承诺，故未走弃用流程）
