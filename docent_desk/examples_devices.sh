#!/usr/bin/env bash
# -*- coding: utf-8 -*-
#
# 无障碍导览设备(接收器 + 可拆控制器)借还与故障追查 —— 可运行 curl HTTP 示例。
#
# 方式 A(推荐, 两个终端):
#   终端 1:  cd /workspace/docent_desk
#            python3 server.py --port 8080 --db devices_example.db
#   终端 2:  bash examples_devices.sh
#
# 方式 B(脚本自建临时服务, 跑完自动关闭):
#   bash examples_devices.sh --self-contained
#
# 想打别的地址: BASE=http://127.0.0.1:9000 bash examples_devices.sh
# 注意: 脚本使用固定序列号与办理号, 请配合全新的 --db 运行; 重复运行请换新库或
#       删除 devices_example.db。完整带断言(含并发/重启/多故障)的场景见
#       `python3 demo_devices.py`。
set -u

BASE="${BASE:-http://127.0.0.1:8080}"
SELF=0
[ "${1:-}" = "--self-contained" ] && SELF=1
SRV_PID=""
FAIL=0

cleanup() { [ -n "$SRV_PID" ] && kill "$SRV_PID" 2>/dev/null; }
trap cleanup EXIT

if [ "$SELF" = "1" ]; then
  PORT="${PORT:-8080}"
  BASE="http://127.0.0.1:${PORT}"
  DB_DIR="$(mktemp -d /tmp/docent_devices_curl_XXXX)"
  DB="$DB_DIR/devices.db"
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  python3 -I "$SCRIPT_DIR/server.py" --port "$PORT" --db "$DB" \
      >"$DB_DIR/server.log" 2>&1 &
  SRV_PID=$!
  for _ in $(seq 1 50); do curl -sS -m 2 "$BASE/health" >/dev/null 2>&1 && break; sleep 0.2; done
  echo "自建示例服务: $BASE (db=$DB)"
else
  if ! curl -sS -m 3 "$BASE/health" >/dev/null 2>&1; then
    echo "连不上 $BASE/health; 请先启动: python3 server.py --port 8080 --db devices_example.db" >&2
    exit 2
  fi
fi

# api METHOD PATH [JSON_BODY]  —— 打印请求/响应与 HTTP 状态, 并把状态放进 $STATUS
api() {
  local method="$1" path="$2" body="${3:-}" raw
  echo; echo "▶ $method $path${body:+  body=$body}"
  if [ -n "$body" ]; then
    raw=$(curl -sS -m 10 -X "$method" "$BASE$path" -H 'Content-Type: application/json' \
          --data-binary "$body" -w $'\n__HTTP__%{http_code}')
  else
    raw=$(curl -sS -m 10 -X "$method" "$BASE$path" -w $'\n__HTTP__%{http_code}')
  fi
  STATUS="${raw##*__HTTP__}"
  BODY="${raw%$'\n__HTTP__'*}"
  printf '%s\n' "$BODY" | python3 -c 'import sys,json
data=sys.stdin.read()
try: print(json.dumps(json.loads(data), ensure_ascii=False, indent=2))
except Exception: print(data)'
  echo "  [HTTP $STATUS]"
}

ok_status() { # want  what
  if [ "$STATUS" = "$1" ]; then echo "  ✓ $2 -> HTTP $STATUS";
  else echo "  ✗ $2: 期望 HTTP $1, 实际 $STATUS"; FAIL=1; fi
}
ok_contains() { # needle what
  if printf '%s' "$BODY" | grep -qF "$1"; then echo "  ✓ $2 (含 $1)";
  else echo "  ✗ $2: 响应中未找到 $1"; FAIL=1; fi
}

echo "=============================================================="
echo " 无障碍导览设备借还与故障追查 · curl 示例  BASE=$BASE"
echo "=============================================================="

api GET /health
ok_status 200 "健康检查"

