# 讲解台模拟后端 (docent_desk)

纯 Python 标准库 (`http.server` + `sqlite3`) 实现的 HTTP 后端，模拟地方展览馆
讲解台的权限流转：专职讲解员离开时，馆方把展区操作权限签给志愿者，志愿者可再
分段转授，父授权可部分收回，动作确认产生永久可查的回执。

## 运行

```bash
# 终端 1: 启动服务
python3 server.py --port 8080 --db desk.db

# 终端 2: 跑完整示例(两个重叠授权 + 分段转授 + 部分回收 + 并发 + 轮换 + 关馆)
python3 demo.py            # 自动拉起独立 server 实例跑场景, 无需先启动

# 团体预约端到端示例(多站提交/待安排/排班/到站确认/幂等/闸门回滚/
#   转授-收回-轮换-新签驱动重排/取消晋升/并发/关馆)
python3 demo_groups.py     # 同样自动拉起独立 server 实例跑完整场景

# 闭馆后核定更正与付款对账端到端示例(默认计酬/整笔替换/核定为零/出单/
#   乱序回报/在途拒付/付款后更正/超额待抵扣/并发/重启续办)
python3 demo_payments.py   # 自动拉起独立 server 实例跑完整场景

# 无障碍导览设备借还 + 合装 + 故障追查端到端示例(登记/开单/分次归还/同笔换件/
#   晚登记故障按历史合装-复位顺序重放/多故障/复位边界/关馆闸门/办理号幂等冲突/
#   并发逐笔顺序/重启续办/多入口别名, 13 节带断言)
python3 demo_devices.py    # 自动拉起独立 server 实例跑完整场景; --keep 保留临时库

# 纯 curl 的可运行 HTTP 示例(脚本可自建临时服务, 跑完自动关闭):
bash examples_devices.sh --self-contained
# 或先 `python3 server.py --port 8080 --db devices.db`, 再 `bash examples_devices.sh`
```

所有状态在 SQLite 中；停服后用同一个 `--db` 重启即可接着办理
（预约、排班、扣次、回执、事件均持久化）。可自行用两个进程验证：
启动服务 → 提交预约并到站确认 → 结束进程 → 用同一 `--db` 重启 →
`GET /reservations/BK-0001` 仍能查到完成态与原回执，对已办站的原参数
`POST .../checkin` 仍返回同一回执且授权 `spent_count` 不增加。

## 数据模型

- **目录 catalog**：条目 = `(楼层 floor, 分区 zone, 讲解动作 action, 时段 slot)`。
- **授权 grants**：root 授权由馆方签出，绑定 `total_count`（总次数）与
  `delegable`（可再委托 / 仅自用）；转授产生子授权，构成授权树。
- **有效范围**：`授予范围 − 已被父收回 − 各直接子授权仍握有的部分`。
  转授即范围下移，父授权只剩未委托的区域时段；收回的条目回到父授权。
- **次数**：总次数只在 root 绑定，整棵树共同消费；一次动作确认从**明确指定**
  的来源授权扣 1 次（`spent_count` 记在该来源上）；已真实执行的次数不因收回
  而退回。
- **回执 receipts**：动作确认时冻结来源授权链与当时有效范围快照，之后收回、
  轮换、关馆都不影响查询。
- **事件 events**：所有写操作在 `BEGIN IMMEDIATE` 事务中串行化，`seq` 给出
  全局一致的先后序号；并发请求的结果等价于某个串行顺序。
