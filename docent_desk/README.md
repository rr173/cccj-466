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
