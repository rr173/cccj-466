#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
讲解台模拟后端(仅 Python 标准库 + SQLite)。

模拟地方展览馆讲解台的权限流转:
  * 展区按 (楼层 floor, 分区 zone) 组织; 目录条目 = (floor, zone, action, slot)。
  * 馆方签出 root 授权: 绑定总次数 total_count, 可再委托(delegable) 或 仅自用。
  * 不同授权人可给同一志愿者签出范围有交集的授权(各自独立成树)。
  * 分段转授 = 把父授权当前有效范围的子集下移给子授权, 父授权随即只剩未委托部分。
  * 父授权可从直接子授权部分收回区域时段(回到父授权); 整体收回自底向上级联。
  * 总次数在整棵授权树中共同消费; 一个动作从明确指定的来源授权扣 1 次;
    已真实执行(已确认)的次数不因收回而退回。
  * 动作确认必须指定一份完整覆盖全部 (分区, 动作, 时段) 的来源授权, 禁止拼接。
  * 并发: 所有写操作在 BEGIN IMMEDIATE 事务中串行化, 事件表给出全局一致序号。
  * 关馆后写操作一律 423, 已办结回执与能力查询仍可用。
"""
import argparse
import datetime
import json
import re
import sqlite3
import threading
import traceback
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

LOCK = threading.RLock()   # 全局串行化: 任何时刻只有一个请求在读写库
DB = None                  # sqlite3 连接, main() 中初始化

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS catalog (
  floor TEXT NOT NULL, zone TEXT NOT NULL, action TEXT NOT NULL, slot TEXT NOT NULL,
  PRIMARY KEY (floor, zone, action, slot));
CREATE TABLE IF NOT EXISTS grants (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  parent_id INTEGER REFERENCES grants(id),
  root_id INTEGER NOT NULL,            -- 整棵树共享 root 的 total_count
  grantor TEXT NOT NULL,               -- 授权人(签出者 / 转授时的父持有人)
  grantee TEXT NOT NULL,               -- 持有人(志愿者 / 讲解员)
  delegable INTEGER NOT NULL DEFAULT 0,
  total_count INTEGER,                 -- 仅 root 授权绑定; 后继共同消费
  spent_count INTEGER NOT NULL DEFAULT 0,  -- 以本授权为来源已确认的次数
  status TEXT NOT NULL DEFAULT 'active',   -- active | revoked
  created_at TEXT NOT NULL,
  revoked_at TEXT);
CREATE TABLE IF NOT EXISTS grant_scopes (           -- 创建时授予的范围(不可变)
  grant_id INTEGER NOT NULL REFERENCES grants(id),
  floor TEXT NOT NULL, zone TEXT NOT NULL, action TEXT NOT NULL, slot TEXT NOT NULL,
  PRIMARY KEY (grant_id, floor, zone, action, slot));
CREATE TABLE IF NOT EXISTS returns (                -- 子授权被收回、已回到父授权的条目
  child_id INTEGER NOT NULL REFERENCES grants(id),
  floor TEXT NOT NULL, zone TEXT NOT NULL, action TEXT NOT NULL, slot TEXT NOT NULL,
  seq INTEGER NOT NULL,
  PRIMARY KEY (child_id, floor, zone, action, slot));
CREATE TABLE IF NOT EXISTS receipts (               -- 回执: 当时权限快照, 永久可查
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  grant_id INTEGER NOT NULL, root_id INTEGER NOT NULL,
  volunteer TEXT NOT NULL,
  items_json TEXT NOT NULL,
  scope_snapshot_json TEXT NOT NULL,   -- 动作时刻来源授权的有效范围
  chain_json TEXT NOT NULL,            -- 动作时刻的来源授权链
  pool_remaining_after INTEGER NOT NULL,
  grant_spent_after INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (                 -- 全局事件日志: seq 即串行化顺序
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL);
"""

# ---------------------------------------------------------------- 基础工具

def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


class ApiError(Exception):
    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


def key_item(t):
    return {"floor": t[0], "zone": t[1], "action": t[2], "slot": t[3]}


def sorted_items(tuples):
    return [key_item(t) for t in sorted(tuples)]