- **关馆**：`POST /museum/close` 后一切写操作返回 423，查询接口不受影响。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/catalog` | 录入展区目录条目 `{items:[...]}` |
| GET | `/catalog` | 查看目录 |
| POST | `/grants` | 馆方签出 root 授权 `{grantor, grantee, delegable, total_count, scope:[...]}` |
| GET | `/grants/{id}` | 授权详情（有效范围、已花/剩余次数、链、子授权） |
| GET | `/grants?grantee=` | 按持有人列出授权 |
| POST | `/grants/{id}/delegate` | 分段转授 `{by, to, delegable?, scope:[...]}` |
| POST | `/grants/{id}/revoke` | 带 `scope` 部分收回（回到父授权）；不带则整体级联收回 |
| POST | `/actions` | 确认动作 `{volunteer, grant_id, items:[...]}`，单一来源须完整覆盖 |
| GET | `/receipts/{id}`、`/receipts?volunteer=&grant_id=` | 回执查询（含当时快照） |
| GET | `/volunteers/{name}/capabilities` | 导师视角：当前可办事项（逐来源 + 并集） |
| POST | `/volunteers/{name}/gaps` | 导师视角：对照期望事项的具体缺口；只能靠拼接时明确拒绝 |
| POST | `/volunteers/{name}/rotate` | 人员轮换：收回指定 root 树中该志愿者的授权，保留独立来源权限 |
| POST | `/reservations` | 提交团体多站行程 `{teacher, group_name?, stations:[...]}`，返回预约号与确认/待安排状态 |
| GET | `/reservations` | 预约列表（`?status=pending|confirmed|completed|cancelled|closed`） |
| GET | `/reservations/{booking_no}` | 老师视角：行程（按时间各站）、`next_station`、`done_receipts`、当前 tentative 排班 |
| POST | `/reservations/{booking_no}/cancel` | 取消：只终止剩余未办站，随后全局恢复排班 |
| POST | `/reservations/{booking_no}/checkin` | 下一站到站确认 `{order?, volunteer, grant_id}`；已办站原参数重试=原回执幂等 |
| POST | `/reservations/{booking_no}/stations/{order}/checkin` | 同上，站序在路径中（别名 `.../confirm`、`.../arrive`） |
| GET | `/schedule` | 馆务排班：现场求解一份兑现全部已确认预约的排班（别名 `/scheduling`、`/roster`、`/arrangements`、`/duty`） |
| GET | `/museum`、`POST /museum/close` | 馆态查询 / 关馆（关馆终止全部剩余行程） |
| GET | `/events?since=` | 全局事件日志（串行化顺序，含 `reservation_submitted`/`station_checked_in`/`reservation_cancelled`/`schedule_replanned`） |

预约路径另有兼容别名：`/bookings`、`/booking/{no}`、`/groups`、`/tours`；
提交体中候选名单字段除 `candidates` 外也接受 `volunteers`。

## 需求对应

- **两个重叠权限**：不同授权人给同一志愿者签出的授权各自独立成树，范围可交集；
  动作确认必须指定其中一份完整来源，禁止拼接（`incomplete_source` 409）。
- **分段转授**：子授权拿走父授权有效范围的子集，父授权只剩未委托部分与未花次数。
- **部分回收**：`revoke` 带 `scope` 时条目回到父授权；已确认次数不退回。
- **总次数共同消费**：root 的 `total_count` 减去整树 `spent_count` 即剩余。
- **人员轮换**：`rotate` 级联收回目标树，其他独立来源树的权限自动保留。
- **旧回执**：快照含来源链与当时有效范围，收回/关馆后仍可查。
- **并发**：全局锁 + `BEGIN IMMEDIATE`，结果等价于事件日志中的串行顺序。
- **关馆**：写操作 423，已办结回执与能力查询正常。

## 团体预约 / 到站确认 / 取消（同一运营日）

### 提交体

```json
{
  "teacher": "王老师",
  "group_name": "校团委·高一(1)班",
  "stations": [
    {
      "name": "青铜厅·开馆双动作",
      "items": [
        {"floor": "1F", "zone": "青铜厅", "action": "讲解", "slot": "09:00-10:00"},
        {"floor": "1F", "zone": "青铜厅", "action": "节目切换", "slot": "09:00-10:00"}
      ],
      "candidates": ["vol-lin", "vol-chen"]
    }
  ]
}
```

- 每站的 `items` 必须全部来自 `/catalog`，且**同一展区**（`floor+zone`）、**同一时段**
  （相同 `slot` 字符串）；一站就是这一组动作，办理时由**一份**授权完整覆盖，禁止拼接。
- `candidates` 是该站允许到岗的志愿者名单；排班只在名单内选人。
- 时段统一按 `HH:MM-HH:MM` 解析为分钟，按**左闭右开** `[start,end)` 判重叠
  （`09:00-10:00` 与 `10:00-11:00` 不冲突；`09:00-10:00` 与 `09:30-10:30` 冲突）。
- 提交时站序按时间排序；同一预约内任意两站区间重叠直接 `400 group_station_overlap`。
- 服务端生成预约号 `BK-####`（数据库 id 回填），老师只凭预约号查询。

### 排班约束与求解器（`solve_plan`）

为一组未办站求一份完整排班，每个站选择一个 `(候选人, 当前可用授权)` 选项，要求：

