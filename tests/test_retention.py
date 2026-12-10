#!/usr/bin/env python3
"""
新特性端到端场景测试（留样槽 + 在线调容 + 未防护试读）。

覆盖任务书的每一条行为：
  R1  /v1/films 标留样 -> 按序入开放的 2、3 号槽，不占常规轮转，满槽拒绝；
      默认开放两槽；/v1/slots 显示开放槽行片号与两进程 PID。
  R2  在线设 0..2：从尾部收槽、缩短共享帧区并清空占用；待裁槽有采集
      停在行间则 409；缩到 0 后 probe 对旧片报 SIGBUS+原槽号，
      常驻验片只报槽已回收+原槽号；未采集报不存在；PID 不变。
  R3  待裁槽上验片停在行间 / 采集停在行间均拒绝缩容。
  R4  完整生命周期：回收 -> SIGBUS 排查 -> 常驻安全上报 -> 扩回 ->
      新片写入复用旧槽 -> 再验旧片按新片来源标记重扫。
  R5  缩到 0 再扩回，新片按 2、3 顺序补位；参数校验与多组 API 别名。
  R6  留样标记/试读路径别名；常规槽上行被覆写后，原停在行间的验片
      仍能续读下行并判定来源（原基线撕裂语义在新布局下保持）。

用法：python3 tests/test_retention.py   （需先 make）
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "service", "app.py")
PORT = int(os.environ.get("TEST_PORT", "18081"))
BASE = f"http://127.0.0.1:{PORT}"

# 每组灰度都带可辨识的基数，便于断言“实读灰度”确实来自当前槽内容
def row(base):
    return [base + i for i in range(8)]


G21U, G21L = row(100), row(200)
G22U, G22L = row(300), row(400)
G41U, G41L = row(1100), row(1200)
G51U, G51L = row(2100), row(2200)
G52U, G52L = row(2300), row(2400)
G61U, G61L = row(3100), row(3200)
G62U, G62L = row(3300), row(3400)
G71U, G71L = row(4100), row(4200)
G72U, G72L = row(4300), row(4400)
G73U, G73L = row(4500), row(4600)
G81U, G81L = row(5100), row(5200)
G82U, G82L = row(5300), row(5400)
G83U, G83L = row(5500), row(5600)
G84U, G84L = row(5700), row(5800)
G101U = [100, 101, 102, 103, 104, 105, 106, 107]
G101L = [200, 201, 202, 203, 204, 205, 206, 207]


def req(method, path, body=None, expect=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            status, payload = resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        status, payload = e.code, json.loads(e.read())
    if expect is not None and status != expect:
        raise AssertionError(f"{method} {path} -> {status}（期望 {expect}）: {payload}")
    return status, payload


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"  ok: {msg}")


def pids_of(slots):
    return slots["acquire_pid"], slots["inspect_pid"]


def scenario_r1():
    print("R1：留样按序入 2/3 槽、不占轮转、满槽拒绝、slots 含 PID")
    req("POST", "/v1/reset", {}, 200)

    _, slots = req("GET", "/v1/slots", expect=200)
    check(slots["retention_open"] == 2 and slots["retention_slots"] == 2,
          "默认开放两个留样槽（retention_open=2）")
    check(slots["open_retention_slots"] == [2, 3], "开放留样槽号为 2、3")
    check(slots["open_slots"] == [0, 1, 2, 3], "四个槽位当前都在帧区内")
    check(len(slots["slots"]) == 4, "/v1/slots 返回 4 个槽位条目")
    by_slot = {s["slot"]: s for s in slots["slots"]}
    check(by_slot[0]["kind"] == "regular" and by_slot[2]["kind"] == "retention",
          "槽 0/1 标记 regular，槽 2/3 标记 retention")
    apid, ipid = pids_of(slots)
    check(isinstance(apid, int) and apid > 0 and isinstance(ipid, int) and ipid > 0
          and apid != ipid and slots["pids"] == {"acquire": apid, "inspect": ipid},
          f"/v1/slots 给出两个常驻进程 PID（acquire={apid}, inspect={ipid}）")

    _, f21 = req("POST", "/v1/films",
                 {"film_no": 21, "upper": G21U, "lower": G21L, "retain": True}, 201)
    check(f21["slot"] == 2 and f21["retain"] is True
          and f21["rows_written"] == ["upper", "lower"],
          "留样片 21 按序进入槽 2 且整帧写完")

    # 常规片轮转不受留样 RFILM 影响：常规计数从 0 开始
    _, f11 = req("POST", "/v1/films",
                 {"film_no": 11, "upper": G101U, "lower": G101L}, 201)
    check(f11["slot"] == 0 and not f11.get("retain"), "常规片 11 仍进槽 0")
    _, f12 = req("POST", "/v1/films",
                 {"film_no": 12, "upper": row(900), "lower": row(950)}, 201)
    check(f12["slot"] == 1, "常规片 12 进槽 1")
    _, f13 = req("POST", "/v1/films",
                 {"film_no": 13, "upper": G101U, "lower": G101L}, 201)
    check(f13["slot"] == 0, "常规片 13 仍按 0/1 轮转回槽 0")

    _, f22 = req("POST", "/v1/films",
                 {"film_no": 22, "upper": G22U, "lower": G22L, "retain": True}, 201)
    check(f22["slot"] == 3, "留样片 22 按序进入槽 3")

    st, body = req("POST", "/v1/films",
                   {"film_no": 23, "upper": row(700), "lower": row(800),
                    "retain": True})
    check(st == 409 and "满" in body.get("error", ""),
          f"两个留样槽满后第三张留样片拒绝（409，实得 {st}: {body}）")

    _, slots = req("GET", "/v1/slots", expect=200)
    by_slot = {s["slot"]: s for s in slots["slots"]}
    check(by_slot[2]["upper_film"] == 21 and by_slot[2]["lower_film"] == 21,
          "槽 2 行片号标签均为 21")
    check(by_slot[3]["upper_film"] == 22 and by_slot[3]["lower_film"] == 22,
          "槽 3 行片号标签均为 22")
    check(by_slot[0]["upper_film"] == 13 and by_slot[0]["lower_film"] == 13,
          "常规槽 0 显示后片 13 的行片号")
    check(pids_of(slots) == (apid, ipid), "查验槽位后两进程 PID 不变")

    _, films = req("GET", "/v1/films", expect=200)
    fmap = {f["film_no"]: f for f in films["films"]}
    check(fmap[21]["retain"] is True and fmap[21]["slot"] == 2
          and fmap[22]["retain"] is True and fmap[22]["slot"] == 3,
          "GET /v1/films 保留留样标记与槽号")


def scenario_r2():
    print("R2：缩容保护、SIGBUS 上报、常驻验片回收上报、未采集不存在")
    req("POST", "/v1/reset", {}, 200)
    _, slots0 = req("GET", "/v1/slots", expect=200)
    apid, ipid = pids_of(slots0)

    # 留样片 41 停在上下行之间 -> 占槽 2
    _, f41 = req("POST", "/v1/films",
                 {"film_no": 41, "upper": G41U, "lower": G41L,
                  "retain": True, "hold": True}, 201)
    check(f41["slot"] == 2 and f41["held"] is True
          and f41["rows_written"] == ["upper"],
          "留样片沿用行间暂停：只写上行并停住")
    _, slots = req("GET", "/v1/slots", expect=200)
    s2 = {s["slot"]: s for s in slots["slots"]}[2]
    check(s2["upper_film"] == 41 and s2["lower_film"] == 0,
          "暂停时槽 2 上行标签=41，下行尚未写（标签 0）")

    # 2 -> 1 只裁尾部槽 3；待裁槽上无暂停，允许
    _, cfg = req("POST", "/v1/slots", {"retention_open": 1}, 200)
    check(cfg["retention_open"] == 1 and cfg["open_retention_slots"] == [2],
          "在线设为 1：从尾部收掉槽 3，槽 2 保留")
    closed = {s["slot"]: s for s in cfg["slots"]}[3]
    check(closed["open"] is False, "槽 3 标记为关闭")
    check(pids_of(cfg) == (apid, ipid), "调槽后常驻采集/验片 PID 不变")

    # 1 -> 0 要裁槽 2，但采集端正停在槽 2 的行间 -> 409
    st, body = req("POST", "/v1/slots", {"retention_open": 0})
    check(st == 409 and "行间" in body.get("error", ""),
          f"待裁槽有采集停在行间时拒绝缩容（409，实得 {st}）")
    _, slots = req("GET", "/v1/slots", expect=200)
    check(slots["retention_open"] == 1, "被拒绝后开放数仍为 1")

    # 补写下行，解除采集暂停
    _, cont = req("POST", "/v1/acquisition/continue", {}, 200)
    check(cont["rows_written"] == ["upper", "lower"] and cont["held"] is False,
          "采集端补写片 41 下行")

    # 现在可以缩到 0：槽 2、3 被收走并清空
    _, cfg0 = req("POST", "/v1/slots", {"retention_open": 0}, 200)
    check(cfg0["retention_open"] == 0 and cfg0["open_slots"] == [0, 1],
          "在线设为 0：仅余常规槽 0、1，留样槽全部回收")
    check(all(not s["open"] for s in cfg0["slots"] if s["kind"] == "retention"),
          "两个留样槽均显示关闭")
    check(pids_of(cfg0) == (apid, ipid), "再次调槽后 PID 仍不变")

    # 未防护试读已回收槽 2：probe 子进程因 SIGBUS 终止
    _, probe = req("POST", "/v1/probe", {"film_no": 41}, 200)
    check(probe["outcome"] == "sigbus" and probe["signal"] == "SIGBUS"
          and probe["signal_no"] == 7 and probe["terminated_by_signal"] is True,
          f"probe 直读回收槽被 SIGBUS 终止（实得 outcome={probe.get('outcome')}, "
          f"signal={probe.get('signal')}/{probe.get('signal_no')}）")
    check(probe["slot"] == 2, f"上报原槽号 2（实得 {probe.get('slot')}）")
    check(probe["probe_pid"] != apid and probe["probe_pid"] != ipid,
          "SIGBUS 来自独立的一次性 probe 子进程，而非常驻进程")
    check(probe["resident_acquire_pid"] == apid
          and probe["resident_inspect_pid"] == ipid,
          "probe 响应回带的常驻 PID 与 /v1/slots 一致")

    # 常驻验片查同一旧片：只报槽已回收 + 原槽号，进程不退出
    st, insp = req("POST", "/v1/inspections", {"film_no": 41})
    check(st == 200 and insp.get("reclaimed") is True and insp.get("slot") == 2
          and insp.get("status") == "slot_reclaimed",
          f"常驻验片安全上报槽 2 已回收（status={st}, body={insp}）")
    _, got = req("GET", "/v1/inspections/41", expect=200)
    check(got.get("reclaimed") is True and got.get("slot") == 2,
          "GET 验片记录同样只含回收标记与原槽号")

    _, slots = req("GET", "/v1/slots", expect=200)
    check(pids_of(slots) == (apid, ipid),
          "常驻验片遇到回收槽后 PID 不变、服务未退出")
    req("GET", "/healthz", expect=200)

    # 未采集的片：probe 报不存在
    _, miss = req("POST", "/v1/probe", {"film_no": 99999}, 200)
    check(miss["outcome"] == "not_found" and miss["exists"] is False
          and miss["slot"] is None, f"未采集片 probe 报不存在（{miss.get('outcome')}）")
    _, miss_get = req("GET", "/v1/probe?film_no=99999", expect=200)
    check(miss_get["outcome"] == "not_found", "GET /v1/probe?film_no= 等价可用")


def scenario_r3():
    print("R3：验片/采集停在待裁槽行间均拒绝缩容")
    # A. 验片停在槽 3 行间
    req("POST", "/v1/reset", {}, 200)
    _, slots0 = req("GET", "/v1/slots", expect=200)
    apid, ipid = pids_of(slots0)
    req("POST", "/v1/films",
        {"film_no": 51, "upper": G51U, "lower": G51L, "retain": True}, 201)
    req("POST", "/v1/films",
        {"film_no": 52, "upper": G52U, "lower": G52L, "retain": True}, 201)
    _, held_insp = req("POST", "/v1/inspections",
                       {"film_no": 52, "hold": True}, 201)
    check(held_insp["rows"][0]["slot"] == 3
          and held_insp["rows"][0]["source_film_no"] == 52,
          "验片端读槽 3 片 52 上行后停住")

    st, body = req("POST", "/v1/slots/config", {"retention_slots": 1})
    check(st == 409 and "行间" in body.get("error", ""),
          f"待裁槽 3 上验片停在行间 -> 拒绝缩容（409，实得 {st}）")
    _, slots = req("GET", "/v1/slots", expect=200)
    check(slots["retention_open"] == 2 and pids_of(slots) == (apid, ipid),
          "拒绝后配置不变且 PID 不变")

    _, done = req("POST", "/v1/inspections/52/continue", {}, 200)
    check([r["source_film_no"] for r in done["rows"]] == [52, 52]
          and done["rescan"] is False, "验片续读槽 3 下行，两行都属 52")
    _, cfg = req("POST", "/v1/slots/config", {"open": 1}, 200)
    check(cfg["retention_open"] == 1, "验片离开行间后缩容成功（别名键 open）")
    _, probe = req("POST", "/v1/probe", {"film_no": 52}, 200)
    check(probe["outcome"] == "sigbus" and probe["slot"] == 3
          and probe["signal_no"] == 7, "槽 3 回收后 probe 对片 52 报 SIGBUS/槽 3")

    # B. 采集停在尾部槽 3 行间
    req("POST", "/v1/reset", {}, 200)
    _, slots0 = req("GET", "/v1/slots", expect=200)
    apid, ipid = pids_of(slots0)
    req("POST", "/v1/films",
        {"film_no": 61, "upper": G61U, "lower": G61L, "retain": True}, 201)
    _, f62 = req("POST", "/v1/films",
                 {"film_no": 62, "upper": G62U, "lower": G62L,
                  "retain": True, "hold": True}, 201)
    check(f62["slot"] == 3 and f62["held"] is True, "留样片 62 在槽 3 上行后暂停")
    st, body = req("POST", "/v1/slots", {"retention_open": 1})
    check(st == 409 and "采集" in body.get("error", ""),
          f"待裁槽 3 上采集停在行间 -> 拒绝缩容（409，实得 {st}: {body}）")
    req("POST", "/v1/acquisition/continue", {}, 200)
    _, cfg = req("POST", "/v1/slots", {"retention_open": 1}, 200)
    check(cfg["retention_open"] == 1 and pids_of(cfg) == (apid, ipid),
          "采集补写后缩容成功，PID 不变")


def scenario_r4():
    print("R4：回收-SIGBUS-安全上报-扩回-新片复用-旧片按新来源重扫")
    req("POST", "/v1/reset", {}, 200)
    _, slots0 = req("GET", "/v1/slots", expect=200)
    apid, ipid = pids_of(slots0)

    _, f71 = req("POST", "/v1/films",
                 {"film_no": 71, "upper": G71U, "lower": G71L, "retain": True}, 201)
    _, f72 = req("POST", "/v1/films",
                 {"film_no": 72, "upper": G72U, "lower": G72L, "retain": True}, 201)
    check(f71["slot"] == 2 and f72["slot"] == 3, "旧留样片 71->槽2、72->槽3")
    _, f70 = req("POST", "/v1/films",
                 {"film_no": 70, "upper": row(7000), "lower": row(7100)}, 201)
    check(f70["slot"] == 0, "常规片 70 仍进槽 0")

    _, cfg = req("POST", "/v1/slots", {"retention_open": 1}, 200)
    check(cfg["retention_open"] == 1, "缩容到 1，槽 3 被裁")

    _, pb72 = req("POST", "/v1/probe", {"film_no": 72}, 200)
    check(pb72["outcome"] == "sigbus" and pb72["signal"] == "SIGBUS"
          and pb72["slot"] == 3,
          "排查：probe 直读已回收的槽 3 旧片 72 -> SIGBUS + 原槽号 3")

    _, pb71 = req("POST", "/v1/probe", {"film_no": 71}, 200)
    check(pb71["outcome"] == "read" and pb71["slot"] == 2 and pb71["open"] is True,
          "开放槽 2 的片 71 probe 正常直读")
    check([r["source_film_no"] for r in pb71["rows"]] == [71, 71]
          and pb71["rows"][0]["gray"] == G71U and pb71["rows"][1]["gray"] == G71L,
          "probe 返回槽 2 实读灰度与来源片号 71")

    st, insp72 = req("POST", "/v1/inspections", {"film_no": 72})
    check(st == 200 and insp72.get("reclaimed") is True and insp72["slot"] == 3,
          "常驻验片查回收槽旧片 72 只报槽已回收与原槽号 3")
    _, slots = req("GET", "/v1/slots", expect=200)
    check(pids_of(slots) == (apid, ipid), "一系列排查后常驻 PID 不变")

    # 扩回两槽：槽 3 页重新出现且为清空状态
    _, cfg2 = req("POST", "/v1/slots", {"retention_open": 2}, 200)
    s3 = {s["slot"]: s for s in cfg2["slots"]}[3]
    check(cfg2["retention_open"] == 2 and s3["open"] is True
          and s3["upper_film"] == 0 and s3["lower_film"] == 0,
          "扩回 2：槽 3 重新开放且占用已清空（行标签 0）")
    check(pids_of(cfg2) == (apid, ipid), "扩槽后 PID 仍不变")

    # 写入新片 73：槽 2 仍被 71 占用，按序应落到空的槽 3
    _, f73 = req("POST", "/v1/films",
                 {"film_no": 73, "upper": G73U, "lower": G73L, "retain": True}, 201)
    check(f73["slot"] == 3, "新留样片 73 写入扩回的槽 3")

    # 再验旧片 72：目录仍指向原槽 3，而槽 3 现属新片 73 -> 按新来源重扫
    _, done72 = req("POST", "/v1/inspections", {"film_no": 72}, 201)
    check(done72["complete"] is True and done72["rescan"] is True,
          "扩回写入新片后再验旧片 72 -> 标记重扫")
    check([r["source_film_no"] for r in done72["rows"]] == [73, 73],
          f"两行来源均为新片 73（实得 {[r['source_film_no'] for r in done72['rows']]}）")
    check(done72["rows"][0]["gray"] == G73U and done72["rows"][1]["gray"] == G73L,
          "实读灰度也是新片 73 的灰度")
    _, got72 = req("GET", "/v1/inspections/72", expect=200)
    check(got72["rescan"] is True and [r["source_film_no"] for r in got72["rows"]] == [73, 73],
          "按片号查询留存重扫结论")

    # 未防护 probe 此刻直读 72 原槽，同样读到新片内容（不再 SIGBUS）
    _, pb72b = req("POST", "/v1/probe", {"film_no": 72}, 200)
    check(pb72b["outcome"] == "read"
          and [r["source_film_no"] for r in pb72b["rows"]] == [73, 73],
          "槽扩回复用后 probe 读旧片号 72 -> 实读新片 73 来源")

    # 槽 2 的旧片 71 从未被裁，结论不变
    _, done71 = req("POST", "/v1/inspections", {"film_no": 71}, 201)
    check([r["source_film_no"] for r in done71["rows"]] == [71, 71]
          and done71["rescan"] is False, "未回收过的槽 2 旧片 71 仍不重扫")

    _, slots = req("GET", "/v1/slots", expect=200)
    check(pids_of(slots) == (apid, ipid), "完整生命周期结束两常驻 PID 始终不变")
    req("GET", "/healthz", expect=200)


def scenario_r5():
    print("R5：缩到 0 再扩回按序补位、参数校验、调槽别名")
    req("POST", "/v1/reset", {}, 200)
    req("POST", "/v1/films",
        {"film_no": 81, "upper": G81U, "lower": G81L, "retain": True}, 201)
    req("POST", "/v1/films",
        {"film_no": 82, "upper": G82U, "lower": G82L, "retain": True}, 201)

    _, cfg = req("POST", "/v1/slots/resize", {"count": 0}, 200)
    check(cfg["retention_open"] == 0, "POST /v1/slots/resize {count:0} 别名生效")
    _, p81 = req("POST", "/v1/probe", {"film_no": 81}, 200)
    _, p82 = req("POST", "/v1/probe", {"film_no": 82}, 200)
    check(p81["outcome"] == "sigbus" and p81["slot"] == 2
          and p82["outcome"] == "sigbus" and p82["slot"] == 3,
          "两槽都回收后，片 81/82 的 probe 分别在槽 2/3 报 SIGBUS")
    _, r81 = req("POST", "/v1/inspections", {"film_no": 81})
    check(r81.get("reclaimed") is True and r81["slot"] == 2,
          "常驻验片对槽 2 旧片 81 报回收")

    _, cfg2 = req("PUT", "/v1/slots/config", {"retention_open": 2}, 200)
    check(cfg2["retention_open"] == 2, "PUT /v1/slots/config 扩回两槽")

    _, f83 = req("POST", "/v1/films",
                 {"film_no": 83, "upper": G83U, "lower": G83L, "retain": True}, 201)
    _, f84 = req("POST", "/v1/films",
                 {"film_no": 84, "upper": G84U, "lower": G84L, "retain": True}, 201)
    check(f83["slot"] == 2 and f84["slot"] == 3,
          "扩回后新留样片按 2、3 顺序补位")

    _, i81 = req("POST", "/v1/inspections", {"film_no": 81}, 201)
    _, i82 = req("POST", "/v1/inspections", {"film_no": 82}, 201)
    check([r["source_film_no"] for r in i81["rows"]] == [83, 83]
          and i81["rescan"] is True, "旧片 81 按槽 2 新片 83 标记重扫")
    check([r["source_film_no"] for r in i82["rows"]] == [84, 84]
          and i82["rescan"] is True, "旧片 82 按槽 3 新片 84 标记重扫")

    _, g83 = req("GET", "/v1/probe?film_no=83", expect=200)
    check(g83["outcome"] == "read"
          and [r["source_film_no"] for r in g83["rows"]] == [83, 83],
          "GET probe 查询新片 83 实读正确")

    for bad in ({"retention_open": 3}, {"retention_open": -1},
                {"retention_open": "abc"}, {}):
        st, _ = req("POST", "/v1/slots", bad)
        check(st == 400, f"非法调槽参数 {bad} -> 400")
    st, _ = req("POST", "/v1/slots/config", {"retention_open": 2.5})
    check(st == 400, "非整数调槽参数 -> 400")

    req("POST", "/v1/slots", {"retention_open": 0}, 200)
    st, body = req("POST", "/v1/films",
                   {"film_no": 90, "upper": row(1), "lower": row(2),
                    "retain": True})
    check(st == 409 and "没有开放的留样槽" in body.get("error", ""),
          "retention_open=0 时提交留样片 -> 409")


def scenario_r6():
    print("R6：标记/试读别名，以及常规槽撕裂续读判定在新布局下保持")
    req("POST", "/v1/reset", {}, 200)
    _, f91 = req("POST", "/v1/films",
                 {"film_no": 91, "upper": G21U, "lower": G21L, "retained": True}, 201)
    _, f92 = req("POST", "/v1/films",
                 {"film_no": 92, "upper": G22U, "lower": G22L, "retention": True}, 201)
    check(f91["slot"] == 2 and f91["retain"] is True
          and f92["slot"] == 3 and f92["retain"] is True,
          "retained/retention 等留样标记别名均被识别并按序入槽")

    _, p1 = req("POST", "/v1/probes", {"film_no": 91}, 200)
    check(p1["outcome"] == "read" and p1["rows"][0]["source_film_no"] == 91,
          "POST /v1/probes 别名可用")
    _, p2 = req("POST", "/v1/raw-read", {"film_no": 92}, 200)
    check(p2["outcome"] == "read" and p2["rows"][1]["source_film_no"] == 92,
          "POST /v1/raw-read 别名可用")
    _, p3 = req("POST", "/v1/inspections/raw", {"film_no": 91}, 200)
    check(p3["outcome"] == "read" and p3["slot"] == 2,
          "POST /v1/inspections/raw 别名可用")
    _, p4 = req("POST", "/v1/inspections/92/probe", {}, 200)
    check(p4["outcome"] == "read" and p4["slot"] == 3,
          "POST /v1/inspections/{film}/probe 别名可用")

    # 常规槽：验片停在 101 上行后，103 只覆写槽 0 上行
    req("POST", "/v1/reset", {}, 200)
    _, slots0 = req("GET", "/v1/slots", expect=200)
    apid, ipid = pids_of(slots0)
    req("POST", "/v1/films",
        {"film_no": 101, "upper": G101U, "lower": G101L}, 201)
    req("POST", "/v1/films",
        {"film_no": 102, "upper": row(1200), "lower": row(1300)}, 201)
    _, hold = req("POST", "/v1/inspections", {"film_no": 101, "hold": True}, 201)
    check(hold["rows"][0]["source_film_no"] == 101, "验片先读常规槽 0 片 101 上行并停住")
    _, f103 = req("POST", "/v1/films",
                  {"film_no": 103, "upper": G101U, "lower": G101L, "hold": True}, 201)
    check(f103["slot"] == 0, "后片 103 轮转到常规槽 0，只覆写上行")
    _, torn = req("GET", "/v1/slots", expect=200)
    s0 = {s["slot"]: s for s in torn["slots"]}[0]
    check(s0["upper_film"] == 103 and s0["lower_film"] == 101,
          "常规槽 0 撕裂：上行标签 103、下行标签 101")
    _, done = req("POST", "/v1/inspections/101/continue", {}, 200)
    check([r["source_film_no"] for r in done["rows"]] == [101, 101]
          and done["rescan"] is False,
          "原停在行间的验片续读下行仍属 101，正确判定不重扫")
    req("POST", "/v1/acquisition/continue", {}, 200)

    # 等 103 整帧写完后重新验 101：两行来源都是 103 -> 重扫
    _, again = req("POST", "/v1/inspections", {"film_no": 101}, 201)
    check([r["source_film_no"] for r in again["rows"]] == [103, 103]
          and again["rescan"] is True,
          "常规槽被后片整帧覆写后，旧片 101 复验按新来源 103 判定重扫")
    _, slots = req("GET", "/v1/slots", expect=200)
    check(pids_of(slots) == (apid, ipid), "常规撕裂全过程常驻 PID 不变")


def main():
    import threading
    env = dict(os.environ, PORT=str(PORT), HOST="127.0.0.1")
    proc = subprocess.Popen([sys.executable, "-u", APP], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    logs = []

    def drain():
        try:
            for line in proc.stdout:
                logs.append(line.rstrip("\n"))
        except Exception:
            pass

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    failed = None
    try:
        for _ in range(100):
            try:
                req("GET", "/healthz", expect=200)
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("服务未就绪")
        scenario_r1()
        scenario_r2()
        scenario_r3()
        scenario_r4()
        scenario_r5()
        scenario_r6()
        print("全部留样/调容/试读场景通过", flush=True)
    except Exception as e:
        failed = e
        print(f"测试失败: {type(e).__name__}: {e}", flush=True)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        reader.join(timeout=3)
    if failed is not None:
        print("---- 服务输出（最后 80 行）----", flush=True)
        for line in logs[-80:]:
            print(line, flush=True)
        raise failed


if __name__ == "__main__":
    main()