@contextmanager
def tx():
    """BEGIN IMMEDIATE: 写事务串行化, 并发的转授/收回/确认得到自洽的先后结果。"""
    DB.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        DB.execute("ROLLBACK")
        raise
    DB.execute("COMMIT")


def req_str(body, key):
    v = (body or {}).get(key)
    if not isinstance(v, str) or not v.strip():
        raise ApiError(400, "bad_field", f"字段 {key} 必须是非空字符串")
    return v.strip()


def req_int(body, key):
    v = (body or {}).get(key)
    if not isinstance(v, int) or isinstance(v, bool):
        raise ApiError(400, "bad_field", f"字段 {key} 必须是整数")
    return v


def norm_items(raw, field="scope"):
    """把 [{floor,zone,action,slot}, ...] 归一成去重后的元组列表。"""
    if not isinstance(raw, list) or not raw:
        raise ApiError(400, "bad_scope", f"{field} 必须是非空数组")
    out, seen = [], set()
    for it in raw:
        if not isinstance(it, dict):
            raise ApiError(400, "bad_item", "每个条目必须是对象", {"item": it})
        try:
            t = (str(it["floor"]).strip(), str(it["zone"]).strip(),
                 str(it["action"]).strip(), str(it["slot"]).strip())
        except KeyError as e:
            raise ApiError(400, "bad_item", f"条目缺少字段 {e}", {"item": it})
        if not all(t):
            raise ApiError(400, "bad_item", "floor/zone/action/slot 不能为空", {"item": it})
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def log_event(type_, payload):
    cur = DB.execute("INSERT INTO events(type, payload_json, created_at) VALUES(?,?,?)",
                     (type_, json.dumps(payload, ensure_ascii=False), now()))
    return cur.lastrowid


def is_open():
    r = DB.execute("SELECT v FROM meta WHERE k='closed'").fetchone()
    return not (r and r["v"] == "1")


def require_open():
    if not is_open():
        raise ApiError(423, "museum_closed", "已关馆, 不再接受新动作(已办结记录仍可查询)")

# ---------------------------------------------------------------- 授权模型

def get_grant(gid):
    r = DB.execute("SELECT * FROM grants WHERE id=?", (gid,)).fetchone()
    if not r:
        raise ApiError(404, "grant_not_found", f"授权 {gid} 不存在")
    return r


def granted_scope(gid):
    return {tuple(r) for r in DB.execute(
        "SELECT floor,zone,action,slot FROM grant_scopes WHERE grant_id=?", (gid,))}


def returned_scope(gid):
    """gid 已被其父授权收回、回到父授权手中的条目。"""
    return {tuple(r) for r in DB.execute(
        "SELECT floor,zone,action,slot FROM returns WHERE child_id=?", (gid,))}


def child_ids(gid):
    return [r["id"] for r in DB.execute("SELECT id FROM grants WHERE parent_id=? ORDER BY id", (gid,))]


def effective_scope(gid):
    """有效范围 = 授予范围 − 已被父收回 − 各直接子授权仍握有的部分。"""
    eff = granted_scope(gid) - returned_scope(gid)
    for c in child_ids(gid):
        eff -= (granted_scope(c) - returned_scope(c))
    return eff


def chain(gid):
    """从 gid 到 root 的授权行列表。"""
    out, cur = [], gid
    while cur is not None:
        g = get_grant(cur)
        out.append(g)
        cur = g["parent_id"]
    return out


def chain_view(gid):
    return [{"id": g["id"], "grantor": g["grantor"], "grantee": g["grantee"],
             "delegable": bool(g["delegable"]), "status": g["status"]} for g in chain(gid)]


def is_usable(gid):
    """整条链均 active 才可用(任一上游被收回, 下游即不可用)。"""
    return all(g["status"] == "active" for g in chain(gid))


def tree_spent(root_id):
    return DB.execute("SELECT COALESCE(SUM(spent_count),0) AS s FROM grants WHERE root_id=?",
                      (root_id,)).fetchone()["s"]


def pool_remaining(root_id):
    root = get_grant(root_id)
    return root["total_count"] - tree_spent(root_id)