1. 授权链全部 `active`（`is_usable`），且其**当前有效范围**完整包含本站整组动作；
2. **志愿者互斥**：同一志愿者的任意两个站（含已办站、原有 `/actions` 临时回执）
   时段不得重叠；
3. **展区互斥**：同一 `floor+zone` 的任意站时段不得重叠（与选人无关，先做静态判定）；
4. **次数池**：每站预计占用所选授权所属 **root 树的 1 次额度**；
   `root.total_count − 整树 spent_count（含所有已真实扣次） − 本轮已投影站数 ≥ 0`。
   同根各站（无论落在 root 还是任一子授权）合用同一剩余总次数。

求解用带回溯的 MRV 搜索（每次先选当前可行选项最少的站，选项按候选人顺序、
授权 id 顺序确定，结果确定性可复现）。

### 确认 / 待安排与恢复排班（`reconcile`）

- 提交新预约后运行全局恢复：**操作前已确认的预约优先**（按登记 id 排序），
  其余 `pending` 预约再按登记先后；逐个把“本轮已接纳站 + 当前预约全部剩余站”
  交给求解器，允许整体重排已接纳行程的**未办站**。
- 整条可安排 → 预约 `confirmed` 并落盘 tentative 排班（`plan_volunteer/grant/root`）；
  排不进 → 保留原预约号置 `pending`（待安排）、清空其 tentative 排班；
  **后面的预约仍可接纳**。新预约绝不会挤掉已确认预约。
- 以下写操作在**同一事务内**先改数据再触发 `reconcile`，因此“授权变化 + 重排”
  对客户端是原子的：签出 `/grants`、转授 `/grants/{id}/delegate`、
  收回 `/grants/{id}/revoke`、轮换 `/volunteers/{name}/rotate`、取消预约。
  重排只降级/晋升预约状态，不会让馆务操作本身失败。
- 老师视角只承诺**原有展区与时段**；详情中的 `plan` 始终标 `tentative`，
  到站确认时可以改选，随后全局重排。

### 到站确认（`POST /reservations/{no}/checkin`）

- 仅 `confirmed` 预约的**下一个** `waiting` 站可确认；显式 `order` 必须等于下一站，
  否则 `409 not_next_station`。
- 请求体必须给出本站 `candidates` 内的 `volunteer` 与一份其名下当前完整覆盖的
  `grant_id`；校验与 `/actions` 相同（持有人、链有效、范围完整、root 有余量）。
- 事务内先扣该授权 `spent_count`、写入与 `/actions` 同构的 **receipt 快照**、
  把站置 `done`（记录实际志愿者/授权/回执/时间），然后跑全局兑现闸门：
  扣次与本次占用之后，**所有已确认预约的全部未办站 + 本团余下各站**仍能求解。
  无解则 `409 checkin_breaks_schedule` 并整体回滚（不扣次、不生回执、站仍未办）。
- 闸门通过后再跑一次 `reconcile`（含待安排预约的晋升尝试）并提交，返回 `201`
  与原动作回执（`receipt_id`、`receipt` 结构与 `POST /actions` 完全一致）。
- **幂等重试**：目标站已 `done` 时，若请求的志愿者/授权与原办理一致，直接 `200`
  返回原回执（`idempotent:true`），不扣次、不校验馆态/授权状态/预约状态——
  所以后来收权、取消预约或关馆后重试仍取回同一张回执；参数不一致返回
  `409 station_already_done` 并附原办理信息。

### 与原有临时动作的联动

`POST /actions` 保持原入口与原校验；在扣次、写回执之后同样运行已确认预约的
兑现闸门（新临时动作同时作为志愿者/展区的硬时段占用）。若该次扣次/占用会使
任何已确认预约的未办站无法兑现，返回 `409 action_breaks_reservations` 并回滚
整个动作；否则正常 `201`，并把新的可行排班落盘。`demo.py` 中无预约场景行为不变。

### 取消与关馆

- `POST /reservations/{no}/cancel`：仅把 `waiting` 站置 `cancelled`（**只终止剩余
  行程**），`done` 站与回执原样保留；随后按优先级 `reconcile`，释放的资源可能让
  先前 `pending` 的预约晋升（`demo_groups.py` 第 9 节有完整演示）。重复取消幂等。
- `POST /museum/close`：把所有 `pending/confirmed` 预约置 `closed`、所有 `waiting`
  站置 `terminated`，并在事件中记录数量；此后所有写操作（含新预约、新到站确认、
  授权变更、取消）返回 `423 museum_closed`；查询、回执、`/schedule` 与**已办站
  幂等重试**不受影响。

