#!/usr/bin/env python3
"""
试扫服务：驱动采集/验片两个常驻 ELF 进程，复现并判定共享帧槽的撕裂读，
并提供留样槽在线调容与“按片号未防护试读”的排查能力。

帧区布局（见 elf/shared.h，页对齐可缩容）：
  - 槽 0、1：常规轮转槽，采集进程按 seq % 2 轮转，始终开放；
  - 槽 2、3：留样槽，POST /v1/films 带 retain 标记的片按序存入，
    不占常规轮转，沿用行间暂停，开放槽满后拒绝；
  - 在线把开放留样槽数设为 0..2 时，从尾部收槽：采集 ELF 清零被裁
    槽页并 ftruncate 缩短共享帧区；待裁槽上有采集/验片停在行间则 409。
  - 调槽全程两个常驻 ELF 的 PID 不变；GET /v1/slots 返回开放槽行片号
    与两个进程 PID。
  - POST /v1/probe 起一个持全槽映射的一次性 probe ELF 子进程未防护直读
    原槽：未采集 -> not_found；开放槽 -> 实读灰度与来源；已回收槽 ->
    子进程因 SIGBUS 终止，上报信号与原槽号。
  - 常驻验片进程遇到已回收槽旧片只回“槽已回收 + 原槽号”，不会退出。
  - 槽扩回并写入新片后，旧片按目录原槽读到新片来源标记 -> 重扫。

仅用 Python 标准库，无第三方依赖。
"""
import atexit
import json
import os
import queue
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROW_LEN = 8
GRAY_MAX = 65535
SHM_PATH = "/dev/shm/gsb_trial_scan"  # 与 elf/shared.h 的 GSB_SHM_NAME 对应

GSB_REG_SLOTS = 2          # 常规轮转槽数（0、1）
GSB_RET_SLOTS = 2          # 留样槽上限数（2、3），默认全部开放
GSB_MAX_SLOTS = GSB_REG_SLOTS + GSB_RET_SLOTS

BIN_DIR = Path(os.environ.get("GSB_BIN_DIR", Path(__file__).resolve().parent.parent / "bin"))
ACQUIRE_BIN = os.environ.get("GSB_ACQUIRE", str(BIN_DIR / "acquire"))
INSPECT_BIN = os.environ.get("GSB_INSPECT", str(BIN_DIR / "inspect"))
PROBE_BIN = os.environ.get("GSB_PROBE", str(BIN_DIR / "probe"))


class BadRequest(Exception):
    status = 400


class NotFound(Exception):
    status = 404


class Conflict(Exception):
    status = 409


class ElfError(Exception):
    status = 502


class ReclaimedSlot(Exception):
    """常驻验片端报告：片的原槽已随帧区缩短被回收（进程本身未退出）。"""

    def __init__(self, film_no, slot):
        self.film_no = film_no
        self.slot = slot
        super().__init__(f"片 {film_no} 的原槽 {slot} 已回收")


