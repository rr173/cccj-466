#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
无障碍导览设备: 实物借还 + 合装编号 + 故障追查 端到端可运行示例(仅标准库 + 现有 server.py)。

一套导览设备 = 一只接收器(receiver) + 一只可拆控制器(controller)。本示例自动拉起一个
独立 server 实例(临时 SQLite), 用带断言的完整场景验证:

  1. 按唯一序列号登记两类配件, 初始在柜; 重复序列号/非法类型/缺字段被拒
  2. 开借单指定访客与实际交出的一对, 每次开单生成合装编号 ASM-xxxx
  3. 借单分次归还(先还一件 -> 再还一件结清); 同笔含无效序列号的归还整笔不生效
  4. 同笔换件: 验收仍挂单的旧件 + 交出同类新件, 换完仍是一对并生成新合装;
     异类换件/新件不在柜/保留旧件受影响均整笔拒绝且不留痕
  5. 以最早问题合装 ASM-0001 登记故障(晚登记): 按历史合装/复位顺序重放,
     受影响合装 = ASM-0001/0003/0008, 追到已结清借单 LOAN-0005 与访客联系方式
  6. 故障识别后立即拦截受影响件发放; 受影响件的归还照常接收; 失败换件整笔不生效
  7. 关馆(/museum/close)后开单/换件 423; 归还、故障登记、在柜复位照常
  8. 复位只对实际在柜单件; 解除该件截至复位带入的故障, 不清他件、不抹历史合装;
     一件可同时受多宗故障; 晚登记的第二宗故障仍按原顺序(含更早的复位)追查
  9. 重开馆后, 已复位的两件重新配成的新合装不被旧故障追及
 10. 办理号幂等: 同号同内容重送取原结果(含当时冻结的借单状态), 同号改内容 409;
     支持 X-Op-Id 头; GET /devices/ops/{op_id} 查原办理结果
 11. 柜台视图: 各 SN 保管状态/当前可借/受影响故障; 借单详情含访客、历次换件、
     仍应归还序列号; 按故障查受影响合装/借单/访客/当前仍受影响 SN 及保管状态
 12. 并发: 6 个不同办理号抢同一对 -> 恰 1 成 5 拒; 4 个同办理号并发 -> 同一借单
 13. 重启同一 --db: 台账/追查结果/幂等原结果延续, 并可继续复位与开单

用法:
    python3 demo_devices.py            # 自动拉起独立 server 跑完整场景
    python3 demo_devices.py --keep     # 跑完保留临时数据库
也可先用 `python3 server.py --port 8080 --db devices.db` 起服务, 再跑
`bash examples_devices.sh` 看纯 curl 的 HTTP 示例。
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = None
DB_PATH = None
SRV = None
PORT = None