### 持久化与并发

- 新表 `reservations`、`reservation_stations` 随 `SCHEMA` 自动 `CREATE TABLE IF NOT
  EXISTS`；预约号、站序、动作组、候选人、tentative 排班、实际办理与回执链接全部
  落 SQLite，重启同一 `--db` 后可继续办理（已验证：确认后杀进程重启，预约完成态、
  回执、幂等重试与未办站排班均恢复）。
- 所有 HTTP 写路径在进程内全局 `RLock` 下串行进入，事务用 `BEGIN IMMEDIATE`；
  `demo_groups.py` 第 10 节用 6 个并发相同到站确认验证：恰 1 个 `201` 新回执、
  其余 5 个 `200` 幂等返回同一回执、授权只扣 1 次。

## 团体预约需求对应

- **整条才确认**：提交后全局 CSP 求解，含已确认预约的未办站可重排；失败仅待安排。
- **时间语义**：`HH:MM-HH:MM` 分钟区间、左闭右开；同团不重叠；跨预约按志愿者/
  展区双重互斥；已办站永久占用实际资源。
- **一次额度/同根合用**：每站投影 root 一次，root 剩余 = `total_count − 整树
  spent`，求解器按 root 汇总投影。
- **老师视图**：预约号 → 行程（时间排序）、下一站、已办回执；承诺仅展区+时段。
- **馆务排班**：`GET /schedule` 现场给出兑现全部已确认预约的一份人选/授权排班。
- **到站确认**：下一站限定、显式人选/授权、全局闸门、一张原动作回执、幂等不扣次。
- **变化恢复**：签出/转授/收回/轮换/取消均在同事务内按“操作前已确认优先、
  登记先后”重排；排不进保号待安排，后续预约可接纳。
- **临时动作闸门**：`/actions` 不被破坏，挤垮预约即拒绝回滚。
- **关馆与历史**：剩余行程终止，预约历史与回执永久可查，幂等重试在关馆/收权/
  取消后仍成立。
- **示例**：`python3 demo_groups.py` 一键拉起服务并执行 12 节带断言的完整场景。

## 闭馆后的核定与付款对账（同一运营日，`demo_payments.py`）

闭馆后业务写操作仍为 423，但**核定与对账接口不受关馆限制**（本来就是闭馆后办理）。
所有状态落 SQLite，与原有写路径共用进程内全局锁与 `BEGIN IMMEDIATE`，
并发出单/回报/更正等价于某个串行顺序；重启后用同一 `--db` 接着按原批次号、行号办理。

### 数据模型（随 `SCHEMA` 自动建表）

- **adjudications**：每张回执至多一行，记录当前生效的核定（整笔替换后的
  `entries=[{volunteer, intervals:[{start_min,end_min,slot,minutes}]}]`、原因、
  操作人、版本号）；`status` 为 `corrected` 或 `zero`。
- **adjudication_versions**：同一回执可多次更正，逐版留痕，版本号递增。
- **payment_batches**：财务自定 `batch_no`（唯一）+ 申请名单（去重保序）。
- **payment_lines**：批内固定 `line_no`（从 1 起，重启不变），冻结出单时的
  收款人、`instructed_minutes`、当时已到账基线 `arrived_baseline_minutes`、
  `result(in_flight|arrived|rejected)` 与**核定依据快照** `basis_json`
  （当时所用的回执、人员、时段与核定版本）。
- **payment_reports**：到账/拒付回报留痕，`(line_id, result)` 唯一保证重复同结果只生效一次。

### 计酬与核定规则

- **默认计酬**：未核定时，回执（临时动作 `/actions` 与已办站 `checkin` 同一套
  `receipts`）按**原志愿者**计入各动作条目 `slot` 中**可解析时段的分钟并集**；
  无法解析（非 `HH:MM-HH:MM`）的条目列在 `unparseable_items` 中且**不计分钟**。
- **整笔替换**：`POST /receipts/{id}/adjudication` 由馆务注明 `by` 与 `reason`，
  用 `entries` 整笔替换计酬人员及各人的实际值勤时段；传 `zero:true` 即核定为零。
  区间一律左闭右开，支持 `"HH:MM-HH:MM"` 或 `{start_min,end_min}` 两种写法。
- **两条硬校验**（违反分别返回 409 `minutes_outside_receipt` /
  `minute_double_assigned`，事务回滚不留痕）：
  1. 核定的每一分钟都必须落在该回执**原有的可计时段**内；
  2. 同一张回执的同一分钟只能归给一个人。
