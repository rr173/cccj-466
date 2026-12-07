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
  * 闭馆后核定与付款对账(不受关馆限制): 馆务按回执整笔替换计酬人员/值勤时段
    (可核定为零), 财务按批次出单、按行回报到账/拒付; 更正只影响计酬,
    超额到账留本人待抵扣, 全部状态持久化、重启按原批次行号续办。
"""
import argparse
import datetime
import json
import re
import sqlite3
import sys
import threading
import traceback
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

sys.setrecursionlimit(10000)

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
CREATE TABLE IF NOT EXISTS reservations (           -- 团体预约(同一运营日)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  booking_no TEXT UNIQUE,                           -- 预约号 BK-0001, 老师凭此查询(插入后回填)
  teacher TEXT NOT NULL,                            -- 带队老师
  group_name TEXT,                                  -- 学校/团名(可选)
  status TEXT NOT NULL DEFAULT 'pending',           -- pending(待安排)|confirmed(已确认)|completed|cancelled|closed
  created_seq INTEGER,
  created_at TEXT NOT NULL,
  cancelled_at TEXT, cancel_reason TEXT,
  closed_at TEXT);
CREATE TABLE IF NOT EXISTS reservation_stations (   -- 一次预约按时间排列的各站
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  reservation_id INTEGER NOT NULL REFERENCES reservations(id),
  ord INTEGER NOT NULL,                             -- 时间顺序(0 起)
  name TEXT,                                        -- 站名(可选)
  floor TEXT NOT NULL, zone TEXT NOT NULL,          -- 本站固定展区(承诺项)
  slot TEXT NOT NULL,                               -- 原始 HH:MM-HH:MM 时段(承诺项)
  start_min INTEGER NOT NULL, end_min INTEGER NOT NULL,
  items_json TEXT NOT NULL,                         -- 本站同一展区同一时段的动作组
  candidates_json TEXT NOT NULL,                    -- 可到岗候选人志愿者名单
  status TEXT NOT NULL DEFAULT 'waiting',           -- waiting(未办)|done(已办)|cancelled|terminated
  plan_volunteer TEXT, plan_grant_id INTEGER, plan_root_id INTEGER,  -- 当前排班(可重排)
  volunteer TEXT, grant_id INTEGER, receipt_id INTEGER,             -- 实际到站确认
  confirmed_at TEXT, confirm_seq INTEGER,
  UNIQUE(reservation_id, ord));
CREATE INDEX IF NOT EXISTS idx_stations_res ON reservation_stations(reservation_id);
CREATE INDEX IF NOT EXISTS idx_stations_status ON reservation_stations(status);
-- 闭馆后核定与付款对账(只处理当前一个运营日; 更正只改计酬, 不动原回执/扣次/预约)
CREATE TABLE IF NOT EXISTS adjudications (            -- 每张回执至多一行: 当前生效的核定(整笔替换)
  receipt_id INTEGER PRIMARY KEY REFERENCES receipts(id),
  status TEXT NOT NULL,                               -- corrected(整笔替换) | zero(核定为零)
  entries_json TEXT NOT NULL,                         -- [{volunteer, intervals:[{start_min,end_min,slot}]}]
  reason TEXT, reason_by TEXT,
  version INTEGER NOT NULL,                           -- 同一回执可再次更正, 版本递增
  updated_seq INTEGER, updated_at TEXT);
CREATE TABLE IF NOT EXISTS adjudication_versions (   -- 历次核定留痕(当前行在 adjudications)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  receipt_id INTEGER NOT NULL REFERENCES receipts(id),
  version INTEGER NOT NULL, status TEXT NOT NULL, reason TEXT,
  entries_json TEXT NOT NULL, by TEXT,
  seq INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS payment_batches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_no TEXT UNIQUE NOT NULL,                      -- 财务自定批次号
  roster_json TEXT NOT NULL,                          -- 申请名单(去重保序), 重送比对用
  created_seq INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS payment_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id INTEGER NOT NULL REFERENCES payment_batches(id),
  line_no INTEGER NOT NULL,                           -- 批内固定编号, 重启不变
  volunteer TEXT NOT NULL,                            -- 收款人(出单后冻结)
  instructed_minutes INTEGER NOT NULL,                -- 指令分钟(出单时 核准−已到账, 为正)
  arrived_baseline_minutes INTEGER NOT NULL,          -- 出单时该人已到账分钟
  basis_json TEXT NOT NULL,                           -- 核定依据快照(回执/人员/时段)
  result TEXT NOT NULL DEFAULT 'in_flight',           -- in_flight | arrived | rejected
  result_seq INTEGER, result_at TEXT,
  created_seq INTEGER NOT NULL, created_at TEXT NOT NULL,
  UNIQUE(batch_id, line_no));
CREATE INDEX IF NOT EXISTS idx_lines_volunteer ON payment_lines(volunteer);
CREATE TABLE IF NOT EXISTS payment_reports (          -- 到账/拒付回报幂等留痕
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  line_id INTEGER NOT NULL REFERENCES payment_lines(id),
  result TEXT NOT NULL,
  seq INTEGER NOT NULL, created_at TEXT NOT NULL,
  UNIQUE(line_id, result));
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
    priority_ids = confirmed_reservation_ids()   # 操作前已确认预约优先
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
        repl = reconcile(priority_ids, reason="grant_created")
    return 201, {"grant_id": gid, "seq": seq, "grant": grant_detail(gid),
                 "schedule_replan": repl}


def op_delegate(gid, body):
    """分段转授: 子授权获得父授权有效范围的子集, 父授权随即只剩未委托部分。"""
    require_open()
    by = req_str(body, "by")
    to = req_str(body, "to")
    child_delegable = bool(body.get("delegable", False))
    items = norm_items(body.get("scope"))
    priority_ids = confirmed_reservation_ids()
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
        repl = reconcile(priority_ids, reason="grant_delegated")
    return 201, {"grant_id": cid, "seq": seq,
                 "child": grant_detail(cid), "parent": grant_detail(gid),
                 "schedule_replan": repl}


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
    priority_ids = confirmed_reservation_ids()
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
            repl = reconcile(priority_ids, reason="grant_revoked_partial")
            return 200, {"seq": seq, "grant": grant_detail(gid),
                         "parent": grant_detail(g["parent_id"]) if g["parent_id"] else None,
                         "schedule_replan": repl}
        revoked = _revoke_whole(gid, by)
        repl = reconcile(priority_ids, reason="grant_revoked_whole")
    return 200, {"revoked_grant_ids": revoked,
                 "grants": [grant_detail(g) for g in revoked],
                 "schedule_replan": repl}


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
        # 团体预约联动: 本次临时动作已真实占用志愿者/展区时段并扣次;
        # 若此后任何已确认预约的未办站无法整条兑现, 整个动作回滚拒绝。
        conf_stations = []
        for cr in DB.execute("SELECT id FROM reservations WHERE status='confirmed' ORDER BY id"):
            conf_stations += waiting_stations(cr["id"])
        plan = solve_plan(conf_stations)
        if plan is None:
            raise ApiError(409, "action_breaks_reservations",
                           "该临时动作的扣次/占用会使当前已确认团体预约无法全部兑现, 已拒绝",
                           {"reservations_at_risk": [
                               reservation_summary(DB.execute(
                                   "SELECT * FROM reservations WHERE id=?",
                                   (cr["id"],)).fetchone())
                               for cr in DB.execute(
                                   "SELECT id FROM reservations WHERE status='confirmed' ORDER BY id")]})
        persist_solution(plan, conf_stations)
        if conf_stations:
            log_event("schedule_replanned", {"reason": "adhoc_action",
                                              "action_receipt_id": rid,
                                              "planned_stations": len(conf_stations)})
    return 201, {"receipt_id": rid, "seq": seq, "receipt": get_receipt(rid),
                 "reservation_schedule_ok": True}


def op_rotate(name, body):
    """人员轮换: 收回该志愿者在指定 root 树下持有的授权(级联);
    仍拥有独立有效来源(其他授权树)的权限自动保留。"""
    require_open()
    root_ids = (body or {}).get("root_ids")
    if not isinstance(root_ids, list) or not root_ids:
        raise ApiError(400, "bad_field", "root_ids 必须是非空数组")
    by = (body or {}).get("by") or "museum-desk"
    priority_ids = confirmed_reservation_ids()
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
        repl = reconcile(priority_ids, reason="volunteer_rotate")
    return 200, {"seq": seq, "volunteer": name, "revoked_grant_ids": revoked,
                 "retained": retained,
                 "schedule_replan": repl,
                 "note": "保留的权限均来自未受影响的独立授权来源"}


def op_close():
    with tx():
        if is_open():
            DB.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('closed','1')")
            DB.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('closed_at',?)", (now(),))
            # 关馆终止所有剩余行程: 未办站一律 terminated, 已办站与回执保留可查
            cur_st = DB.execute(
                "UPDATE reservation_stations SET status='terminated' "
                "WHERE status='waiting'")
            terminated_stations = cur_st.rowcount
            cur_rv = DB.execute(
                "UPDATE reservations SET status='closed', closed_at=? "
                "WHERE status IN ('pending','confirmed')", (now(),))
            terminated_reservations = cur_rv.rowcount
            seq = log_event("museum_closed", {
                "terminated_reservations": terminated_reservations,
                "terminated_stations": terminated_stations})
            return 200, {"open": False, "seq": seq,
                         "terminated_reservations": terminated_reservations,
                         "terminated_stations": terminated_stations}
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

# ---------------------------------------------------------------- 团体预约

SLOT_RE = re.compile(r"^(\d{1,2}):([0-5]\d)-(\d{1,2}):([0-5]\d)$")


def parse_slot(slot):
    """HH:MM-HH:MM -> (start_min, end_min); 左闭右开分钟区间。"""
    if not isinstance(slot, str):
        raise ApiError(400, "bad_slot", "时段必须是 HH:MM-HH:MM 字符串")
    m = SLOT_RE.match(slot.strip())
    if not m:
        raise ApiError(400, "bad_slot", f"时段 {slot!r} 不是合法的 HH:MM-HH:MM")
    sh, sm, eh, em = (int(x) for x in m.groups())
    if sh > 23 or eh > 23:
        raise ApiError(400, "bad_slot", f"时段 {slot!r} 超出同一运营日")
    start, end = sh * 60 + sm, eh * 60 + em
    if start >= end:
        raise ApiError(400, "bad_slot", f"时段 {slot!r} 起点必须早于终点")
    return start, end


def try_parse_slot(slot):
    try:
        return parse_slot(slot)
    except ApiError:
        return None


def intervals_overlap(a, b):
    """左闭右开区间重叠判定: [a0,a1) 与 [b0,b1)。"""
    return a[0] < b[1] and b[0] < a[1]


def fmt_hhmm(mins):
    return f"{mins // 60:02d}:{mins % 60:02d}"


def confirmed_reservation_ids():
    return [r["id"] for r in DB.execute(
        "SELECT id FROM reservations WHERE status='confirmed' ORDER BY id")]


def waiting_stations(reservation_id):
    return DB.execute(
        "SELECT * FROM reservation_stations WHERE reservation_id=? AND status='waiting' ORDER BY ord",
        (reservation_id,)).fetchall()


def get_reservation_by_no(booking_no):
    r = DB.execute("SELECT * FROM reservations WHERE booking_no=?", (booking_no,)).fetchone()
    if not r:
        raise ApiError(404, "reservation_not_found", f"预约号 {booking_no} 不存在")
    return r


def station_item_tuples(st):
    return [(it["floor"], it["zone"], it["action"], it["slot"])
            for it in json.loads(st["items_json"])]


def load_hard_occupations():
    """所有已实际发生的占用: 已办站(实际志愿者/展区) + 原有临时动作回执。
    返回 volunteer -> [(start,end,kind,ref)] 与 (floor,zone) -> [...]。"""
    vol_blocks, zone_blocks = {}, {}
    for st in DB.execute("SELECT * FROM reservation_stations WHERE status='done'"):
        iv = (st["start_min"], st["end_min"])
        vol_blocks.setdefault(st["volunteer"], []).append((iv[0], iv[1], "station", st["id"]))
        zone_blocks.setdefault((st["floor"], st["zone"]), []).append(
            (iv[0], iv[1], "station", st["id"]))
    linked = {r["receipt_id"] for r in DB.execute(
        "SELECT receipt_id FROM reservation_stations WHERE receipt_id IS NOT NULL")}
    for rc in DB.execute("SELECT * FROM receipts ORDER BY id"):
        if rc["id"] in linked:
            continue  # 站回执的占用已由 done 站行表达
        for it in json.loads(rc["items_json"]):
            iv = try_parse_slot(it.get("slot"))
            if iv is None:
                continue
            vol_blocks.setdefault(rc["volunteer"], []).append(
                (iv[0], iv[1], "action", rc["id"]))
            zone_blocks.setdefault((it["floor"], it["zone"]), []).append(
                (iv[0], iv[1], "action", rc["id"]))
    return vol_blocks, zone_blocks


def station_options(st):
    """一个未办站的全部可行 (候选人, 当前完整覆盖的可用授权) 选项。
    单一授权必须完整覆盖本站整组动作(禁止拼接), 授权链须全部有效。"""
    cands = json.loads(st["candidates_json"])
    items = station_item_tuples(st)
    opts, seen = [], set()
    for v in cands:
        rows = DB.execute(
            "SELECT id FROM grants WHERE grantee=? AND status='active' ORDER BY id", (v,)).fetchall()
        for row in rows:
            gid = row["id"]
            if not is_usable(gid):
                continue
            eff = effective_scope(gid)
            if all(t in eff for t in items):
                key = (v, gid)
                if key in seen:
                    continue
                seen.add(key)
                opts.append({"volunteer": v, "grant_id": gid,
                             "root_id": get_grant(gid)["root_id"]})
    return opts


def solve_plan(stations):
    """在资源约束下为一组未办站求一份完整排班。
    约束: 每站一位候选人+一份完整覆盖授权; 同志愿者/同展区时段不重叠;
    已办站与临时动作是硬占用; 同 root 各站合用 root 剩余总次数(含已扣)。
    返回 {station_id: option}; 无解返回 None。"""
    if not stations:
        return {}
    vol_hard, zone_hard = load_hard_occupations()

    def zone_blocked(fz, iv):
        return any(iv[0] < e and s < iv[1] for s, e, *_ in zone_hard.get(fz, ()))

    # 展区冲突与分配无关, 先做静态判定(需求站 vs 已办/临时动作)
    for st in stations:
        if zone_blocked((st["floor"], st["zone"]), (st["start_min"], st["end_min"])):
            return None
    for i, a in enumerate(stations):
        for b in stations[i + 1:]:
            if (a["floor"], a["zone"]) == (b["floor"], b["zone"]) and intervals_overlap(
                    (a["start_min"], a["end_min"]), (b["start_min"], b["end_min"])):
                return None

    opts_by_id = {st["id"]: station_options(st) for st in stations}
    if any(not opts_by_id[st["id"]] for st in stations):
        return None

    roots = {o["root_id"] for os_ in opts_by_id.values() for o in os_}
    base_spent = {r: tree_spent(r) for r in roots}          # 已真实扣次(含已办站/临时动作)
    root_total = {r: get_grant(r)["total_count"] for r in roots}

    def vol_hard_blocked(v, iv):
        return any(iv[0] < e and s < iv[1] for s, e, *_ in vol_hard.get(v, ()))

    assignment, assigned_vol, proj = {}, [], {}
    remaining = list(stations)

    def live_options(st):
        iv = (st["start_min"], st["end_min"])
        out = []
        for o in opts_by_id[st["id"]]:
            v, r = o["volunteer"], o["root_id"]
            if vol_hard_blocked(v, iv):
                continue
            if any(av == v and iv[0] < ae and as_ < iv[1]
                   for av, as_, ae, _sid in assigned_vol):
                continue
            if base_spent[r] + proj.get(r, 0) + 1 > root_total[r]:
                continue
            out.append(o)
        return out

    def backtrack():
        if not remaining:
            return True
        best, best_opts = None, None
        for st in remaining:           # MRV: 优先安排当前可行选项最少的站
            fo = live_options(st)
            if not fo:
                return False
            if best is None or len(fo) < len(best_opts):
                best, best_opts = st, fo
                if len(fo) == 1:
                    break
        iv = (best["start_min"], best["end_min"])
        remaining.remove(best)
        for o in best_opts:
            assignment[best["id"]] = o
            assigned_vol.append((o["volunteer"], iv[0], iv[1], best["id"]))
            proj[o["root_id"]] = proj.get(o["root_id"], 0) + 1
            if backtrack():
                return True
            proj[o["root_id"]] -= 1
            assigned_vol.pop()
            del assignment[best["id"]]
        remaining.append(best)
        return False

    return dict(assignment) if backtrack() else None


def persist_solution(plan, stations):
    for st in stations:
        o = plan.get(st["id"])
        if o:
            DB.execute(
                "UPDATE reservation_stations SET plan_volunteer=?, plan_grant_id=?, plan_root_id=? "
                "WHERE id=?", (o["volunteer"], o["grant_id"], o["root_id"], st["id"]))


def reconcile(priority_ids, reason="change"):
    """恢复排班: 操作前已确认预约优先(按登记先后), 其余待安排预约按登记先后;
    逐个判断能否在保住本轮已接纳预约的情况下接纳整条剩余行程, 未办站允许整体重排;
    排不进的保留原号标为 pending, 后面的预约仍可接纳。"""
    rows = DB.execute(
        "SELECT * FROM reservations WHERE status IN ('confirmed','pending') ORDER BY id").fetchall()
    by_id = {r["id"]: r for r in rows}
    prio = [i for i in priority_ids if i in by_id]
    seen = set(prio)
    order = prio + [r["id"] for r in rows if r["id"] not in seen]

    cum_stations, sol, accepted, decisions = [], {}, [], []
    for rid in order:
        r = by_id[rid]
        sts = waiting_stations(rid)
        if not sts:
            DB.execute("UPDATE reservations SET status='completed' WHERE id=? "
                       "AND status IN ('confirmed','pending')", (rid,))
            decisions.append({"booking_no": r["booking_no"], "reservation_id": rid,
                               "decision": "completed"})
            continue
        trial = cum_stations + list(sts)
        trial_sol = solve_plan(trial)
        if trial_sol is not None:
            cum_stations, sol = trial, trial_sol
            accepted.append(rid)
            DB.execute("UPDATE reservations SET status='confirmed' WHERE id=?", (rid,))
            decisions.append({"booking_no": r["booking_no"], "reservation_id": rid,
                               "decision": "confirmed", "remaining_stations": len(sts)})
        else:
            DB.execute("UPDATE reservations SET status='pending' WHERE id=?", (rid,))
            DB.execute("UPDATE reservation_stations SET plan_volunteer=NULL, plan_grant_id=NULL, "
                       "plan_root_id=NULL WHERE reservation_id=? AND status='waiting'", (rid,))
            decisions.append({"booking_no": r["booking_no"], "reservation_id": rid,
                               "decision": "pending", "remaining_stations": len(sts),
                               "reason": "资源(志愿者/展区时段/授权次数)无法整条安排"})
    persist_solution(sol, cum_stations)
    seq = log_event("schedule_replanned", {
        "reason": reason, "priority_ids": priority_ids, "decisions": decisions,
        "confirmed_booking_nos": [by_id[i]["booking_no"] for i in accepted]})
    return {"seq": seq, "reason": reason, "decisions": decisions,
            "confirmed_booking_nos": [by_id[i]["booking_no"] for i in accepted]}


def station_view(st):
    d = {
        "id": st["id"], "order": st["ord"] + 1, "ord": st["ord"], "name": st["name"],
        "floor": st["floor"], "zone": st["zone"], "slot": st["slot"],
        "start": fmt_hhmm(st["start_min"]), "end": fmt_hhmm(st["end_min"]),
        "start_min": st["start_min"], "end_min": st["end_min"],
        "items": json.loads(st["items_json"]),
        "candidates": json.loads(st["candidates_json"]),
        "status": st["status"],
        "plan": None, "actual": None,
    }
    if st["plan_volunteer"]:
        d["plan"] = {"volunteer": st["plan_volunteer"], "grant_id": st["plan_grant_id"],
                     "root_id": st["plan_root_id"], "tentative": True,
                     "note": "当前排班建议; 到站确认时可按实指定, 之后全局重排"}
    if st["status"] == "done":
        d["actual"] = {"volunteer": st["volunteer"], "grant_id": st["grant_id"],
                       "receipt_id": st["receipt_id"], "confirmed_at": st["confirmed_at"],
                       "seq": st["confirm_seq"]}
    return d


def reservation_summary(r):
    done = DB.execute(
        "SELECT COUNT(*) AS c FROM reservation_stations WHERE reservation_id=? AND status='done'",
        (r["id"],)).fetchone()["c"]
    total = DB.execute(
        "SELECT COUNT(*) AS c FROM reservation_stations WHERE reservation_id=?",
        (r["id"],)).fetchone()["c"]
    nxt = DB.execute(
        "SELECT ord FROM reservation_stations WHERE reservation_id=? AND status='waiting' "
        "ORDER BY ord LIMIT 1", (r["id"],)).fetchone()
    return {"booking_no": r["booking_no"], "reservation_id": r["id"],
            "teacher": r["teacher"], "group_name": r["group_name"], "status": r["status"],
            "station_count": total, "done_count": done,
            "next_order": (nxt["ord"] + 1) if nxt else None,
            "created_at": r["created_at"]}


def reservation_detail(r):
    sts = DB.execute(
        "SELECT * FROM reservation_stations WHERE reservation_id=? ORDER BY ord",
        (r["id"],)).fetchall()
    stations = [station_view(st) for st in sts]
    next_station = next((v for v in stations if v["status"] == "waiting"), None)
    receipts = [get_receipt(st["receipt_id"]) for st in sts
                if st["status"] == "done" and st["receipt_id"]]
    return {
        "booking_no": r["booking_no"], "reservation_id": r["id"],
        "teacher": r["teacher"], "group_name": r["group_name"], "status": r["status"],
        "museum_open": is_open(), "created_at": r["created_at"],
        "cancelled_at": r["cancelled_at"], "cancel_reason": r["cancel_reason"],
        "closed_at": r["closed_at"],
        "station_count": len(stations),
        "itinerary": stations,
        "next_station": next_station,
        "can_checkin": r["status"] == "confirmed" and next_station is not None,
        "done_receipts": receipts,
        "promise": "馆方只承诺目录中的展区(floor/zone)与时段(slot); 未办站的志愿者与授权可重排",
    }


def op_create_reservation(body):
    """提交一条按时间排列的多站团体行程; 只有整条剩余行程能安排时才确认, 否则待安排。"""
    require_open()
    teacher = req_str(body, "teacher")
    gn = body.get("group_name")
    group_name = gn.strip() if isinstance(gn, str) and gn.strip() else None
    raw_stations = body.get("stations")
    if not isinstance(raw_stations, list) or not raw_stations:
        raise ApiError(400, "bad_stations", "stations 必须是非空数组(按时间排列的多站行程)")
    priority_ids = confirmed_reservation_ids()
    parsed = []
    for idx, rs in enumerate(raw_stations):
        if not isinstance(rs, dict):
            raise ApiError(400, "bad_station", f"stations[{idx}] 必须是对象")
        items = norm_items(rs.get("items"), field=f"stations[{idx}].items")
        zones = {(t[0], t[1]) for t in items}
        slots = {t[3] for t in items}
        if len(zones) != 1:
            raise ApiError(400, "station_mixed_zone",
                           f"第 {idx + 1} 站的动作必须属于同一展区(楼层+分区)",
                           {"zones": sorted(zones)})
        if len(slots) != 1:
            raise ApiError(400, "station_mixed_slot",
                           f"第 {idx + 1} 站的动作必须使用同一时段", {"slots": sorted(slots)})
        floor, zone = next(iter(zones))
        slot = next(iter(slots))
        s_min, e_min = parse_slot(slot)
        missing_cat = [t for t in items if not DB.execute(
            "SELECT 1 FROM catalog WHERE floor=? AND zone=? AND action=? AND slot=?", t).fetchone()]
        if missing_cat:
            raise ApiError(409, "not_in_catalog",
                           f"第 {idx + 1} 站选用的动作必须存在于现有目录",
                           {"items": sorted_items(missing_cat)})
        cands = rs.get("candidates")
        if not isinstance(cands, list):
            cands = rs.get("volunteers", rs.get("candidate_volunteers"))
        if not isinstance(cands, list) or not cands or not all(
                isinstance(c, str) and c.strip() for c in cands):
            raise ApiError(400, "bad_candidates",
                           f"第 {idx + 1} 站必须列出可到岗志愿者 candidates(非空字符串数组)")
        cands = list(dict.fromkeys(c.strip() for c in cands))
        nm = rs.get("name")
        name = nm.strip() if isinstance(nm, str) and nm.strip() else f"{zone} {slot}"
        parsed.append({"name": name, "floor": floor, "zone": zone, "slot": slot,
                       "s": s_min, "e": e_min, "items": items, "cands": cands})
    parsed.sort(key=lambda x: (x["s"], x["e"]))   # 按时间确定站序
    for i in range(len(parsed)):
        for j in range(i + 1, len(parsed)):
            if intervals_overlap((parsed[i]["s"], parsed[i]["e"]),
                                 (parsed[j]["s"], parsed[j]["e"])):
                raise ApiError(400, "group_station_overlap",
                               "同一预约内各站时段不得重叠(按左闭右开分钟区间)",
                               {"stations": [
                                   {"name": parsed[i]["name"], "slot": parsed[i]["slot"]},
                                   {"name": parsed[j]["name"], "slot": parsed[j]["slot"]}]})
    with tx():
        cur = DB.execute(
            "INSERT INTO reservations(booking_no,teacher,group_name,status,created_at)"
            " VALUES(NULL,?,?, 'pending', ?)", (teacher, group_name, now()))
        rid = cur.lastrowid
        booking_no = f"BK-{rid:04d}"
        DB.execute("UPDATE reservations SET booking_no=? WHERE id=?", (booking_no, rid))
        for ord_, st in enumerate(parsed):
            DB.execute(
                "INSERT INTO reservation_stations(reservation_id,ord,name,floor,zone,slot,"
                "start_min,end_min,items_json,candidates_json,status)"
                " VALUES(?,?,?,?,?,?,?,?,?,?, 'waiting')",
                (rid, ord_, st["name"], st["floor"], st["zone"], st["slot"],
                 st["s"], st["e"], json.dumps(sorted_items(st["items"]), ensure_ascii=False),
                 json.dumps(st["cands"], ensure_ascii=False)))
        seq = log_event("reservation_submitted", {
            "booking_no": booking_no, "teacher": teacher, "group_name": group_name,
            "station_count": len(parsed),
            "stations": [{"order": i + 1, "name": s["name"], "floor": s["floor"], "zone": s["zone"],
                          "slot": s["slot"], "items": sorted_items(s["items"]),
                          "candidates": s["cands"]} for i, s in enumerate(parsed)]})
        repl = reconcile(priority_ids, reason="reservation_submitted")
        detail = reservation_detail(DB.execute(
            "SELECT * FROM reservations WHERE id=?", (rid,)).fetchone())
    return 201, {"reservation": detail, "seq": seq, "reconcile": repl,
                 "scheduling_status": detail["status"],
                 "message": ("预约已确认, 请凭预约号到站办理" if detail["status"] == "confirmed"
                             else "已登记原预约号; 当前资源排不开, 标记为待安排, 资源变化后自动恢复排班")}


def op_list_reservations(q):
    status = q.get("status", [None])[0]
    sql, args = "SELECT * FROM reservations", []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY id"
    rows = DB.execute(sql, args).fetchall()
    return 200, {"reservations": [reservation_summary(r) for r in rows]}


def op_get_reservation(booking_no):
    r = get_reservation_by_no(booking_no)
    return 200, reservation_detail(r)


def op_cancel_reservation(booking_no, body):
    """取消只终止剩余(未办)行程; 已办站与回执不受影响, 随后按优先级恢复排班。"""
    reason = (body or {}).get("reason")
    reason = reason.strip() if isinstance(reason, str) and reason.strip() else None
    with tx():
        r = get_reservation_by_no(booking_no)
        if r["status"] == "cancelled":
            return 200, {"reservation": reservation_detail(r), "already_cancelled": True}
        if r["status"] == "completed":
            return 200, {"reservation": reservation_detail(r), "already_completed": True,
                         "terminated_stations": 0}
        require_open()
        priority_ids = confirmed_reservation_ids()
        DB.execute("UPDATE reservations SET status='cancelled', cancelled_at=?, cancel_reason=? WHERE id=?",
                   (now(), reason, r["id"]))
        cur = DB.execute(
            "UPDATE reservation_stations SET status='cancelled' "
            "WHERE reservation_id=? AND status='waiting'", (r["id"],))
        terminated = cur.rowcount
        by = (body or {}).get("by") or r["teacher"]
        seq = log_event("reservation_cancelled", {
            "booking_no": booking_no, "by": by, "reason": reason,
            "terminated_stations": terminated})
        repl = reconcile(priority_ids, reason="reservation_cancelled")
        detail = reservation_detail(DB.execute(
            "SELECT * FROM reservations WHERE id=?", (r["id"],)).fetchone())
    return 200, {"reservation": detail, "seq": seq,
                 "terminated_stations": terminated, "reconcile": repl}


def op_station_checkin(booking_no, body, path_order=None):
    """下一站到站确认: 指定本站候选志愿者与其当前完整覆盖授权;
    本次占用+扣次后仍须能兑现全部已确认预约的剩余行程与本团余下各站。
    已办站用原人员/授权重试 -> 返回原回执且不再扣次(收权/取消/关馆后亦然)。"""
    body = body or {}
    with tx():
        r = get_reservation_by_no(booking_no)
        want_order = path_order
        if want_order is None:
            want_order = body.get("order", body.get("ord"))
        if want_order is not None and (not isinstance(want_order, int)
                                       or isinstance(want_order, bool) or want_order < 1):
            raise ApiError(400, "bad_order", "站序号 order 必须是从 1 开始的整数")

        # 定位目标站: 显式 order 优先; 否则取下一个未办站
        target = None
        if want_order is not None:
            target = DB.execute(
                "SELECT * FROM reservation_stations WHERE reservation_id=? AND ord=?",
                (r["id"], want_order - 1)).fetchone()
            if target is None:
                raise ApiError(404, "station_not_found",
                               f"预约 {booking_no} 没有第 {want_order} 站")
        else:
            target = waiting_stations(r["id"])[0] if waiting_stations(r["id"]) else None
            if target is None:
                target = DB.execute(
                    "SELECT * FROM reservation_stations WHERE reservation_id=? ORDER BY ord DESC LIMIT 1",
                    (r["id"],)).fetchone()

        # 幂等重试: 目标站已办 -> 原人员+原授权一致则返回原回执, 不扣次、不看馆态
        if target is not None and target["status"] == "done":
            try:
                rv = req_str(body, "volunteer")
                gv = req_int(body, "grant_id")
            except ApiError:
                rv, gv = target["volunteer"], target["grant_id"]
            if rv == target["volunteer"] and gv == target["grant_id"]:
                receipt = get_receipt(target["receipt_id"])
                return 200, {"receipt_id": target["receipt_id"],
                              "seq": receipt["seq"], "receipt": receipt,
                              "station": station_view(target),
                              "reservation": reservation_detail(r),
                              "idempotent": True,
                              "message": "该站已办结, 返回原回执, 未再次扣次"}
            raise ApiError(409, "station_already_done",
                           "该站已办结; 请以原志愿者与原授权重试以取回原回执",
                           {"original": {"volunteer": target["volunteer"],
                                         "grant_id": target["grant_id"],
                                         "receipt_id": target["receipt_id"]}})

        # 以下为新确认: 馆必须开放、预约必须已确认、目标必须是下一站
        require_open()
        if r["status"] != "confirmed":
            raise ApiError(409, "reservation_not_confirmed",
                           f"预约 {booking_no} 当前为 {r['status']} 状态; "
                           "只有已确认预约的下一站可到站确认",
                           {"status": r["status"]})
        nxt = waiting_stations(r["id"])[0]
        if target["id"] != nxt["id"]:
            raise ApiError(409, "not_next_station",
                           "只有按时间顺序的下一个未办站可到站确认",
                           {"next_order": nxt["ord"] + 1,
                            "requested_order": target["ord"] + 1})

        volunteer = req_str(body, "volunteer")
        gid = req_int(body, "grant_id")
        candidates = json.loads(target["candidates_json"])
        if volunteer not in candidates:
            raise ApiError(403, "not_candidate",
                           f"志愿者 {volunteer} 不在本站可到岗候选人名单中",
                           {"candidates": candidates})
        g = get_grant(gid)
        if g["grantee"] != volunteer:
            raise ApiError(403, "not_holder", "该授权不属于此志愿者",
                           {"holder": g["grantee"]})
        if not is_usable(gid):
            raise ApiError(409, "grant_inactive",
                           "来源授权不可用(已收回或上游已收回)", {"chain": chain_view(gid)})
        eff = effective_scope(gid)
        items = station_item_tuples(target)
        missing = [t for t in items if t not in eff]
        if missing:
            raise ApiError(409, "incomplete_source",
                           "指定授权未完整覆盖本站整组动作; 不允许拼接多份授权",
                           {"missing": sorted_items(missing),
                            "missing_coverage": covering_grants(volunteer, missing)})
        remaining = pool_remaining(g["root_id"])
        if remaining < 1:
            raise ApiError(409, "count_exhausted", "该授权树的总次数已用完",
                           {"root_id": g["root_id"],
                            "total": get_grant(g["root_id"])["total_count"]})

        # 扣次 + 生成原有动作回执(与 /actions 同构) + 站落为已办
        DB.execute("UPDATE grants SET spent_count = spent_count + 1 WHERE id=?", (gid,))
        spent_after = g["spent_count"] + 1
        remaining_after = remaining - 1
        seq = log_event("station_checked_in", {
            "booking_no": r["booking_no"], "station_id": target["id"],
            "order": target["ord"] + 1, "volunteer": volunteer, "grant_id": gid,
            "root_id": g["root_id"], "items": sorted_items(items)})
        cur = DB.execute(
            "INSERT INTO receipts(grant_id, root_id, volunteer, items_json,"
            " scope_snapshot_json, chain_json, pool_remaining_after,"
            " grant_spent_after, seq, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (gid, g["root_id"], volunteer,
             json.dumps(sorted_items(items), ensure_ascii=False),
             json.dumps(sorted_items(eff), ensure_ascii=False),
             json.dumps(chain_view(gid), ensure_ascii=False),
             remaining_after, spent_after, seq, now()))
        rid_rcpt = cur.lastrowid
        DB.execute(
            "UPDATE reservation_stations SET status='done', volunteer=?, grant_id=?, "
            "receipt_id=?, confirmed_at=?, confirm_seq=? WHERE id=?",
            (volunteer, gid, rid_rcpt, now(), seq, target["id"]))

        # 全局兑现闸门: 扣次与本次占用后, 所有已确认预约的未办站必须仍能整条安排
        conf_ids = confirmed_reservation_ids()
        conf_stations = []
        for crid in conf_ids:
            conf_stations += waiting_stations(crid)
        gate_plan = solve_plan(conf_stations)
        if gate_plan is None:
            raise ApiError(409, "checkin_breaks_schedule",
                           "本次确认指定的人员/授权与扣次会使其他已确认预约或本团余下各站"
                           "无法兑现, 本次到站确认已拒绝(事务回滚, 未扣次)",
                           {"booking_no": booking_no, "station_order": target["ord"] + 1})
        # 通过后按统一规则恢复排班(含待安排预约的晋升尝试)并落盘
        repl = reconcile(conf_ids, reason="station_checked_in")
        st_done = DB.execute("SELECT * FROM reservation_stations WHERE id=?",
                             (target["id"],)).fetchone()
        r_now = DB.execute("SELECT * FROM reservations WHERE id=?", (r["id"],)).fetchone()
    return 201, {"receipt_id": rid_rcpt, "seq": seq,
                 "receipt": get_receipt(rid_rcpt),
                 "station": station_view(st_done),
                 "reservation": reservation_detail(r_now),
                 "reconcile": repl, "idempotent": False}


def op_schedule():
    """馆务排班: 现场求解一份能兑现当前所有已确认预约的排班(未办站可重排)。"""
    conf = DB.execute(
        "SELECT * FROM reservations WHERE status='confirmed' ORDER BY id").fetchall()
    waiting = []
    for r in conf:
        waiting += waiting_stations(r["id"])
    sol = solve_plan(waiting) if waiting else {}
    schedule = []
    for r in conf:
        sts = DB.execute(
            "SELECT * FROM reservation_stations WHERE reservation_id=? ORDER BY ord",
            (r["id"],)).fetchall()
        stations = []
        for st in sts:
            v = station_view(st)
            if st["status"] == "waiting" and sol is not None and st["id"] in sol:
                o = sol[st["id"]]
                v["plan"] = {"volunteer": o["volunteer"], "grant_id": o["grant_id"],
                             "root_id": o["root_id"], "tentative": True,
                             "source": "current_solver"}
            stations.append(v)
        schedule.append({"booking_no": r["booking_no"], "teacher": r["teacher"],
                         "group_name": r["group_name"], "status": r["status"],
                         "station_count": len(stations), "stations": stations})
    pending = [reservation_summary(r) for r in DB.execute(
        "SELECT * FROM reservations WHERE status='pending' ORDER BY id")]
    cancelled = [reservation_summary(r) for r in DB.execute(
        "SELECT * FROM reservations WHERE status IN ('cancelled','closed','completed') ORDER BY id")]
    return 200, {"museum_open": is_open(), "generated_at": now(),
                 "feasible": sol is not None,
                 "confirmed_reservation_count": len(conf),
                 "pending_reservation_count": len(pending),
                 "schedule": schedule, "pending": pending, "history": cancelled,
                 "note": "本排班保证所有已确认预约的未办站可由一位候选人凭一份完整覆盖授权兑现; "
                         "到站确认以实际指定为准, 之后自动重排"}


# ---------------------------------------------------------------- 闭馆后核定与付款对账
#
# 规则要点(只处理当前一个运营日):
#   * 回执(临时动作与已办站同一套)默认按"原志愿者 + 各条目可解析 slot 的分钟并集"计酬,
#     无法解析的条目不计分钟。
#   * 馆务按回执号整笔替换计酬人员与各人的实际值勤时段(可核定为零); 仅影响计酬,
#     原动作回执、授权扣次与预约历史原样保留。左闭右开分钟区间; 核定的每一分钟都须
#     落在回执原有可计时段内, 同一回执的同一分钟只能归一人。
#   * 一个人被多张回执覆盖的同一分钟只计一次(核准 = 各回执核定分钟的并集)。
#   * 财务按自定批次号 + 志愿者名单出单: 指令分钟 = 当前核准 − 已到账, 必须为正;
#     该人有在途指令则整批拒绝; 同批次号同名单重送取回原单, 名单变化冲突。
#   * 到账/拒付按行回报, 同批可分次乱序; 同行重复同结果只生效一次, 已定结果不可改报。
#   * 更正可发生在在途/到账之后: 到账仍按原指令的收款人/分钟确认; 拒付解除在途占用,
#     下次出单按最新核定重算。已到账超出当前核准的部分留在原收款人名下待后续抵扣,
#     不抵其他人的应得。
#   * 所有写路径与原有操作共用全局锁 + BEGIN IMMEDIATE, 状态全部落 SQLite, 重启续办。

PAY_RESULTS = ("arrived", "rejected")


def merge_intervals(ivs):
    """合并左闭右开分钟区间, 返回不重叠且有序的 [(start,end), ...]。"""
    out = []
    for s, e in sorted(ivs):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def interval_view(s, e):
    return {"start_min": s, "end_min": e, "minutes": e - s,
            "slot": f"{fmt_hhmm(s)}-{fmt_hhmm(e)}"}


def receipt_row(rid):
    r = DB.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    if not r:
        raise ApiError(404, "receipt_not_found", f"回执 {rid} 不存在")
    return r


def receipt_parsable_union(rid):
    """回执各条目中可解析 slot 的分钟并集, 以及无法解析(不计分钟)的条目。"""
    r = receipt_row(rid)
    ivs, unparsable = [], []
    for it in json.loads(r["items_json"]):
        iv = try_parse_slot(it.get("slot"))
        if iv is None:
            unparsable.append(it)
        else:
            ivs.append(iv)
    return merge_intervals(ivs), unparsable


def entries_from_intervals(volunteer, ivs):
    return [{"volunteer": volunteer,
             "intervals": [interval_view(s, e) for s, e in merge_intervals(ivs)]}]


def effective_entries(rid):
    """该回执当前生效的计酬条目。
    返回 (entries, unparsable_items): 未核定时取默认(原志愿者+可解析并集)。"""
    _, unparsable = receipt_parsable_union(rid)
    row = DB.execute("SELECT * FROM adjudications WHERE receipt_id=?", (rid,)).fetchone()
    if row:
        return json.loads(row["entries_json"]), unparsable
    ivs, unparsable = receipt_parsable_union(rid)
    return entries_from_intervals(receipt_row(rid)["volunteer"], ivs), unparsable


def entries_minute_sets(entries):
    """entries -> {volunteer: set(minutes)}, 同时把各人区间合并。"""
    out = {}
    for e in entries:
        mins = out.setdefault(e["volunteer"], set())
        for iv in e["intervals"]:
            mins.update(range(iv["start_min"], iv["end_min"]))
    return out


def adjudication_view(rid):
    r = receipt_row(rid)
    ivs, unparsable = receipt_parsable_union(rid)
    default_entries = entries_from_intervals(r["volunteer"], ivs)
    row = DB.execute("SELECT * FROM adjudications WHERE receipt_id=?", (rid,)).fetchone()
    versions = [{"version": x["version"], "status": x["status"], "reason": x["reason"],
                 "entries": json.loads(x["entries_json"]), "by": x["by"],
                 "seq": x["seq"], "created_at": x["created_at"]}
                for x in DB.execute(
                    "SELECT * FROM adjudication_versions WHERE receipt_id=? ORDER BY version",
                    (rid,)).fetchall()]
    if row:
        entries = json.loads(row["entries_json"])
        current = {"mode": "adjudicated", "status": row["status"],
                   "version": row["version"], "reason": row["reason"],
                   "by": row["reason_by"], "seq": row["updated_seq"],
                   "at": row["updated_at"]}
    else:
        entries = default_entries
        current = {"mode": "default",
                   "note": "未经馆务核定, 按原志愿者与可解析时段并集默认计酬"}
    return {
        "receipt_id": rid,
        "original_volunteer": r["volunteer"],
        "original_payable_intervals": [interval_view(s, e) for s, e in ivs],
        "unparseable_items": unparsable,
        "unparseable_note": "格式无法解析的条目不计分钟" if unparsable else None,
        "default_entries": default_entries,
        "current": current,
        "entries": entries,
        "payable_minutes": sum(len(m) for m in entries_minute_sets(entries).values()),
        "version_history": versions,
    }


def parse_correction_entries(raw):
    """解析馆务更正里的人员时段: [{volunteer, intervals:["HH:MM-HH:MM" 或 {start_min,end_min}]}]。"""
    if not isinstance(raw, list):
        raise ApiError(400, "bad_entries", "entries 必须是数组(空数组表示核定为零)")
    out = []
    for idx, e in enumerate(raw):
        if not isinstance(e, dict):
            raise ApiError(400, "bad_entry", f"entries[{idx}] 必须是对象")
        volunteer = e.get("volunteer")
        if not isinstance(volunteer, str) or not volunteer.strip():
            raise ApiError(400, "bad_entry", f"entries[{idx}].volunteer 必须是非空字符串")
        raw_ivs = e.get("intervals")
        if not isinstance(raw_ivs, list) or not raw_ivs:
            raise ApiError(400, "bad_intervals",
                           f"entries[{idx}].intervals 必须是非空数组; 核定为零请传空 entries 或 zero=true")
        ivs = []
        for j, iv in enumerate(raw_ivs):
            if isinstance(iv, str):
                s, e2 = parse_slot(iv)
            elif isinstance(iv, dict) and isinstance(iv.get("start_min"), int) \
                    and isinstance(iv.get("end_min"), int):
                s, e2 = iv["start_min"], iv["end_min"]
                if not (0 <= s < e2 <= 24 * 60):
                    raise ApiError(400, "bad_interval",
                                   f"entries[{idx}].intervals[{j}] 分钟区间非法(需 0<=start<end<=1440)")
            else:
                raise ApiError(400, "bad_interval",
                               f"entries[{idx}].intervals[{j}] 需为 HH:MM-HH:MM 字符串或"
                               " {start_min,end_min} 对象")
            ivs.append((s, e2))
        out.append({"volunteer": volunteer.strip(),
                    "intervals": [interval_view(s, e2) for s, e2 in merge_intervals(ivs)]})
    return out


def op_adjudicate(rid, body):
    """馆务按回执号整笔替换计酬人员与各人实际值勤时段(可核定为零), 注明原因。"""
    body = body or {}
    by = req_str(body, "by")
    reason = body.get("reason")
    reason = reason.strip() if isinstance(reason, str) and reason.strip() else None
    zero = bool(body.get("zero", False))
    r = receipt_row(rid)
    orig_ivs, _ = receipt_parsable_union(rid)
    orig_minutes = set()
    for s, e in orig_ivs:
        orig_minutes.update(range(s, e))
    if zero:
        if "entries" in body and body["entries"]:
            raise ApiError(400, "bad_entries", "zero=true 表示核定为零, 不能同时给出非空 entries")
        entries = []
    else:
        entries = parse_correction_entries(body.get("entries", []))
    # 规则校验: 每分钟落在回执原有可计时段内; 同一回执同一分钟只能归一人
    assigned, bad_outside, conflicts = {}, [], set()
    for e in entries:
        for iv in e["intervals"]:
            for m in range(iv["start_min"], iv["end_min"]):
                if m not in orig_minutes:
                    bad_outside.append(m)
                if m in assigned and assigned[m] != e["volunteer"]:
                    conflicts.add(m)
                assigned[m] = e["volunteer"]
    if bad_outside:
        ms = sorted(set(bad_outside))
        raise ApiError(409, "minutes_outside_receipt",
                       "核定的每一分钟都必须落在该回执原有的可计时段内",
                       {"outside_minutes": [{"minute": m, "slot": f"{fmt_hhmm(m)}-{fmt_hhmm(m + 1)}"}
                                            for m in ms[:20]],
                        "original_intervals": [interval_view(s, e) for s, e in orig_ivs]})
    if conflicts:
        ms = sorted(conflicts)
        raise ApiError(409, "minute_double_assigned",
                       "同一张回执的同一分钟只能归给一个人",
                       {"conflict_minutes": [{"minute": m, "slot": f"{fmt_hhmm(m)}-{fmt_hhmm(m + 1)}",
                                              "volunteers": sorted(
                                                  {e["volunteer"] for e in entries
                                                   for iv in e["intervals"]
                                                   if iv["start_min"] <= m < iv["end_min"]})}
                                             for m in ms[:20]]})
    total = sum(len(m) for m in entries_minute_sets(entries).values())
    status = "zero" if total == 0 else "corrected"
    with tx():
        prev = DB.execute("SELECT version FROM adjudications WHERE receipt_id=?", (rid,)).fetchone()
        version = (prev["version"] + 1) if prev else 1
        seq = log_event("receipt_adjudicated", {
            "receipt_id": rid, "version": version, "status": status, "by": by,
            "reason": reason, "original_volunteer": r["volunteer"],
            "entries": entries, "payable_minutes": total,
            "note": "仅更正计酬; 原动作回执、授权扣次与预约历史保持原样"})
        ts = now()
        payload = json.dumps(entries, ensure_ascii=False)
        DB.execute(
            "INSERT INTO adjudications(receipt_id,status,entries_json,reason,reason_by,"
            "version,updated_seq,updated_at) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(receipt_id) DO UPDATE SET status=excluded.status,"
            " entries_json=excluded.entries_json, reason=excluded.reason,"
            " reason_by=excluded.reason_by, version=excluded.version,"
            " updated_seq=excluded.updated_seq, updated_at=excluded.updated_at",
            (rid, status, payload, reason, by, version, seq, ts))
        DB.execute(
            "INSERT INTO adjudication_versions(receipt_id,version,status,reason,"
            "entries_json,by,seq,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (rid, version, status, reason, payload, by, seq, ts))
    return 200, {"receipt_id": rid, "version": version, "seq": seq,
                 "adjudication": adjudication_view(rid)}


def approved_minutes_by_volunteer():
    """当前核准: 全部回执当前生效核定条目的分钟并集(同人多张回执的同一分钟只计一次)。"""
    out = {}
    for r in DB.execute("SELECT id FROM receipts ORDER BY id"):
        entries, _ = effective_entries(r["id"])
        for v, mins in entries_minute_sets(entries).items():
            out.setdefault(v, set()).update(mins)
    return out


def payment_totals():
    """按人汇总在途与已到账(到账按原指令的收款人与分钟确认, 不随后续更正改变)。"""
    inflight, arrived = {}, {}
    for ln in DB.execute("SELECT * FROM payment_lines ORDER BY id"):
        if ln["result"] == "in_flight":
            inflight[ln["volunteer"]] = inflight.get(ln["volunteer"], 0) + ln["instructed_minutes"]
        elif ln["result"] == "arrived":
            arrived[ln["volunteer"]] = arrived.get(ln["volunteer"], 0) + ln["instructed_minutes"]
    return inflight, arrived


def volunteer_ledger_row(v, approved, inflight, arrived):
    ap = len(approved.get(v, ()))
    inf, arr = inflight.get(v, 0), arrived.get(v, 0)
    # 已到账超过当前核准的部分留在原收款人名下待后续应得抵扣
    pending_offset = max(0, arr - ap)
    available = max(0, ap - arr)
    return {
        "volunteer": v,
        "approved_minutes": ap,
        "in_flight_minutes": inf,
        "arrived_minutes": arr,
        "now_payable_minutes": available,
        "pending_offset_minutes": pending_offset,
        "has_in_flight": inf > 0,
        "can_issue": inf == 0 and available > 0,
        "note": ("已到账超出当前核准, 超额部分待后续应得抵扣" if pending_offset else None),
    }


def all_volunteer_names(approved, inflight, arrived):
    names = set(approved) | set(inflight) | set(arrived)
    # 历史上被核定过、当前核准为 0(如核定为零/全部时段改归他人)的收款人也要出现
    for rid, in DB.execute("SELECT DISTINCT receipt_id FROM adjudications"):
        entries, _ = effective_entries(rid)
        names.update(e["volunteer"] for e in entries)
    return sorted(names)


def op_volunteer_ledger(name=None):
    approved = approved_minutes_by_volunteer()
    inflight, arrived = payment_totals()
    if name is not None:
        if name not in all_volunteer_names(approved, inflight, arrived):
            raise ApiError(404, "volunteer_not_found",
                           f"志愿者 {name} 没有任何核定/付款记录")
        return 200, volunteer_ledger_row(name, approved, inflight, arrived)
    rows = [volunteer_ledger_row(v, approved, inflight, arrived)
            for v in all_volunteer_names(approved, inflight, arrived)]
    return 200, {"volunteers": rows,
                 "note": "核准=各回执当前核定分钟并集; 可出单=无在途且(核准−已到账)>0; "
                         "待抵扣=已到账超出当前核准、留在本人名下的部分"}


def basis_for(volunteer):
    """出单当时该收款人的核定依据: 每张回执当前生效的人员与时段。"""
    out = []
    for r in DB.execute("SELECT id FROM receipts ORDER BY id"):
        rid = r["id"]
        entries, unparsable = effective_entries(rid)
        mine = next((e for e in entries if e["volunteer"] == volunteer), None)
        if not mine:
            continue
        adj = DB.execute("SELECT status,version FROM adjudications WHERE receipt_id=?",
                         (rid,)).fetchone()
        minutes = 0
        for iv in mine["intervals"]:
            minutes += iv["end_min"] - iv["start_min"]
        out.append({"receipt_id": rid,
                    "adjudication_status": adj["status"] if adj else "default",
                    "adjudication_version": adj["version"] if adj else 0,
                    "volunteer": volunteer,
                    "intervals": mine["intervals"],
                    "receipt_minutes_before_cross_receipt_union": minutes,
                    "unparseable_items_ignored": unparsable})
    return out


def op_create_payment_batch(body):
    """财务用自定批次号和志愿者名单申请付款; 任一人不能出单则整批拒绝(不产生任何行)。"""
    batch_no = req_str(body, "batch_no")
    raw = body.get("volunteers")
    if not isinstance(raw, list) or not raw or not all(
            isinstance(x, str) and x.strip() for x in raw):
        raise ApiError(400, "bad_volunteers", "volunteers 必须是非空字符串数组")
    roster = list(dict.fromkeys(x.strip() for x in raw))
    with tx():
        existing = DB.execute("SELECT * FROM payment_batches WHERE batch_no=?",
                              (batch_no,)).fetchone()
        if existing:
            old_roster = json.loads(existing["roster_json"])
            if old_roster != roster:
                raise ApiError(409, "batch_no_conflict",
                               "批次号已存在且名单不同; 相同批次号与相同名单重送可取回原单",
                               {"batch_no": batch_no, "existing_roster": old_roster,
                                "submitted_roster": roster})
            bid = existing["id"]
            lines = DB.execute("SELECT * FROM payment_lines WHERE batch_id=? ORDER BY line_no",
                               (bid,)).fetchall()
            return 200, {"idempotent": True, "batch": batch_view(bid, existing, lines),
                         "message": "相同批次号与相同名单重送, 取回原付款单"}
        approved = approved_minutes_by_volunteer()
        inflight, arrived = payment_totals()
        rejected = []
        for v in roster:
            row = volunteer_ledger_row(v, approved, inflight, arrived)
            if row["has_in_flight"]:
                rejected.append({"volunteer": v, "reason": "in_flight",
                                 "detail": "该志愿者有在途指令, 不能再为其出单",
                                 "in_flight_minutes": row["in_flight_minutes"]})
            elif row["now_payable_minutes"] <= 0:
                rejected.append({"volunteer": v, "reason": "non_positive_instruction",
                                 "detail": "指令分钟=当前核准−已到账, 必须为正",
                                 "approved_minutes": row["approved_minutes"],
                                 "arrived_minutes": row["arrived_minutes"],
                                 "pending_offset_minutes": row["pending_offset_minutes"]})
        if rejected:
            raise ApiError(409, "batch_rejected",
                           "名单中有人不能出单, 整批拒绝(未生成任何付款行)",
                           {"batch_no": batch_no, "rejected": rejected})
        seq = log_event("payment_batch_created", {"batch_no": batch_no, "roster": roster})
        ts = now()
        cur = DB.execute(
            "INSERT INTO payment_batches(batch_no,roster_json,created_seq,created_at)"
            " VALUES(?,?,?,?)", (batch_no, json.dumps(roster, ensure_ascii=False), seq, ts))
        bid = cur.lastrowid
        made = []
        for line_no, v in enumerate(roster, start=1):
            instructed = len(approved[v]) - arrived.get(v, 0)
            baseline = arrived.get(v, 0)
            basis = basis_for(v)
            lcur = DB.execute(
                "INSERT INTO payment_lines(batch_id,line_no,volunteer,instructed_minutes,"
                "arrived_baseline_minutes,basis_json,result,created_seq,created_at)"
                " VALUES(?,?,?,?,?,?,'in_flight',?,?)",
                (bid, line_no, v, instructed, baseline,
                 json.dumps(basis, ensure_ascii=False), seq, ts))
            made.append({"line_no": line_no, "line_id": lcur.lastrowid,
                         "volunteer": v, "instructed_minutes": instructed})
    return 201, {"idempotent": False, "batch_no": batch_no, "seq": seq,
                 "batch": op_get_payment_batch(batch_no)[1], "lines": made}


def line_view(ln):
    return {
        "line_id": ln["id"], "line_no": ln["line_no"],
        "volunteer": ln["volunteer"],
        "instructed_minutes": ln["instructed_minutes"],
        "arrived_baseline_minutes": ln["arrived_baseline_minutes"],
        "result": ln["result"],
        "result_seq": ln["result_seq"], "result_at": ln["result_at"],
        "created_seq": ln["created_seq"], "created_at": ln["created_at"],
        "basis": json.loads(ln["basis_json"]),
    }


def batch_view(bid, b=None, lines=None):
    if b is None:
        b = DB.execute("SELECT * FROM payment_batches WHERE id=?", (bid,)).fetchone()
    if lines is None:
        lines = DB.execute("SELECT * FROM payment_lines WHERE batch_id=? ORDER BY line_no",
                           (bid,)).fetchall()
    line_views = [line_view(x) for x in lines]
    settled = all(x["result"] != "in_flight" for x in lines)
    return {
        "batch_id": bid, "batch_no": b["batch_no"],
        "roster": json.loads(b["roster_json"]),
        "status": "settled" if settled else "in_flight",
        "created_seq": b["created_seq"], "created_at": b["created_at"],
        "line_count": len(line_views),
        "lines": line_views,
    }


def _get_batch_or_error(batch_no):
    b = DB.execute("SELECT * FROM payment_batches WHERE batch_no=?", (batch_no,)).fetchone()
    if not b:
        raise ApiError(404, "batch_not_found", f"付款批次 {batch_no} 不存在")
    lines = DB.execute("SELECT * FROM payment_lines WHERE batch_id=? ORDER BY line_no",
                       (b["id"],)).fetchall()
    return b, lines


def op_get_payment_batch(batch_no):
    b, lines = _get_batch_or_error(batch_no)
    return 200, batch_view(b["id"], b, lines)


def op_list_payment_batches():
    rows = DB.execute("SELECT * FROM payment_batches ORDER BY id").fetchall()
    return 200, {"batches": [batch_view(b["id"], b, DB.execute(
        "SELECT * FROM payment_lines WHERE batch_id=? ORDER BY line_no", (b["id"],)).fetchall())
        for b in rows]}


def _apply_line_result(ln, result, by, note):
    """单行到账/拒付回报: 重复同结果幂等; 已定结果不可改报。返回 (view, applied, seq?)。"""
    if result not in PAY_RESULTS:
        raise ApiError(400, "bad_result", "result 只能是 arrived 或 rejected")
    if ln["result"] != "in_flight":
        if ln["result"] == result:
            return line_view(ln), False, None
        raise ApiError(409, "result_locked",
                       "该行结果已确定, 不能改报(同一行重复报相同结果只生效一次)",
                       {"line_id": ln["id"], "existing": ln["result"], "submitted": result})
    seq = log_event("payment_line_result", {
        "line_id": ln["id"], "line_no": ln["line_no"],
        "batch_id": ln["batch_id"], "volunteer": ln["volunteer"],
        "instructed_minutes": ln["instructed_minutes"], "result": result,
        "by": by, "note": note,
        "note2": ("到账按原指令的收款人与分钟确认" if result == "arrived"
                 else "拒付解除在途占用, 下次出单按最新核定重算")})
    ts = now()
    DB.execute("UPDATE payment_lines SET result=?, result_seq=?, result_at=? WHERE id=?",
               (result, seq, ts, ln["id"]))
    DB.execute("INSERT INTO payment_reports(line_id,result,seq,created_at) VALUES(?,?,?,?)",
               (ln["id"], result, seq, ts))
    return line_view(DB.execute("SELECT * FROM payment_lines WHERE id=?",
                                (ln["id"],)).fetchone()), True, seq


def op_report_line_result(line_id, body):
    body = body or {}
    result = req_str(body, "result")
    by = req_str(body, "by")
    note = body.get("note")
    note = note.strip() if isinstance(note, str) and note.strip() else None
    with tx():
        ln = DB.execute("SELECT * FROM payment_lines WHERE id=?", (line_id,)).fetchone()
        if not ln:
            raise ApiError(404, "line_not_found", f"付款行 {line_id} 不存在")
        view, applied, seq = _apply_line_result(ln, result, by, note)
        batch = DB.execute("SELECT * FROM payment_batches WHERE id=?", (ln["batch_id"],)).fetchone()
    return 200, {"applied": applied, "seq": seq, "line": view,
                 "batch_no": batch["batch_no"],
                 "message": "重复同结果回报, 未重复生效" if not applied else "结果已生效"}


def op_report_batch_results(batch_no, body):
    """同一批可分次乱序回报: 按行号(或行 id)逐条到账/拒付。"""
    body = body or {}
    by = req_str(body, "by")
    reports = body.get("reports")
    if not isinstance(reports, list) or not reports:
        raise ApiError(400, "bad_reports", "reports 必须是非空数组")
    with tx():
        b, lines = _get_batch_or_error(batch_no)
        by_id = {x["id"]: x for x in lines}
        by_no = {x["line_no"]: x for x in lines}
        applied, idempotent, errors = [], [], []
        for idx, rp in enumerate(reports):
            if not isinstance(rp, dict):
                raise ApiError(400, "bad_report", f"reports[{idx}] 必须是对象")
            result = rp.get("result")
            if not isinstance(result, str) or result not in PAY_RESULTS:
                raise ApiError(400, "bad_result",
                               f"reports[{idx}].result 必须是 arrived 或 rejected")
            if "line_no" in rp:
                ln = by_no.get(rp["line_no"])
                where = f"line_no={rp['line_no']}"
            elif "line_id" in rp:
                ln = by_id.get(rp["line_id"])
                where = f"line_id={rp['line_id']}"
            else:
                raise ApiError(400, "bad_report",
                               f"reports[{idx}] 必须给出 line_no 或 line_id")
            if ln is None:
                raise ApiError(404, "line_not_found",
                               f"批次 {batch_no} 中不存在 {where}")
            note = rp.get("note")
            note = note.strip() if isinstance(note, str) and note.strip() else None
            view, ok, seq = _apply_line_result(ln, result, by, note)
            (applied if ok else idempotent).append(
                {"line_no": view["line_no"], "line_id": view["line_id"],
                 "volunteer": view["volunteer"], "result": view["result"], "seq": seq})
        out_lines = DB.execute("SELECT * FROM payment_lines WHERE batch_id=? ORDER BY line_no",
                               (b["id"],)).fetchall()
        view = batch_view(b["id"], b, out_lines)
    return 200, {"batch_no": batch_no, "applied": applied, "idempotent": idempotent,
                 "batch": view}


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
            "POST /reservations", "GET /reservations", "GET /reservations/{booking_no}",
            "POST /reservations/{booking_no}/cancel",
            "POST /reservations/{booking_no}/checkin",
            "POST /reservations/{booking_no}/stations/{order}/checkin",
            "GET /schedule (馆务排班; 别名 /roster /arrangements /bookings)",
            "GET /museum", "POST /museum/close", "GET /events?since=",
            "POST /receipts/{id}/adjudication (馆务核定/更正, 关馆后可用; 别名 /settlements)",
            "GET /receipts/{id}/adjudication", "GET /adjudications",
            "POST /payments/batches (财务出单 {batch_no,volunteers})",
            "GET /payments/batches", "GET /payments/batches/{batch_no}",
            "POST /payments/lines/{line_id}/result (单行到账/拒付回报)",
            "POST /payments/batches/{batch_no}/results (批量分次乱序回报)",
            "GET /payments/volunteers/{name}/ledger", "GET /payments/ledger"]}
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

    # ------------------------------------------------ 团体预约 / 排班
    if method == "POST" and p in ("/reservations", "/bookings", "/groups", "/tours"):
        return op_create_reservation(body)
    if method == "GET" and p in ("/reservations", "/bookings", "/groups", "/tours"):
        return op_list_reservations(q)
    if method == "GET" and p in ("/schedule", "/scheduling", "/roster", "/arrangements", "/duty"):
        return op_schedule()

    m = re.fullmatch(r"/(?:reservations|bookings|booking|groups|tours)/([^/]+)", p)
    if m and method == "GET":
        return op_get_reservation(m.group(1))
    m = re.fullmatch(r"/(?:reservations|bookings|groups|tours)/([^/]+)/cancel", p)
    if m and method == "POST":
        return op_cancel_reservation(m.group(1), body)
    m = re.fullmatch(r"/(?:reservations|bookings|groups|tours)/([^/]+)/checkin", p)
    if m and method == "POST":
        return op_station_checkin(m.group(1), body)
    m = re.fullmatch(
        r"/(?:reservations|bookings|groups|tours)/([^/]+)/stations/(\d+)/(?:checkin|confirm|arrive)", p)
    if m and method == "POST":
        return op_station_checkin(m.group(1), body, path_order=int(m.group(2)))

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

    # ------------------------------------------------ 闭馆后核定与付款对账
    if method == "GET" and p == "/adjudications":
        ids = [r["id"] for r in DB.execute("SELECT id FROM receipts ORDER BY id")]
        only_corrected = q.get("status", ["all"])[0] == "adjudicated"
        views = [adjudication_view(i) for i in ids]
        if only_corrected:
            views = [v for v in views if v["current"]["mode"] == "adjudicated"]
        return 200, {"adjudications": views}
    m = re.fullmatch(r"/receipts/(\d+)/(?:adjudication|settlement|adjudications|settlements)", p)
    if m:
        rid = int(m.group(1))
        if method == "GET":
            return 200, adjudication_view(rid)
        if method == "POST":
            return op_adjudicate(rid, body)
    if method == "POST" and p in ("/payments/batches", "/payment-batches", "/payments"):
        return op_create_payment_batch(body)
    if method == "GET" and p in ("/payments/batches", "/payment-batches"):
        return op_list_payment_batches()
    if method == "GET" and p in ("/payments/ledger", "/payments/volunteers"):
        return op_volunteer_ledger()
    m = re.fullmatch(r"/payments/volunteers/([^/]+)/ledger", p)
    if m and method == "GET":
        return op_volunteer_ledger(m.group(1))
    m = re.fullmatch(r"/payments/batches/([^/]+)/results", p)
    if m and method == "POST":
        return op_report_batch_results(m.group(1), body)
    m = re.fullmatch(r"/payments/batches/([^/]+)", p)
    if m and method == "GET":
        return op_get_payment_batch(m.group(1))
    m = re.fullmatch(r"/payments/lines/(\d+)/result", p)
    if m and method == "POST":
        return op_report_line_result(int(m.group(1)), body)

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