def grant_detail(gid):
    g = get_grant(gid)
    root = get_grant(g["root_id"])
    spent = tree_spent(g["root_id"])
    return {
        "id": g["id"], "parent_id": g["parent_id"], "root_id": g["root_id"],
        "grantor": g["grantor"], "grantee": g["grantee"],
        "delegable": bool(g["delegable"]), "status": g["status"],
        "usable": is_usable(gid),
        "total_count_root": root["total_count"],
        "spent_by_this_grant": g["spent_count"],
        "tree_spent": spent,
        "pool_remaining": root["total_count"] - spent,
        "granted_scope": sorted_items(granted_scope(gid)),
        "returned_to_parent": sorted_items(returned_scope(gid)),
        "effective_scope": sorted_items(effective_scope(gid)),
        "children": child_ids(gid),
        "chain": chain_view(gid),
        "created_at": g["created_at"], "revoked_at": g["revoked_at"],
    }


def covering_grants(volunteer, items):
    """该志愿者每条条目分别被哪些可用授权覆盖(仅用于提示, 不允许拼接)。"""
    rows = DB.execute("SELECT id FROM grants WHERE grantee=? AND status='active'",
                      (volunteer,)).fetchall()
    usable = [r["id"] for r in rows if is_usable(r["id"])]
    effs = {g: effective_scope(g) for g in usable}
    return [{"item": key_item(t),
             "covered_by_grants": [g for g in usable if t in effs[g]]} for t in items]


def get_receipt(rid):
    r = DB.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    if not r:
        raise ApiError(404, "receipt_not_found", f"回执 {rid} 不存在")
    return {
        "id": r["id"], "grant_id": r["grant_id"], "root_id": r["root_id"],
        "volunteer": r["volunteer"],
        "items": json.loads(r["items_json"]),
        "source_scope_snapshot": json.loads(r["scope_snapshot_json"]),
        "source_chain_snapshot": json.loads(r["chain_json"]),
        "pool_remaining_after": r["pool_remaining_after"],
        "grant_spent_after": r["grant_spent_after"],
        "seq": r["seq"], "created_at": r["created_at"],
    }

# ---------------------------------------------------------------- 写操作

def op_seed_catalog(body):
    require_open()
    items = norm_items(body.get("items"), field="items")
    with tx():
        for t in items:
            DB.execute("INSERT OR IGNORE INTO catalog VALUES(?,?,?,?)", t)
        seq = log_event("catalog_seeded", {"items": sorted_items(items)})
        n = DB.execute("SELECT COUNT(*) AS c FROM catalog").fetchone()["c"]
    return 201, {"seq": seq, "catalog_size": n}


def op_create_grant(body):
    """馆方签出 root 授权: 绑定总次数, 可再委托或仅自用。"""
    require_open()
    grantor = req_str(body, "grantor")
    grantee = req_str(body, "grantee")
    delegable = bool(body.get("delegable", False))
    total = body.get("total_count")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise ApiError(400, "bad_count", "total_count 必须是非负整数")
    items = norm_items(body.get("scope"))
    with tx():
        bad = [t for t in items if not DB.execute(
            "SELECT 1 FROM catalog WHERE floor=? AND zone=? AND action=? AND slot=?", t).fetchone()]
        if bad:
            raise ApiError(409, "not_in_catalog", "部分条目不在展区目录中",
                           {"items": sorted_items(bad)})
        cur = DB.execute(
            "INSERT INTO grants(parent_id, root_id, grantor, grantee, delegable,"
            " total_count, spent_count, status, created_at)"
            " VALUES(NULL, 0, ?,?,?,?, 0, 'active', ?)",
            (grantor, grantee, int(delegable), total, now()))
        gid = cur.lastrowid
        DB.execute("UPDATE grants SET root_id=? WHERE id=?", (gid, gid))
        for t in items:
            DB.execute("INSERT INTO grant_scopes VALUES(?,?,?,?,?)", (gid,) + t)
        seq = log_event("grant_created", {
            "grant_id": gid, "grantor": grantor, "grantee": grantee,
            "delegable": delegable, "total_count": total, "scope": sorted_items(items)})
    return 201, {"grant_id": gid, "seq": seq, "grant": grant_detail(gid)}


