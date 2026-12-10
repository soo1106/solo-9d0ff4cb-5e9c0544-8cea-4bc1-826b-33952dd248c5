#!/usr/bin/env bash
# 留样槽 + 在线调容 + 未防护试读 全流程演示（含关键断言）。
# 用法：
#   docker compose up -d --build   # 或本地 make && python3 service/app.py
#   ./scripts/demo_retention.sh
# 可用 BASE 覆盖服务地址。
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8080}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

J() { python3 -c 'import sys,json; print(json.dumps(json.load(sys.stdin), ensure_ascii=False, indent=2))'; }

# assert_json <响应文件> <python 表达式（d 为 JSON 对象）> <说明>
assert_json() {
  local file="$1" expr="$2" msg="$3"
  python3 - "$file" "$expr" "$msg" <<'PY'
import json, sys
path, expr, msg = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, encoding="utf-8") as f:
    d = json.load(f)
if not eval(expr, {"d": d}):
    raise SystemExit(f"断言失败：{msg}\n实际：{json.dumps(d, ensure_ascii=False)}")
print(f"  ok: {msg}")
PY
}

post() { # post <path> <json> <outfile>
  curl -s -XPOST "$BASE$1" -H 'Content-Type: application/json' -d "$2" -o "$TMP/$3"
}
post_status() { # post_status <path> <json> -> 输出 HTTP 状态码到 stdout
  curl -s -o "$TMP/last.json" -w '%{http_code}' -XPOST "$BASE$1" \
    -H 'Content-Type: application/json' -d "$2"
}

F21='{"film_no":21,"upper":[1001,1002,1003,1004,1005,1006,1007,1008],"lower":[2001,2002,2003,2004,2005,2006,2007,2008],"retain":true}'
F22='{"film_no":22,"upper":[3001,3002,3003,3004,3005,3006,3007,3008],"lower":[4001,4002,4003,4004,4005,4006,4007,4008],"retain":true}'
F23='{"film_no":23,"upper":[5001,5002,5003,5004,5005,5006,5007,5008],"lower":[6001,6002,6003,6004,6005,6006,6007,6008],"retain":true}'

echo '================ 0. 复位；默认开放 2、3 两个留样槽，/v1/slots 带两进程 PID'
curl -s -XPOST "$BASE/v1/reset" > /dev/null
curl -s "$BASE/v1/slots" -o "$TMP/slots0.json"
J < "$TMP/slots0.json" | sed -n '1,12p'
assert_json "$TMP/slots0.json" 'd["retention_open"]==2 and d["open_retention_slots"]==[2,3]' '默认开放留样槽 2、3'
assert_json "$TMP/slots0.json" 'isinstance(d["acquire_pid"],int) and isinstance(d["inspect_pid"],int) and d["acquire_pid"]!=d["inspect_pid"]' 'slots 返回采集/验片两进程 PID'
PID_A0="$(python3 -c 'import json;print(json.load(open("'$TMP'/slots0.json"))["acquire_pid"])')"
PID_I0="$(python3 -c 'import json;print(json.load(open("'$TMP'/slots0.json"))["inspect_pid"])')"

echo
echo '================ 1. 留样片 21、22 按序入槽 2、3（不占 0/1 常规轮转）'
post /v1/films "$F21" f21.json; J < "$TMP/f21.json" | grep -E '"film_no"|"slot"|"retain"'
assert_json "$TMP/f21.json" 'd["slot"]==2 and d["retain"] is True' '片 21 -> 留样槽 2'
post /v1/films "$F22" f22.json
assert_json "$TMP/f22.json" 'd["slot"]==3' '片 22 -> 留样槽 3'
ST="$(post_status /v1/films '{"film_no":23,"upper":[1,2,3,4,5,6,7,8],"lower":[9,10,11,12,13,14,15,16],"retain":true}')"
echo "第三张留样片 HTTP $ST"; test "$ST" = "409" && echo '  ok: 满槽拒绝（409）'

echo
echo '================ 2. 在线缩到 1：从尾部收掉槽 3，帧区按页缩短并清空'
post /v1/slots '{"retention_open":1}' resize1.json; J < "$TMP/resize1.json" | grep -E '"retention_open"|"slot"|"open"|"acquire_pid"|"inspect_pid"' | head -20
assert_json "$TMP/resize1.json" 'd["retention_open"]==1 and [s["slot"] for s in d["slots"] if not s["open"]]==[3]' '仅尾部槽 3 被收'
assert_json "$TMP/resize1.json" 'd["acquire_pid"]=='"$PID_A0"' and d["inspect_pid"]=='"$PID_I0"'' '调槽后两常驻 PID 不变'

echo
echo '================ 3. 未防护试读：probe 子进程直读回收槽 3 -> SIGBUS(7)+原槽号'
post /v1/probe '{"film_no":22}' probe22.json; J < "$TMP/probe22.json"
assert_json "$TMP/probe22.json" 'd["outcome"]=="sigbus" and d["signal"]=="SIGBUS" and d["signal_no"]==7 and d["slot"]==3' '上报 SIGBUS/信号 7/原槽 3'
assert_json "$TMP/probe22.json" 'd["probe_pid"]!=d["resident_acquire_pid"] and d["probe_pid"]!=d["resident_inspect_pid"]' 'SIGBUS 来自独立 probe 子进程'

echo '-- 常驻验片查同一旧片：只报槽已回收 + 原槽号，进程不退出'
ST="$(post_status /v1/inspections '{"film_no":22}')"
echo "常驻验片 HTTP $ST"; J < "$TMP/last.json"
assert_json "$TMP/last.json" 'd.get("reclaimed") is True and d.get("slot")==3' '常驻验片安全上报槽 3 已回收'

echo '-- 未采集片：probe 报不存在'
post /v1/probe '{"film_no":99999}' missing.json
assert_json "$TMP/missing.json" 'd["outcome"]=="not_found" and d["exists"] is False' '未采集片报不存在'

echo
echo '================ 4. 扩回两槽，写入新片 23 复用槽 3，再验旧片 22 -> 按新来源重扫'
post /v1/slots '{"retention_open":2}' resize2.json
assert_json "$TMP/resize2.json" 'd["retention_open"]==2 and d["slots"][3]["open"] is True and d["slots"][3]["upper_film"]==0' '槽 3 扩回且为空'
assert_json "$TMP/resize2.json" 'd["acquire_pid"]=='"$PID_A0"' and d["inspect_pid"]=='"$PID_I0"'' '扩槽后 PID 仍不变'
post /v1/films "$F23" f23.json
assert_json "$TMP/f23.json" 'd["slot"]==3' '新片 23 写入扩回的槽 3'
post /v1/inspections '{"film_no":22}' insp22.json; J < "$TMP/insp22.json"
assert_json "$TMP/insp22.json" 'd["rescan"] is True and [r["source_film_no"] for r in d["rows"]]==[23,23]' '旧片 22 按新片 23 来源标记重扫'

echo
echo '================ 5. 待裁槽上有行间暂停时拒绝缩容（409）'
curl -s -XPOST "$BASE/v1/reset" > /dev/null
post /v1/films '{"film_no":41,"upper":[1,2,3,4,5,6,7,8],"lower":[9,10,11,12,13,14,15,16],"retain":true,"hold":true}' h41.json
ST="$(post_status /v1/slots '{"retention_open":0}')"
echo "采集停在槽 2 行间时缩到 0 -> HTTP $ST（响应：$(cat "$TMP/last.json")）"
test "$ST" = "409" && echo '  ok: 行间暂停保护生效（409）'

echo
echo '全部留样演示断言通过。'