- **跨回执并集**：一个人的当前核准 = 各回执当前核定分钟的**并集**，
  被多张回执覆盖的同一分钟只计一次。
- **只影响计酬**：更正不修改原动作回执、授权 `spent_count` 扣次与预约历史
  （demo 第 4 节有对照断言）。

### 出单、回报与对账规则

- **出单** `POST /payments/batches`：`{batch_no, volunteers}`。每人的
  `指令分钟 = 当前核准 − 已到账`，必须为正；该人有在途指令（`in_flight` 行）
  时不能再出单；名单中任一人不满足则**整批拒绝**（`409 batch_rejected`，
  details 逐人给出 `in_flight` / `non_positive_instruction`，不产生任何行）。
- **幂等与冲突**：相同 `batch_no` + 相同名单重送返回 `200 idempotent:true`
  取回原单（行号/行 id 不变）；同批次号但名单不同返回
  `409 batch_no_conflict`。
- **固定编号与快照**：成功后每行有批内固定 `line_no`；`GET /payments/batches/{no}`
  可查出单时收款人、指令分钟、已到账基线与核定依据（回执/人员/时段/核定版本）。
- **回报**：到账/拒付按**指令行**回报，同一批可分次、乱序：
  - `POST /payments/batches/{no}/results`，体 `{by, reports:[{line_no|line_id, result, note?}]}`；
  - 或单行 `POST /payments/lines/{line_id}/result`。
  - 重复报相同结果只生效一次（响应中归入 `idempotent`），已定结果改报其他结果
    返回 `409 result_locked`。
- **更正与在途/到账的关系**：更正可以发生在付款在途或到账之后。到账始终按
  **原指令的收款人与分钟数**确认（行数据冻结，不随后续更正变化）；拒付则解除
  在途占用，下次出单按最新核定重算。
- **待抵扣**：已到账超过当前核准的部分留在**原收款人名下**（台账
  `pending_offset_minutes`），后续该人有应得时先抵扣（净额出单），
  不会抵掉其他人的应得。
- **按人台账**：`GET /payments/volunteers/{name}/ledger`（或全量
  `GET /payments/ledger`）给出 `approved_minutes`（当前核准）、
  `in_flight_minutes`（在途）、`arrived_minutes`（已到账）、
  `now_payable_minutes`（现在可出单 = 无在途时的 `max(0, 核准−已到账)`）、
  `pending_offset_minutes`（待抵扣）与 `can_issue`。

### 新增 API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/receipts/{id}/adjudication` | 馆务核定/更正（别名 `.../settlement(s)`）：`{by, reason?, entries?}` 或 `{by, reason, zero:true}` |
| GET | `/receipts/{id}/adjudication` | 该回执默认计酬、当前核定、版本历史、不可解析条目 |
| GET | `/adjudications?status=adjudicated` | 全部（或仅已更正）回执的核定视图 |
| POST | `/payments/batches` | 财务出单 `{batch_no, volunteers:[...]}`；重送幂等、名单冲突 409 |
| GET | `/payments/batches`、`/payments/batches/{batch_no}` | 批次列表 / 批次详情（固定行号、结果、核定依据快照） |
| POST | `/payments/batches/{batch_no}/results` | 按行号/行 id 批量分次乱序回报 `arrived`/`rejected` |
| POST | `/payments/lines/{line_id}/result` | 单行到账/拒付回报 |
| GET | `/payments/ledger`、`/payments/volunteers/{name}/ledger` | 全员/单人分钟台账 |

事件日志新增 `receipt_adjudicated`、`payment_batch_created`、`payment_line_result`
三类事件，仍带全局 `seq`，可经 `GET /events?since=` 复核串行化顺序。
`python3 demo_payments.py` 一键执行 10 节带断言的完整场景（含重启后续办与并发出单）。

---

# 无障碍导览设备：实物借还与故障追查（同一 HTTP 服务，`demo_devices.py`）

讲解台借出的每套无障碍导览设备 = **一只接收器 `receiver` + 一只可拆控制器
`controller`**，两件合装时可能互相带入错误导览配置。本域只记录现场办理，不接真实
设备；与既有授权/预约/付款域共用同一个 `server.py`、同一套 SQLite、全局锁与
`events.seq` 串行顺序。运行：