def op_delegate(gid, body):
    """分段转授: 子授权获得父授权有效范围的子集, 父授权随即只剩未委托部分。"""
    require_open()
    by = req_str(body, "by")
    to = req_str(body, "to")
    child_delegable = bool(body.get("delegable", False))
    items = norm_items(body.get("scope"))
    with tx():
        p = get_grant(gid)
        if not is_usable(gid):
            raise ApiError(409, "grant_inactive", "父授权不可用(已收回或上游已收回)")
        if by != p["grantee"]:
            raise ApiError(403, "not_holder", "只有父授权持有人可以转授",
                           {"holder": p["grantee"]})
        if not p["delegable"]:
            raise ApiError(409, "not_delegable", "该授权为仅自用, 不允许再委托")
        eff = effective_scope(gid)
        missing = [t for t in items if t not in eff]
        if missing:
            raise ApiError(409, "scope_exceeds_parent",
                           "转授范围超出父授权当前有效范围",
                           {"not_held": sorted_items(missing)})
        cur = DB.execute(
            "INSERT INTO grants(parent_id, root_id, grantor, grantee, delegable,"
            " total_count, spent_count, status, created_at)"
            " VALUES(?,?,?,?,?, NULL, 0, 'active', ?)",
            (gid, p["root_id"], by, to, int(child_delegable), now()))
        cid = cur.lastrowid
        for t in items:
            DB.execute("INSERT INTO grant_scopes VALUES(?,?,?,?,?)", (cid,) + t)
        seq = log_event("delegated", {
            "parent_id": gid, "child_id": cid, "by": by, "to": to,
            "delegable": child_delegable, "scope": sorted_items(items)})
    return 201, {"grant_id": cid, "seq": seq,
                 "child": grant_detail(cid), "parent": grant_detail(gid)}


def _revoke_whole(gid, by):
    """整体收回: 先自底向上级联收回活跃子授权, 再把剩余有效范围交还父授权(root 则交还馆方)。
    已真实执行的次数(spent_count)一律保留, 不随收回退回。"""
    revoked = []
    for c in child_ids(gid):
        if get_grant(c)["status"] == "active":
            revoked += _revoke_whole(c, by)
    g = get_grant(gid)
    eff = sorted(effective_scope(gid))
    seq = log_event("revoked_whole", {
        "grant_id": gid, "grantee": g["grantee"], "by": by,
        "scope_returned": sorted_items(eff),
        "returned_to": g["parent_id"] if g["parent_id"] is not None else "museum"})
    if g["parent_id"] is not None:
        for t in eff:
            DB.execute("INSERT OR IGNORE INTO returns VALUES(?,?,?,?,?,?)", (gid,) + t + (seq,))
    DB.execute("UPDATE grants SET status='revoked', revoked_at=? WHERE id=?", (now(), gid))
    revoked.append(gid)
    return revoked


def _maybe_mark_empty_revoked(gid):
    """部分收回后若授权已被掏空且无活跃子授权, 标记为已收回。"""
    g = get_grant(gid)
    if g["status"] != "active" or effective_scope(gid):
        return
    if any(get_grant(c)["status"] == "active" for c in child_ids(gid)):
        return
    DB.execute("UPDATE grants SET status='revoked', revoked_at=? WHERE id=?", (now(), gid))


