#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
团体预约端到端可运行示例(仅标准库 + 现有 server.py)。

覆盖需求:
  * 一次提交按时间排列的多站行程; 每站 = 现有目录中同一展区、同一时段的一组动作 + 候选人名单
  * HH:MM-HH:MM 左闭右开分钟区间重叠; 同团各站不重叠; 同志愿者/同展区不接两站
  * 未办站由一位候选人凭一份当前完整覆盖授权安排, 预计占用 root 一次额度, 同根合用剩余次数
  * 整条剩余行程能安排才确认; 排不开保留原预约号标为待安排, 后面的预约仍可接纳
  * 凭预约号查行程 / 下一站 / 已办回执; 馆务 GET /schedule 一份当前排班
  * 只有已确认预约的下一站可到站确认; 指定候选人 + 当前完整覆盖授权; 全局兑现闸门
  * 已办站原人员/授权重试返回原回执且不再扣次(收权/取消/关馆后亦然)
  * 原有 POST /actions 临时动作继续走原入口; 扣次会挤垮已确认预约则拒绝并回滚
  * 签出/转授/收回/轮换 + 取消触发按"操作前已确认优先、登记先后"的恢复排班, 允许重排
  * 并发到站确认的自洽结果; 关馆终止剩余行程, 历史与回执仍可查; 重启持久化见 README

用法:
    python3 demo_groups.py            # 自动拉起独立 server 实例跑完整场景
    python3 demo_groups.py --keep     # 跑完保留临时数据库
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

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = None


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


def station(name, items, candidates):
    return {"name": name, "items": items, "candidates": candidates}


def sched_entry(sched, bno):
    return next(x for x in sched["schedule"] if x["booking_no"] == bno)


