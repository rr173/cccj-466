#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
闭馆后核定与付款对账端到端可运行示例(仅标准库 + 现有 server.py)。

覆盖需求:
  * 临时动作与已办站同一套回执; 默认按原志愿者 + 各条目可解析时段并集计酬,
    无法解析的条目不计分钟
  * 馆务按回执号注明原因整笔替换计酬人员/实际值勤时段, 也可核定为零;
    左闭右开; 核定分钟须落在回执原可计时段内; 同一回执同一分钟只能归一人;
    同人多回执的同一分钟只计一次; 更正只影响计酬, 原回执/扣次/预约历史不变
  * 财务自定批次号 + 名单出单: 指令分钟=当前核准−已到账且为正; 在途不可再出单;
    任一人不行整批拒绝; 同批次号同名单重送取回原单, 名单变化冲突
  * 每行固定编号; 按批次查出单时收款人/指令分钟/已到账/核定依据快照
  * 到账/拒付按行分次乱序回报; 重复同结果只生效一次; 已定结果不可改报
  * 更正发生在在途/到账之后: 到账仍按原指令确认; 拒付释放占用; 超额到账留本人待抵扣
  * 按人查核准/在途/已到账/现在可出单/待抵扣; 并发出单自洽; 重启后按原批次行号续办

用法:
    python3 demo_payments.py            # 自动拉起独立 server 实例跑完整场景
    python3 demo_payments.py --keep     # 跑完保留临时数据库