```bash
python3 server.py --port 8080 --db devices.db        # 起服务
python3 demo_devices.py                              # 13 节带断言端到端(自动起临时服务)
bash examples_devices.sh --self-contained             # 纯 curl 示例(自建临时服务)
```

所有设备域接口同时挂在 `/devices`（别名 `/device`、`/guide-devices`、
`/guide_devices`、`/accessibility-devices`、`/aids`）与顶层资源路径
`/items`、`/loans`、`/assemblies`、`/faults`、`/resets`、`/desk` 下；编号
`LOAN-0001`/`ASM-0001`/`FLT-0001`/`RST-0001` 的路径参数也接受数字主键或
`LD-1`/`A-1`/`F-1` 简写。

## 业务规则（与需求逐条对应）

1. **登记**：柜台按唯一序列号 `serial_no` 登记两类配件（`kind=receiver|controller`，
   也接受中文“接收器/可拆控制器”等别名），初始 `cabinet`（在柜）；重复 SN 返回
   `409 serial_exists`。
2. **开借单** `POST /devices/loans`：指定访客（`visitor_name`，可选
   `visitor_contact` 电话；也接受 `visitor:{name,contact}`）与**实际交出的一对**
   `receiver_sn` + `controller_sn`。校验类型、在柜、当前不受故障影响；成功后生成
   借单号 `LOAN-####` 与该对的**合装编号** `ASM-####`（`kind=loan`）。
3. **分次归还** `POST /devices/loans/{no}/returns`：体 `{serial_numbers:[...]}`
   （也接受单个 `serial_no` 或 `serials/sns/items`）。只接受当前仍挂该单的 SN；
   可分多笔、可一次还一对；全部卸下后借单 `settled`。**归还不产生合装，也不解除
   故障影响**；受影响件照常接收回柜。清单中任一 SN 不在单上则整笔 `409
   serial_not_on_loan`，全部不生效。
4. **换件** `POST /devices/loans/{no}/replace`：一笔内验收仍挂该单的旧件
   `old_serial_no`（回柜）并交出**同类**新件 `new_serial_no`（出柜挂单），保留另一
   类旧件 `retained_sn`；换完必须仍是一对（换前该单须恰挂“旧件 + 另一类保留件”，
   否则 `409 replace_requires_pair`）。成功后为新组合生成新合装 `ASM-####`
   （`kind=replace`）并留 `device_replacements` 台账（旧/新/保留/新合装）。
   新件必须**在柜且未受故障影响**，保留旧件也必须**未受影响**，否则
   `409 replace_blocked`（`details.blocked` 逐件给原因），整笔回滚、旧件仍挂单、
   新件不出柜、不生合装。异类换件 `409 kind_mismatch`。
5. **单一占用不变量**：一件配件任一时刻只能 `cabinet` 或挂在一张 `active` 借单上
   （`device_items.loan_id` + `device_loan_items.detached_seq IS NULL`）。
6. **关馆**：复用既有馆态 `meta.closed`（`POST /museum/close` 或设备域
   `POST /devices/close`；`POST /museum/open` / `POST /devices/open` 重开）。
   关馆后开单与换件返回 `423 museum_closed`；**归还、故障登记、复位、所有查询照常**。
7. **故障模型（核心）**：
   - 技术员 `POST /devices/faults` 以一次**已发生的合装** `anchor_assembly_id`
     （`ASM-xxxx` 或 id）为起点登记一宗故障 `FLT-####`。锚点合装两件**都视为**
     带入错误配置。
   - 追查按**服务成功登记的全局 `events.seq`** 顺序重放“合装 + 复位”时间线：
     锚点之后的每个合装，只要参与件中至少一件对该故障仍为“受影响”，合装后两件
     都受影响（并把该合装记入受影响列表、记录触发件）；否则不传播。
   - 复位 `POST /devices/items/{sn}/reset`（或 `POST /devices/resets`）只允许对
     **实际在柜**的单件登记（在借件 `409 reset_requires_cabinet`），生成
     `RST-####`；重放时该复位点把该 SN 对**这宗**故障的影响清零（“解除截至这次
     复位带入的故障”）。复位不清除其他件、不抹去任何历史受影响合装。
   - 一件可同时受多宗故障：每宗故障独立重放；一次物理复位在各宗故障的重放中都
     是该 SN 的清零切点。**晚登记的故障**同样从其锚点沿历史时间线（含登记之前
     发生的复位与合装）重放，因此“先换件/归还/复位、后登记故障”的场景能被正确
     追查到。
   - 每次开单/换件的发放校验与柜台“当前可借”都取**全部已登记故障重放后的当前
     并集**：`在柜 且 不在任何故障的 current_affected 中` 才 `lendable=true`。
     故障登记后立即拦截受影响件后续发放；之后新发生的干净合装（两件均已被复位
     或从未被波及）不会被旧故障追加。