class Elf:
    """一个常驻 ELF 子进程：stdin 发命令，stdout 按行收应答（请求/应答一一对应）。"""

    def __init__(self, path, name, timeout=5.0):
        self.name = name
        self.timeout = timeout
        self.path = path
        self.proc = subprocess.Popen(
            [path], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True,
        )
        self.lines = queue.Queue()
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()
        greeting = self._get()
        if not greeting.startswith("READY"):
            raise ElfError(f"{name}: 握手失败: {greeting!r}")

    @property
    def pid(self):
        return self.proc.pid if self.proc is not None else None

    def _pump(self):
        try:
            for line in self.proc.stdout:
                self.lines.put(line.rstrip("\n"))
        finally:
            self.lines.put(None)  # EOF

    def _get(self):
        try:
            item = self.lines.get(timeout=self.timeout)
        except queue.Empty:
            raise ElfError(f"{self.name}: 应答超时")
        if item is None:
            rc = self.proc.returncode
            raise ElfError(f"{self.name}: 进程已退出（returncode={rc}）")
        return item

    def cmd(self, line):
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        resp = self._get()
        if resp.startswith("ERR"):
            self._raise_mapped(resp)
        return resp

    def _raise_mapped(self, resp):
        kv = parse_kv(resp)[1]
        msg = f"{self.name}: {resp}"
        if "reclaimed" in resp:
            raise ReclaimedSlot(int(kv.get("film", 0) or 0),
                                int(kv.get("slot", -1) or -1))
        if "not-found" in resp:
            raise NotFound(msg)
        if "held" in resp or "not-held" in resp:
            raise Conflict(msg)
        raise ElfError(msg)

    def stop(self):
        try:
            if self.proc.poll() is None:
                self.proc.stdin.write("QUIT\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=2)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def parse_kv(resp):
    """'OK UPPER film=11 slot=0 src=11 gray=1,2,...' -> (动作, {键: 值})"""
    parts = resp.split()
    kv = {}
    for tok in parts[1:]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            kv[k] = v
    return (parts[1] if len(parts) > 1 else ""), kv


def parse_gray(csv):
    return [int(x) for x in csv.split(",")]


def row_from_kv(kv, row_name=None):
    return {
        "row": row_name or kv.get("row", "?"),
        "slot": int(kv["slot"]),
        "source_film_no": int(kv["src"]) if "src" in kv else int(kv.get("source", 0)),
        "gray": parse_gray(kv["gray"]),
    }


class Controller:
    """持有两个常驻 ELF 进程与全部试扫状态；所有操作串行化。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.acquire = None
        self.inspect = None
        self.reset()

    # ---- 进程与共享帧区 ----

    def reset(self):
        with self.lock:
            self._stop_processes()
            try:
                os.unlink(SHM_PATH)
            except OSError:
                pass
            self.acquire = Elf(ACQUIRE_BIN, "acquire")
            try:
                self.inspect = Elf(INSPECT_BIN, "inspect")
            except Exception:
                self.acquire.stop()
                raise
            self.films = {}             # film_no -> 送采记录
            self.inspections = {}       # film_no -> 验片记录
            self.held_film = None       # 采集端停在上下行之间的片号
            self.held_inspection = None # 验片端停在上下行之间的片号
            # 留样槽在线状态（与采集 ELF 头区 ret_open 同步）
            self.ret_open = GSB_RET_SLOTS
            self.ret_occupancy = {}     # 开放留样槽号 -> 占用该片号

    def _stop_processes(self):
        for proc in (self.acquire, self.inspect):
            if proc is not None:
                proc.stop()
        self.acquire = self.inspect = None

    def stop(self):
        with self.lock:
            self._stop_processes()
            try:
                os.unlink(SHM_PATH)
            except OSError:
                pass

    # ---- 采集端 ----

    def _alloc_ret_slot(self, film_no):
        """按序在当前开放的留样槽 2..2+ret_open-1 中找第一个空槽；满则 409。"""
        # 同片号重送时先释放它原占的留样槽，避免重复占用
        old = self.films.get(film_no)
        if old is not None and old.get("retain"):
            old_slot = old.get("slot")
            if self.ret_occupancy.get(old_slot) == film_no:
                self.ret_occupancy.pop(old_slot, None)
        for slot in range(GSB_REG_SLOTS, GSB_REG_SLOTS + self.ret_open):
            if slot not in self.ret_occupancy:
                return slot
        if self.ret_open == 0:
            raise Conflict("当前没有开放的留样槽（retention_open=0），请先在线开槽（0..2）")
        open_slots = list(range(GSB_REG_SLOTS, GSB_REG_SLOTS + self.ret_open))
        raise Conflict(
            f"留样槽已满：开放槽 {open_slots} 均已暂存留样片，满槽拒绝；"
            "可在线缩容回收尾部槽或 POST /v1/reset")

    def submit_film(self, film_no, upper, lower, hold, retain=False):
        with self.lock:
            if self.held_film is not None:
                raise Conflict(
                    f"采集端停在片 {self.held_film} 的上/下行之间，"
                    "请先 POST /v1/acquisition/continue")
            slot = None
            if retain:
                slot = self._alloc_ret_slot(film_no)
                resp = self.acquire.cmd(
                    f"RFILM {film_no} {slot} "
                    f"{','.join(map(str, upper))} {','.join(map(str, lower))}")
            else:
                resp = self.acquire.cmd(
                    f"FILM {film_no} {','.join(map(str, upper))} "
                    f"{','.join(map(str, lower))}")
            _, kv = parse_kv(resp)
            slot = int(kv["slot"])
            rec = {
                "film_no": film_no,
                "slot": slot,
                "retain": bool(retain),
                "upper": upper,
                "lower": lower,
                "rows_written": ["upper"],
                "held": True,
                "slot_open": slot < GSB_REG_SLOTS + self.ret_open,
            }
            if retain:
                self.ret_occupancy[slot] = film_no
            if hold:
                self.held_film = film_no
            else:
                self._write_lower(rec)
            self.films[film_no] = rec
            return rec

    def _write_lower(self, rec):
        resp = self.acquire.cmd("STEP")
        _, kv = parse_kv(resp)
        rec["rows_written"].append("lower")
        rec["held"] = False
        self.held_film = None

    def continue_acquisition(self):
        with self.lock:
            if self.held_film is None:
                raise Conflict("采集端当前没有停在上下行之间的片")
            rec = self.films[self.held_film]
            self._write_lower(rec)
            return rec

    # ---- 留样槽在线调容 ----

    def set_retention_open(self, n):
        with self.lock:
            if isinstance(n, bool) or not isinstance(n, int) \
                    or n < 0 or n > GSB_RET_SLOTS:
                raise BadRequest(f"开放留样槽数必须是 0..{GSB_RET_SLOTS} 的整数")
            old = self.ret_open
            if n == old:
                return self.slots_dump()

            cut_slots = []
            if n < old:
                # 缩减从尾部收槽：本次被裁的留样槽号区间 [2+n, 2+old)
                cut_slots = list(range(GSB_REG_SLOTS + n, GSB_REG_SLOTS + old))
                if self.held_film is not None:
                    hrec = self.films.get(self.held_film)
                    if hrec is not None and hrec.get("slot") in cut_slots:
                        raise Conflict(
                            f"待裁槽 {hrec['slot']} 上采集端正停在行间"
                            f"（片 {self.held_film} 的上/下行之间），拒绝缩槽；"
                            "请先 POST /v1/acquisition/continue")
                if self.held_inspection is not None:
                    irec = self.inspections.get(self.held_inspection) or {}
                    islot = irec.get("slot")
                    if islot is None and irec.get("rows"):
                        islot = irec["rows"].get("upper", {}).get("slot")
                    if islot in cut_slots:
                        raise Conflict(
                            f"待裁槽 {islot} 上验片端正停在行间"
                            f"（片 {self.held_inspection} 的上/下行之间），拒绝缩槽；"
                            "请先 POST /v1/inspections/"
                            f"{self.held_inspection}/continue")

            # 通知常驻采集 ELF 清零被裁页并按页 ftruncate；进程 PID 不变
            resp = self.acquire.cmd(f"RESIZE {n}")
            _, kv = parse_kv(resp)
            elf_ret_open = int(kv.get("ret_open", n))
            if elf_ret_open != n:
                raise ElfError(f"RESIZE 后头区 ret_open={elf_ret_open} 与请求 {n} 不一致")

            self.ret_open = n
            if n < old:
                for s in cut_slots:
                    self.ret_occupancy.pop(s, None)
                for frec in self.films.values():
                    if frec.get("retain") and frec.get("slot") in cut_slots:
                        frec["slot_open"] = False
                        frec["reclaimed"] = True
            else:
                # 扩回的尾部槽页是清零的空页
                for s in range(GSB_REG_SLOTS + old, GSB_REG_SLOTS + n):
                    self.ret_occupancy.pop(s, None)
            return self.slots_dump()

    # ---- 验片端（常驻、受保护） ----

    def start_inspection(self, film_no, hold):
        with self.lock:
            if self.held_inspection is not None:
                raise Conflict(
                    f"验片端停在片 {self.held_inspection} 的上/下行之间，"
                    f"请先 POST /v1/inspections/{self.held_inspection}/continue")
            try:
                resp = self.inspect.cmd(f"FILM {film_no}")
            except ReclaimedSlot as e:
                # 常驻验片端安全上报：只报槽已回收与原槽号，进程不退出
                rec = {
                    "film_no": film_no,
                    "rows": {},
                    "complete": False,
                    "rescan": None,
                    "reclaimed": True,
                    "slot": e.slot,
                }
                self.inspections[film_no] = rec
                return rec
            rec = {"film_no": film_no, "rows": {}, "complete": False,
                   "rescan": None, "reclaimed": False}
            upper = self._parse_row(resp, "upper")
            rec["rows"]["upper"] = upper
            rec["slot"] = upper["slot"]
            if hold:
                self.held_inspection = film_no
            else:
                self._read_lower(rec)
            self.inspections[film_no] = rec
            return rec

    def _parse_row(self, resp, row_name):
        _, kv = parse_kv(resp)
        return row_from_kv(kv, row_name)

    def _read_lower(self, rec):
        resp = self.inspect.cmd("STEP")
        rec["rows"]["lower"] = self._parse_row(resp, "lower")
        rec["complete"] = True
        self.held_inspection = None
        film_no = rec["film_no"]
        rec["rescan"] = any(
            r["source_film_no"] != film_no for r in rec["rows"].values())

    def continue_inspection(self, film_no):
        with self.lock:
            if self.held_inspection is None:
                raise Conflict("验片端当前没有停在上下行之间的片")
            if self.held_inspection != film_no:
                raise Conflict(
                    f"验片端停的是片 {self.held_inspection}，不是片 {film_no}")
            rec = self.inspections[film_no]
            try:
                self._read_lower(rec)
            except ReclaimedSlot as e:
                rec["reclaimed"] = True
                rec["slot"] = e.slot
                rec["complete"] = False
                rec["rescan"] = None
                self.held_inspection = None
            return rec

    def get_inspection(self, film_no):
        with self.lock:
            rec = self.inspections.get(film_no)
            if rec is None:
                raise NotFound(f"片 {film_no} 没有验片记录")
            return rec

    # ---- 按片号未防护试读（一次性独立 probe 子进程） ----

    def probe_film(self, film_no):
        with self.lock:
            if not (os.path.exists(PROBE_BIN) and os.access(PROBE_BIN, os.X_OK)):
                raise ElfError(f"未防护试读 ELF 不存在或不可执行: {PROBE_BIN}（请先 make）")
            rec = self.films.get(film_no)
            slot_hint = rec["slot"] if rec is not None else None
            p = subprocess.Popen(
                [PROBE_BIN, str(film_no)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                stdout, stderr = p.communicate(timeout=8.0)
            except subprocess.TimeoutExpired:
                p.kill()
                stdout, stderr = p.communicate()
                raise ElfError(f"probe 试读片 {film_no} 超时")

            lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
            target = None
            rows = []
            err_resp = None
            for ln in lines:
                action, kv = parse_kv(ln)
                if action == "TARGET":
                    target = kv
                elif action == "ROW":
                    rows.append(row_from_kv(kv))
                elif ln.startswith("ERR"):
                    err_resp = ln

            base = {
                "film_no": film_no,
                "probe_pid": p.pid,
                "probe_bin": PROBE_BIN,
                "resident_acquire_pid": self.acquire.pid,
                "resident_inspect_pid": self.inspect.pid,
            }

            # 子进程被信号终止（回收槽直读 -> SIGBUS）
            if p.returncode is not None and p.returncode < 0:
                sig_no = -p.returncode
                try:
                    sig_name = signal.Signals(sig_no).name
                except ValueError:
                    sig_name = f"SIG{sig_no}"
                slot = int(target["slot"]) if target and "slot" in target else slot_hint
                outcome = "sigbus" if sig_no == signal.SIGBUS else "signal"
                return {
                    **base,
                    "outcome": outcome,
                    "status": outcome,
                    "result": outcome,
                    "exists": True,
                    "open": False,
                    "slot": slot,
                    "signal": sig_name,
                    "signal_name": sig_name,
                    "signal_no": sig_no,
                    "signum": sig_no,
                    "exit_code": p.returncode,
                    "terminated_by_signal": True,
                    "rows": rows,
                    "message": (
                        f"未防护试读子进程（pid={p.pid}）直读原槽 {slot} 时"
                        f"被 {sig_name}（信号 {sig_no}）终止：共享帧区缩短后"
                        "该槽页已回收，旧的全槽映射直读触发总线错误"),
                }

            if p.returncode != 0:
                detail = (stderr or "").strip()
                raise ElfError(
                    f"probe 试读片 {film_no} 异常退出 code={p.returncode}: {detail}")

            if err_resp is not None and "not-found" in err_resp:
                return {
                    **base,
                    "outcome": "not_found",
                    "status": "not_found",
                    "result": "not_found",
                    "exists": False,
                    "open": False,
                    "slot": None,
                    "signal": None,
                    "signal_name": None,
                    "signal_no": None,
                    "signum": None,
                    "exit_code": p.returncode,
                    "terminated_by_signal": False,
                    "rows": [],
                    "message": f"片 {film_no} 未采集，片号目录中不存在（{err_resp}）",
                }

            slot = int(target["slot"]) if target and "slot" in target else slot_hint
            if not rows and target is None:
                raise ElfError(
                    f"probe 未返回有效结果: stdout={stdout!r} stderr={stderr!r}")
            return {
                **base,
                "outcome": "read",
                "status": "read",
                "result": "read",
                "exists": True,
                "open": True,
                "slot": slot,
                "signal": None,
                "signal_name": None,
                "signal_no": None,
                "signum": None,
                "exit_code": p.returncode,
                "terminated_by_signal": False,
                "rows": rows,
                "message": f"未防护试读直读开放槽 {slot} 成功，返回实读灰度与来源片号",
            }

    # ---- 槽位排查 ----

    def slots_dump(self):
        with self.lock:
            resp = self.inspect.cmd("DUMP")
            _, kv = parse_kv(resp)
            ret_open = int(kv.get("ret_open", self.ret_open))
            slots = []
            for i in range(GSB_MAX_SLOTS):
                is_ret = i >= GSB_REG_SLOTS
                is_open = i < GSB_REG_SLOTS + ret_open
                slots.append({
                    "slot": i,
                    "open": is_open,
                    "kind": "retention" if is_ret else "regular",
                    "upper_film": int(kv.get(f"s{i}u", 0) or 0),
                    "lower_film": int(kv.get(f"s{i}l", 0) or 0),
                })
            return {
                "slots": slots,
                "retention_open": ret_open,
                "retention_slots": ret_open,
                "max_retention_slots": GSB_RET_SLOTS,
                "open_retention_slots": list(
                    range(GSB_REG_SLOTS, GSB_REG_SLOTS + ret_open)),
                "open_slots": list(range(GSB_REG_SLOTS + ret_open)),
                "acquire_pid": self.acquire.pid,
                "inspect_pid": self.inspect.pid,
                "pids": {
                    "acquire": self.acquire.pid,
                    "inspect": self.inspect.pid,
                },
                "acquisition_held": self.held_film,
                "inspection_held": self.held_inspection,
            }


def inspection_view(rec):
    rows = [rec["rows"][k] for k in ("upper", "lower") if k in rec["rows"]]
    view = {
        "film_no": rec["film_no"],
        "complete": rec["complete"],
        "rescan": rec["rescan"],
        "rows": rows,
    }
    if rec.get("slot") is not None:
        view["slot"] = rec["slot"]
    if rec.get("reclaimed"):
        view["reclaimed"] = True
        view["status"] = "slot_reclaimed"
        view["message"] = (
            f"片 {rec['film_no']} 的原槽 {rec['slot']} 已回收"
            "（共享帧区已缩短）；常驻验片进程未直读该槽，PID 不变")
    return view


CONTROLLER = None  # main() 里赋值


def valid_row(value, name):
    if (not isinstance(value, list) or len(value) != ROW_LEN
            or any(isinstance(v, bool) or not isinstance(v, int)
                   or v < 0 or v > GRAY_MAX for v in value)):
        raise BadRequest(f"{name} 必须是 {ROW_LEN} 个 0..{GRAY_MAX} 的整数")
    return value


def valid_film_no(value):
    if isinstance(value, bool) or not isinstance(value, int) \
            or value <= 0 or value > 0x7FFFFFFF:
        raise BadRequest("film_no 必须是 1..2147483647 的整数")
    return value


def truthy(v):
    if isinstance(v, bool):
        return v
    if v is None:
        return False
    return str(v).lower() in ("1", "true", "yes", "on", "留样", "retain")


RETENTION_KEYS = ("retain", "retained", "retention", "keep", "keep_sample",
                  "sample", "liuyang", "留样")
RETENTION_KIND_VALUES = ("retention", "retain", "retained", "sample",
                         "liuyang", "留样")
SLOT_COUNT_KEYS = ("retention_open", "retention_slots", "open_retention_slots",
                   "open_retention", "online_retention", "online_slots",
                   "retention", "open", "count", "n", "slots")


def is_retention_request(body, qs):
    for k in RETENTION_KEYS:
        if k in body and truthy(body.get(k)):
            return True
    for k in ("kind", "type", "storage", "class"):
        v = body.get(k)
        if isinstance(v, str) and v.strip().lower() in RETENTION_KIND_VALUES:
            return True
    for k in RETENTION_KEYS:
        if k in qs and truthy((qs.get(k) or [None])[0]):
            return True
    return False


def slot_count_from(body, qs):
    """从多种可能的字段名/查询参数中解析开放留样槽数 0..2。"""
    for k in SLOT_COUNT_KEYS:
        if k in body and body.get(k) is not None:
            v = body.get(k)
            if isinstance(v, bool):
                raise BadRequest(f"{k} 必须是 0..2 的整数")
            if isinstance(v, int):
                n = v
            else:
                try:
                    n = int(str(v).strip())
                except (ValueError, TypeError):
                    raise BadRequest(f"{k} 不是整数: {v!r}")
            if not 0 <= n <= GSB_RET_SLOTS:
                raise BadRequest(f"开放留样槽数必须是 0..{GSB_RET_SLOTS}（收到 {n}）")
            return n
    for k in SLOT_COUNT_KEYS:
        if k in qs:
            raw = (qs.get(k) or [""])[0]
            try:
                n = int(str(raw).strip())
            except (ValueError, TypeError):
                raise BadRequest(f"查询参数 {k} 不是整数: {raw!r}")
            if not 0 <= n <= GSB_RET_SLOTS:
                raise BadRequest(f"开放留样槽数必须是 0..{GSB_RET_SLOTS}（收到 {n}）")
            return n
    raise BadRequest("请指定开放留样槽数（0..2），如 {\"retention_open\": 2}")


def film_no_from(body, qs):
    raw = body.get("film_no")
    if raw is None:
        raw = body.get("film")
    if raw is None:
        for k in ("film_no", "film"):
            if k in qs:
                raw = (qs.get(k) or [None])[0]
                break
    if raw is None:
        raise BadRequest("缺少 film_no")
    if isinstance(raw, str):
        try:
            raw = int(raw.strip())
        except ValueError:
            raise BadRequest(f"film_no 不是整数: {raw!r}")
    return valid_film_no(raw)


class Handler(BaseHTTPRequestHandler):
    server_version = "GSBTrialScan/2.0"
    protocol_version = "HTTP/1.1"

    # ---- 基础 ----

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw)
        except ValueError:
            raise BadRequest("请求体不是合法 JSON")
        if not isinstance(data, dict):
            raise BadRequest("请求体必须是 JSON 对象")
        return data

    def _dispatch(self, method):
        try:
            url = urlparse(self.path)
            qs = parse_qs(url.query)
            segs = [s for s in url.path.split("/") if s]
            result = self.route(method, segs, qs)
            status, obj = result
            self._send(status, obj)
        except ReclaimedSlot as e:
            # 兜底：正常流程中 Controller 已把它变成验片记录视图
            self._send(200, {
                "film_no": e.film_no, "slot": e.slot,
                "reclaimed": True, "status": "slot_reclaimed",
                "message": str(e),
            })
        except (BadRequest, NotFound, Conflict, ElfError) as e:
            self._send(e.status, {"error": str(e)})
        except BrokenPipeError:
            pass
        except Exception as e:  # 兜底，保证返回 JSON
            self._send(500, {"error": f"内部错误: {e}"})

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    # ---- 路由 ----

    def route(self, method, segs, qs):
        ctl = CONTROLLER
        if method == "GET" and segs == ["healthz"]:
            return 200, {"status": "ok"}
        if method == "GET" and not segs:
            return 200, {
                "service": "trial-scan",
                "version": 2,
                "endpoints": [
                    "POST /v1/films {film_no, upper[8], lower[8], hold?, retain?}",
                    "POST /v1/acquisition/continue",
                    "GET  /v1/films",
                    "POST /v1/inspections {film_no, hold?}",
                    "POST /v1/inspections/{film_no}/continue",
                    "GET  /v1/inspections/{film_no}",
                    "GET  /v1/inspections",
                    "GET  /v1/slots            # 开放槽行片号 + acquire/inspect PID",
                    "POST /v1/slots {retention_open:0..2}  # 在线调留样槽（别名 /v1/slots/config）",
                    "POST /v1/probe {film_no}  # 独立全槽映射子进程未防护试读（SIGBUS 上报）",
                    "POST /v1/reset",
                ],
            }

        if segs[:1] != ["v1"]:
            raise NotFound("未知路径")

        # 采集端
        if method == "POST" and segs == ["v1", "films"]:
            body = self._body()
            film_no = valid_film_no(body.get("film_no"))
            upper = valid_row(body.get("upper"), "upper")
            lower = valid_row(body.get("lower"), "lower")
            hold = truthy(body.get("hold")) or truthy((qs.get("hold") or [None])[0])
            retain = is_retention_request(body, qs)
            rec = ctl.submit_film(film_no, upper, lower, hold, retain=retain)
            return 201, rec
        if method == "GET" and segs == ["v1", "films"]:
            return 200, {"films": list(ctl.films.values())}
        if method == "POST" and segs == ["v1", "acquisition", "continue"]:
            return 200, ctl.continue_acquisition()

        # 验片端（常驻受保护进程）
        if method == "POST" and segs == ["v1", "inspections"]:
            body = self._body()
            film_no = valid_film_no(body.get("film_no"))
            hold = truthy(body.get("hold")) or truthy((qs.get("hold") or [None])[0])
            rec = ctl.start_inspection(film_no, hold)
            status = 200 if rec.get("reclaimed") else 201
            return status, inspection_view(rec)
        if method == "GET" and segs == ["v1", "inspections"]:
            return 200, {"inspections": [inspection_view(r)
                                         for r in ctl.inspections.values()]}
        if len(segs) == 3 and segs[:2] == ["v1", "inspections"]:
            if method == "POST" and segs[2] in ("raw", "probe"):
                body = self._body()
                return 200, ctl.probe_film(film_no_from(body, qs))
            film_no = self._path_film_no(segs[2])
            if method == "GET":
                return 200, inspection_view(ctl.get_inspection(film_no))
        if len(segs) == 4 and segs[:2] == ["v1", "inspections"] and segs[3] == "continue":
            film_no = self._path_film_no(segs[2])
            if method == "POST":
                return 200, inspection_view(ctl.continue_inspection(film_no))
        if len(segs) == 4 and segs[:2] == ["v1", "inspections"] and segs[3] == "probe":
            film_no = self._path_film_no(segs[2])
            if method == "POST":
                return 200, ctl.probe_film(film_no)

        # 槽位排查与在线调容
        if method == "GET" and segs == ["v1", "slots"]:
            return 200, ctl.slots_dump()
        if method in ("POST", "PUT") and segs == ["v1", "slots"]:
            body = self._body()
            n = slot_count_from(body, qs)
            return 200, ctl.set_retention_open(n)
        if method in ("POST", "PUT") and len(segs) == 3 \
                and segs[:2] == ["v1", "slots"] \
                and segs[2] in ("config", "retention", "open", "resize"):
            body = self._body()
            n = slot_count_from(body, qs)
            return 200, ctl.set_retention_open(n)

        # 按片号未防护试读（独立 probe 子进程），提供多组等价路径
        if method == "POST" and segs in (
                ["v1", "probe"], ["v1", "probes"],
                ["v1", "raw-read"], ["v1", "raw_read"],
                ["v1", "probe-read"], ["v1", "probe_read"], ["v1", "raw"]):
            body = self._body()
            return 200, ctl.probe_film(film_no_from(body, qs))
        if method == "GET" and segs in (["v1", "probe"], ["v1", "probes"]):
            return 200, ctl.probe_film(film_no_from({}, qs))

        # 帧区与复位
        if method == "POST" and segs == ["v1", "reset"]:
            ctl.reset()
            return 200, {"status": "reset"}

        raise NotFound("未知路径")

    @staticmethod
    def _path_film_no(seg):
        try:
            return valid_film_no(int(seg))
        except ValueError:
            raise BadRequest(f"片号不是整数: {seg!r}")


def main():
    global CONTROLLER
    port = int(os.environ.get("PORT", "8080"))
    host = os.environ.get("HOST", "0.0.0.0")
    CONTROLLER = Controller()
    atexit.register(CONTROLLER.stop)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    print(f"trial-scan service on http://{host}:{port} "
          f"(acquire={ACQUIRE_BIN}, inspect={INSPECT_BIN}, probe={PROBE_BIN})",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