def op_revoke(gid, body):
    """收回: 带 scope = 从该授权部分收回(条目回到其父授权); 不带 scope = 整体级联收回。"""
    require_open()
    by = req_str(body, "by")
    scope_raw = (body or {}).get("scope", None)
    with tx():
        g = get_grant(gid)
        if g["status"] != "active":
            raise ApiError(409, "grant_inactive", "该授权已被收回")
        # 模拟权限校验: 由父授权持有人发起; root 授权由其签出人(馆方)发起
        expected = get_grant(g["parent_id"])["grantee"] if g["parent_id"] is not None else g["grantor"]
        if by != expected:
            raise ApiError(403, "not_holder", "只有父授权持有人(或根授权签出人)可以收回",
                           {"expected": expected})
        if scope_raw is not None:
            items = norm_items(scope_raw)
            eff = effective_scope(gid)
            not_held = [t for t in items if t not in eff]
            if not_held:
                raise ApiError(409, "scope_not_held",
                               "收回范围超出该授权当前有效范围(已向下转授的部分请先收回下游)",
                               {"not_held": sorted_items(not_held)})
            seq = log_event("revoked_partial", {
                "grant_id": gid, "by": by, "scope": sorted_items(items),
                "returned_to": g["parent_id"] if g["parent_id"] is not None else "museum",
                "note": "已真实执行的次数不退回"})
            if g["parent_id"] is not None:
                for t in items:
                    DB.execute("INSERT OR IGNORE INTO returns VALUES(?,?,?,?,?,?)",
                               (gid,) + t + (seq,))
            else:  # root 被部分收回: 条目交还馆方(不再属于任何授权)
                for t in items:
                    DB.execute("INSERT OR IGNORE INTO returns VALUES(?,?,?,?,?,?)",
                               (gid,) + t + (seq,))
            _maybe_mark_empty_revoked(gid)
            return 200, {"seq": seq, "grant": grant_detail(gid),
                         "parent": grant_detail(g["parent_id"]) if g["parent_id"] else None}
        revoked = _revoke_whole(gid, by)
    return 200, {"revoked_grant_ids": revoked,
                 "grants": [grant_detail(g) for g in revoked]}


def op_perform(body):
    """实际确认一个动作: 必须指定一份完整覆盖的来源授权, 从该来源扣 1 次。"""
    require_open()
    volunteer = req_str(body, "volunteer")
    gid = req_int(body, "grant_id")
    items = norm_items(body.get("items"), field="items")
    with tx():
        g = get_grant(gid)
        if g["grantee"] != volunteer:
            raise ApiError(403, "not_holder", "该授权不属于此志愿者",
                           {"holder": g["grantee"]})
        if not is_usable(gid):
            raise ApiError(409, "grant_inactive",
                           "来源授权不可用(已收回或上游已收回)", {"chain": chain_view(gid)})
        eff = effective_scope(gid)
        missing = [t for t in items if t not in eff]
        if missing:
            raise ApiError(409, "incomplete_source",
                           "来源授权未覆盖全部分区/动作/时段; 不允许拼接多份权限,"
                           "请改用一份完整覆盖的来源授权",
                           {"missing": sorted_items(missing),
                            "missing_coverage": covering_grants(volunteer, missing)})
        remaining = pool_remaining(g["root_id"])
        if remaining < 1:
            raise ApiError(409, "count_exhausted", "该授权树的总次数已用完",
                           {"root_id": g["root_id"], "total": get_grant(g["root_id"])["total_count"]})
        DB.execute("UPDATE grants SET spent_count = spent_count + 1 WHERE id=?", (gid,))
        spent_after = g["spent_count"] + 1
        remaining_after = remaining - 1
        seq = log_event("action_confirmed", {
            "grant_id": gid, "root_id": g["root_id"], "volunteer": volunteer,
            "items": sorted_items(items)})
        cur = DB.execute(
            "INSERT INTO receipts(grant_id, root_id, volunteer, items_json,"
            " scope_snapshot_json, chain_json, pool_remaining_after,"
            " grant_spent_after, seq, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (gid, g["root_id"], volunteer,
             json.dumps(sorted_items(items), ensure_ascii=False),
             json.dumps(sorted_items(eff), ensure_ascii=False),
             json.dumps(chain_view(gid), ensure_ascii=False),
             remaining_after, spent_after, seq, now()))
        rid = cur.lastrowid
    return 201, {"receipt_id": rid, "seq": seq, "receipt": get_receipt(rid)}