def call(method, path, body=None, headers=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def show(title):
    print("\n" + "=" * 78 + f"\n{title}\n" + "=" * 78)


def step(msg):
    print(f"\n-- {msg}")


def pj(x):
    print(json.dumps(x, ensure_ascii=False, indent=2,
                     default=lambda o: sorted(o) if isinstance(o, (set, tuple)) else str(o)))


def must(cond, what, payload=None):
    if not cond:
        if payload is not None:
            pj(payload)
        raise SystemExit(f"!! 检查失败: {what}")


def must_status(got, want, what, payload=None):
    must(got == want, f"{what}: 期望 HTTP {want}, 实际 {got}", payload)


def err_code(b):
    return (b.get("error") or {}).get("code")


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
    if SRV is None:
        return
    SRV.terminate()
    try:
        SRV.wait(timeout=5)
    except subprocess.TimeoutExpired:
        SRV.kill()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def run():
    # ------------------------------------------------------------ 1. 登记配件
    show("1. 柜台按唯一序列号登记两类配件, 初始在柜")
    pool = [
        ("RX-A", "receiver"), ("RX-B", "receiver"), ("RX-C", "receiver"),
        ("RX-D", "receiver"), ("RX-E", "receiver"),
        ("CTL-A", "controller"), ("CTL-B", "controller"), ("CTL-C", "controller"),
        ("CTL-D", "controller"), ("CTL-E", "controller"),
    ]
    for sn, kind in pool:
        s, b = call("POST", "/devices/items",
                    {"op_id": f"reg-{sn}", "serial_no": sn, "kind": kind,
                     "operator": "柜台-小周"})
        must_status(s, 201, f"登记 {sn}", b)
        must(b["item"]["status"] == "cabinet" and b["item"]["lendable"] is True
             and b["item"]["affected"] is False, f"{sn} 初始在柜且可借", b["item"])
    s, b = call("GET", "/devices/items")
    must_status(s, 200, "配件列表", b)
    must(b["count"] == 10, f"已登记 10 件, 实际 {b['count']}", b)

    s, b = call("POST", "/devices/items",
                {"op_id": "reg-dup", "serial_no": "RX-A", "kind": "receiver"})
    must_status(s, 409, "重复序列号", b)
    must(err_code(b) == "serial_exists", "重复登记报 serial_exists", b)
    s, b = call("POST", "/devices/items",
                {"op_id": "reg-bad-kind", "serial_no": "RX-X", "kind": "watch"})
    must_status(s, 400, "非法类型", b)
    must(err_code(b) == "bad_kind", "类型校验", b)
    s, b = call("POST", "/devices/items", {"op_id": "reg-no-sn", "kind": "receiver"})
    must_status(s, 400, "缺序列号", b)
    must(err_code(b) == "bad_serial", "序列号必填", b)
    print("✔ 登记与基础校验通过")

    # ------------------------------------------------------------ 2. 开借单
    show("2. 开借单: 指定访客与实际交出的一对, 每次配成有合装编号")
    s, l1 = call("POST", "/devices/loans", {
        "op_id": "loan-1", "visitor_name": "甲同学", "visitor_contact": "13800000001",
        "receiver_sn": "RX-A", "controller_sn": "CTL-A", "operator": "柜台-小周"})
    must_status(s, 201, "开借单 L1", l1)
    must(l1["loan_no"] == "LOAN-0001" and l1["assembly_no"] == "ASM-0001",
         "首张借单/首个合装编号", l1)
    must(l1["assembly"]["pair"] == ["RX-A", "CTL-A"], "合装按接收器+控制器排序", l1["assembly"])
    must(l1["loan"]["status"] == "active"
         and sorted(x["serial_no"] for x in l1["loan"]["current_serials"]) == ["CTL-A", "RX-A"],
         "L1 仍应归还一对", l1["loan"])

    s, l2 = call("POST", "/devices/loans", {
        "op_id": "loan-2", "visitor": {"name": "乙老师", "contact": "13800000002"},
        "receiver_sn": "RX-B", "controller_sn": "CTL-B"})
    must_status(s, 201, "开借单 L2(visitor 对象写法)", l2)
    must(l2["loan_no"] == "LOAN-0002" and l2["assembly_no"] == "ASM-0002", "L2/A2", l2)

    s, b = call("POST", "/devices/loans", {
        "op_id": "loan-bad-role", "visitor_name": "错配",
        "receiver_sn": "CTL-A", "controller_sn": "RX-A"})
    must_status(s, 409, "角色填反", b)
    must(err_code(b) == "kind_mismatch", "类型不符拒绝", b)
    s, b = call("POST", "/devices/loans",
                {"op_id": "loan-no-visitor", "receiver_sn": "RX-C", "controller_sn": "CTL-C"})
    must_status(s, 400, "缺访客", b)
    must(err_code(b) == "bad_visitor", "访客必填", b)

    # 换件校验: 异类换件整笔拒绝, L1 不变
    s, b = call("POST", "/devices/loans/LOAN-0001/replace",
                {"op_id": "rep-kind-bad", "old_serial_no": "CTL-A", "new_serial_no": "RX-B"})
    must_status(s, 409, "异类换件", b)
    must(err_code(b) == "kind_mismatch", "换件必须同类", b)
    s, b = call("GET", "/devices/loans/LOAN-0001")
    must(s == 200 and sorted(x["serial_no"] for x in b["loan"]["current_serials"])
         == ["CTL-A", "RX-A"] and len(b["loan"]["replacement_history"]) == 0,
         "失败换件后 L1 原样", b)
    # 新件不在柜也拒绝
    s, b = call("POST", "/devices/loans/LOAN-0001/replace",
                {"op_id": "rep-new-out", "old_serial_no": "CTL-A", "new_serial_no": "CTL-B"})
    must_status(s, 409, "新件在借", b)
    must(err_code(b) == "replace_blocked"
         and b["error"]["details"]["blocked"][0]["reason"] == "new_not_in_cabinet",
         "新件须在柜", b)
    s, b = call("GET", "/devices/items/CTL-B")
    must(b["item"]["status"] == "loaned" and b["item"]["loan_no"] == "LOAN-0002",
         "CTL-B 仍挂 L2", b)
    print("✔ 开单与换件前置校验通过")

    # ------------------------------------------------------------ 3. 分次归还
    show("3. 凭借单分次归还: 先还一件, 同笔无效清单整笔不生效, 再还一件结清")
    s, r = call("POST", "/devices/loans/LOAN-0002/returns",
                {"op_id": "ret-2a", "serial_numbers": ["RX-B"], "operator": "柜台-小周"})
    must_status(s, 200, "L2 先还 RX-B", r)
    must(r["settled"] is False and r["remaining_outstanding"] == 1
         and r["returned_serials"] == ["RX-B"], "部分归还后仍欠 1 件", r)
    s, b = call("GET", "/devices/items/RX-B")
    must(b["item"]["status"] == "cabinet" and b["item"]["lendable"] is True,
         "RX-B 回柜且可借(此时无故障)", b)
    s, b = call("GET", "/devices/items/CTL-B")
    must(b["item"]["status"] == "loaned" and b["item"]["loan_no"] == "LOAN-0002",
         "CTL-B 仍挂 L2", b)

    s, b = call("POST", "/devices/loans/LOAN-0002/returns",
                {"op_id": "ret-2-bad", "serial_numbers": ["CTL-B", "RX-B"]})
    must_status(s, 409, "含已还 SN 的归还", b)
    must(err_code(b) == "serial_not_on_loan"
         and "RX-B" in b["error"]["details"]["not_attached"], "整笔不生效并指明不在单上", b)
    s, b = call("GET", "/devices/loans/LOAN-0002")
    must([x["serial_no"] for x in b["loan"]["current_serials"]] == ["CTL-B"],
         "失败归还未动 CTL-B(同笔原子)", b)

    s, r = call("POST", "/devices/loans/LOAN-0002/returns",
                {"op_id": "ret-2b", "serial_numbers": ["CTL-B"]})
    must_status(s, 200, "L2 还 CTL-B 结清", r)
    must(r["settled"] is True and r["remaining_outstanding"] == 0, "L2 结清", r)
    s, b = call("POST", "/devices/loans/LOAN-0002/returns",
                {"op_id": "ret-2-again", "serial_no": "CTL-B"})
    must_status(s, 409, "已结清单再还", b)
    must(err_code(b) == "loan_settled", "借单已结清", b)
    print("✔ 分次归还/原子性/结清通过(归还不产生合装)")

    # ------------------------------------------------------------ 4. 换件与合装链
    show("4. 换件同笔验收旧件+交出同类新件, 换完一对并生成新合装")
    s, r = call("POST", "/devices/loans/LOAN-0001/replace", {
        "op_id": "rep-1", "old_serial_no": "CTL-A", "new_serial_no": "CTL-C",
        "note": "控制器按键失灵, 换同型号", "operator": "柜台-小周"})
    must_status(s, 201, "L1 换控制器", r)
    must(r["assembly_no"] == "ASM-0003", "换件生成 ASM-0003", r)
    must(r["assembly"]["pair"] == ["RX-A", "CTL-C"], "新组合=保留 RX-A + 新 CTL-C", r["assembly"])
    must(r["replacement"]["old_serial_no"] == "CTL-A"
         and r["replacement"]["new_serial_no"] == "CTL-C"
         and r["replacement"]["retained_serial_no"] == "RX-A", "换件台账三编号", r["replacement"])
    s, b = call("GET", "/devices/items/CTL-A")
    must(b["item"]["status"] == "cabinet" and b["item"]["loan_no"] is None,
         "旧 CTL-A 验收回柜", b)
    s, b = call("GET", "/devices/loans/LOAN-0001")
    must(len(b["loan"]["replacement_history"]) == 1
         and [a["assembly_no"] for a in b["loan"]["assemblies"]] == ["ASM-0001", "ASM-0003"],
         "L1 历次换件与合装留痕", b["loan"])

    s, l3 = call("POST", "/devices/loans", {
        "op_id": "loan-3", "visitor_name": "丙访客", "visitor_contact": "13800000003",
        "receiver_sn": "RX-B", "controller_sn": "CTL-B"})
    must_status(s, 201, "L3 重新借出原一对(新合装)", l3)
    must(l3["assembly_no"] == "ASM-0004", "同物理对再次借出也有新合装号", l3)

    s, r = call("POST", "/devices/loans/LOAN-0003/replace",
                {"op_id": "rep-3", "old_serial_no": "RX-B", "new_serial_no": "RX-C"})
    must_status(s, 201, "L3 换接收器", r)
    must(r["assembly_no"] == "ASM-0005" and r["assembly"]["pair"] == ["RX-C", "CTL-B"],
         "ASM-0005 = 新 RX-C + 保留 CTL-B", r)

    s, l4 = call("POST", "/devices/loans", {
        "op_id": "loan-4", "visitor_name": "丁团队", "visitor_contact": "13800000004",
        "receiver_sn": "RX-D", "controller_sn": "CTL-D"})
    must_status(s, 201, "L4 干净一对", l4)
    must(l4["assembly_no"] == "ASM-0006", "ASM-0006", l4)

    s, l5 = call("POST", "/devices/loans", {
        "op_id": "loan-5", "visitor_name": "戊先生", "visitor_contact": "13800000005",
        "receiver_sn": "RX-E", "controller_sn": "CTL-E"})
    must_status(s, 201, "L5", l5)
    must(l5["assembly_no"] == "ASM-0007", "ASM-0007", l5)

    s, r = call("POST", "/devices/loans/LOAN-0005/replace",
                {"op_id": "rep-5", "old_serial_no": "CTL-E", "new_serial_no": "CTL-A"})
    must_status(s, 201, "L5 用回柜的 CTL-A 换入", r)
    must(r["assembly_no"] == "ASM-0008" and r["assembly"]["pair"] == ["RX-E", "CTL-A"],
         "ASM-0008 = RX-E + CTL-A(历史锚点件再次合装)", r)

    s, r = call("POST", "/devices/loans/LOAN-0005/returns",
                {"op_id": "ret-5", "serial_numbers": ["RX-E", "CTL-A"]})
    must_status(s, 200, "L5 整对归还", r)
    must(r["settled"] is True, "L5 整对归还结清", r)

    # 故障尚未登记, 先对在柜 CTL-A 做一次预防性复位(它在历史顺序里位于 ASM-0008 之后)
    s, r = call("POST", "/devices/items/CTL-A/reset",
                {"op_id": "rst-0", "note": "交接班预防性复位", "technician": "技术员-赵"})
    must_status(s, 201, "复位 CTL-A", r)
    must(r["reset"]["reset_no"] == "RST-0001" and r["cleared_faults"] == []
         and r["item"]["lendable"] is True, "无故障时复位也登记且件可借", r)

    s, b = call("GET", "/devices/assemblies")
    nos = [a["assembly_no"] for a in b["assemblies"]]
    must(nos == [f"ASM-{i:04d}" for i in range(1, 9)], f"8 个合装按序编号, 实际 {nos}", b)
    seqs = [a["seq"] for a in b["assemblies"]]
    must(seqs == sorted(seqs) and len(set(seqs)) == 8, "合装 seq 即成功登记先后且严格有序", b)
    print("✔ 换件/合装编号/复位时序铺垫完成(8 个合装)")

    # ------------------------------------------------------------ 5. 登记故障并追查
    show("5. 技术员以最早问题合装 ASM-0001 登记故障 FLT-0001(晚登记, 按历史顺序重放)")
    s, f1 = call("POST", "/devices/faults", {
        "op_id": "flt-1", "anchor_assembly_id": "ASM-0001",
        "technician": "技术员-王", "note": "追查最早错误导览配置来源"})
    must_status(s, 201, "登记 F1", f1)
    must(f1["fault_no"] == "FLT-0001", "故障编号", f1)
    fa = f1["fault"]
    aff_nos = [a["assembly_no"] for a in fa["affected_assemblies"]]
    must(aff_nos == ["ASM-0001", "ASM-0003", "ASM-0008"],
         f"F1 受影响合装应为 1/3/8, 实际 {aff_nos}", fa)
    cur = sorted(x["serial_no"] for x in fa["current_affected_serials"])
    must(cur == ["CTL-C", "RX-A", "RX-E"],
         f"F1 当前仍受影响 SN 应为 CTL-C/RX-A/RX-E(CTL-A 已被历史复位清除), 实际 {cur}", fa)
    loan_nos = [l["loan_no"] for l in fa["affected_loans"]]
    must(loan_nos == ["LOAN-0001", "LOAN-0005"],
         f"受影响借单含已结清的 L5, 实际 {loan_nos}", fa)
    contacts = {(c["loan_no"], c["visitor_name"], c["visitor_contact"], c["loan_status"])
                for c in fa["contact_visitors"]}
    must(("LOAN-0001", "甲同学", "13800000001", "active") in contacts
         and ("LOAN-0005", "戊先生", "13800000005", "settled") in contacts,
         "需要联系的访客(含已归还借单)都列出", contacts)
    trig = {p["assembly_no"]: p["trigger_serials"] for p in fa["propagation_path"]}
    must(trig["ASM-0003"] == ["RX-A"] and trig["ASM-0008"] == ["CTL-A"],
         "传播触发件与重放顺序正确", trig)
    # 当前受影响 SN 的保管状态
    custody = {x["serial_no"]: (x["status"], x["loan_no"]) for x in fa["current_affected_serials"]}
    must(custody["RX-A"] == ("loaned", "LOAN-0001")
         and custody["CTL-C"] == ("loaned", "LOAN-0001")
         and custody["RX-E"] == ("cabinet", None),
         "受影响 SN 显示保管状态(在借/在柜)", custody)
    s, b = call("GET", "/devices/faults")
    must_status(s, 200, "故障列表", b)
    must(b["count"] == 1, "此刻只有 F1 一宗故障", b)
    print("✔ 故障追查: 受影响合装/借单/访客/当前 SN 与保管状态全部正确")

    # ------------------------------------------------------------ 6. 拦截发放
    show("6. 识别故障后立即拦截受影响件发放; 失败换件整笔不生效")
    s, b = call("POST", "/devices/loans", {
        "op_id": "loan-block-aff", "visitor_name": "想借 RX-E 的访客",
        "receiver_sn": "RX-E", "controller_sn": "CTL-E"})
    must_status(s, 409, "受影响 RX-E 发放被拦", b)
    must(err_code(b) == "pair_not_issuable"
         and any(x["serial_no"] == "RX-E" and x["reason"] == "fault_affected"
                 for x in b["error"]["details"]["blocked"]), "拦截原因 fault_affected", b)
    s, b = call("GET", "/devices/items?affected=true")
    must_status(s, 200, "受影响件过滤", b)
    must({i["serial_no"] for i in b["items"]} == {"RX-A", "CTL-C", "RX-E"},
         "当前受影响三件", b)

    s, b = call("POST", "/devices/loans/LOAN-0001/replace",
                {"op_id": "rep-block", "old_serial_no": "CTL-C", "new_serial_no": "CTL-E"})
    must_status(s, 409, "保留旧件 RX-A 受影响 -> 换件被拦", b)
    must(err_code(b) == "replace_blocked"
         and any(x["serial_no"] == "RX-A" and x["reason"] == "retained_fault_affected"
                 for x in b["error"]["details"]["blocked"]),
         "换件保留的旧件也必须未受影响", b)
    s, b = call("GET", "/devices/loans/LOAN-0001")
    must(sorted(x["serial_no"] for x in b["loan"]["current_serials"]) == ["CTL-C", "RX-A"]
         and len(b["loan"]["replacement_history"]) == 1,
         "被拦换件整笔不生效(L1 仍是 RX-A+CTL-C, 无新换件记录)", b)
    s, b = call("GET", "/devices/assemblies")
    must(b["count"] == 8, "被拦换件未生成合装", b)
    print("✔ 发放拦截与失败原子性通过; 受影响件归还通道仍开着(下节验证)")

    # ------------------------------------------------------------ 7. 关馆
    show("7. 关馆后停止开单/换件(423), 仍可归还与处理故障")
    s, d0 = call("GET", "/devices/desk")
    must_status(s, 200, "馆态查询", d0)
    must(d0["open"] is True, "初始开馆态", d0)
    s, c = call("POST", "/museum/close", {"op_id": "close-museum", "by": "馆务值班"})
    must_status(s, 200, "关馆", c)
    must(c["open"] is False, "馆态关闭", c)
    s, d1 = call("GET", "/devices/desk")
    must(d1["open"] is False and d1["closed"] is True, "/devices/desk 同步关馆态", d1)

    s, b = call("POST", "/devices/loans", {
        "op_id": "loan-closed", "visitor_name": "关馆后来人",
        "receiver_sn": "RX-B", "controller_sn": "CTL-A"})
    must_status(s, 423, "关馆后开单拒绝", b)
    must(err_code(b) == "museum_closed", "423 museum_closed", b)
    s, b = call("POST", "/devices/loans/LOAN-0001/replace",
                {"op_id": "rep-closed", "old_serial_no": "CTL-C", "new_serial_no": "CTL-E"})
    must_status(s, 423, "关馆后换件拒绝", b)
    must(err_code(b) == "museum_closed", "换件同样 423", b)

    # 受影响件照常归还
    s, r = call("POST", "/devices/loans/LOAN-0001/returns",
                {"op_id": "ret-1", "serial_numbers": ["RX-A", "CTL-C"]})
    must_status(s, 200, "关馆后归还 L1(含受影响件)", r)
    must(r["settled"] is True, "L1 结清", r)
    s, b = call("GET", "/devices/items/CTL-C")
    must(b["item"]["status"] == "cabinet" and b["item"]["affected"] is True
         and b["item"]["lendable"] is False, "归还不清故障: CTL-C 在柜但仍受影响不可借", b)

    # 关馆后仍可登记第二宗故障(晚登记, 锚定 ASM-0003)
    s, f2 = call("POST", "/devices/faults", {
        "op_id": "flt-2", "anchor_assembly_id": "ASM-0003", "technician": "技术员-王"})
    must_status(s, 201, "关馆后登记 F2", f2)
    must(f2["fault_no"] == "FLT-0002", "F2 编号", f2)
    must([a["assembly_no"] for a in f2["fault"]["affected_assemblies"]] == ["ASM-0003"],
         "F2 以 ASM-0003 为起点只追其后(此处无后续传播)", f2["fault"])
    must(sorted(x["serial_no"] for x in f2["fault"]["current_affected_serials"])
         == ["CTL-C", "RX-A"], "F2 当前受影响 RX-A/CTL-C", f2["fault"])

    # 复位只能对实际在柜单件: CTL-B 仍挂 L3 -> 拒绝
    s, b = call("POST", "/devices/items/CTL-B/reset", {"op_id": "rst-bad-loaned"})
    must_status(s, 409, "对在借件复位", b)
    must(err_code(b) == "reset_requires_cabinet", "复位须实际在柜", b)

    # 复位 RX-E(仅受 F1 影响)
    s, r = call("POST", "/devices/items/RX-E/reset",
                {"op_id": "rst-1", "technician": "技术员-王", "note": "重刷导览配置"})
    must_status(s, 201, "复位 RX-E", r)
    must(r["cleared_faults"] == ["FLT-0001"] and r["affected_faults_after"] == [],
         "RX-E 仅解除 F1", r)
    s, b = call("GET", "/devices/items/RX-E")
    must(b["item"]["lendable"] is True and b["item"]["affected_faults"] == [],
         "RX-E 复位后可借", b)

    # 复位 RX-A(同时受 F1+F2) -> 一次物理复位对两宗故障都生效
    s, r = call("POST", "/devices/items/RX-A/reset", {"op_id": "rst-2"})
    must_status(s, 201, "复位 RX-A(多故障)", r)
    must(set(r["cleared_faults"]) == {"FLT-0001", "FLT-0002"},
         "RX-A 同时解除两宗故障截至复位的影响", r)
    print("✔ 关馆闸门/归还通道/故障与复位办理全部符合规则")

    # ------------------------------------------------------------ 8. 重开馆与新合装
    show("8. 重开馆: 已复位件重新配成的新合装不被旧故障追及")
    s, o = call("POST", "/devices/open", {"op_id": "open-desk", "by": "馆务值班"})
    must_status(s, 200, "重新开馆", o)
    must(o["open"] is True, "馆态恢复开放", o)
    s, l6 = call("POST", "/devices/loans", {
        "op_id": "loan-6", "visitor_name": "己访客", "visitor_contact": "13800000006",
        "receiver_sn": "RX-A", "controller_sn": "CTL-A"})
    must_status(s, 201, "复位后的 RX-A+CTL-A 重新借出", l6)
    must(l6["assembly_no"] == "ASM-0009", "新合装 ASM-0009", l6)
    must(l6["assembly"]["affected_by_faults"] == [], "新合装形成时两件均无当前故障", l6["assembly"])

    s, b = call("GET", "/devices/faults/FLT-0001")
    must([a["assembly_no"] for a in b["fault"]["affected_assemblies"]]
         == ["ASM-0001", "ASM-0003", "ASM-0008"], "复位与新合装不抹去/追加历史受影响合装", b)
    must([x["serial_no"] for x in b["fault"]["current_affected_serials"]] == ["CTL-C"],
         "F1 当前只剩未复位的 CTL-C", b["fault"])
    s, b = call("GET", "/devices/faults/FLT-0002")
    must([x["serial_no"] for x in b["fault"]["current_affected_serials"]] == ["CTL-C"],
         "F2 当前也只剩 CTL-C", b["fault"])
    s, b = call("GET", "/devices/items/CTL-C")
    must(b["item"]["affected_faults"] == ["FLT-0001", "FLT-0002"]
         and b["item"]["lendable"] is False, "CTL-C 同时受两宗故障且不可借", b["item"])
    print("✔ 复位边界与多故障独立追查通过")

    # ------------------------------------------------------------ 9. 办理号幂等
    show("9. 办理号幂等: 同号同内容取原结果, 同号改内容冲突, 台账可查")
    s, replay = call("POST", "/devices/loans", {
        "op_id": "loan-6", "visitor_name": "己访客", "visitor_contact": "13800000006",
        "receiver_sn": "RX-A", "controller_sn": "CTL-A"})
    must_status(s, 201, "同号同内容重送", replay)
    must(replay.get("idempotent") is True and replay["loan_no"] == "LOAN-0006"
         and replay["assembly_no"] == "ASM-0009", "取回原借单/合装, 未重复开单", replay)

    s, conflict = call("POST", "/devices/loans", {
        "op_id": "loan-6", "visitor_name": "被改过的访客", "visitor_contact": "13800000006",
        "receiver_sn": "RX-A", "controller_sn": "CTL-A"})
    must_status(s, 409, "同号改内容", conflict)
    must(err_code(conflict) == "op_id_conflict", "op_id_conflict", conflict)

    # 重送更早的分次归还: 取回的是当时冻结的原结果(仍欠 1 件), 而不是当前状态
    # (请求体与首次完全一致, 包括 operator; 少字段即算"改内容"会 409)
    s, replay_ret = call("POST", "/devices/loans/LOAN-0002/returns",
                          {"op_id": "ret-2a", "serial_numbers": ["RX-B"],
                           "operator": "柜台-小周"})
    must_status(s, 200, "重送 ret-2a", replay_ret)
    must(replay_ret.get("idempotent") is True
         and replay_ret["loan"]["loan_no"] == "LOAN-0002"
         and replay_ret["remaining_outstanding"] == 1
         and replay_ret["settled"] is False, "原办理结果(当时部分归还)原样返回", replay_ret)

    s, rec = call("GET", "/devices/ops/loan-6")
    must_status(s, 200, "办理号台账查询", rec)
    must(rec["response"]["assembly_no"] == "ASM-0009", "台账保存原响应(ASM-0009)", rec)
    s, b = call("POST", "/devices/items", {"serial_no": "RX-H", "kind": "receiver"},
                 headers={"X-Op-Id": "hdr-reg-1"})
    must_status(s, 201, "请求头携带办理号", b)
    s, rec = call("GET", "/devices/ops/hdr-reg-1")
    must_status(s, 200, "头办理号台账查询", rec)
    must(rec["response"]["item"]["serial_no"] == "RX-H",
         "请求头办理号同样入台账", rec)
    s, b = call("GET", "/devices/ops/no-such-op")
    must_status(s, 404, "未知办理号", b)
    must(err_code(b) == "op_record_not_found", "未知办理号报 op_record_not_found", b)
    print("✔ 幂等/冲突/台账/请求头办理号通过")

    # ------------------------------------------------------------ 10. 柜台与技术员查询视图
    show("10. 柜台可借清单 / 借单详情 / 按故障查合装与借单")
    s, b = call("GET", "/devices/items?lendable=true")
    must_status(s, 200, "可借清单", b)
    must({i["serial_no"] for i in b["items"]} == {"RX-B", "RX-E", "CTL-E", "RX-H"},
         f"当前在柜且未受影响: RX-B/RX-E/CTL-E/RX-H, 实际 {[i['serial_no'] for i in b['items']]}", b)
    s, b = call("GET", "/devices/loans?status=active")
    must_status(s, 200, "未结清单", b)
    must({l["loan_no"] for l in b["loans"]} == {"LOAN-0003", "LOAN-0004", "LOAN-0006"},
         "当前未结清借单 L3/L4/L6", b)
    s, b = call("GET", "/devices/loans/LOAN-0001")
    ld = b["loan"]
    must(ld["visitor"]["name"] == "甲同学" and ld["visitor"]["contact"] == "13800000001",
         "借单访客与联系方式", ld)
    must([(r["old_serial_no"], r["new_serial_no"], r["assembly_no"])
          for r in ld["replacement_history"]] == [("CTL-A", "CTL-C", "ASM-0003")],
         "历次实际换件", ld["replacement_history"])
    must({r["sn"] for r in ld["return_history"]} == {"RX-A", "CTL-C"}
         and ld["current_serials"] == [] and ld["status"] == "settled",
         "仍应归还序列号为空 + 归还流水", ld)
    s, b = call("GET", "/devices/assemblies?fault=FLT-0001")
    must([a["assembly_no"] for a in b["assemblies"]] == ["ASM-0001", "ASM-0003", "ASM-0008"],
         "按故障反查受影响合装", b)
    s, b = call("GET", "/events?since=0")
    etypes = {e["type"] for e in b["events"]}
    must({"device_item_registered", "device_loan_opened", "device_returned",
          "device_replaced", "device_fault_registered", "device_reset_registered",
          "museum_closed", "museum_opened"} <= etypes,
         "全局事件日志含全部设备域笔次(关馆/开馆复用 /museum 馆态事件)", sorted(etypes))
    print("✔ 柜台/技术员查询视图与事件日志通过")

    # ------------------------------------------------------------ 11. 并发
    show("11. 并发办理等价于某个完整逐笔顺序")
    for sn, kind in [("RX-F", "receiver"), ("CTL-F", "controller"),
                     ("RX-G", "receiver"), ("CTL-G", "controller")]:
        s, b = call("POST", "/devices/items", {"op_id": f"reg-{sn}", "serial_no": sn, "kind": kind})
        must_status(s, 201, f"并发铺垫登记 {sn}", b)

    race = []

    def race_issue(i):
        race.append(call("POST", "/devices/loans", {
            "op_id": f"race-{i}", "visitor_name": "竞态访客",
            "receiver_sn": "RX-F", "controller_sn": "CTL-F"}))

    threads = [threading.Thread(target=race_issue, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    codes = Counter(s for s, _ in race)
    must(codes == Counter({201: 1, 409: 5}), f"不同办理号抢同一对: 1 成 5 拒, 实际 {dict(codes)}", race)
    must(all(err_code(b) == "pair_not_issuable" for s, b in race if s == 409),
         "负者均因配件已挂单被拒(完整串行顺序)", race)
    s, b = call("GET", "/devices/loans?sn=RX-F")
    must(len(b["loans"]) == 1 and b["loans"][0]["status"] == "active"
         and set(b["loans"][0]["current_serials"]) == {"RX-F", "CTL-F"},
         "同一对只可能挂在一张借单上", b)

    same = []

    def same_op_issue():
        same.append(call("POST", "/devices/loans", {
            "op_id": "same-op-conc", "visitor_name": "同号并发访客",
            "receiver_sn": "RX-G", "controller_sn": "CTL-G"}))

    threads = [threading.Thread(target=same_op_issue) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    must(all(s == 201 for s, _ in same), f"同号并发全部返回原结果状态 201, 实际 {[s for s,_ in same]}", same)
    same_nos = {b["loan_no"] for _, b in same}
    same_asms = {b["assembly_no"] for _, b in same}
    must(len(same_nos) == 1 and len(same_asms) == 1,
         f"同号并发取回同一借单/合装: {same_nos}/{same_asms}", same)
    s, b = call("GET", "/devices/loans?sn=RX-G")
    must(len(b["loans"]) == 1, "同号并发只开了一张借单", b)
    s, rec = call("GET", "/devices/ops/same-op-conc")
    must_status(s, 200, "并发办理号台账查询", rec)
    must(rec["response"]["loan_no"] == next(iter(same_nos)),
         "并发办理号台账唯一", rec)
    print("✔ 并发串行化与同号幂等通过")

    # ------------------------------------------------------------ 12. 重启续办
    show("12. 重启同一 --db: 查账/追查/幂等结果延续, 并可继续办理")
    faults_before = call("GET", "/devices/faults")[1]
    f1_before = call("GET", "/devices/faults/FLT-0001")[1]["fault"]
    items_before = call("GET", "/devices/items")[1]["count"]
    loans_before = call("GET", "/devices/loans")[1]["count"]
    op_loan6_before = call("GET", "/devices/ops/loan-6")[1]["response"]
    stop_server()
    start_server()
    must_status(call("GET", "/health")[0], 200, "重启后健康", None)

    faults_after = call("GET", "/devices/faults")[1]
    must(faults_after["count"] == faults_before["count"] == 2, "故障台账延续", faults_after)
    f1_after = call("GET", "/devices/faults/FLT-0001")[1]["fault"]
    must([a["assembly_no"] for a in f1_after["affected_assemblies"]]
         == [a["assembly_no"] for a in f1_before["affected_assemblies"]]
         and f1_after["current_affected_serials"] == f1_before["current_affected_serials"],
         "重启后 F1 追查结果一致", f1_after)
    must(call("GET", "/devices/items")[1]["count"] == items_before == 15, "配件台账延续", None)
    must(call("GET", "/devices/loans")[1]["count"] == loans_before == 8, "借单台账延续", None)

    s, rb = call("POST", "/devices/loans", {
        "op_id": "loan-1", "visitor_name": "甲同学", "visitor_contact": "13800000001",
        "receiver_sn": "RX-A", "controller_sn": "CTL-A", "operator": "柜台-小周"})
    must_status(s, 201, "重启后重送 loan-1", rb)
    must(rb.get("idempotent") is True and rb["loan_no"] == "LOAN-0001"
         and rb["assembly_no"] == "ASM-0001",
         "重启后同号重送仍取原借单/合装", rb)
    s, rf = call("POST", "/devices/faults", {
        "op_id": "flt-1", "anchor_assembly_id": "ASM-0001", "technician": "技术员-王",
        "note": "追查最早错误导览配置来源"})
    must_status(s, 201, "重启后重送 flt-1", rf)
    must(rf.get("idempotent") is True and rf["fault_no"] == "FLT-0001",
         "重启后故障办理号返回原故障", rf)
    must(call("GET", "/devices/faults")[1]["count"] == 2, "重送未产生第二宗故障", None)
    s, rec = call("GET", "/devices/ops/same-op-conc")
    must_status(s, 200, "重启后并发台账查询", rec)
    must(rec["response"]["loan_no"] == "LOAN-0008",
         "并发办理台账重启后可查", rec)

    # 重启后继续: 复位最后一个仍受影响的 CTL-C, 再与干净的 RX-B 开新单
    s, rr = call("POST", "/devices/items/CTL-C/reset",
                 {"op_id": "rst-3", "technician": "技术员-王", "note": "重启后续做复位"})
    must_status(s, 201, "重启后复位 CTL-C", rr)
    must(set(rr["cleared_faults"]) == {"FLT-0001", "FLT-0002"}
         and rr["item"]["lendable"] is True, "CTL-C 两宗故障影响均解除", rr)
    s, nl = call("POST", "/devices/loans", {
        "op_id": "loan-continue", "visitor_name": "庚访客", "visitor_contact": "13800000007",
        "receiver_sn": "RX-B", "controller_sn": "CTL-C"})
    must_status(s, 201, "重启后续办开单", nl)
    must(nl["loan_no"] == "LOAN-0009" and nl["assembly_no"] == "ASM-0012"
         and nl["assembly"]["pair"] == ["RX-B", "CTL-C"],
         f"续办借单/合装编号接续(LOAN-0009/ASM-0012), 实际 {nl['loan_no']}/{nl['assembly_no']}", nl)
    s, b = call("GET", "/devices/faults/FLT-0001")
    must([a["assembly_no"] for a in b["fault"]["affected_assemblies"]]
         == ["ASM-0001", "ASM-0003", "ASM-0008"],
         "复位在新合装之前 -> ASM-0012 不被追及, 历史受影响合装不变", b)
    s, b = call("GET", "/devices/loans/LOAN-0009")
    must({x["serial_no"] for x in b["loan"]["current_serials"]} == {"RX-B", "CTL-C"}
         and b["loan"]["status"] == "active", "续办借单挂对", b)

    # ------------------------------------------------------------ 13. 入口别名
    show("13. 同一套馆态的多个 HTTP 入口别名都可用")
    s, c2 = call("POST", "/devices/close", {"op_id": "close-device-alias", "reason": "示例收尾关馆"})
    must_status(s, 200, "/devices/close", c2)
    must(c2["open"] is False, "设备域关馆入口生效", c2)
    s, b = call("GET", "/desk")
    must_status(s, 200, "顶层 /desk 别名", b)
    must(b["closed"] is True, "/desk 同步关馆态", b)
    s, o2 = call("POST", "/museum/open", {"op_id": "open-museum-alias"})
    must_status(s, 200, "/museum/open 恢复", o2)
    must(o2["open"] is True, "馆态恢复开馆", o2)
    s, b = call("GET", "/guide-devices/assemblies/ASM-0012")
    must_status(s, 200, "/guide-devices 前缀合装直查", b)
    must(b["assembly"]["assembly_no"] == "ASM-0012", "ASM-0012 可经别名前缀查到", b)
    # 顶层资源别名 /faults 与 /loans 同样路由到设备域
    s, b = call("GET", "/faults/FLT-0002")
    must_status(s, 200, "顶层 /faults 别名", b)
    must(b["fault"]["fault_no"] == "FLT-0002", "顶层故障直查", b)

    print("\n✔ 无障碍导览设备借还与故障追查全部场景检查通过")


def main():
    global BASE, DB_PATH, PORT
    PORT = free_port()
    BASE = f"http://127.0.0.1:{PORT}"
    keep = "--keep" in sys.argv
    tmp = tempfile.mkdtemp(prefix="docent_devices_")
    DB_PATH = os.path.join(tmp, "devices.db")
    start_server()
    try:
        run()
        if keep:
            print(f"\n临时数据库保留在: {DB_PATH}")
    finally:
        stop_server()


if __name__ == "__main__":
    main()
