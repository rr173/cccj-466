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
```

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
| GET | `/museum`、`POST /museum/close` | 馆态查询 / 关馆 |
| GET | `/events?since=` | 全局事件日志（串行化顺序） |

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
