#!/usr/bin/env python3
"""交班盘点功能端到端自测：起真实 uvicorn 子进程，覆盖盘点全部关键规则。

用法：  python3 tests/inventory_selftest.py
覆盖：
  开单快照（开单时可领号）/ 同时仅一张在办 / 同单幂等开单 /
  盘点期间照常换签并按 WAL 序号核算“盘中领用” /
  没扫到的可领号列短缺并停发（封签查询显示停发、取号自动跳过）/
  扫到已不可领或从未入盒的号列多扫 /
  差异清单+停发同帧落盘 / 结单重试返回首次清单且不新写 WAL /
  未结单盘点重启后续办 / 结单落盘后崩溃、重启重试取回首次清单 /
  二次重启清单仍在 / 网页已包含盘点 UI。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = int(os.environ.get("INV_TEST_PORT", "8792"))
BASE = f"http://127.0.0.1:{PORT}"

passed, failed = [], []


def check(name, cond, detail=""):
    (passed if cond else failed).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  | {detail}" if detail else ""))


def api(method, path, body=None, timeout=10):
    req = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def get_raw(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return r.status, r.read().decode("utf-8")


def start_server(data_dir, log_path, preset):
    env = dict(os.environ, DATA_DIR=data_dir, PRESET=preset)
    logf = open(log_path, "ab")
    p = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env=env, stdout=logf, stderr=subprocess.STDOUT)
    for _ in range(150):
        if p.poll() is not None:
            raise RuntimeError(f"server exited early, see {log_path}")
        try:
            s, b = api("GET", "/api/health")
            if s == 200:
                return p, b["pid"]
        except Exception:
            time.sleep(0.1)
    raise RuntimeError(f"server did not start, see {log_path}")


def stop_server(p):
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


def wait_exit(p, timeout=10):
    try:
        p.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


def phase_reconciliation(tmp):
    """阶段一：核算规则、停发、幂等重试、取号跳过。"""
    data_dir = os.path.join(tmp, "data-a")
    log_path = os.path.join(tmp, "server-a.log")
    preset = os.path.join(ROOT, "tests", "preset_test.json")
    print(f"[phase A] 核算/停发/幂等  data_dir={data_dir}")
    p, pid = start_server(data_dir, log_path, preset)
    try:
        s, html = get_raw("/")
        check("A00 网页已包含盘点工作台与接口",
              s == 200 and "交班盘点单" in html and "/api/inventory/close" in html
              and "封签查询" in html)

        st = api("GET", "/api/state")[1]
        check("A01 首次播种：3 仪表 + 4 盒号",
              len(st["instruments"]) == 3 and st["pool_remaining"] == 4
              and st["pool_claimable"] == 4)

        print("-- A1 开盘点单：快照开单时可领号")
        s, b = api("POST", "/api/inventory/open", {"inv_no": "INV-1"})
        check("A1 开单成功，可领快照=SL-2001~2004，wal_synced=1",
              s == 200 and b["status"] == "open" and b["wal_synced"] == 1
              and b["inventory"]["claimable"] == ["SL-2001", "SL-2002", "SL-2003", "SL-2004"]
              and isinstance(b["inventory"]["seq"], int), json.dumps(b, ensure_ascii=False))

        print("-- A2 同时只能一张在办")
        s, b = api("POST", "/api/inventory/open", {"inv_no": "INV-2"})
        check("A2 第二张单被拒 409 inventory_in_progress 并带回当前单",
              s == 409 and b["status"] == "inventory_in_progress"
              and b["current"]["inv_no"] == "INV-1", json.dumps(b, ensure_ascii=False))
        s, b = api("GET", "/api/inventory/current")
        check("A2 GET current 返回在办 INV-1", s == 200 and b["status"] == "open"
              and b["inventory"]["inv_no"] == "INV-1")
        s, b = api("POST", "/api/inventory/open", {"inv_no": "INV-1"})
        check("A2 同单号重复开单幂等返回快照（不新写 WAL）",
              s == 200 and b["replayed"] is True and b["wal_synced"] == 0)

        print("-- A3 盘点期间照常换签：SL-1001 -> SL-2001（盘中领用）")
        s, b = api("POST", "/api/replace",
                   {"order_no": "JD-INV-1", "old_seal": "SL-1001"})
        check("A3 盘点中换签成功取 SL-2001",
              s == 200 and b["new_seal"] == "SL-2001" and b["wal_synced"] == 1,
              json.dumps(b, ensure_ascii=False))

        print("-- A4 一次提交实扫号并结单，按 WAL 顺序核算")
        scans = ["SL-2002", "SL-2004", "SL-1002", "SL-9999"]
        s, b = api("POST", "/api/inventory/close",
                   {"inv_no": "INV-1", "scanned": scans})
        r = b.get("result", {})
        sm = r.get("summary", {})
        check("A4 结单 200 且 wal_synced=1",
              s == 200 and b["status"] == "closed" and b["wal_synced"] == 1,
              json.dumps(b, ensure_ascii=False)[:600])
        check("A4 汇总：可领4/实扫4/领用1/相符2/短缺1/多扫2/停发1",
              sm == {"claimable": 4, "scanned": 4, "claimed_during": 1, "present": 2,
                     "shortage": 1, "over_scan": 2, "stopped": 1},
              json.dumps(sm, ensure_ascii=False))
        check("A4 盘中领用=SL-2001 且关联换签单 JD-INV-1",
              [i["seal"] for i in r.get("claimed_during", [])] == ["SL-2001"]
              and r["claimed_during"][0]["order_no"] == "JD-INV-1"
              and r["claimed_during"][0]["seq"] > r["open_seq"])
        check("A4 没扫到的 SL-2003 列短缺并进入停发集合",
              r.get("shortages") == ["SL-2003"] and r.get("stopped") == ["SL-2003"])
        check("A4 在盒相符=SL-2002/SL-2004", r.get("present") == ["SL-2002", "SL-2004"])
        over = {o["seal"]: o["reason"] for o in r.get("over_scans", [])}
        check("A4 多扫 SL-1002/SL-9999 均判定从未入盒",
              over.get("SL-1002") == "never_in_box" and over.get("SL-9999") == "never_in_box",
              json.dumps(over, ensure_ascii=False))

        print("-- A5 停发状态落盘后：封签查询显示停发，state 可见")
        s, b = api("GET", "/api/seals/SL-2003")
        check("A5 GET /api/seals/SL-2003 返回 stopped_issuance 与盘点单号",
              s == 200 and b["where"] == "stopped"
              and b["status"] == "stopped_issuance" and b["stopped_by"] == "INV-1",
              json.dumps(b, ensure_ascii=False))
        st = api("GET", "/api/state")[1]
        stopped = {x["seal"]: x["inv_no"] for x in st["inventory"]["stopped"]}
        check("A5 state.inventory.stopped 含 SL-2003->INV-1", stopped.get("SL-2003") == "INV-1")
        pool2003 = next(p for p in st["pool"] if p["seal"] == "SL-2003")
        check("A5 SL-2003 账面仍 unused 但带 stopped 标记",
              pool2003["status"] == "unused" and pool2003["stopped"] is True)
        inv_row = next(v for v in st["inventory"]["orders"] if v["inv_no"] == "INV-1")
        check("A5 盘点台账 INV-1 已结单且短缺数=1",
              inv_row["status"] == "closed" and inv_row["summary"]["shortage"] == 1)

        print("-- A6 结单重试：返回首次清单，不新写 WAL")
        syncs_before = api("GET", "/api/state")[1]["wal"]["sync_count"]
        s, b = api("POST", "/api/inventory/close",
                   {"inv_no": "INV-1", "scanned": ["SL-2003", "totally", "different"]})
        check("A6 重试 200 replayed=true wal_synced=0",
              s == 200 and b["replayed"] is True and b["wal_synced"] == 0)
        check("A6 重试返回的是首次扫描清单（而非本次入参）",
              b["result"]["scanned"] == scans and b["result"]["shortages"] == ["SL-2003"])
        check("A6 全局 fsync 次数未增加",
              api("GET", "/api/state")[1]["wal"]["sync_count"] == syncs_before)
        s, b = api("GET", "/api/inventory/INV-1")
        check("A6 GET 盘点单同样取回首次清单",
              s == 200 and b["status"] == "closed"
              and b["result"]["scanned"] == scans)

        print("-- A7 不存在的盘点单")
        s, b = api("GET", "/api/inventory/NOPE")
        check("A7 GET 未知盘点单 404 inventory_not_found",
              s == 404 and b["status"] == "inventory_not_found")
        s, b = api("POST", "/api/inventory/close", {"inv_no": "NOPE", "scanned": []})
        check("A7 结不存在的单 404", s == 404 and b["status"] == "inventory_not_found")

        print("-- A8 停发号在换签取号时被跳过")
        s, b = api("POST", "/api/replace",
                   {"order_no": "JD-INV-2", "old_seal": "SL-1002"})
        check("A8a SL-1002 换签取 SL-2002（SL-2001 已用）",
              s == 200 and b["new_seal"] == "SL-2002", json.dumps(b, ensure_ascii=False))
        s, b = api("POST", "/api/replace",
                   {"order_no": "JD-INV-3", "old_seal": "SL-1003"})
        check("A8b SL-1003 换签跳过停发的 SL-2003，取 SL-2004",
              s == 200 and b["new_seal"] == "SL-2004", json.dumps(b, ensure_ascii=False))
        s, b = api("GET", "/api/seals/SL-2003")
        check("A8c 被跳过的 SL-2003 仍为停发、未被发出",
              s == 200 and b["where"] == "stopped")
    finally:
        stop_server(p)
    return data_dir, log_path


def phase_restart(tmp):
    """阶段二：未结单重启续办 + 结单落盘后崩溃/重启重试首次清单 + 耐久。"""
    data_dir = os.path.join(tmp, "data-b")
    log_path = os.path.join(tmp, "server-b.log")
    preset = os.path.join(ROOT, "tests", "preset_test.json")
    print(f"[phase B] 重启续办 / 回执丢失重试  data_dir={data_dir}")
    p, pid1 = start_server(data_dir, log_path, preset)
    try:
        print("-- B1 开单后做一笔盘中领签，然后杀进程（模拟重启）")
        s, b = api("POST", "/api/inventory/open", {"inv_no": "INV-RESTART"})
        check("B1 开 INV-RESTART 成功", s == 200 and b["status"] == "open")
        s, b = api("POST", "/api/replace",
                   {"order_no": "JD-R1", "old_seal": "SL-1001"})
        check("B1 盘点中领走 SL-2001", s == 200 and b["new_seal"] == "SL-2001")

        api("POST", "/admin/kill")
        check("B1 进程已退出", wait_exit(p))
        p, pid2 = start_server(data_dir, log_path, preset)
        check("B2 重启后 pid 变化", pid2 != pid1)

        s, b = api("GET", "/api/inventory/current")
        check("B2 重启后未结盘点单仍在，开单快照可领 4 号",
              s == 200 and b["status"] == "open"
              and b["inventory"]["inv_no"] == "INV-RESTART"
              and b["inventory"]["claimable"] == ["SL-2001", "SL-2002", "SL-2003", "SL-2004"],
              json.dumps(b, ensure_ascii=False))

        print("-- B3 重启后续办结单")
        s, b = api("POST", "/api/inventory/close",
                   {"inv_no": "INV-RESTART",
                    "scanned": ["SL-2002", "SL-2004", "SL-2099"]})
        r = b.get("result", {})
        check("B3 续办结单成功：短缺 SL-2003、多扫 SL-2099、领用 SL-2001",
              s == 200 and b["wal_synced"] == 1
              and r.get("shortages") == ["SL-2003"]
              and [o["seal"] for o in r.get("over_scans", [])] == ["SL-2099"]
              and [i["seal"] for i in r.get("claimed_during", [])] == ["SL-2001"],
              json.dumps(r.get("summary"), ensure_ascii=False))

        print("-- B4 新单快照排除此前已停发号")
        s, b = api("POST", "/api/inventory/open", {"inv_no": "INV-CRASH"})
        check("B4 INV-CRASH 开单，可领快照只剩 SL-2002/SL-2004（SL-2003 已停发）",
              s == 200 and b["inventory"]["claimable"] == ["SL-2002", "SL-2004"],
              json.dumps(b.get("inventory", {}).get("claimable"), ensure_ascii=False))

        print("-- B5 结单帧落盘后崩溃（回执丢失）")
        first_scans = ["SL-2002", "SL-1001"]
        crashed = False
        try:
            api("POST", "/api/inventory/close",
                {"inv_no": "INV-CRASH", "scanned": first_scans,
                 "simulate_crash": True}, timeout=15)
        except Exception:
            crashed = True
        check("B5 结单请求回执未送达（连接中断/进程退出）", crashed)
        check("B5 服务进程已退出", wait_exit(p, timeout=15))
        p, pid3 = start_server(data_dir, log_path, preset)
        check("B5 服务被重新拉起（新 pid）", pid3 != pid2)

        print("-- B6 重启后重试：取回首次清单")
        s, b = api("GET", "/api/inventory/INV-CRASH")
        check("B6 GET 找回已落盘结单：短缺 SL-2004（SL-2002 扫到相符）",
              s == 200 and b["status"] == "closed"
              and b["result"]["shortages"] == ["SL-2004"]
              and b["result"]["present"] == ["SL-2002"],
              json.dumps(b.get("result", {}).get("summary"), ensure_ascii=False))
        check("B6 首次扫描清单原样保留（含多扫 SL-1001）",
              b["result"]["scanned"] == first_scans
              and [o["seal"] for o in b["result"]["over_scans"]] == ["SL-1001"])
        syncs = api("GET", "/api/state")[1]["wal"]["sync_count"]
        s, b = api("POST", "/api/inventory/close",
                   {"inv_no": "INV-CRASH", "scanned": ["X"]})
        check("B6 POST 重试返回首次清单且 replayed、wal_synced=0",
              s == 200 and b["replayed"] is True and b["wal_synced"] == 0
              and b["result"]["scanned"] == first_scans)
        check("B6 重试未新增 fsync",
              api("GET", "/api/state")[1]["wal"]["sync_count"] == syncs)
        s, b = api("GET", "/api/seals/SL-2004")
        check("B6 新停发号 SL-2004 查询显示停发（INV-CRASH）",
              s == 200 and b["where"] == "stopped" and b["stopped_by"] == "INV-CRASH")
        stopped = {x["seal"]: x["inv_no"]
                   for x in api("GET", "/api/state")[1]["inventory"]["stopped"]}
        check("B6 两次盘点的停发号都在：SL-2003->INV-RESTART, SL-2004->INV-CRASH",
              stopped.get("SL-2003") == "INV-RESTART" and stopped.get("SL-2004") == "INV-CRASH",
              json.dumps(stopped, ensure_ascii=False))

        print("-- B7 再重启一次：两份清单与停发全部耐久")
        stop_server(p)
        p, _ = start_server(data_dir, log_path, preset)
        s, b1 = api("GET", "/api/inventory/INV-RESTART")
        s2, b2 = api("GET", "/api/inventory/INV-CRASH")
        stopped = {x["seal"]: x["inv_no"]
                   for x in api("GET", "/api/state")[1]["inventory"]["stopped"]}
        check("B7 二次重启后 INV-RESTART/INV-CRASH 清单均在",
              b1["status"] == "closed" and b1["result"]["shortages"] == ["SL-2003"]
              and b2["status"] == "closed" and b2["result"]["shortages"] == ["SL-2004"])
        check("B7 停发状态重放恢复",
              stopped.get("SL-2003") == "INV-RESTART" and stopped.get("SL-2004") == "INV-CRASH")
        stop_server(p)
    finally:
        try:
            stop_server(p)
        except Exception:
            pass


def main():
    tmp = tempfile.mkdtemp(prefix="invtest-")
    print(f"[inventory_selftest] tmp={tmp} port={PORT}")
    try:
        phase_reconciliation(tmp)
        phase_restart(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n[inventory_selftest] 通过 {len(passed)} 项，失败 {len(failed)} 项")
    if failed:
        print("失败项:", ", ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