8. **办理号幂等**：每个设备域写操作接收调用方办理号，放体字段 `op_id`
   （别名 `op_no/operation_id/operation_no/request_id/idempotency_key/办理号`）
   或请求头 `X-Op-Id`（及 `X-Operation-Id`、`X-Idempotency-Key` 等）。服务端把
   `(endpoint, 规范化请求体)` 的哈希与原响应、HTTP 状态同业务变更放在**同一个
   事务**写入 `device_op_records`：
   - 同号同内容重送 → 返回**原办理结果与原状态**，响应带 `idempotent:true`，不
     重复生效（即使原操作是分次归还，取回的也是当时冻结的结果）；
   - 同号不同内容 → `409 op_id_conflict`（附原 endpoint/status）；
   - 失败的业务校验不写台账，同号修正后可重新办理；
   - 台账在 SQLite 中，重启同一 `--db` 后重送仍取原结果，查账与续办不受影响。
9. **并发顺序**：HTTP 层 `ThreadingHTTPServer` + 进程内全局 `RLock` 包住
   `route()`，写事务 `BEGIN IMMEDIATE`；所有成功笔次在 `events` 表有单调
   `seq`。并发办理的结果等价于某个完整逐笔顺序（`demo_devices.py` 第 11 节：
   6 个不同办理号抢同一对恰 1 成 5 拒；4 个同办理号并发只产生一张借单）。

## 数据模型（随 `SCHEMA` 自动建表）

- `device_items(sn PK, kind, status cabinet|loaned, loan_id, registered_seq, created_at)`
- `device_loans(id, loan_no UNIQUE LOAN-####, visitor_name, visitor_contact,
  status active|settled, created_seq, created_at, settled_at)`
- `device_loan_items(loan_id, sn, kind, attached_seq, detached_seq NULL=仍挂单,
  detach_reason return|replace, UNIQUE(loan_id,sn))`
- `device_assemblies(id, assembly_no UNIQUE ASM-####, seq UNIQUE=产生该合装的写操作
  全局 seq, loan_id, kind loan|replace, receiver_sn, controller_sn, source_op_id)`
- `device_returns(loan_id, sn, seq, op_id)`（分次归还流水）
- `device_replacements(loan_id, old_sn, new_sn, retained_sn, assembly_id, seq, op_id, note)`
- `device_faults(id, fault_no UNIQUE FLT-####, anchor_assembly_id, note, technician,
  registered_seq, op_id)`
- `device_resets(id, reset_no UNIQUE RST-####, sn, seq UNIQUE, op_id, note, technician)`
- `device_op_records(op_id PK, endpoint, content_hash, request_json, status,
  response_json, created_at)`

设备域写操作同时向共享 `events` 表追加 `device_item_registered` /
`device_loan_opened` / `device_returned` / `device_replaced` /
`device_fault_registered` / `device_reset_registered` / `device_desk_closed` /
`museum_opened` 事件，可用既有 `GET /events?since=` 复核逐笔顺序。