def op_rotate(name, body):
    """人员轮换: 收回该志愿者在指定 root 树下持有的授权(级联);
    仍拥有独立有效来源(其他授权树)的权限自动保留。"""
    require_open()
    root_ids = (body or {}).get("root_ids")
    if not isinstance(root_ids, list) or not root_ids:
        raise ApiError(400, "bad_field", "root_ids 必须是非空数组")
    by = (body or {}).get("by") or "museum-desk"
    with tx():
        revoked = []
        for rid in root_ids:
            root = get_grant(rid)
            if root["parent_id"] is not None:
                raise ApiError(400, "not_root", f"授权 {rid} 不是根授权")
            held = [g for g in DB.execute(
                "SELECT * FROM grants WHERE root_id=? AND grantee=? AND status='active'",
                (rid, name)).fetchall()]
            held_ids = {g["id"] for g in held}
            tops = [g for g in held if g["parent_id"] not in held_ids]
            for g in tops:
                revoked += _revoke_whole(g["id"], by)
        seq = log_event("rotated", {"volunteer": name, "root_ids": root_ids,
                                    "revoked_grant_ids": revoked, "by": by})
        retained = [grant_detail(r["id"]) for r in DB.execute(
            "SELECT id FROM grants WHERE grantee=? AND status='active'", (name,)).fetchall()
            if is_usable(r["id"])]
    return 200, {"seq": seq, "volunteer": name, "revoked_grant_ids": revoked,
                 "retained": retained,
                 "note": "保留的权限均来自未受影响的独立授权来源"}


def op_close():
    with tx():
        if is_open():
            DB.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('closed','1')")
            DB.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('closed_at',?)", (now(),))
            seq = log_event("museum_closed", {})
            return 200, {"open": False, "seq": seq}
        return 200, {"open": False, "already_closed": True}

# ---------------------------------------------------------------- 读操作

def op_capabilities(name):
    """导师视角: 该志愿者当前可办事项(逐来源 + 并集)。"""
    rows = DB.execute("SELECT id FROM grants WHERE grantee=? ORDER BY id", (name,)).fetchall()
    grants = [grant_detail(r["id"]) for r in rows]
    union = set()
    for r in rows:
        if is_usable(r["id"]):
            union |= effective_scope(r["id"])
    return 200, {"volunteer": name, "museum_open": is_open(),
                 "grants": grants, "union_scope": sorted_items(union)}


def op_gaps(name, body):
    """导师视角: 对照期望事项给出具体缺口; 若只能靠拼接多份权限覆盖则明确拒绝。"""
    items = norm_items(body.get("items"), field="items")
    rows = DB.execute("SELECT id FROM grants WHERE grantee=? AND status='active'",
                      (name,)).fetchall()
    usable = [r["id"] for r in rows if is_usable(r["id"])]
    effs = {g: effective_scope(g) for g in usable}
    per_item, missing = [], []
    for t in items:
        cov = [g for g in usable if t in effs[g]]
        per_item.append({"item": key_item(t), "covered_by_grants": cov})
        if not cov:
            missing.append(key_item(t))
    scope_complete = [g for g in usable if all(t in effs[g] for t in items)]
    complete = [g for g in scope_complete
                if pool_remaining(get_grant(g)["root_id"]) >= 1]
    note = None
    if not complete and not missing:
        if scope_complete:
            note = "存在范围完整的来源授权, 但其授权树总次数已用完"
        else:
            note = "并集虽可覆盖, 但没有单一来源完整覆盖; 多份权限互不允许合用, 禁止拼接"
    pools = {}
    for g in usable:
        rid = get_grant(g)["root_id"]
        pools[str(rid)] = pool_remaining(rid)
    return 200, {"volunteer": name, "items": per_item, "missing": missing,
                 "complete_sources": complete,
                 "pool_remaining_by_root": pools, "note": note}

# ---------------------------------------------------------------- 路由

