# Changelog

版本规则：新增符号升 minor，删除 / 改名 / 改签名升 major（旧符号保留一个版本弃用）。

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