# 1) 柜台登记两类配件(唯一序列号, 初始在柜) ---------------------------------
api POST /devices/items '{"op_id":"ex-reg-RX-1","serial_no":"RX-1","kind":"receiver"}'
ok_status 201 "登记接收器 RX-1"
api POST /devices/items '{"op_id":"ex-reg-CTL-1","serial_no":"CTL-1","kind":"controller"}'
ok_status 201 "登记控制器 CTL-1"
api POST /devices/items '{"op_id":"ex-reg-RX-2","serial_no":"RX-2","kind":"receiver"}'
ok_status 201 "登记接收器 RX-2"
api POST /devices/items '{"op_id":"ex-reg-CTL-2","serial_no":"CTL-2","kind":"controller"}'
ok_status 201 "登记控制器 CTL-2"
api POST /devices/items '{"op_id":"ex-reg-CTL-3","serial_no":"CTL-3","kind":"controller"}'
ok_status 201 "登记控制器 CTL-3(换件新件)"
api GET '/devices/items?lendable=true'
ok_contains 'RX-1' "当前可借清单含 RX-1"

# 2) 开借单: 指定访客与实际交出的一对; 每次配成有合装编号 --------------------
api POST /devices/loans '{
  "op_id":"ex-loan-1", "visitor_name":"林访客", "visitor_contact":"13900000001",
  "receiver_sn":"RX-1", "controller_sn":"CTL-1"}'
ok_status 201 "L1 开单 RX-1+CTL-1"
ok_contains 'ASM-0001' "首张合装 ASM-0001(故障起点)"
api POST /devices/loans '{
  "op_id":"ex-loan-2", "visitor_name":"陈访客", "visitor_contact":"13900000002",
  "receiver_sn":"RX-2", "controller_sn":"CTL-2"}'
ok_status 201 "L2 开单 RX-2+CTL-2"
ok_contains 'ASM-0002' "第二张合装 ASM-0002"

# 3) 同笔换件: 验收仍挂 L1 的旧控制器 CTL-1, 交出同类新件 CTL-3, 保留 RX-1 ---
api POST /devices/loans/LOAN-0001/replace '{
  "op_id":"ex-rep-1", "old_serial_no":"CTL-1", "new_serial_no":"CTL-3",
  "note":"示例: 控制器按键故障"}'
ok_status 201 "L1 换件 CTL-1 -> CTL-3"
ok_contains 'ASM-0003' "换后新合装 ASM-0003 = RX-1+CTL-3"
ok_contains '"retained_serial_no": "RX-1"' "保留旧件 RX-1"

# 4) L2 整对归还(归还不产生合装) -------------------------------------------
api POST /devices/loans/LOAN-0002/returns '{"op_id":"ex-ret-2","serial_numbers":["RX-2","CTL-2"]}'
ok_status 200 "L2 归还结清"
ok_contains '"settled": true' "L2 已结清"

# 5) 对已回柜的 CTL-1 做一次复位(位于故障重放时间线中 ASM-0003 之后) --------
api POST /devices/items/CTL-1/reset '{"op_id":"ex-rst-0","note":"交接班复位"}'
ok_status 201 "复位在柜 CTL-1"
ok_contains 'RST-0001' "复位编号 RST-0001"

# 6) 技术员以最早问题合装 ASM-0001 登记故障(晚登记, 按历史顺序追查) ----------
api POST /devices/faults '{
  "op_id":"ex-flt-1", "anchor_assembly_id":"ASM-0001",
  "technician":"王技术员", "note":"最早错误配置合装"}'
ok_status 201 "登记故障 FLT-0001"
ok_contains 'FLT-0001' "故障编号"
ok_contains 'ASM-0003' "追查波及换件合装 ASM-0003"
ok_contains 'LOAN-0001' "受影响借单 L1"
ok_contains '13900000001' "列出需联系的访客电话"

api GET /devices/faults/FLT-0001
ok_contains '"current_affected_serials": [' "当前仍受影响序列号清单"