"""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = None
DB_PATH = None
SRV = None
PORT = None


def call(method, path, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def show(title):
    print("\n" + "=" * 76 + f"\n{title}\n" + "=" * 76)


def step(msg):
    print(f"\n-- {msg}")


def pj(x):
    print(json.dumps(x, ensure_ascii=False, indent=2))


def must(cond, what, payload=None):
    if not cond:
        if payload is not None:
            pj(payload)
        raise SystemExit(f"!! 检查失败: {what}")


def must_status(got, want, what, payload=None):
    must(got == want, f"{what}: 期望 HTTP {want}, 实际 {got}", payload)


def it(floor, zone, action, slot):
    return {"floor": floor, "zone": zone, "action": action, "slot": slot}


def ledger_of(resp, name):
    return next(v for v in resp["volunteers"] if v["volunteer"] == name)


def line_of(batch, no):
    return next(l for l in batch["lines"] if l["line_no"] == no)


def wait_healthy():
    for _ in range(100):
        try:
            s, _ = call("GET", "/health")
            if s == 200:
                return
        except OSError:
            pass
        time.sleep(0.1)
    out = SRV.stdout.read() if SRV and SRV.stdout else ""
    raise SystemExit("server 未能启动:\n" + out)


def start_server():
    global SRV
    SRV = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "server.py"),
         "--port", str(PORT), "--db", DB_PATH],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    wait_healthy()


def stop_server():
    SRV.terminate()
    try:
        SRV.wait(timeout=5)
    except subprocess.TimeoutExpired:
        SRV.kill()


def run():
    # ------------------------------------------------------------ 0. 目录与授权
    show("0. 录入同一运营日目录并签出授权")
    catalog = [
        it("1F", "A厅", "讲解", "09:00-10:00"),
        it("1F", "A厅", "讲解", "09:30-10:30"),
        it("1F", "A厅", "讲解", "10:00-11:00"),
        it("2F", "B厅", "演示", "14:00-15:00"),
        it("2F", "B厅", "演示", "15:00-16:00"),
    ]
    s, b = call("POST", "/catalog", {"items": catalog})
    must_status(s, 201, "录入目录", b)

    s, b = call("POST", "/grants", {
        "grantor": "museum-wang", "grantee": "vol-lin", "delegable": True,
        "total_count": 20,
        "scope": [it("1F", "A厅", "讲解", "09:00-10:00"),
                  it("1F", "A厅", "讲解", "09:30-10:30"),
                  it("1F", "A厅", "讲解", "10:00-11:00")]})
    must_status(s, 201, "lin 的授权", b)
    lin_grant = b["grant_id"]
    s, b = call("POST", "/grants", {
        "grantor": "museum-wang", "grantee": "vol-chen", "delegable": False,
        "total_count": 20,
        "scope": [it("2F", "B厅", "演示", "14:00-15:00"),
                  it("2F", "B厅", "演示", "15:00-16:00")]})
    must_status(s, 201, "chen 的授权", b)
    chen_grant = b["grant_id"]

    # ------------------------------------------------------------ 1. 办动作, 拿回执
    show("1. 临时动作(同一套回执): lin 两张时段重叠的回执, chen 一张")
    s, r1 = call("POST", "/actions", {
        "volunteer": "vol-lin", "grant_id": lin_grant,
        "items": [it("1F", "A厅", "讲解", "09:00-10:00")]})
    must_status(s, 201, "动作 R1", r1)
    rid1 = r1["receipt_id"]
    s, r2 = call("POST", "/actions", {
        "volunteer": "vol-lin", "grant_id": lin_grant,
        "items": [it("1F", "A厅", "讲解", "09:30-10:30")]})
    must_status(s, 201, "动作 R2", r2)
    rid2 = r2["receipt_id"]
    s, r3 = call("POST", "/actions", {
        "volunteer": "vol-chen", "grant_id": chen_grant,
        "items": [it("2F", "B厅", "演示", "14:00-15:00")]})
    must_status(s, 201, "动作 R3", r3)
    rid3 = r3["receipt_id"]
    print(f"回执: R1={rid1}(lin 09:00-10:00), R2={rid2}(lin 09:30-10:30), R3={rid3}(chen 14:00-15:00)")

    # 已办站也产生同构回执
    s, b = call("POST", "/reservations", {
        "teacher": "王老师", "group_name": "高二研学团",
        "stations": [{"name": "B厅下午场",
                      "items": [it("2F", "B厅", "演示", "15:00-16:00")],
                      "candidates": ["vol-chen"]}]})
    must_status(s, 201, "提交预约", b)
    bno = b["reservation"]["booking_no"]
    s, b = call("POST", f"/reservations/{bno}/checkin",
                {"volunteer": "vol-chen", "grant_id": chen_grant})
    must_status(s, 201, "到站确认 R4", b)
    rid4 = b["receipt_id"]
    print(f"已办站回执: R4={rid4}(chen 15:00-16:00), 预约号 {bno}")

    # 模拟一条历史遗留的坏时段条目(直接落库, 验证"无法解析不计分钟")
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT INTO receipts(grant_id,root_id,volunteer,items_json,scope_snapshot_json,"
        "chain_json,pool_remaining_after,grant_spent_after,seq,created_at)"
        " VALUES(1,1,'vol-chen',?,?,?,0,0,0,?)",
        (json.dumps([it("2F", "B厅", "演示", "15:00-16:00"),
                     {"floor": "2F", "zone": "B厅", "action": "演示", "slot": "全天"}],
                    ensure_ascii=False),
         "[]", "[]", time.strftime("%Y-%m-%dT%H:%M:%S")))
    conn.commit()
    rid5 = conn.execute("SELECT max(id) FROM receipts").fetchone()[0]
    conn.close()
    print(f"含不可解析 slot 的遗留回执: R5={rid5}")

    # ------------------------------------------------------------ 2. 关馆
    show("2. 闭馆: 此后业务写操作 423, 核定/对账接口照常")
    s, b = call("POST", "/museum/close", {})
    must_status(s, 200, "关馆", b)
    s, b = call("POST", "/actions", {
        "volunteer": "vol-lin", "grant_id": lin_grant,
        "items": [it("1F", "A厅", "讲解", "10:00-11:00")]})
    must_status(s, 423, "关馆后拒绝新动作", b)

    # ------------------------------------------------------------ 3. 默认计酬视图
    show("3. 默认核定: 原志愿者 + 可解析时段并集; 不可解析条目不计分钟")
    s, v1 = call("GET", f"/receipts/{rid1}/adjudication")
    must_status(s, 200, "R1 核定视图", v1)
    must(v1["current"]["mode"] == "default" and v1["payable_minutes"] == 60,
         "R1 默认 60 分钟", v1)
    s, v5 = call("GET", f"/receipts/{rid5}/adjudication")
    must_status(s, 200, "R5 核定视图", v5)
    must(v5["payable_minutes"] == 60 and len(v5["unparseable_items"]) == 1,
         "R5 只计可解析的 60 分钟, 坏条目列出但不计", v5)
    pj({"receipt": rid5, "payable_minutes": v5["payable_minutes"],
        "unparseable_items": v5["unparseable_items"]})

    s, lg = call("GET", "/payments/ledger")
    must_status(s, 200, "默认台账", lg)
    lin0 = ledger_of(lg, "vol-lin")
    chen0 = ledger_of(lg, "vol-chen")
    # lin: 09:00-10:00 ∪ 09:30-10:30 = 09:00-10:30 = 90 分钟(重叠分钟只计一次)
    must(lin0["approved_minutes"] == 90, "lin 默认核准 90(两回执并集)", lin0)
    # chen: 14:00-15:00 + 15:00-16:00(R4) + 15:00-16:00(R5, 与 R4 同分钟并集) = 120
    must(chen0["approved_minutes"] == 120, "chen 默认核准 120(多回执同分钟只计一次)", chen0)
    pj({"lin": lin0, "chen": chen0})

    # ------------------------------------------------------------ 4. 馆务核定更正
    show("4. 馆务更正 R2: 09:30-10:00 仍归 lin, 10:00-10:30 改归 vol-wang(整笔替换)")
    s, b = call("POST", f"/receipts/{rid2}/adjudication", {
        "by": "desk-li", "reason": "该时段实际由 wang 顶岗",
        "entries": [
            {"volunteer": "vol-lin", "intervals": ["09:30-10:00"]},
            {"volunteer": "vol-wang", "intervals": ["10:00-10:30"]}]})
    must_status(s, 200, "更正 R2", b)
    must(b["adjudication"]["current"]["version"] == 1, "首次更正版本=1", b)

    step("校验失败: 核定分钟超出回执原可计时段")
    s, b = call("POST", f"/receipts/{rid1}/adjudication", {
        "by": "desk-li", "reason": "超界试验",
        "entries": [{"volunteer": "vol-wang", "intervals": ["09:30-10:30"]}]})
    must_status(s, 409, "超界拒绝", b)
    must(b["error"]["code"] == "minutes_outside_receipt", "错误码", b)

    step("校验失败: 同一回执同一分钟归两个人")
    s, b = call("POST", f"/receipts/{rid1}/adjudication", {
        "by": "desk-li", "reason": "冲突试验",
        "entries": [
            {"volunteer": "vol-lin", "intervals": ["09:00-09:30"]},
            {"volunteer": "vol-chen", "intervals": ["09:15-09:45"]}]})
    must_status(s, 409, "冲突拒绝", b)
    must(b["error"]["code"] == "minute_double_assigned", "错误码", b)

    step("把 R3 核定为零(chen 该场不计酬)")
    s, b = call("POST", f"/receipts/{rid3}/adjudication",
                {"by": "desk-li", "reason": "该场临时取消, 核定为零", "zero": True})
    must_status(s, 200, "R3 核定为零", b)
    must(b["adjudication"]["payable_minutes"] == 0
         and b["adjudication"]["current"]["status"] == "zero", "零核定", b)

    step("更正后的核准: lin=60, wang=30, chen=60")
    s, lg = call("GET", "/payments/ledger")
    must(ledger_of(lg, "vol-lin")["approved_minutes"] == 60, "lin 核准 60", lg)
    must(ledger_of(lg, "vol-wang")["approved_minutes"] == 30, "wang 核准 30", lg)
    must(ledger_of(lg, "vol-chen")["approved_minutes"] == 60, "chen 核准 60(14 点场归零)", lg)
    pj(lg)

    step("更正只影响计酬: 原回执、授权扣次与预约历史保持原样")
    s, orig = call("GET", f"/receipts/{rid2}")
    must(orig["volunteer"] == "vol-lin", "R2 原志愿者仍是 lin", orig)
    s, g = call("GET", f"/grants/{lin_grant}")
    must(g["spent_by_this_grant"] == 2, "lin 授权仍是已扣 2 次", g)
    s, rv = call("GET", f"/reservations/{bno}")
    must(rv["status"] == "completed", "预约历史保持 completed", rv)

    # ------------------------------------------------------------ 5. 财务出单
    show("5. 财务出单 B-2026-001: 名单 [lin, wang], 行号固定, 带核定依据快照")
    s, b = call("POST", "/payments/batches",
                {"batch_no": "B-2026-001", "volunteers": ["vol-lin", "vol-wang"]})
    must_status(s, 201, "创建批次", b)
    batch1 = b["batch"]
    must(line_of(batch1, 1)["volunteer"] == "vol-lin"
         and line_of(batch1, 1)["instructed_minutes"] == 60, "第 1 行 lin 60", batch1)
    must(line_of(batch1, 2)["volunteer"] == "vol-wang"
         and line_of(batch1, 2)["instructed_minutes"] == 30, "第 2 行 wang 30", batch1)
    must(line_of(batch1, 1)["arrived_baseline_minutes"] == 0, "出单时已到账基线=0", batch1)
    basis_rids = {x["receipt_id"] for x in line_of(batch1, 1)["basis"]}
    must(rid1 in basis_rids and rid2 in basis_rids, "lin 的核定依据含 R1/R2", batch1)
    pj({"line_no": 1, "basis": line_of(batch1, 1)["basis"]})

    step("相同批次号 + 相同名单重送: 取回原单(幂等, 行号不变)")
    s, b2 = call("POST", "/payments/batches",
                 {"batch_no": "B-2026-001", "volunteers": ["vol-lin", "vol-wang"]})
    must_status(s, 200, "幂等重送", b2)
    must(b2["idempotent"] is True
         and [l["line_id"] for l in b2["batch"]["lines"]]
         == [l["line_id"] for l in batch1["lines"]], "原单行 id 不变", b2)

    step("相同批次号但名单变化: 冲突 409")
    s, b3 = call("POST", "/payments/batches",
                 {"batch_no": "B-2026-001", "volunteers": ["vol-lin"]})
    must_status(s, 409, "名单冲突", b3)
    must(b3["error"]["code"] == "batch_no_conflict", "冲突错误码", b3)

    step("在途期间不能再为 lin 出单; 名单任一人不行则整批拒绝(零行产生)")
    n_before = len(call("GET", "/payments/batches")[1]["batches"])
    s, b4 = call("POST", "/payments/batches",
                 {"batch_no": "B-2026-002", "volunteers": ["vol-lin", "vol-chen"]})
    must_status(s, 409, "整批拒绝", b4)
    must(b4["error"]["code"] == "batch_rejected", "整批拒绝码", b4)
    must(any(x["volunteer"] == "vol-lin" and x["reason"] == "in_flight"
             for x in b4["error"]["details"]["rejected"]), "lin 在途原因", b4)
    n_after = len(call("GET", "/payments/batches")[1]["batches"])
    must(n_before == n_after, "被拒批次不落库", b4)

    step("chen 无在途且可出 60 分钟: B-2026-003 成功")
    s, b5 = call("POST", "/payments/batches",
                 {"batch_no": "B-2026-003", "volunteers": ["vol-chen"]})
    must_status(s, 201, "chen 出单", b5)
    must(line_of(b5["batch"], 1)["instructed_minutes"] == 60, "chen 指令 60", b5)

    # ------------------------------------------------------------ 6. 分次乱序回报
    show("6. 到账/拒付按行回报: 同批分次、乱序; 重复幂等; 已定不可改报")
    step("先报第 2 行(wang)到账, 再报第 1 行(lin)拒付 —— 乱序")
    s, b = call("POST", "/payments/batches/B-2026-001/results", {
        "by": "finance-zhao",
        "reports": [{"line_no": 2, "result": "arrived", "note": "银行代发到账"}]})
    must_status(s, 200, "wang 到账", b)
    must(len(b["applied"]) == 1 and b["applied"][0]["line_no"] == 2, "生效 1 行", b)
    s, b = call("POST", "/payments/lines/{}/result".format(line_of(batch1, 1)["line_id"]),
                {"by": "finance-zhao", "result": "rejected", "note": "账户信息有误退回"})
    must_status(s, 200, "lin 拒付", b)
    must(b["applied"] is True and b["line"]["result"] == "rejected", "lin 已拒付", b)

    step("重复报相同结果只生效一次; 改报其他结果 409")
    s, b = call("POST", "/payments/batches/B-2026-001/results", {
        "by": "finance-zhao", "reports": [{"line_no": 2, "result": "arrived"}]})
    must_status(s, 200, "重复到账", b)
    must(len(b["idempotent"]) == 1 and len(b["applied"]) == 0, "重复不生效", b)
    s, b = call("POST", "/payments/batches/B-2026-001/results", {
        "by": "finance-zhao", "reports": [{"line_no": 2, "result": "rejected"}]})
    must_status(s, 409, "已定结果不可改报", b)
    must(b["error"]["code"] == "result_locked", "锁定码", b)

    step("台账: wang 已到账 30; lin 拒付后在途释放、仍可出 60; 批次状态可查")
    s, lg = call("GET", "/payments/ledger")
    must(ledger_of(lg, "vol-wang")["arrived_minutes"] == 30, "wang 到账 30", lg)
    lin_now = ledger_of(lg, "vol-lin")
    must(lin_now["in_flight_minutes"] == 0 and lin_now["now_payable_minutes"] == 60
         and lin_now["can_issue"] is True, "lin 拒付后释放可重出", lin_now)
    s, b = call("GET", "/payments/batches/B-2026-001")
    must(b["status"] == "settled", "B-001 全行结清", b)

    step("chen 的 60 分钟到账(按原指令的收款人与分钟)")
    s, b = call("POST", "/payments/batches/B-2026-003/results", {
        "by": "finance-zhao", "reports": [{"line_no": 1, "result": "arrived"}]})
    must_status(s, 200, "chen 到账", b)

    # ------------------------------------------------------------ 7. 更正发生在付款之后
    show("7. 付款后再更正: 到账不追回, 后续出单按最新核定重算")
    step("把 R1 整笔改归 wang(lin 失去 09:00-10:00), 首次成功核定版本=1")
    s, b = call("POST", f"/receipts/{rid1}/adjudication", {
        "by": "desk-li", "reason": "复核监控确认整场由 wang 完成",
        "entries": [{"volunteer": "vol-wang", "intervals": ["09:00-10:00"]}]})
    must_status(s, 200, "再更正 R1", b)
    must(b["adjudication"]["current"]["version"] == 1, "版本=1", b)
    must(len(b["adjudication"]["version_history"]) == 1, "留痕一版(此前两次校验失败已回滚)", b)

    s, lg = call("GET", "/payments/ledger")
    # lin 只剩 R2 的 09:30-10:00 = 30; wang = R1(60) ∪ R2 的 10:00-10:30(30) = 90, 已到账 30
    must(ledger_of(lg, "vol-lin")["approved_minutes"] == 30, "lin 最新核准 30", lg)
    wang_now = ledger_of(lg, "vol-wang")
    must(wang_now["approved_minutes"] == 90 and wang_now["arrived_minutes"] == 30
         and wang_now["now_payable_minutes"] == 60, "wang 核准 90/到账 30/可出 60", wang_now)

    step("lin 按最新核准重出 30 分钟并到账")
    s, b = call("POST", "/payments/batches",
                {"batch_no": "B-2026-004", "volunteers": ["vol-lin"]})
    must_status(s, 201, "lin 重出", b)
    must(line_of(b["batch"], 1)["instructed_minutes"] == 30, "lin 指令 30", b)
    s, b = call("POST", "/payments/batches/B-2026-004/results", {
        "by": "finance-zhao", "reports": [{"line_no": 1, "result": "arrived"}]})
    must_status(s, 200, "lin 30 到账", b)

    show("8. 超额到账留在本人名下待抵扣, 不抵其他人的应得")
    step("再把 R2 中 lin 的 09:30-10:00 也改归 wang -> lin 核准归零, 但已到账 30")
    s, b = call("POST", f"/receipts/{rid2}/adjudication", {
        "by": "desk-li", "reason": "复核: R2 全程 wang 顶岗",
        "entries": [{"volunteer": "vol-wang", "intervals": ["09:30-10:30"]}]})
    must_status(s, 200, "R2 全归 wang", b)
    s, lg = call("GET", "/payments/ledger")
    lin_now = ledger_of(lg, "vol-lin")
    must(lin_now["approved_minutes"] == 0 and lin_now["arrived_minutes"] == 30
         and lin_now["pending_offset_minutes"] == 30 and lin_now["can_issue"] is False,
         "lin 超额 30 待抵扣、不可出单", lin_now)
    pj(lin_now)
    s, b = call("POST", "/payments/batches",
                {"batch_no": "B-2026-005", "volunteers": ["vol-lin"]})
    must_status(s, 409, "待抵扣时指令非正, 拒绝出单", b)

    step("lin 后续又有应得 30 分钟: 先抵扣, 可出单为 0; 应得 60 时只能出净额 30")
    call("POST", f"/receipts/{rid1}/adjudication", {
        "by": "desk-li", "reason": "复核改判: 开场半小时 lin 在岗",
        "entries": [
            {"volunteer": "vol-lin", "intervals": ["09:00-09:30"]},
            {"volunteer": "vol-wang", "intervals": ["09:30-10:00"]}]})
    s, lg = call("GET", "/payments/ledger")
    must(ledger_of(lg, "vol-lin")["now_payable_minutes"] == 0, "30 应得被待抵扣全额吸收", lg)
    call("POST", f"/receipts/{rid1}/adjudication", {
        "by": "desk-li", "reason": "复核改判: 整场归 lin",
        "entries": [{"volunteer": "vol-lin", "intervals": ["09:00-10:00"]}]})
    s, lg = call("GET", "/payments/ledger")
    lin_now = ledger_of(lg, "vol-lin")
    must(lin_now["approved_minutes"] == 60 and lin_now["arrived_minutes"] == 30
         and lin_now["pending_offset_minutes"] == 0
         and lin_now["now_payable_minutes"] == 30, "净额 30 可出, 抵扣清零", lin_now)
    s, b = call("POST", "/payments/batches",
                {"batch_no": "B-2026-006", "volunteers": ["vol-lin"]})
    must_status(s, 201, "lin 净额出单", b)
    must(line_of(b["batch"], 1)["instructed_minutes"] == 30, "只出净额 30", b)
    s, b = call("POST", "/payments/batches/B-2026-006/results", {
        "by": "finance-zhao", "reports": [{"line_no": 1, "result": "arrived"}]})
    must_status(s, 200, "净额到账", b)

    step("wang 的在途/到账与 lin 完全独立, 不互相抵扣")
    s, lg = call("GET", "/payments/ledger")
    wang_now = ledger_of(lg, "vol-wang")
    must(wang_now["arrived_minutes"] == 30, "wang 到账仍是其本人 30", wang_now)
    pj(lg)

    # ------------------------------------------------------------ 9. 并发出单
    show("9. 并发出单自洽: 同批次号并发 -> 一单一取回; 不同人各批次并发 -> 两单都成")
    # 先造两位无在途、各有核准分钟的新收款人(分 R4 的两个半小时)
    s, b = call("POST", f"/receipts/{rid4}/adjudication", {
        "by": "desk-li", "reason": "并发场景: R4 由 zhao/qian 各值半小时",
        "entries": [
            {"volunteer": "vol-zhao", "intervals": ["15:00-15:30"]},
            {"volunteer": "vol-qian", "intervals": ["15:30-16:00"]}]})
    must_status(s, 200, "R4 拆分核定", b)

    results_a = []

    def issue(batch_no, roster):
        results_a.append(call("POST", "/payments/batches",
                              {"batch_no": batch_no, "volunteers": roster}))

    t1 = threading.Thread(target=issue, args=("B-CONC-1", ["vol-wang"]))
    t2 = threading.Thread(target=issue, args=("B-CONC-1", ["vol-wang"]))
    t1.start(); t2.start(); t1.join(); t2.join()
    codes = sorted(s for s, _ in results_a)
    must(codes == [200, 201], f"同批次并发: 一个 201 一个 200 幂等, 实际 {codes}", results_a)
    id_batch = next(x[1]["batch"] for x in results_a if x[0] == 201)
    id_fetch = call("GET", "/payments/batches/B-CONC-1")[1]
    must([l["line_id"] for l in id_fetch["lines"]]
         == [l["line_id"] for l in id_batch["lines"]], "并发取回的是同一单", id_fetch)

    results_b = []

    def issue2(batch_no, who):
        results_b.append(call("POST", "/payments/batches",
                              {"batch_no": batch_no, "volunteers": [who]}))

    t3 = threading.Thread(target=issue2, args=("B-CONC-2", "vol-zhao"))
    t4 = threading.Thread(target=issue2, args=("B-CONC-3", "vol-qian"))
    t3.start(); t4.start(); t3.join(); t4.join()
    codes = sorted(s for s, _ in results_b)
    must(codes == [201, 201], f"不同人并发各自批次: 两单都成, 实际 {codes}", results_b)

    step("结清这两单后, 重新核定让 zhao 新增可出分钟(无在途), 再做同人抢单竞态")
    for bno in ("B-CONC-2", "B-CONC-3"):
        s, b = call("POST", f"/payments/batches/{bno}/results", {
            "by": "finance-zhao", "reports": [{"line_no": 1, "result": "arrived"}]})
        must_status(s, 200, f"{bno} 到账", b)
    s, b = call("POST", f"/receipts/{rid4}/adjudication", {
        "by": "desk-li", "reason": "复核: R4 整场由 zhao 值勤",
        "entries": [{"volunteer": "vol-zhao", "intervals": ["15:00-16:00"]}]})
    must_status(s, 200, "R4 改判整场 zhao", b)
    s, lg = call("GET", "/payments/volunteers/vol-zhao/ledger")
    must(s == 200 and lg["approved_minutes"] == 60 and lg["arrived_minutes"] == 30
         and lg["in_flight_minutes"] == 0 and lg["now_payable_minutes"] == 30,
         "zhao 核准 60/到账 30/无在途/可出 30", lg)

    step("在途保护的并发: 同一新人两个不同批次同时抢 -> 一成一拒(被拒批次不落库)")
    results_c = []

    def issue3(batch_no):
        results_c.append(call("POST", "/payments/batches",
                              {"batch_no": batch_no, "volunteers": ["vol-zhao"]}))

    t5 = threading.Thread(target=issue3, args=("B-CONC-4",))
    t6 = threading.Thread(target=issue3, args=("B-CONC-5",))
    t5.start(); t6.start(); t5.join(); t6.join()
    codes = sorted(s for s, _ in results_c)
    must(codes == [201, 409], f"同人并发不同批次: 一成一拒, 实际 {codes}", results_c)
    must(next(x[1] for x in results_c if x[0] == 409)["error"]["code"] == "batch_rejected",
         "被拒原因 batch_rejected", results_c)
    must(next(iter(next(x[1] for x in results_c if x[0] == 409)["error"]["details"]
                   ["rejected"]))["reason"] == "in_flight", "拒绝原因为在途", results_c)

    # ------------------------------------------------------------ 10. 重启续办
    show("10. 重启服务: 原批次号、固定行号、结果、核定依据与台账全部延续")
    snapshot = call("GET", "/payments/batches")[1]
    ledger_before = call("GET", "/payments/ledger")[1]
    adj_before = call("GET", f"/receipts/{rid2}/adjudication")[1]
    stop_server()
    start_server()
    s, b = call("GET", "/payments/batches/B-2026-001")
    must_status(s, 200, "重启后查批次", b)
    must([(l["line_no"], l["volunteer"], l["instructed_minutes"], l["result"])
          for l in b["lines"]]
         == [(l["line_no"], l["volunteer"], l["instructed_minutes"], l["result"])
             for l in snapshot["batches"][0]["lines"]], "行号/人/分钟/结果不变", b)
    must(line_of(b, 1)["basis"], "核定依据快照仍在", b)
    s, b2 = call("POST", "/payments/batches",
                 {"batch_no": "B-2026-001", "volunteers": ["vol-lin", "vol-wang"]})
    must_status(s, 200, "重启后同批次重送仍幂等", b2)
    must(call("GET", "/payments/ledger")[1] == ledger_before, "台账重启前后一致")
    adj_after = call("GET", f"/receipts/{rid2}/adjudication")[1]
    must(adj_after["current"] == adj_before["current"]
         and len(adj_after["version_history"]) == len(adj_before["version_history"]),
         "核定版本历史延续")
    # 重启后仍可继续回报未结清的行
    open_line = next(l for bt in snapshot["batches"] for l in bt["lines"]
                     if l["result"] == "in_flight")
    s, b = call("POST", f"/payments/lines/{open_line['line_id']}/result",
                {"by": "finance-zhao", "result": "arrived"})
    must_status(s, 200, "重启后在途行继续办理", b)

    s, b = call("GET", "/adjudications?status=adjudicated")
    must_status(s, 200, "核定列表", b)
    must({v["receipt_id"] for v in b["adjudications"]} >= {rid1, rid2, rid3},
         "已更正回执都在列表中", b)

    print("\n✔ 闭馆核定与付款对账全部场景检查通过")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def main():
    global BASE, DB_PATH, PORT
    PORT = free_port()
    BASE = f"http://127.0.0.1:{PORT}"
    keep = "--keep" in sys.argv
    tmp = tempfile.mkdtemp(prefix="docent_payments_")
    DB_PATH = os.path.join(tmp, "payments.db")
    start_server()
    try:
        run()
        if keep:
            print(f"\n临时数据库保留在: {DB_PATH}")
    finally:
        stop_server()


if __name__ == "__main__":
    main()
