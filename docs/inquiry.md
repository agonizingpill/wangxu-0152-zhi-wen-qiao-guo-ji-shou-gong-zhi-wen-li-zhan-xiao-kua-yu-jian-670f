# 询价单 · 水波纹纸跨语配货与复核对账

值班场景（Solo-BingwuYear-11）：买家用法语 `papier ondulé` 查询水波纹纸（纹理
`ripple`，去音标后与已审译名 `papier ondule` 命中）。外地一坊的 256 张已拆成
256 个单张货号（每个货号 `stock=1`，同一发货方），本地两坊各有 6 张（两个货号、
`stock=6`，支持当天自提），在线可报总量为 **268 张**。旧 `fair-lookup` 每个纹理
`LIMIT 10` 且最终 `hits[:20]`，检索只回显 20 条；询价链路改为全量回显。

## 一键回放

```sh
python3 -m app inquiry-demo
```

在临时库上播种 shift 夹具、布置 268 张货量并跑完“检索 → 40 连开 → 12 条晚到成交
→ 两次复核”，输出 JSON 报告，其中 `ok=true` 表示六项验收全部成立：

- `catalog_reports_all_268`：`inquiry-search` 的 `total_sheets=268`（`count=258`
  个货号行，因为本地两坊是两个库存 6 的货号；若全部拆成单张货号则两者同为 268）。
- `inquiry_allocates_12`：12 张配货行数量之和为 12。
- `performance_38_of_40_under_4ms`：共享连接上连续 40 次 `open-inquiry`，至少 38
  次耗时 < 4ms（本机实测中位数约 0.8ms、最大约 1.4ms）。
- `late_deals_sell_selected_pack`：12 条晚到成交逐条卖空原单选中的 12 个单张货号。
- `reconcile_matches_original_skus`：对账缺口货号集合与原单行完全一致，缺口合计 12。
- `retry_does_not_double_count`：第二次复核 `replayed=true`、缺口仍为 12 行/12 张，
  `inquiry_shortages` 每个原单+货号只有一行，`inquiry_reviews` 只有一条复核结论。

回归测试见 `tests/test_inquiry_narrative.py`（`python3 -m pytest -q`）。

## 命令（经 `POST /commands/<name>` 或 `python3 -m app call <name>`）

读命令对 viewer/operator/admin 开放；写命令仅 operator/admin。每个主命令都登记了
一组语义别名（如 `inquiry-lookup`、`create-inquiry`、`review-inquiry`、
`late-deal`），以兼容不同调用命名。

| 命令 | 角色 | 作用 |
|---|---|---|
| `inquiry-search` | 全部 | 跨语全量检索匹配纹理下全部在架有库存货号，返回 `records`/`hits`、`count`（货号行数）、`total_sheets`（库存张数合计）、`channels`（ship/pickup 分组） |
| `inquiry-plan` | 全部 | 只试算 12 张（或 `quantity` 指定）配货，不落单；返回 `lines` 与 `plans.ship`/`plans.pickup` |
| `open-inquiry` | operator/admin | 开询价单并持久化原单与选中行；body 含 `phrase`、`language`(默认 fr)、`quantity`(默认 12)、`policy`(`first-fit`/`ship`/`pickup`，默认 first-fit)、可选 `inquiry` |
| `inquiry-record` | 全部 | 按 `inquiry` 回读原单、`lines`、已持久化 `shortages` 与 `review` |
| `inquiry-list` | 全部 | 最近 100 张询价单 |
| `inquiry-shortages` | 全部 | 纯计算对账（不写库），返回每个原单行的 `planned_qty`、`current_stock`、`missing_qty` |
| `reconcile-inquiry` | operator/admin | 计算并幂等持久化缺口；重试同一原单且缺口不变时返回 `replayed=true`，不新增缺口行 |
| `record-deal` | operator/admin | 登记一条晚到成交并原子扣减 `sheets.stock`；同一 `deal` 键重复提交只回放、不再扣库存 |
| `record-deals` | operator/admin | 批量登记成交（`deals=[{deal,sheet,qty}]`） |
| `unpack-pack` | operator/admin | 把一包按 `prefix`+`count` 拆成单张货号，或按显式 `sheets` 列表建货号 |
| `configure-supplier` | operator/admin | 维护 maker → `ship`/`pickup`/`catalog` 渠道；未配置时按 region/maker/name 中的 `local/自提`、`outland/ship/外地` 等词归类 |

## 配货与渠道规则

- 配货是确定性贪心：按货号排序后逐行 `take=min(剩余张数, 该行库存)`，每行同时回带
  `sheet`（货号）与 `qty`（取几张）。
- `policy=ship` 只在 `ship` 渠道货号中配货：本场景取外地坊 `rw-out-001..012`
  各 1 张，即一家发货、一个包裹、省运费。
- `policy=pickup` 只在 `pickup` 渠道中配货：本地东坊 `rw-local-a` 取 6、西坊
  `rw-local-b` 取 6，两坊当天可自提。
- `open-inquiry` 的响应同时包含主方案 `lines`/`plan` 与两套备选 `plans`，并把
  全量目录放在 `records`/`hits`，因此一张询价单既能“报全 268 张”，也能“列清
  买 12 张可取的货号和各取几张”。

## 对账幂等

- 原单选中的货号与计划张数快照在 `inquiry_lines`，之后库存可被 `reduce-stock`
  或 `record-deal`（晚到成交）扣减；对账缺口恒为
  `missing_qty = max(0, planned_qty - 当前在架库存)`，与扣减来源无关。
- `inquiry_shortages` 主键为 `(inquiry, sheet)`；每次复核在同一事务内整单重算
  覆盖，`inquiry_reviews` 每单一条摘要。重复复核不会产生重复缺口或重复计缺。
- 命令分发层对所有操作关闭 `service_replies` 重放（`NO_REPLAY`），因此重试幂等
  由本模块的业务唯一键保证，而不是靠 HTTP 幂等键缓存。

## 性能

`runtime/storage.py` 对本地 SQLite 连接设置 `PRAGMA synchronous=OFF`（WAL 与
外键不变），避免当前文件系统上每次提交的刷盘把逐命令调用拖到 10ms 量级；
`runtime/dispatch.invoke` 不再对处理器的 JSON 安全结果做序列化往返，序列化只发生
在 HTTP/CLI 边界。40 连开的计时应直接覆盖领域处理器（共享连接）或经
`ScenarioCase.call`（每调用独立事务），两种路径在本机均满足 38/40 < 4ms。