# 7) L1 归还受影响件(照常接收, 不清故障) ------------------------------------
api POST /devices/loans/LOAN-0001/returns '{"op_id":"ex-ret-1","serial_numbers":["RX-1","CTL-3"]}'
ok_status 200 "L1 归还(含受影响件)"
ok_contains '"settled": true' "L1 结清"
api GET /devices/items/CTL-3
ok_contains '"affected": true' "CTL-3 归还后仍受故障影响"
ok_contains '"lendable": false' "CTL-3 不可再借"

# 8) 立即拦截受影响件发放: 干净 RX-2 + 受影响 CTL-3 -> 整笔拒 --------------
api POST /devices/loans '{
  "op_id":"ex-block", "visitor_name":"被拦截访客",
  "receiver_sn":"RX-2", "controller_sn":"CTL-3"}'
ok_status 409 "受影响件发放被拦截"
ok_contains 'pair_not_issuable' "错误码 pair_not_issuable"

# 9) 关馆: 开单/换件 423; 查询与故障处理不受限 -----------------------------
api POST /devices/close '{"op_id":"ex-close","reason":"闭馆"}'
ok_status 200 "关馆"
api POST /devices/loans '{
  "op_id":"ex-loan-closed", "visitor_name":"关馆后",
  "receiver_sn":"RX-2", "controller_sn":"CTL-2"}'
ok_status 423 "关馆后开单拒绝"
ok_contains 'museum_closed' "错误码 museum_closed"
api GET /devices/faults
ok_status 200 "关馆后仍可查故障"

# 10) 对最后一个仍受影响的在柜件 CTL-3 复位, 解除本宗故障 -------------------
api POST /devices/items/CTL-3/reset '{"op_id":"ex-rst-1","technician":"王技术员"}'
ok_status 201 "复位 CTL-3"
ok_contains 'FLT-0001' "解除 FLT-0001 对该件的影响"

# 11) 重开馆, 干净对 RX-2 + CTL-3 开新单(新合装不被旧故障追及) -------------
api POST /devices/open '{"op_id":"ex-open"}'
ok_status 200 "重开馆"
api POST /devices/loans '{
  "op_id":"ex-loan-3", "visitor_name":"周访客", "visitor_contact":"13900000003",
  "receiver_sn":"RX-2", "controller_sn":"CTL-3"}'
ok_status 201 "复位后重新借出"
ok_contains 'ASM-0004' "新合装 ASM-0004"

# 12) 办理号幂等: 同号同内容取原结果; 同号改内容冲突 ------------------------
api POST /devices/loans '{
  "op_id":"ex-loan-3", "visitor_name":"周访客", "visitor_contact":"13900000003",
  "receiver_sn":"RX-2", "controller_sn":"CTL-3"}'
ok_status 201 "同号同内容重送"
ok_contains '"idempotent": true' "返回原办理结果并标记幂等"
api POST /devices/loans '{
  "op_id":"ex-loan-3", "visitor_name":"改了访客", "visitor_contact":"13900000003",
  "receiver_sn":"RX-2", "controller_sn":"CTL-3"}'
ok_status 409 "同号改内容"
ok_contains 'op_id_conflict' "错误码 op_id_conflict"
api GET /devices/ops/ex-loan-3
ok_status 200 "办理号台账可查原结果"

# 13) 柜台/技术员常用查询 ---------------------------------------------------
api GET /devices/items/RX-1
ok_status 200 "查 RX-1 保管状态/履历"
api GET /devices/loans/LOAN-0001
ok_status 200 "查 L1 访客/历次换件/应还序列"
ok_contains 'CTL-1' "L1 换件历史含旧件 CTL-1"
api GET '/devices/loans?status=active'
ok_status 200 "未结清借单列表"
api GET '/devices/assemblies?fault=FLT-0001'
ok_status 200 "按故障反查受影响合装"
api GET /devices/overview
ok_status 200 "柜台总览"

echo
if [ "$FAIL" -eq 0 ]; then
  echo "✔ examples_devices.sh 全部 curl 示例检查通过"
else
  echo "✗ examples_devices.sh 有检查失败(见上)"
  exit 1
fi
