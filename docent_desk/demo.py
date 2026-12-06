#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
可运行示例: 两个重叠授权 + 分段转授 + 部分回收 + 并发一致性 + 人员轮换 + 关馆。

用法:
    python3 demo.py            # 自动拉起 server.py 跑完整场景
    python3 demo.py --keep     # 跑完后不删临时数据库, 便于检查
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
BASE = None  # main() 里确定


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
    print("\n" + "=" * 72 + f"\n{title}\n" + "=" * 72)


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


def brief_grant(g):
    return {"id": g["id"], "持有人": g["grantee"], "状态": g["status"],
            "可用": g["usable"], "有效范围": g["effective_scope"],
            "本授权已花次数": g["spent_by_this_grant"],
            "树剩余次数": g["pool_remaining"]}


def run_demo():
    # ------------------------------------------------------------ 0. 目录
    show("0. 开馆: 录入展区目录 (楼层 / 分区 / 讲解动作 / 时段)")
    s, b = call("POST", "/catalog", {"items": [
        it("1F", "青铜厅", "讲解", "09:00-10:00"),
        it("1F", "青铜厅", "节目切换", "09:00-10:00"),
        it("1F", "青铜厅", "讲解", "10:00-11:00"),
        it("1F", "青铜厅", "节目切换", "10:00-11:00"),
        it("1F", "陶瓷厅", "讲解", "09:00-10:00"),
        it("2F", "书画厅", "讲解", "14:00-15:00"),
        it("2F", "书画厅", "节目切换", "14:00-15:00"),
    ]})
    must_status(s, 201, "录入目录", b)
    print(f"目录共 {b['catalog_size']} 条")

    # ------------------------------------------------------------ 1. 两份重叠授权
    show("1. 馆方签出两份 root 授权: 不同授权人、同一志愿者、范围有交集")
    s, b = call("POST", "/grants", {
        "grantor": "docent-wang", "grantee": "vol-zhou",
        "delegable": True, "total_count": 5,
        "scope": [it("1F", "青铜厅", "讲解", "09:00-10:00"),
                  it("1F", "青铜厅", "节目切换", "09:00-10:00"),
                  it("1F", "青铜厅", "讲解", "10:00-11:00"),
                  it("1F", "青铜厅", "节目切换", "10:00-11:00"),
                  it("1F", "陶瓷厅", "讲解", "09:00-10:00")]})
    must_status(s, 201, "签出 G1", b)
    G1 = b["grant_id"]
    print(f"G1 (王老师→小周, 可再委托, 总次数 5): {len(b['grant']['effective_scope'])} 项")

    s, b = call("POST", "/grants", {
        "grantor": "docent-li", "grantee": "vol-zhou",
        "delegable": False, "total_count": 3,
        "scope": [it("1F", "青铜厅", "讲解", "10:00-11:00"),
                  it("1F", "青铜厅", "节目切换", "10:00-11:00"),
                  it("2F", "书画厅", "讲解", "14:00-15:00")]})
    must_status(s, 201, "签出 G2", b)
    G2 = b["grant_id"]
    print(f"G2 (李老师→小周, 仅自用, 总次数 3): {len(b['grant']['effective_scope'])} 项")

    s, b = call("GET", "/volunteers/vol-zhou/capabilities")
    overlap = [x for x in b["grants"][0]["effective_scope"]
               if x in b["grants"][1]["effective_scope"]]
    print(f"小周可办事项并集 {len(b['union_scope'])} 项; 两份授权的交集 {len(overlap)} 项:")
    pj(overlap)
    must(len(overlap) == 2, "G1/G2 应在青铜厅 10:00-11:00 有两项交集")

    # ------------------------------------------------------------ 2. 分段转授
    show("2. 分段转授: G1 → G3(小周→小吴) → G4(小吴→小赵), 父授权只剩未委托部分")
    s, b = call("POST", f"/grants/{G1}/delegate", {
        "by": "vol-zhou", "to": "vol-wu", "delegable": True,
        "scope": [it("1F", "青铜厅", "讲解", "09:00-10:00"),
                  it("1F", "青铜厅", "节目切换", "09:00-10:00"),
                  it("1F", "青铜厅", "节目切换", "10:00-11:00")]})
    must_status(s, 201, "G1→G3", b)
    G3 = b["grant_id"]
    print("转授后父授权 G1 只剩:")
    pj(b["parent"]["effective_scope"])
    must(len(b["parent"]["effective_scope"]) == 2, "G1 应只剩 2 项未委托范围")

    s, b = call("POST", f"/grants/{G3}/delegate", {
        "by": "vol-wu", "to": "vol-zhao", "delegable": False,
        "scope": [it("1F", "青铜厅", "讲解", "09:00-10:00")]})
    must_status(s, 201, "G3→G4", b)
    G4 = b["grant_id"]
    print(f"G3 再分出 G4 后, G3 有效范围: "
          f"{[x['action'] + '@' + x['slot'] for x in b['parent']['effective_scope']]}")

    step("仅自用的 G2 不允许再委托")
    s, b = call("POST", f"/grants/{G2}/delegate", {
        "by": "vol-zhou", "to": "vol-wu",
        "scope": [it("1F", "青铜厅", "讲解", "10:00-11:00")]})
    must_status(s, 409, "G2 转授应被拒", b)
    must(b["error"]["code"] == "not_delegable", "应为 not_delegable", b)
    print(f"被拒({b['error']['code']}): {b['error']['message']}")

    # ------------------------------------------------------------ 3. 动作确认
    show("3. 实际确认: 一个动作从明确指定的来源授权扣 1 次, 总次数全树共同消费")
    s, b = call("POST", "/actions", {"volunteer": "vol-zhao", "grant_id": G4,
                                     "items": [it("1F", "青铜厅", "讲解", "09:00-10:00")]})
    must_status(s, 201, "小赵确认动作", b)
    R1 = b["receipt_id"]
    print(f"回执 R{R1}: 来源 G{G4}, 该来源已花 {b['receipt']['grant_spent_after']} 次, "
          f"G1 树剩余 {b['receipt']['pool_remaining_after']} 次")

    s, b = call("POST", "/actions", {"volunteer": "vol-wu", "grant_id": G3,
                                     "items": [it("1F", "青铜厅", "节目切换", "09:00-10:00")]})
    must_status(s, 201, "小吴确认动作", b)
    R2 = b["receipt_id"]
    print(f"回执 R{R2}: 来源 G{G3}, 该来源已花 {b['receipt']['grant_spent_after']} 次, "
          f"G1 树剩余 {b['receipt']['pool_remaining_after']} 次 (G3/G4 共同消费 G1 的总次数)")

    step("小周在交集条目上显式选择 G2 作为来源(也可用 G1, 但必须指定一份)")
    s, b = call("POST", "/actions", {"volunteer": "vol-zhou", "grant_id": G2,
                                     "items": [it("1F", "青铜厅", "讲解", "10:00-11:00")]})
    must_status(s, 201, "小周确认动作", b)
    R3 = b["receipt_id"]
    print(f"回执 R{R3}: 来源 G{G2}, G2 树剩余 {b['receipt']['pool_remaining_after']} 次")
    s, b1 = call("GET", f"/grants/{G1}")
    s, b2 = call("GET", f"/grants/{G2}")
    print(f"扣次归属: G1 已花 {b1['spent_by_this_grant']} 次, "
          f"G2 已花 {b2['spent_by_this_grant']} 次 (各算各的来源, 各树共享各自总次数)")
    must(b1["spent_by_this_grant"] == 0 and b2["spent_by_this_grant"] == 1,
         "次数应只扣在明确指定的 G2 上")

    # ------------------------------------------------------------ 4. 禁止拼接
    show("4. 禁止拼接: 单一来源必须完整覆盖全部分区/动作/时段")
    s, b = call("POST", "/actions", {"volunteer": "vol-zhou", "grant_id": G1,
                                     "items": [it("1F", "陶瓷厅", "讲解", "09:00-10:00"),
                                               it("2F", "书画厅", "讲解", "14:00-15:00")]})
    must_status(s, 409, "拼接应被拒", b)
    must(b["error"]["code"] == "incomplete_source", "应为 incomplete_source", b)
    print(f"被拒({b['error']['code']}): {b['error']['message']}")
    print("缺口与覆盖情况:")
    pj(b["error"]["details"]["missing_coverage"])

    s, b = call("POST", "/volunteers/vol-zhou/gaps",
                {"items": [it("1F", "陶瓷厅", "讲解", "09:00-10:00"),
                           it("2F", "书画厅", "讲解", "14:00-15:00")]})
    print(f"导师视角缺口分析: complete_sources={b['complete_sources']}, 提示: {b['note']}")
    must(b["complete_sources"] == [] and b["note"], "应提示只能靠拼接、禁止拼接")

    # ------------------------------------------------------------ 5. 部分回收
    show("5. 部分回收: 小周从 G3 收回 [青铜厅/节目切换/09:00-10:00], 已花次数不退回")
    s, before = call("GET", f"/grants/{G3}")
    s, b = call("POST", f"/grants/{G3}/revoke", {
        "by": "vol-zhou",
        "scope": [it("1F", "青铜厅", "节目切换", "09:00-10:00")]})
    must_status(s, 200, "部分收回", b)
    print("收回后 G3(子):")
    pj(brief_grant(b["grant"]))
    print("收回后 G1(父, 条目已回到父授权):")
    pj(brief_grant(b["parent"]))
    must(b["grant"]["spent_by_this_grant"] == 1, "G3 已真实执行的次数不得追回")
    must(b["parent"]["tree_spent"] == 2, "G1 树已花次数不变")
    print(f"G3 已花次数仍为 {b['grant']['spent_by_this_grant']} (真实执行的节目切换不可追回), "
          f"G1 树剩余 {b['parent']['pool_remaining']} 次")

    # ------------------------------------------------------------ 6. 导师视角
    show("6. 导师视角: 小吴当前可办事项与具体缺口")
    s, b = call("GET", "/volunteers/vol-wu/capabilities")
    print("小吴可办事项:")
    pj(b["union_scope"])
    s, b = call("POST", "/volunteers/vol-wu/gaps", {"items": [
        it("1F", "青铜厅", "节目切换", "09:00-10:00"),
        it("1F", "青铜厅", "节目切换", "10:00-11:00"),
        it("2F", "书画厅", "讲解", "14:00-15:00")]})
    print("对照期望事项的缺口:")
    pj({"missing": b["missing"], "complete_sources": b["complete_sources"]})
    must(len(b["missing"]) == 2, "被收回的 09:00-10:00 与从未拥有的书画厅应列为缺口")

    # ------------------------------------------------------------ 7. 并发一致性
    show("7. 并发: 6 个动作确认 + 1 个收回同时打向 G3, 串行化给出自洽先后")
    print("并发前: G1 树剩余 3 次, G3 有效范围只剩 [节目切换@10:00-11:00]")
    results = []
    barrier = threading.Barrier(7)

    def worker(fn, tag):
        barrier.wait()
        st, payload = fn()
        results.append((tag, st, payload))

    def do_perform():
        return call("POST", "/actions", {"volunteer": "vol-wu", "grant_id": G3,
                                         "items": [it("1F", "青铜厅", "节目切换", "10:00-11:00")]})

    def do_revoke():
        return call("POST", f"/grants/{G3}/revoke", {
            "by": "vol-zhou",
            "scope": [it("1F", "青铜厅", "节目切换", "10:00-11:00")]})

    threads = [threading.Thread(target=worker, args=(do_perform, f"确认#{i+1}"))
               for i in range(6)]
    threads.append(threading.Thread(target=worker, args=(do_revoke, "收回#1")))
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok = [r for r in results if r[1] == 201 or (r[1] == 200 and r[0].startswith("收回"))]
    succ = [r for r in results if r[1] == 201]
    for tag, st, payload in sorted(results):
        if st in (200, 201):
            print(f"  {tag}: HTTP {st} 成功 (seq={payload.get('seq')})")
        else:
            print(f"  {tag}: HTTP {st} 被拒 ({payload['error']['code']})")
    must(len(succ) <= 3, "成功确认数不得超过剩余次数 3")
    must(sum(1 for r in results if r[0] == "收回#1" and r[1] == 200) == 1, "收回应成功一次")
    s, b = call("GET", f"/grants/{G1}")
    must(b["tree_spent"] == 2 + len(succ), "树已花次数应与成功确认数一致")
    must(b["pool_remaining"] == 3 - len(succ), "剩余次数应自洽")
    print(f"结果自洽: 成功 {len(succ)} 次, 树已花 {b['tree_spent']}/5, "
          f"剩余 {b['pool_remaining']} (每个结果都对应事件日志中的一个确定序号)")

    # ------------------------------------------------------------ 8. 人员轮换
    show("8. 人员轮换: 收回小周在 G1 树的授权, 独立来源的 G2 保留")
    s, b = call("POST", "/volunteers/vol-zhou/rotate", {"root_ids": [G1]})
    must_status(s, 200, "轮换", b)
    print(f"被级联收回的授权: {b['revoked_grant_ids']} (G4 小赵、G3 小吴随 G1 一并失效)")
    print(f"小周保留的独立来源权限: {[g['id'] for g in b['retained']]}")
    must(set(b["revoked_grant_ids"]) == {G1, G3, G4}, "应级联收回整棵 G1 树")
    must([g["id"] for g in b["retained"]] == [G2], "G2 来自李老师, 独立有效, 应保留")

    s, b = call("GET", "/volunteers/vol-zhou/capabilities")
    print(f"轮换后小周可办事项 {len(b['union_scope'])} 项(全部来自 G2):")
    pj(b["union_scope"])
    s, b = call("GET", "/volunteers/vol-wu/capabilities")
    print(f"轮换后小吴可办事项 {len(b['union_scope'])} 项 (其唯一来源 G3 已随 G1 收回)")
    must(b["union_scope"] == [], "小吴应无可办事项")
    s, b = call("POST", "/volunteers/vol-zhou/gaps",
                {"items": [it("1F", "陶瓷厅", "讲解", "09:00-10:00"),
                           it("1F", "青铜厅", "讲解", "10:00-11:00")]})
    print(f"小周的新缺口: {[x['zone'] + '/' + x['action'] for x in b['missing']]} "
          f"(青铜厅讲解仍可由 G2 办理)")

    # ------------------------------------------------------------ 9. 旧回执
    show("9. 旧回执: 来源授权已收回, 回执仍可查原来源与当时权限")
    s, b = call("GET", f"/receipts/{R1}")
    must_status(s, 200, "查回执", b)
    print(f"回执 R{R1}: 来源 G{b['grant_id']}(现已收回), 动作时链 "
          f"{[c['id'] for c in b['source_chain_snapshot']]}, 当时有效范围:")
    pj(b["source_scope_snapshot"])
    must(b["grant_id"] == G4 and b["source_scope_snapshot"], "回执应保留当时快照")

    # ------------------------------------------------------------ 10. 关馆
    show("10. 关馆: 不再有新动作, 已真实办结仍可查询")
    s, b = call("POST", "/museum/close")
    must_status(s, 200, "关馆", b)
    s, b = call("POST", "/actions", {"volunteer": "vol-zhou", "grant_id": G2,
                                     "items": [it("2F", "书画厅", "讲解", "14:00-15:00")]})
    must_status(s, 423, "关馆后动作应被拒", b)
    print(f"关馆后确认动作: HTTP 423 ({b['error']['code']}) {b['error']['message']}")
    s, b = call("GET", f"/receipts/{R2}")
    must_status(s, 200, "关馆后回执可查", b)
    print(f"关馆后回执 R{R2} 仍可查: 来源 G{b['grant_id']}, "
          f"当时树剩余 {b['pool_remaining_after']} 次")
    s, b = call("GET", "/volunteers/vol-zhou/capabilities")
    must_status(s, 200, "关馆后能力可查", b)

    # ------------------------------------------------------------ 11. 事件日志
    show("11. 事件日志: 全部写操作的全局一致顺序")
    s, b = call("GET", "/events")
    for e in b["events"]:
        p = e["payload"]
        brief = {k: p[k] for k in ("grant_id", "child_id", "volunteer", "grantee")
                 if k in p}
        print(f"  seq={e['seq']:>2}  {e['type']:<16} {brief}")

    print("\n✔ 全部检查通过")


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
    tmp = tempfile.mkdtemp(prefix="docent_demo_")
    db = os.path.join(tmp, "demo.db")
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
            raise SystemExit("server 未能启动")
        run_demo()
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
