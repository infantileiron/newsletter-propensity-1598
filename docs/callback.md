# 试读卡片到期与订阅回访

领班按专栏、发行区/地点和序日查询读者试读到期人数，再按读者-专栏去重安排电话。
本域与原有专栏推荐共用同一个 SQLite/WAL 应用，但卡片期限以**发卡时的印刷快照**
为准；发行部之后改印六天卡、五天卡，不会回溯改变已经发出的七天卡。

## 核心口径

- 每张卡保存 `issued_day`（领卡序日）和 `term_days`（卡面约定的“领卡后第几天
  可以来电”）。到期日固定为：

  ```text
  due_day = issued_day + term_days
  ```

- 查询日 `day >= due_day` 时，该卡进入到期可回访状态；否则仍在试读。
- 排班名额按 `(edition_id, reader_id)` 去重。同一读者在同一专栏有多张卡时，
  即使一张已到期、另一张未到期，也只占一个名额：
  - 至少一张卡到期：读者计入 `callback_reader_count`，并选择到期日最晚的已到期卡
    作为 `scheduled_card_id`；
  - 所有卡都未到期：读者计入 `trialing_reader_count`，返回最早的下一张到期卡；
  - 点读记录只影响 `clicked_callback_reader_count`，不影响可回访人数。
- 点读记录按 `record_id` 幂等；重试同一条记录不会增加点击人数。服务重启后从
  SQLite 中的卡片和点读表重算，不依赖进程内计数。

## 题面数据在第 106 日的结果

固定演示数据由 `callback-demo` 幂等载入：

| 场景 | 正确结果 |
|---|---:|
| 北街 1200 张原七天卡（第 100/101 日各 600 张），按卡面七天期限 | 可回访 0 人，仍在试读 1200 人 |
| 若错误地用后来的六天期限重算这批旧卡 | 600 人 |
| 若错误地用后来的五天期限重算这批旧卡 | 1200 人 |
| 北街另外 20 人第 101 日领五天卡，其中 10 人有点读；第 106 日查询 | 可回访 20 人，其中点开专栏 10 人 |
| 迟到的第 11 张五天卡点读入账并重试 | 可回访仍为 20 人，点开专栏变为 11 人 |
| 北站读者第 100 日七天卡、第 101 日五天卡，两张均点读 | 只占 1 个可回访名额；排第 106 日到期的五天短卡，七天长卡第 107 日才到期 |

`GET /v1/callback/term-audit` 会显式复现 `7/6/5` 三种错误重算结果，用于回归
“当前政策不能改写已发卡约定”。正式 `/summary` 和 `/roster` 始终使用卡片自身的
`term_days`。

## 命令

```sh
export CATALOG_DB=data/callback.sqlite3

# 载入题面数据，执行全部口径检查，并输出四领班并发 P95 延迟。
python3 -m app --role viewer callback-demo

# 查询北街第 106 日汇总（JSON 文件也可用 - 从标准输入读取）。
python3 -m app --role viewer callback-query examples/callback-query.json

# 返回每个读者-专栏的唯一名册和建议排班卡。
python3 -m app --role viewer callback-roster examples/callback-station-query.json

# 复现错误地切换当前期限后的 0/600/1200。
python3 -m app --role viewer callback-term-audit examples/callback-old-batch-query.json

# 批量导入已发出的卡；相同 card_id 的相同内容为重放，不同印刷约定返回 409。
python3 -m app --role editor callback-cards cards.json

# 入账一条迟到点读记录；--key 可选，record_id 本身也保证底层幂等。
python3 -m app --role editor callback-click examples/callback-click.json --key story-late-click

# 为北站双卡读者安排唯一回访名额。
python3 -m app --role editor callback-appointment examples/callback-appointment.json --key station-appt
```

查询 JSON 支持 `edition_id`（也接受 `edition`/`column_id`/`column` 或专栏标题）、
`day`（也接受 `query_day`）、可选 `market`、`location`/`area`、`batch` 和
`include_roster`。

## HTTP 接口

所有 `/v1/callback/*` 接口都需要现有 Bearer 令牌，三个角色均有 `callback` 权限；
既有发布、审计等角色隔离不变。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/v1/callback/summary?edition_id=...&day=106&location=...` | 读者-专栏级计数和点击子集 |
| POST | `/v1/callback/query` | 同 summary，请求体为查询 JSON |
| GET/POST | `/v1/callback/roster` | 返回每个读者-专栏的唯一状态、到期卡和建议排班卡 |
| GET/POST | `/v1/callback/term-audit` | 用 7/6/5 等期限错误重算旧批次，仅供对比 |
| POST | `/v1/callback/cards` | 批量导入卡片 `{"cards":[...]}` |
| POST | `/v1/callback/clicks` | 入账点读记录 `{"record_id","card_id","click_day?"}`，可选 `Idempotency-Key` |
| POST | `/v1/callback/appointments` | 按当日名册创建一个读者-专栏-日唯一预约 |
| GET | `/v1/callback/appointments?edition_id=...&day=...` | 读取排班预约 |

输入错误返回 400；卡片或点读对应的卡不存在返回 404；同记录号改内容、同读者
同日换卡等冲突返回 409。

## 存储与并发

- `callback_cards`：每张卡一行，主键 `card_id`，保存不可变的 `issued_day` 和
  `term_days`，并在 `(edition_id, market, location, batch)`、
  `(edition_id, reader_id)`、`(issued_day, term_days)` 上建索引。
- `callback_click_records`：每条点读记录一行，主键 `record_id`，外键指向卡片。
- `callback_appointments`：以 `(edition_id, reader_id, day)` 唯一约束保证同一
  读者同一专栏同一天只有一个回访名额。
- SQLite 使用 WAL；查询在独立只读事务中执行，点读写入在写事务中提交，因此入账
  期间仍可查到一致快照。
- 汇总 SQL 先按读者-专栏聚合到期卡数，再左连接点读聚合；1220 张北街卡片规模下，
  四名并发领班、100 次采样的 P95 在本仓库自动化测试中要求低于 90 毫秒，实测约
  20 毫秒量级（随宿主机负载变化）。

## 测试

```sh
python3 -m unittest tests.test_callback_cards tests.test_callback_http -v
python3 -m pytest -q
```

覆盖边界日期、旧卡期限快照、20/10→20/11、双卡读者单名额、并发查询 P95、
写入期间查询、同记录并发只落一次、重试幂等、v1→v2 迁移、重启和 HTTP/CLI 端到端。