def route(method, url, body):
    p = url.path.rstrip("/") or "/"
    q = parse_qs(url.query)

    if method == "GET" and p == "/":
        return 200, {"service": "讲解台模拟后端", "endpoints": [
            "POST /catalog", "GET /catalog",
            "POST /grants", "GET /grants", "GET /grants/{id}",
            "POST /grants/{id}/delegate", "POST /grants/{id}/revoke",
            "POST /actions", "GET /receipts", "GET /receipts/{id}",
            "GET /volunteers/{name}/capabilities", "POST /volunteers/{name}/gaps",
            "POST /volunteers/{name}/rotate",
            "GET /museum", "POST /museum/close", "GET /events?since="]}
    if method == "GET" and p == "/health":
        return 200, {"ok": True}
    if method == "GET" and p == "/museum":
        closed_at = DB.execute("SELECT v FROM meta WHERE k='closed_at'").fetchone()
        return 200, {"open": is_open(),
                     "closed_at": closed_at["v"] if closed_at else None}
    if method == "POST" and p == "/museum/close":
        return op_close()
    if method == "POST" and p == "/catalog":
        return op_seed_catalog(body)
    if method == "GET" and p == "/catalog":
        items = DB.execute("SELECT * FROM catalog ORDER BY floor, zone, slot, action").fetchall()
        return 200, {"items": [key_item(tuple(r)) for r in items]}
    if method == "POST" and p == "/grants":
        return op_create_grant(body)
    if method == "GET" and p == "/grants":
        grantee = q.get("grantee", [None])[0]
        if grantee:
            rows = DB.execute("SELECT id FROM grants WHERE grantee=? ORDER BY id",
                              (grantee,)).fetchall()
        else:
            rows = DB.execute("SELECT id FROM grants ORDER BY id").fetchall()
        return 200, {"grants": [grant_detail(r["id"]) for r in rows]}
    if method == "POST" and p == "/actions":
        return op_perform(body)
    if method == "GET" and p == "/receipts":
        sql, args = "SELECT id FROM receipts", []
        conds = []
        if q.get("volunteer"):
            conds.append("volunteer=?"); args.append(q["volunteer"][0])
        if q.get("grant_id"):
            conds.append("grant_id=?"); args.append(int(q["grant_id"][0]))
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY id"
        return 200, {"receipts": [get_receipt(r["id"]) for r in DB.execute(sql, args)]}
    if method == "GET" and p == "/events":
        since = int(q.get("since", [0])[0])
        rows = DB.execute("SELECT * FROM events WHERE seq>? ORDER BY seq", (since,)).fetchall()
        return 200, {"events": [{"seq": r["seq"], "type": r["type"],
                                 "payload": json.loads(r["payload_json"]),
                                 "created_at": r["created_at"]} for r in rows]}

    m = re.fullmatch(r"/grants/(\d+)", p)
    if m and method == "GET":
        return 200, grant_detail(int(m.group(1)))
    m = re.fullmatch(r"/grants/(\d+)/delegate", p)
    if m and method == "POST":
        return op_delegate(int(m.group(1)), body)
    m = re.fullmatch(r"/grants/(\d+)/revoke", p)
    if m and method == "POST":
        return op_revoke(int(m.group(1)), body)
    m = re.fullmatch(r"/receipts/(\d+)", p)
    if m and method == "GET":
        return 200, get_receipt(int(m.group(1)))
    m = re.fullmatch(r"/volunteers/([^/]+)/capabilities", p)
    if m and method == "GET":
        return op_capabilities(m.group(1))
    m = re.fullmatch(r"/volunteers/([^/]+)/gaps", p)
    if m and method == "POST":
        return op_gaps(m.group(1), body)
    m = re.fullmatch(r"/volunteers/([^/]+)/rotate", p)
    if m and method == "POST":
        return op_rotate(m.group(1), body)

    raise ApiError(404, "not_found", f"{method} {p} 不存在")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except json.JSONDecodeError:
            raise ApiError(400, "bad_json", "请求体不是合法 JSON")

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        try:
            url = urlparse(self.path)
            body = self._body() if method == "POST" else None
            with LOCK:
                status, obj = route(method, url, body)
            self._send(status, obj)
        except ApiError as e:
            self._send(e.status, {"error": {"code": e.code, "message": e.message,
                                            "details": e.details}})
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self._send(500, {"error": {"code": "internal", "message": str(e)}})


def main():
    global DB
    ap = argparse.ArgumentParser(description="讲解台模拟后端")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--db", default="docent_desk.db")
    args = ap.parse_args()
    DB = sqlite3.connect(args.db, check_same_thread=False)
    DB.row_factory = sqlite3.Row
    DB.isolation_level = None          # 手动控制事务(tx 里 BEGIN IMMEDIATE)
    DB.executescript(SCHEMA)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    print(f"讲解台后端已启动: http://{args.host}:{args.port}  (db={args.db})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