def run():
    # ------------------------------------------------------------ 0. 目录
    show("0. 录入同一运营日的展区目录(含跨整点重叠时段与多个楼层展区)")
    catalog = [
        it("1F", "青铜厅", "讲解", "09:00-10:00"),    # C1
        it("1F", "青铜厅", "节目切换", "09:00-10:00"),  # C2
        it("1F", "青铜厅", "讲解", "10:00-11:00"),      # C3
        it("1F", "青铜厅", "节目切换", "10:00-11:00"),  # C4
        it("1F", "陶瓷厅", "讲解", "09:00-10:00"),      # C5
        it("2F", "书画厅", "讲解", "14:00-15:00"),      # C6
        it("2F", "书画厅", "临摹示范", "14:00-15:00"),  # C7
        it("1F", "青铜厅", "讲解", "09:30-10:30"),      # C8 与 09-10 / 10-11 都重叠
        it("1F", "青铜厅", "节目切换", "09:30-10:30"),  # C9
        it("1F", "陶瓷厅", "讲解", "11:00-12:00"),      # C10
        it("1F", "陶瓷厅", "问答互动", "11:00-12:00"),  # C11
        it("2F", "科技厅", "演示", "15:00-16:00"),      # C12
        it("3F", "自然厅", "讲解", "13:00-14:00"),      # C20 (避开已办的上午占用)
        it("3F", "自然厅", "标本演示", "13:00-14:00"),  # C21
        it("3F", "自然厅", "讲解", "16:00-17:00"),      # C22
        it("3F", "自然厅", "标本演示", "16:00-17:00"),  # C23
        it("4F", "天文厅", "讲解", "10:00-11:00"),      # C30
        it("4F", "天文厅", "星象演示", "10:00-11:00"),  # C31
        it("4F", "天文厅", "讲解", "11:00-12:00"),      # C32
        it("4F", "天文厅", "星象演示", "11:00-12:00"),  # C33
        it("5F", "科技馆", "讲解", "09:00-10:00"),      # C40
        it("6F", "陈列厅", "讲解", "17:00-18:00"),      # C50
        it("7F", "机器人厅", "讲解", "10:00-11:00"),    # C60 (轮换场景, 新志愿者)
    ]
    s, b = call("POST", "/catalog", {"items": catalog})
    must_status(s, 201, "录入目录", b)
    must(b["catalog_size"] == len(catalog), "目录条数", b)
    print(f"目录 {b['catalog_size']} 条")

    # ------------------------------------------------------------ 1. 基础授权
    show("1. 签出基础授权(不同 root 树, 次数各自共享)")
    s, b = call("POST", "/grants", {
        "grantor": "museum-wang", "grantee": "vol-lin", "delegable": True,
        "total_count": 4,
        "scope": [it("1F", "青铜厅", "讲解", "09:00-10:00"),
                  it("1F", "青铜厅", "节目切换", "09:00-10:00"),
                  it("1F", "青铜厅", "讲解", "10:00-11:00"),
                  it("1F", "青铜厅", "节目切换", "10:00-11:00")]})
    must_status(s, 201, "签出 GA(小林/青铜上午, 4 次, 可转授)", b)
    GA = b["grant_id"]
    s, b = call("POST", "/grants", {
        "grantor": "museum-li", "grantee": "vol-chen", "delegable": False,
        "total_count": 2,
        "scope": [it("1F", "陶瓷厅", "讲解", "09:00-10:00"),
                  it("2F", "书画厅", "讲解", "14:00-15:00"),
                  it("2F", "书画厅", "临摹示范", "14:00-15:00")]})
    must_status(s, 201, "签出 GB(小陈/陶瓷+书画, 2 次)", b)
    GB = b["grant_id"]
    s, b = call("POST", "/grants", {
        "grantor": "museum-zhao", "grantee": "vol-lin", "delegable": False,
        "total_count": 1,
        "scope": [it("1F", "青铜厅", "讲解", "10:00-11:00"),
                  it("1F", "青铜厅", "节目切换", "10:00-11:00")]})
    must_status(s, 201, "签出 GC(小林/青铜 10-11 备选独立 root, 1 次)", b)
    GC = b["grant_id"]
    print(f"GA=G{GA} GB=G{GB} GC=G{GC}")

    # ------------------------------------------------------------ 2. R1 正常团体
    show("2. 提交 R1: 校团委一团 3 站(青铜 09 动作组 / 青铜 10 动作组 / 书画 14 动作组)")
    r1_body = {"teacher": "王老师", "group_name": "校团委·高一(1)班", "stations": [
        station("青铜厅·开馆双动作",
                [it("1F", "青铜厅", "讲解", "09:00-10:00"),
                 it("1F", "青铜厅", "节目切换", "09:00-10:00")],
                ["vol-lin", "vol-chen"]),
        station("青铜厅·第二时段双动作",
                [it("1F", "青铜厅", "讲解", "10:00-11:00"),
                 it("1F", "青铜厅", "节目切换", "10:00-11:00")],
                ["vol-lin"]),
        station("书画厅·下午双动作",
                [it("2F", "书画厅", "讲解", "14:00-15:00"),
                 it("2F", "书画厅", "临摹示范", "14:00-15:00")],
                ["vol-chen"]),
    ]}
    s, b = call("POST", "/reservations", r1_body)
    must_status(s, 201, "提交 R1", b)
    must(b["scheduling_status"] == "confirmed", "R1 应整条可安排而确认", b)
    R1 = b["reservation"]["booking_no"]
    print(f"R1 预约号 {R1} 已确认: {b['message']}")
    pj({"booking_no": R1, "status": b["reservation"]["status"],
        "next_station": b["reservation"]["next_station"]["name"],
        "plan": [{"order": st["order"], "name": st["name"],
                  "plan": st["plan"]} for st in b["reservation"]["itinerary"]]})
    must([st["plan"]["grant_id"] for st in b["reservation"]["itinerary"]]
         == [GA, GA, GB], "R1 排班应为 S1->GA, S2->GA, S3->GB", b["reservation"])
    # 老师凭号查询
    s, d = call("GET", f"/reservations/{R1}")
    must_status(s, 200, "老师查 R1", d)
    must(d["next_station"]["order"] == 1 and len(d["itinerary"]) == 3, "行程与下一站", d)
    must(d["done_receipts"] == [], "尚无已办回执", d)

    step("非法提交被拒: 同团两站时段重叠(09:00-10:00 与 09:30-10:30)")
    bad_overlap = {"teacher": "测试老师", "stations": [
        station("A", [it("1F", "青铜厅", "讲解", "09:00-10:00")], ["vol-lin"]),
        station("B", [it("1F", "青铜厅", "讲解", "09:30-10:30")], ["vol-lin"])]}
    s, b = call("POST", "/reservations", bad_overlap)
    must_status(s, 400, "同团重叠应 400", b)
    must(b["error"]["code"] == "group_station_overlap", "错误码", b)
    print(f"被拒({b['error']['code']}): {b['error']['message']}")

    step("非法提交被拒: 一站内动作跨展区 / 不在目录")
    s, b = call("POST", "/reservations", {"teacher": "测试老师", "stations": [
        station("跨区", [it("1F", "青铜厅", "讲解", "09:00-10:00"),
                        it("2F", "书画厅", "讲解", "14:00-15:00")], ["vol-lin"])]})
    must_status(s, 400, "跨展区应 400", b)
    must(b["error"]["code"] == "station_mixed_zone", "错误码", b)
    s, b = call("POST", "/reservations", {"teacher": "测试老师", "stations": [
        station("目录外", [it("9F", "火星厅", "讲解", "09:00-10:00")], ["vol-lin"])]})
    must_status(s, 409, "目录外应 409", b)
    must(b["error"]["code"] == "not_in_catalog", "错误码", b)

    # ------------------------------------------------------------ 3. R2 待安排 / R3 仍接纳
    show("3. R2 与 R1 已占展区时段正面重叠 -> 保留原号待安排; R3 不冲突仍可确认")
    s, b = call("POST", "/grants", {
        "grantor": "museum-wang", "grantee": "vol-lin", "delegable": False,
        "total_count": 1,
        "scope": [it("1F", "青铜厅", "讲解", "09:30-10:30"),
                  it("1F", "青铜厅", "节目切换", "09:30-10:30")]})
    must_status(s, 201, "签出 GD(覆盖重叠时段)", b)
    GD = b["grant_id"]
    s, b = call("POST", "/reservations", {"teacher": "李老师", "group_name": "高二(2)班",
                                          "stations": [
        station("青铜·跨整点冲突站",
                [it("1F", "青铜厅", "讲解", "09:30-10:30"),
                 it("1F", "青铜厅", "节目切换", "09:30-10:30")],
                ["vol-lin"])]})
    must_status(s, 201, "R2 仍登记成功(不报错)", b)
    must(b["scheduling_status"] == "pending", "R2 应待安排", b)
    R2 = b["reservation"]["booking_no"]
    print(f"R2 {R2} 状态 pending(原号保留): {b['message']}")
    must(any(d["booking_no"] == R2 and d["decision"] == "pending"
             for d in b["reconcile"]["decisions"]), "reconcile 应记录 R2 pending", b["reconcile"])

    s, b = call("POST", "/grants", {
        "grantor": "museum-li", "grantee": "vol-chen", "delegable": False,
        "total_count": 1,
        "scope": [it("1F", "陶瓷厅", "讲解", "11:00-12:00"),
                  it("1F", "陶瓷厅", "问答互动", "11:00-12:00")]})
    must_status(s, 201, "签出 GE", b)
    GE = b["grant_id"]
    s, b = call("POST", "/reservations", {"teacher": "张老师", "group_name": "高二(3)班",
                                          "stations": [
        station("陶瓷厅·11 点双动作",
                [it("1F", "陶瓷厅", "讲解", "11:00-12:00"),
                 it("1F", "陶瓷厅", "问答互动", "11:00-12:00")],
                ["vol-chen"])]})
    must_status(s, 201, "提交 R3", b)
    must(b["scheduling_status"] == "confirmed", "R3 不应被前面待安排的 R2 挡住", b)
    R3 = b["reservation"]["booking_no"]
    print(f"R3 {R3} 已确认(后面的预约仍可接纳)")

    s, sch = call("GET", "/schedule")
    must_status(s, 200, "馆务排班", sch)
    must(sch["feasible"] is True, "排班必须可行", sch)
    must(sch["confirmed_reservation_count"] == 2, "当前已确认 R1+R3", sch)
    must(sch["pending_reservation_count"] == 1, "待安排 R2", sch)
    e1 = sched_entry(sch, R1)
    must([st["plan"]["grant_id"] for st in e1["stations"]] == [GA, GA, GB],
         "排班中 R1 三站人员/授权", e1)
    e3 = sched_entry(sch, R3)
    must(e3["stations"][0]["plan"]["volunteer"] == "vol-chen"
         and e3["stations"][0]["plan"]["grant_id"] == GE, "R3 排班 -> 小陈/GE", e3)
    print("馆务排班 /schedule 中已确认预约:")
    for e in sch["schedule"]:
        print(f"  {e['booking_no']} {e['teacher']}: " +
              "; ".join(f"{st['order']}.{st['zone']} {st['slot']} -> "
                        f"{st['plan']['volunteer']}/G{st['plan']['grant_id']}"
                        for st in e["stations"]))
    print(f"  待安排: {[p['booking_no'] for p in sch['pending']]}")

    # ------------------------------------------------------------ 4. R1 到站确认 + 幂等
    show("4. R1 第 1 站到站确认: 指定小林 + GA(完整覆盖动作组), 生成原动作回执并扣 1 次")
    s, b = call("POST", f"/reservations/{R1}/checkin",
                {"order": 1, "volunteer": "vol-lin", "grant_id": GA})
    must_status(s, 201, "R1-S1 确认", b)
    R1R1 = b["receipt_id"]
    must(b["receipt"]["grant_id"] == GA and len(b["receipt"]["items"]) == 2,
         "回执应冻结 GA 与两个动作", b["receipt"])
    must(b["receipt"]["pool_remaining_after"] == 3, "GA root 4 次扣 1 后剩 3", b["receipt"])
    print(f"回执 R{R1R1}: 来源 G{GA}, 树剩余 {b['receipt']['pool_remaining_after']}")
    s, gA = call("GET", f"/grants/{GA}")
    must(gA["spent_by_this_grant"] == 1 and gA["pool_remaining"] == 3, "GA 扣次归属", gA)
    s, d = call("GET", f"/reservations/{R1}")
    must(d["next_station"]["order"] == 2, "下一站变为第 2 站", d)
    must([r["id"] for r in d["done_receipts"]] == [R1R1], "老师可见已办回执", d)

    step("已办站以原人员/授权重试 -> 同一原回执, 不再扣次")
    s, b2 = call("POST", f"/reservations/{R1}/checkin",
                 {"order": 1, "volunteer": "vol-lin", "grant_id": GA})
    must_status(s, 200, "幂等重试 200", b2)
    must(b2.get("idempotent") is True and b2["receipt_id"] == R1R1, "返回原回执", b2)
    s, gA2 = call("GET", f"/grants/{GA}")
    must(gA2["spent_by_this_grant"] == 1, "重试不得再次扣次", gA2)
    print(f"幂等重试返回 R{R1R1}, GA 已花仍为 {gA2['spent_by_this_grant']}")

    step("用不同授权重试已办站 -> 409 并给出原办理信息")
    s, b = call("POST", f"/reservations/{R1}/checkin",
                {"order": 1, "volunteer": "vol-lin", "grant_id": GC})
    must_status(s, 409, "错配重试应 409", b)
    must(b["error"]["code"] == "station_already_done"
         and b["error"]["details"]["original"]["receipt_id"] == R1R1, "返回原回执线索", b)

    step("跳过下一站直接确认第 3 站 -> 409 not_next_station")
    s, b = call("POST", f"/reservations/{R1}/stations/3/checkin",
                {"volunteer": "vol-chen", "grant_id": GB})
    must_status(s, 409, "非下一站应拒", b)
    must(b["error"]["code"] == "not_next_station", "错误码", b)
    print(f"被拒({b['error']['code']}): {b['error']['message']}")

    # ------------------------------------------------------------ 5. 显式改选 GC
    show("5. R1 第 2 站: 不沿用排班建议, 显式指定独立 root 的 GC 完整覆盖并扣次")
    s, b = call("POST", f"/reservations/{R1}/checkin",
                {"order": 2, "volunteer": "vol-lin", "grant_id": GC})
    must_status(s, 201, "R1-S2 用 GC 确认", b)
    R1R2 = b["receipt_id"]
    must(b["receipt"]["grant_id"] == GC and b["receipt"]["root_id"] == GC,
         "回执来源应为 GC 独立树", b["receipt"])
    s, gC = call("GET", f"/grants/{GC}")
    must(gC["spent_by_this_grant"] == 1 and gC["pool_remaining"] == 0, "GC 1 次用尽", gC)
    s, gA3 = call("GET", f"/grants/{GA}")
    must(gA3["tree_spent"] == 1, "GA 树次数不被 S2 占用", gA3)
    print(f"回执 R{R1R2} 来自 G{GC}(独立 root, 已用尽); GA 树仍只花 1 次")
    s, b = call("POST", f"/reservations/{R1}/checkin",
                {"order": 2, "volunteer": "vol-lin", "grant_id": GC})
    must_status(s, 200, "S2 重试", b)
    must(b["receipt_id"] == R1R2 and b.get("idempotent"), "S2 原回执幂等", b)

    # ------------------------------------------------------------ 6. 临时动作闸门
    show("6. 原有 /actions 临时动作走原入口; 扣次会挤垮已确认 R4 -> 409 回滚")
    s, b = call("POST", "/grants", {
        "grantor": "museum-zhao", "grantee": "vol-han", "delegable": False,
        "total_count": 1, "scope": [it("2F", "科技厅", "演示", "15:00-16:00")]})
    must_status(s, 201, "签出 GF(韩/科技厅 1 次)", b)
    GF = b["grant_id"]
    s, b = call("POST", "/reservations", {"teacher": "监考老师", "group_name": "科技社",
                                          "stations": [station(
        "科技厅·演示站", [it("2F", "科技厅", "演示", "15:00-16:00")], ["vol-han"])]})
    must_status(s, 201, "提交 R4", b)
    must(b["scheduling_status"] == "confirmed", "R4 确认(GF 的 1 次预留给该站)", b)
    R4 = b["reservation"]["booking_no"]

    s, b = call("POST", "/actions", {"volunteer": "vol-han", "grant_id": GF,
                                     "items": [it("2F", "科技厅", "演示", "15:00-16:00")]})
    must_status(s, 409, "临时动作应被预约闸门拒绝", b)
    must(b["error"]["code"] == "action_breaks_reservations", "错误码", b)
    print(f"临时动作被拒({b['error']['code']}): {b['error']['message']}")
    s, gF = call("GET", f"/grants/{GF}")
    must(gF["spent_by_this_grant"] == 0, "拒绝必须回滚扣次", gF)
    s, b = call("GET", f"/receipts?grant_id={GF}")
    must(b["receipts"] == [], "不得产生回执", b)

    s, b = call("POST", f"/reservations/{R4}/checkin",
                {"order": 1, "volunteer": "vol-han", "grant_id": GF})
    must_status(s, 201, "R4 到站确认成功(预约优先兑现)", b)
    R4R1 = b["receipt_id"]
    s, gF2 = call("GET", f"/grants/{GF}")
    must(gF2["spent_by_this_grant"] == 1, "R4 确认后 GF 扣 1", gF2)
    s, d4 = call("GET", f"/reservations/{R4}")
    must(d4["status"] == "completed" and len(d4["done_receipts"]) == 1, "R4 完成", d4)
    print(f"R4 凭预约确认生成回执 R{R4R1}; 之后同内容临时动作将因次数用尽走 count_exhausted")

    # ------------------------------------------------------------ 7. 授权变化驱动重排
    show("7. 转授 -> 部分收回 -> 整体收回 -> 新签出: 按优先级与登记先后恢复排班")
    s, b = call("POST", "/grants", {
        "grantor": "museum-wang", "grantee": "vol-lin", "delegable": True,
        "total_count": 3,
        "scope": [it("3F", "自然厅", "讲解", "13:00-14:00"),
                  it("3F", "自然厅", "标本演示", "13:00-14:00"),
                  it("3F", "自然厅", "讲解", "16:00-17:00"),
                  it("3F", "自然厅", "标本演示", "16:00-17:00")]})
    must_status(s, 201, "签出 GH(自然厅, 3 次, 可转授)", b)
    GH = b["grant_id"]
    s, b = call("POST", "/grants", {
        "grantor": "museum-li", "grantee": "vol-chen", "delegable": False,
        "total_count": 1,
        "scope": [it("3F", "自然厅", "讲解", "13:00-14:00"),
                  it("3F", "自然厅", "标本演示", "13:00-14:00")]})
    must_status(s, 201, "签出 GI(小陈/自然 13 组备选, 1 次)", b)
    GI = b["grant_id"]

    s, b = call("POST", "/reservations", {"teacher": "周老师", "group_name": "自然观察团",
                                          "stations": [
        station("自然厅·13 动作组",
                [it("3F", "自然厅", "讲解", "13:00-14:00"),
                 it("3F", "自然厅", "标本演示", "13:00-14:00")],
                ["vol-lin", "vol-chen"]),
        station("自然厅·16 动作组",
                [it("3F", "自然厅", "讲解", "16:00-17:00"),
                 it("3F", "自然厅", "标本演示", "16:00-17:00")],
                ["vol-lin", "vol-han"])]})
    must_status(s, 201, "提交 R5(两站)", b)
    must(b["scheduling_status"] == "confirmed", "R5 初始应确认", b)
    R5 = b["reservation"]["booking_no"]
    plans0 = [(st["order"], st["plan"]["volunteer"], st["plan"]["grant_id"])
              for st in b["reservation"]["itinerary"]]
    print(f"R5 {R5} 初始排班: {plans0}")
    must(plans0 == [(1, "vol-lin", GH), (2, "vol-lin", GH)], "初始两站均排 GH", plans0)

    step("转授 GH 的 16 点组给小林→小韩的 GK: R5 第 2 站自动重排到 vol-han/GK")
    s, b = call("POST", f"/grants/{GH}/delegate", {
        "by": "vol-lin", "to": "vol-han", "delegable": False,
        "scope": [it("3F", "自然厅", "讲解", "16:00-17:00"),
                  it("3F", "自然厅", "标本演示", "16:00-17:00")]})
    must_status(s, 201, "GH -> GK 转授", b)
    GK = b["grant_id"]
    must(any(d["booking_no"] == R5 and d["decision"] == "confirmed"
             for d in b["schedule_replan"]["decisions"]), "转授后 R5 仍确认", b["schedule_replan"])
    s, d5 = call("GET", f"/reservations/{R5}")
    p2 = d5["itinerary"][1]["plan"]
    must(p2["volunteer"] == "vol-han" and p2["grant_id"] == GK,
         "第 2 站重排为小韩/GK(未办站人员授权可重排)", p2)
    must(d5["itinerary"][0]["plan"]["grant_id"] == GH, "第 1 站仍为小林/GH", d5["itinerary"][0])
    print(f"转授后 R5 第 2 站 -> {p2['volunteer']}/G{p2['grant_id']}")

    step("馆方从 GH 部分收回 13 点组: 第 1 站改由小陈/GI 完整覆盖")
    s, b = call("POST", f"/grants/{GH}/revoke", {"by": "museum-wang", "scope": [
        it("3F", "自然厅", "讲解", "13:00-14:00"),
        it("3F", "自然厅", "标本演示", "13:00-14:00")]})
    must_status(s, 200, "GH 部分收回", b)
    must(any(d["booking_no"] == R5 and d["decision"] == "confirmed"
             for d in b["schedule_replan"]["decisions"]), "收回后 R5 仍可整条安排", b["schedule_replan"])
    s, d5 = call("GET", f"/reservations/{R5}")
    p1 = d5["itinerary"][0]["plan"]
    must(p1["volunteer"] == "vol-chen" and p1["grant_id"] == GI,
         "第 1 站重排为小陈/GI", p1)
    must(d5["itinerary"][1]["plan"]["grant_id"] == GK, "第 2 站保持小韩/GK", d5["itinerary"][1])
    print(f"部分收回后 R5 第 1 站 -> {p1['volunteer']}/G{p1['grant_id']}")

    step("整体收回 GI(唯一覆盖第 1 站的来源) -> R5 排不进, 保留原号标待安排")
    s, b = call("POST", f"/grants/{GI}/revoke", {"by": "museum-li"})
    must_status(s, 200, "GI 整体收回", b)
    must(GI in b["revoked_grant_ids"], "GI 被收回", b)
    dec5 = next(d for d in b["schedule_replan"]["decisions"] if d["booking_no"] == R5)
    must(dec5["decision"] == "pending", "R5 应降为待安排", dec5)
    s, d5 = call("GET", f"/reservations/{R5}")
    must(d5["status"] == "pending", "R5 查询为 pending(原号不变)", d5)
    must(all(st["plan"] is None for st in d5["itinerary"]), "待安排站清空 tentative 排班", d5)
    print(f"R5 {R5} 转为待安排: {dec5.get('reason')}")

    step("馆方新签 GL 覆盖自然厅全部时段 -> 恢复排班自动把 R5 重新接纳为已确认")
    s, b = call("POST", "/grants", {
        "grantor": "museum-wang", "grantee": "vol-lin", "delegable": False,
        "total_count": 2,
        "scope": [it("3F", "自然厅", "讲解", "13:00-14:00"),
                  it("3F", "自然厅", "标本演示", "13:00-14:00"),
                  it("3F", "自然厅", "讲解", "16:00-17:00"),
                  it("3F", "自然厅", "标本演示", "16:00-17:00")]})
    must_status(s, 201, "签出 GL", b)
    GL = b["grant_id"]
    dec5 = next(d for d in b["schedule_replan"]["decisions"] if d["booking_no"] == R5)
    must(dec5["decision"] == "confirmed", "新授权后 R5 应重新确认", dec5)
    s, d5 = call("GET", f"/reservations/{R5}")
    must(d5["status"] == "confirmed", "R5 恢复 confirmed", d5)
    must([st["plan"]["grant_id"] for st in d5["itinerary"]] == [GL, GL],
         "两站合占 GL root 的 2 次额度", d5["itinerary"])
    print(f"新授权 G{GL}(2 次) 后 R5 恢复确认, 两站合用同根剩余次数")

    # ------------------------------------------------------------ 8. 到站确认全局闸门
    show("8. R8: 显式指定会挤垮本站余下行程的授权 -> 409 回滚; 改用排班人选成功")
    s, b = call("POST", "/grants", {
        "grantor": "museum-zhao", "grantee": "vol-han", "delegable": False,
        "total_count": 1, "scope": [it("4F", "天文厅", "讲解", "10:00-11:00"),
                                    it("4F", "天文厅", "星象演示", "10:00-11:00")]})
    must_status(s, 201, "签出 GP(小韩/天文 10 组)", b)
    GP = b["grant_id"]
    s, b = call("POST", "/grants", {
        "grantor": "museum-wang", "grantee": "vol-lin", "delegable": False,
        "total_count": 1,
        "scope": [it("4F", "天文厅", "讲解", "10:00-11:00"),
                  it("4F", "天文厅", "星象演示", "10:00-11:00"),
                  it("4F", "天文厅", "讲解", "11:00-12:00"),
                  it("4F", "天文厅", "星象演示", "11:00-12:00")]})
    must_status(s, 201, "签出 GM(小林/天文两组共用 1 次)", b)
    GM = b["grant_id"]
    s, b = call("POST", "/reservations", {"teacher": "吴老师", "group_name": "天文兴趣班",
                                          "stations": [
        station("天文·10 组",
                [it("4F", "天文厅", "讲解", "10:00-11:00"),
                 it("4F", "天文厅", "星象演示", "10:00-11:00")],
                ["vol-han", "vol-lin"]),
        station("天文·11 组",
                [it("4F", "天文厅", "讲解", "11:00-12:00"),
                 it("4F", "天文厅", "星象演示", "11:00-12:00")],
                ["vol-lin"])]})
    must_status(s, 201, "提交 R8", b)
    must(b["scheduling_status"] == "confirmed", "R8 整条可安排", b)
    R8 = b["reservation"]["booking_no"]
    p1 = b["reservation"]["itinerary"][0]["plan"]
    p2 = b["reservation"]["itinerary"][1]["plan"]
    print(f"R8 {R8} 排班: 10 组 -> {p1['volunteer']}/G{p1['grant_id']}; "
          f"11 组 -> {p2['volunteer']}/G{p2['grant_id']}")
    must(p1["grant_id"] == GP and p2["grant_id"] == GM,
         "排班把 10 组给 GP、11 组给 GM, 保住 GM 仅有的 1 次", b["reservation"])

    step("第 1 站却指定小林/GM(扣掉 GM 唯一额度, 第 2 站将无法兑现) -> 拒绝并回滚")
    s, b = call("POST", f"/reservations/{R8}/checkin",
                {"order": 1, "volunteer": "vol-lin", "grant_id": GM})
    must_status(s, 409, "闸门应拒绝破坏性确认", b)
    must(b["error"]["code"] == "checkin_breaks_schedule", "错误码", b)
    print(f"被拒({b['error']['code']}): {b['error']['message']}")
    s, gM = call("GET", f"/grants/{GM}")
    must(gM["spent_by_this_grant"] == 0, "回滚: GM 未扣次", gM)
    s, d8 = call("GET", f"/reservations/{R8}")
    must(d8["next_station"]["order"] == 1 and d8["itinerary"][0]["status"] == "waiting",
         "第 1 站仍未办", d8)

    step("按排班用小韩/GP 确认第 1 站 -> 成功; 再用小林/GM 确认第 2 站 -> R8 完成")
    s, b = call("POST", f"/reservations/{R8}/checkin",
                {"order": 1, "volunteer": "vol-han", "grant_id": GP})
    must_status(s, 201, "R8-S1 用 GP 确认", b)
    R8R1 = b["receipt_id"]
    s, b = call("POST", f"/reservations/{R8}/checkin",
                {"order": 2, "volunteer": "vol-lin", "grant_id": GM})
    must_status(s, 201, "R8-S2 用 GM 确认", b)
    R8R2 = b["receipt_id"]
    s, d8 = call("GET", f"/reservations/{R8}")
    must(d8["status"] == "completed" and len(d8["done_receipts"]) == 2, "R8 两站均办", d8)
    s, b = call("POST", f"/reservations/{R8}/checkin",
                {"order": 1, "volunteer": "vol-han", "grant_id": GP})
    must_status(s, 200, "R8-S1 重试", b)
    must(b.get("idempotent") and b["receipt_id"] == R8R1, "R8-S1 重试幂等同回执", b)
    print(f"R8 完成: 回执 R{R8R1}(GP) / R{R8R2}(GM)")

    # ------------------------------------------------------------ 9. 取消释放 -> 待安排晋升
    show("9. 取消 R9 终止剩余行程, 与其资源冲突而待安排的 R10 自动晋升确认并可办理")
    s, b = call("POST", "/grants", {
        "grantor": "museum-li", "grantee": "vol-han", "delegable": False,
        "total_count": 1, "scope": [it("5F", "科技馆", "讲解", "09:00-10:00")]})
    must_status(s, 201, "签出 GQ", b)
    GQ = b["grant_id"]
    s, b = call("POST", "/reservations", {"teacher": "孙老师", "group_name": "科技馆一团",
                                           "stations": [station(
        "科技馆·09 站", [it("5F", "科技馆", "讲解", "09:00-10:00")], ["vol-han"])]})
    must_status(s, 201, "提交 R9", b)
    must(b["scheduling_status"] == "confirmed", "R9 确认", b)
    R9 = b["reservation"]["booking_no"]
    s, b = call("POST", "/reservations", {"teacher": "钱老师", "group_name": "科技馆二团",
                                           "stations": [station(
        "科技馆·09 站(同时段同展区同志愿者)",
        [it("5F", "科技馆", "讲解", "09:00-10:00")], ["vol-han"])]})
    must_status(s, 201, "提交 R10", b)
    must(b["scheduling_status"] == "pending", "R10 与 R9 资源冲突 -> 待安排", b)
    R10 = b["reservation"]["booking_no"]

    s, b = call("POST", f"/reservations/{R9}/cancel",
                {"by": "孙老师", "reason": "学校临时改期"})
    must_status(s, 200, "取消 R9", b)
    must(b["terminated_stations"] == 1, "终止 1 个未办站", b)
    dec10 = next(d for d in b["reconcile"]["decisions"] if d["booking_no"] == R10)
    must(dec10["decision"] == "confirmed", "R10 在 R9 取消后晋升确认", dec10)
    s, d9 = call("GET", f"/reservations/{R9}")
    must(d9["status"] == "cancelled" and d9["itinerary"][0]["status"] == "cancelled",
         "R9 已取消、站已终止", d9)
    s, d10 = call("GET", f"/reservations/{R10}")
    must(d10["status"] == "confirmed"
         and d10["itinerary"][0]["plan"]["grant_id"] == GQ, "R10 拿到 GQ 排班", d10)
    s, b = call("POST", f"/reservations/{R9}/cancel", {})
    must_status(s, 200, "重复取消 R9", b)
    must(b.get("already_cancelled") is True, "重复取消幂等", b)
    s, b = call("POST", f"/reservations/{R10}/checkin",
                {"order": 1, "volunteer": "vol-han", "grant_id": GQ})
    must_status(s, 201, "R10 到站确认", b)
    R10R1 = b["receipt_id"]
    print(f"R9 取消后 R10 {R10} 晋升并办结, 回执 R{R10R1}")

    step("取消已有两站回执的 R1: 只终止剩余第 3 站, 历史回执完整保留")
    s, b = call("POST", f"/reservations/{R1}/cancel", {"by": "王老师", "reason": "团组提前离校"})
    must_status(s, 200, "取消 R1", b)
    must(b["terminated_stations"] == 1, "仅终止 S3", b)
    s, d1 = call("GET", f"/reservations/{R1}")
    must(d1["status"] == "cancelled", "R1 cancelled", d1)
    must([st["status"] for st in d1["itinerary"]] == ["done", "done", "cancelled"],
         "S1/S2 已办保留, S3 终止", d1)
    must(len(d1["done_receipts"]) == 2, "两张已办回执仍在预约下可查", d1)
    s, rcpt = call("GET", f"/receipts/{R1R1}")
    must_status(s, 200, "原回执 R1R1 仍可查", rcpt)
    must(rcpt["grant_id"] == GA, "R1R1 来源仍是 GA", rcpt)
    print(f"R1 取消: S3 终止; 回执 R{R1R1}/R{R1R2} 与快照仍可查询")

    # ------------------------------------------------------------ 9B. 人员轮换
    show("9B. 人员轮换收回指定 root 树 -> 预约待安排; 新签独立授权后自动恢复")
    s, b = call("POST", "/grants", {
        "grantor": "museum-wang", "grantee": "vol-yang", "delegable": False,
        "total_count": 2, "scope": [it("7F", "机器人厅", "讲解", "10:00-11:00")]})
    must_status(s, 201, "签出 GRT(小杨/机器人厅)", b)
    GRT = b["grant_id"]
    s, b = call("POST", "/reservations", {"teacher": "冯老师", "group_name": "机器人社团",
                                          "stations": [station(
        "机器人厅·讲解站", [it("7F", "机器人厅", "讲解", "10:00-11:00")], ["vol-yang"])]})
    must_status(s, 201, "提交 R12", b)
    must(b["scheduling_status"] == "confirmed", "R12 初始确认", b)
    R12 = b["reservation"]["booking_no"]
    must(b["reservation"]["itinerary"][0]["plan"]["grant_id"] == GRT, "R12 排班 GRT", b)

    s, b = call("POST", "/volunteers/vol-yang/rotate", {"root_ids": [GRT], "by": "museum-desk"})
    must_status(s, 200, "轮换小杨并收回 GRT 树", b)
    must(GRT in b["revoked_grant_ids"], "GRT 被级联收回", b)
    dec12 = next(d for d in b["schedule_replan"]["decisions"] if d["booking_no"] == R12)
    must(dec12["decision"] == "pending", "轮换后 R12 无有效授权 -> 待安排", dec12)
    s, d12 = call("GET", f"/reservations/{R12}")
    must(d12["status"] == "pending", "R12 保留原号待安排", d12)

    s, b = call("POST", "/grants", {
        "grantor": "museum-li", "grantee": "vol-yang", "delegable": False,
        "total_count": 1, "scope": [it("7F", "机器人厅", "讲解", "10:00-11:00")]})
    must_status(s, 201, "签出 GRT2(小杨独立新来源)", b)
    GRT2 = b["grant_id"]
    dec12 = next(d for d in b["schedule_replan"]["decisions"] if d["booking_no"] == R12)
    must(dec12["decision"] == "confirmed", "新授权后 R12 恢复确认", dec12)
    s, d12 = call("GET", f"/reservations/{R12}")
    must(d12["status"] == "confirmed"
         and d12["itinerary"][0]["plan"]["grant_id"] == GRT2, "R12 改排 GRT2", d12)
    print(f"轮换收回 G{GRT} 后 R12 待安排; 新签 G{GRT2} 后 R12 {R12} 自动恢复确认")

    # ------------------------------------------------------------ 10. 并发
    show("10. 并发: 6 个相同到站确认同时打向 R11 唯一下一站 -> 仅 1 次新回执, 其余幂等同号")
    s, b = call("POST", "/grants", {
        "grantor": "museum-wang", "grantee": "vol-lin", "delegable": False,
        "total_count": 2, "scope": [it("6F", "陈列厅", "讲解", "17:00-18:00")]})
    must_status(s, 201, "签出 GR(陈列厅, 2 次)", b)
    GR = b["grant_id"]
    s, b = call("POST", "/reservations", {"teacher": "郑老师", "group_name": " concurrent 班",
                                          "stations": [station(
        "陈列厅·17 站", [it("6F", "陈列厅", "讲解", "17:00-18:00")], ["vol-lin"])]})
    must_status(s, 201, "提交 R11", b)
    R11 = b["reservation"]["booking_no"]

    results, barrier = [], threading.Barrier(6)

    def worker():
        barrier.wait()
        results.append(call("POST", f"/reservations/{R11}/checkin",
                            {"order": 1, "volunteer": "vol-lin", "grant_id": GR}))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    created = [r for r in results if r[0] == 201]
    idem = [r for r in results if r[0] == 200 and r[1].get("idempotent")]
    for st, p in sorted(results, key=lambda x: x[0]):
        tag = f"HTTP {st}"
        if st == 201:
            tag += f" 新回执 R{p['receipt_id']} seq={p['seq']}"
        elif st == 200:
            tag += f" 幂等回执 R{p['receipt_id']}"
        else:
            tag += f" {p['error']['code']}"
        print("  " + tag)
    must(len(created) == 1, f"恰有 1 个新确认, 实际 {len(created)}", results)
    must(len(idem) == 5, f"其余 5 个幂等返回, 实际 {len(idem)}", results)
    winner_rid = created[0][1]["receipt_id"]
    must(all(r[1]["receipt_id"] == winner_rid for r in idem), "所有重试返回同一原回执", results)
    s, gR = call("GET", f"/grants/{GR}")
    must(gR["spent_by_this_grant"] == 1, "并发下只扣 1 次", gR)
    s, d11 = call("GET", f"/reservations/{R11}")
    must(d11["status"] == "completed" and len(d11["done_receipts"]) == 1, "R11 完成且仅 1 回执", d11)

    # ------------------------------------------------------------ 11. 事件日志
    show("11. 全局事件日志: 预约/确认/取消/重排的串行顺序")
    s, b = call("GET", "/events")
    types = {}
    for e in b["events"]:
        types[e["type"]] = types.get(e["type"], 0) + 1
    print("事件计数:", json.dumps(types, ensure_ascii=False))
    must(types.get("reservation_submitted", 0) == 10, "10 条预约提交(3 条非法在入库前拒绝)", types)
    must(types.get("station_checked_in", 0) == 7, "7 次真实到站确认(含并发唯一成功者)", types)
    must(types.get("reservation_cancelled", 0) == 2, "2 次取消(R9/R1; 重复取消不记事件)", types)
    must(types.get("rotated", 0) == 1, "1 次人员轮换", types)
    must(types.get("schedule_replanned", 0) >= 12, "每次授权/取消/确认/轮换都触发重排日志", types)

    # ------------------------------------------------------------ 12. 收权 + 关馆
    show("12. 收权 GA 后关馆: 剩余行程全部终止; 历史预约/回执/幂等重试仍可查")
    s, b = call("POST", f"/grants/{GA}/revoke", {"by": "museum-wang"})
    must_status(s, 200, "关馆前整体收回 GA", b)
    s, b = call("POST", "/museum/close")
    must_status(s, 200, "关馆", b)
    print(f"关馆: 终止预约 {b['terminated_reservations']} 个, 剩余站 {b['terminated_stations']} 站")
    must(b["terminated_reservations"] == 4, "R2(pending)/R3/R5/R12(confirmed) 共 4 个", b)
    must(b["terminated_stations"] == 5, "R2 1 + R3 1 + R5 2 + R12 1 = 5 站", b)

    s, b = call("POST", "/reservations", {"teacher": "关馆后", "stations": []})
    must_status(s, 423, "关馆后提交预约 423", b)
    must(b["error"]["code"] == "museum_closed", "错误码", b)
    s, b = call("POST", f"/reservations/{R3}/checkin",
                {"order": 1, "volunteer": "vol-chen", "grant_id": GE})
    must_status(s, 423, "关馆后新到站确认 423", b)

    step("R1-S1 原办理人/授权重试: 此时 GA 已收权、R1 已取消、馆已关 -> 仍返回原回执")
    s, b = call("POST", f"/reservations/{R1}/checkin",
                {"order": 1, "volunteer": "vol-lin", "grant_id": GA})
    must_status(s, 200, "三重失效下幂等重试仍 200", b)
    must(b.get("idempotent") and b["receipt_id"] == R1R1, "原回执不变且不扣次", b)
    print(f"幂等取回 R{R1R1} 成功(来源 G{GA} 已 revoked, 预约 cancelled, museum closed)")

    s, d3 = call("GET", f"/reservations/{R3}")
    must_status(s, 200, "查 R3", d3)
    must(d3["status"] == "closed", "R3 状态 closed 可查", d3)
    must(d3["itinerary"][0]["status"] == "terminated", "R3 剩余站 terminated", d3)
    s, rcpt = call("GET", f"/receipts/{R1R2}")
    must_status(s, 200, "查 R1-S2 回执", rcpt)
    must(rcpt["grant_id"] == GC, "R1-S2 回执(GC)仍可查", rcpt)
    s, sch = call("GET", "/schedule")
    must_status(s, 200, "关馆后查排班", sch)
    must(sch["schedule"] == [] and sch["feasible"] is True,
         "关馆后无已确认预约, 排班为空但接口正常", sch)
    s, museum = call("GET", "/museum")
    must(museum["open"] is False, "馆态 closed", museum)
    s, b = call("GET", "/events?since=0")
    must(b["events"][-1]["type"] == "museum_closed", "最后一条事件是关馆", b["events"][-1])

    print("\n" + "✔ 团体预约全部场景检查通过")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def main():
    global BASE
    port = free_port()
    BASE = f"http://127.0.0.1:{port}"
    keep = "--keep" in sys.argv
    tmp = tempfile.mkdtemp(prefix="docent_groups_")
    db = os.path.join(tmp, "groups.db")
    srv = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "server.py"),
         "--port", str(port), "--db", db],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(100):
            try:
                s, _ = call("GET", "/health")
                if s == 200:
                    break
            except OSError:
                pass
            time.sleep(0.1)
        else:
            out = srv.stdout.read() if srv.stdout else ""
            raise SystemExit("server 未能启动:\n" + out)
        run()
        if keep:
            print(f"\n临时数据库保留在: {db}")
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except subprocess.TimeoutExpired:
            srv.kill()


if __name__ == "__main__":
    main()