## API 一览（前缀 `/devices`，下表路径省略前缀；错误信封同既有服务）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/devices/desk`、`/devices/overview` | 馆态（open/closed/closed_at）、计数、可借清单、当前受影响件、未结借单 |
| POST | `/devices/close`、`/devices/open` | 关馆/开馆（与 `POST /museum/close`、`POST /museum/open` 同一 `closed` 态） |
| POST | `/devices/items` | 登记配件 `{op_id, serial_no, kind, note?}` → 201 `{item, seq}` |
| GET | `/devices/items` | 列表；过滤 `kind`、`status=cabinet|loaned`、`lendable=true`、`affected=true`、`q=` |
| GET | `/devices/items/{sn}` | 单件：保管状态、`lendable`、`affected_faults`、登记/借还/合装/复位履历 |
| POST | `/devices/items/{sn}/reset` | 在柜单件配置复位 `{op_id,note?,technician?}` → 清除该件当前故障并返回 `cleared_faults` |
| POST | `/devices/loans` | 开单 `{op_id, visitor_name, visitor_contact?, receiver_sn, controller_sn, operator?}` → 201 `{loan, assembly, loan_no, assembly_no}` |
| GET | `/devices/loans` | 借单列表；过滤 `status=active|settled`、`visitor=`、`sn=`（历史挂过） |
| GET | `/devices/loans/{loan_no}` | 借单详情：访客、`current_serials`（仍应归还，含每件可借/受影响状态）、`return_history`、`replacement_history`（历次实际换件）、`assemblies`（历次合装） |
| POST | `/devices/loans/{loan_no}/returns` | 分次归还 `{op_id, serial_numbers:[...]}` → `{loan, returned, settled, remaining_outstanding, seq}`；别名 `/return` |
| POST | `/devices/loans/{loan_no}/replace` | 同笔换件 `{op_id, old_serial_no, new_serial_no, note?}` → `{loan, replacement, assembly}`；别名 `/swap`、`/exchange` |
| GET | `/devices/assemblies` | 合装列表；过滤 `kind=loan|replace`、`loan_no=`、`fault=FLT-####`（只看该故障受影响合装） |
| GET | `/devices/assemblies/{asm_no}` | 合装详情（一对 SN、所属借单与访客、`affected_by_faults`） |
| POST | `/devices/faults` | 登记故障 `{op_id, anchor_assembly_id:"ASM-0001"|id, note?, technician?}` → 201 `{fault, seq}`，响应即完整追查结果 |
| GET | `/devices/faults` | 故障摘要列表（锚点、受影响合装数、当前受影响 SN） |
| GET | `/devices/faults/{fault_no}` | 故障详情：锚点、**受影响合装（含所属借单，含已归还）**、`affected_loans` 与 `contact_visitors`（访客姓名/电话/借单状态）、**`current_affected_serials`（每件当前 SN + 保管状态/借单号/全部故障号）**、`propagation_path`（逐合装触发件）、`reset_points` |
| POST | `/devices/resets` | 复位的另一入口 `{op_id, serial_no,...}`；`GET /devices/resets` 复位流水 |
| GET | `/devices/ops/{op_id}` | 按办理号查原 endpoint/状态/请求/原响应（查账） |

常见错误码：`bad_json`/`bad_field`/`bad_kind`/`bad_serial`/`bad_visitor`/
`bad_pair`/`bad_returns`/`bad_anchor`（400）；`device_item_not_found`/
`loan_not_found`/`assembly_not_found`/`fault_not_found`/`op_record_not_found`
（404）；`serial_exists`、`kind_mismatch`、`pair_not_issuable`、
`serial_not_on_loan`、`loan_settled`、`loan_not_active`、`same_serial`、
`replace_requires_pair`、`replace_blocked`、`old_not_on_loan`、
`reset_requires_cabinet`、`op_id_conflict`（409）；`museum_closed`（423）。

## 最小 HTTP 示例

```bash
# 起服务
python3 server.py --port 8080 --db devices.db &

# 登记一对
curl -s -X POST localhost:8080/devices/items -H 'Content-Type: application/json' \
  -d '{"op_id":"o1","serial_no":"RX-01","kind":"receiver"}'
curl -s -X POST localhost:8080/devices/items -H 'Content-Type: application/json' \
  -d '{"op_id":"o2","serial_no":"CTL-01","kind":"controller"}'

# 开单 -> ASM-0001
curl -s -X POST localhost:8080/devices/loans -H 'Content-Type: application/json' \
  -d '{"op_id":"o3","visitor_name":"林访客","visitor_contact":"13900000001",
       "receiver_sn":"RX-01","controller_sn":"CTL-01"}'

# 换件(CTL-01 回柜, CTL-02 交出, 保留 RX-01) -> ASM-0002
curl -s -X POST localhost:8080/devices/loans/LOAN-0001/replace \
  -H 'Content-Type: application/json' \
  -d '{"op_id":"o4","old_serial_no":"CTL-01","new_serial_no":"CTL-02"}'

# 以最早合装登记故障并追查
curl -s -X POST localhost:8080/devices/faults -H 'Content-Type: application/json' \
  -d '{"op_id":"o5","anchor_assembly_id":"ASM-0001","technician":"王技术员"}' \
  | python3 -m json.tool
```

完整可运行脚本见 `examples_devices.sh`（自带断言与预期状态码），完整业务场景与
并发/重启断言见 `demo_devices.py`（第 5–8 节专门构造“换过件、归还过、借给别人、
复位过、故障晚登记、两宗故障叠加”的追查链并逐笔断言）。

