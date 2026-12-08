#!/usr/bin/env python3
"""盘点功能网页演示的脚本版：起真实 uvicorn（正式预置 seed/preset.json），
完整跑一遍任务要求的三个演示节拍，并把差异清单打印出来：

  1. 开盘点单 INV-WEB-DEMO（开单可领 SL-2001~2010）；
  2. 盘点期间在“工位 A”换签 SL-1001 -> SL-2001（盘中领签，记为盘中领用）；
  3. 一次提交实扫号结单，simulate_crash=True：结单帧已 fsync、回执丢失、进程退出；
  4. 用同一 DATA_DIR 重启服务，GET/POST 重试取回首次清单；
  5. 封签查询 SL-2003/SL-2005 显示“停发”；再换签验证取号自动跳过停发号。

用法：  python3 scripts/demo_inventory.py
（需要已安装 requirements.txt；默认端口 8793，可用 DEMO_PORT 覆盖。）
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
PORT = int(os.environ.get("DEMO_PORT", "8793"))
BASE = f"http://127.0.0.1:{PORT}"
INV = "INV-WEB-DEMO"
CLAIM_ORDER = "JD-WEB-CLAIM"
SCANNED = [
    "SL-2002", "SL-2004", "SL-2006", "SL-2007", "SL-2008", "SL-2009", "SL-2010",
    "SL-1005",   # 多扫：仪表绑定号，从未入盒
    "SL-2099",   # 多扫：从未入盒
]
failures = []


def step(title):
    print(f"\n=== {title} ===")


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


def start(data_dir, log_path):
    env = dict(os.environ, DATA_DIR=data_dir,
               PRESET=os.path.join(ROOT, "seed", "preset.json"))
    logf = open(log_path, "ab")
    p = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env=env, stdout=logf, stderr=subprocess.STDOUT)
    for _ in range(150):
        if p.poll() is not None:
            raise RuntimeError(f"server exited early, log: {log_path}")
        try:
            s, b = api("GET", "/api/health")
            if s == 200:
                return p, b["pid"]
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("server did not start")


def stop(p):
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()


def show_result(r):
    sm = r["summary"]
    print("  差异清单（首次结单结果）：")
    print(f"    开单可领 {sm['claimable']} ｜ 实扫 {sm['scanned']} ｜ "
          f"盘中领用 {sm['claimed_during']} ｜ 在盒相符 {sm['present']} ｜ "
          f"短缺停发 {sm['shortage']} ｜ 多扫 {sm['over_scan']}")
    for i in r["claimed_during"]:
        print(f"    [盘中领用] {i['seal']}  换签单 {i['order_no']}  仪表 {i['instrument']}  WAL seq={i['seq']}")
    for s in r["shortages"]:
        print(f"    [短缺·停发] {s}")
    for o in r["over_scans"]:
        print(f"    [多扫] {o['seal']}  原因：{o['reason_text']}")
    print(f"    [在盒相符] {', '.join(r['present'])}")


def main():
    tmp = tempfile.mkdtemp(prefix="inv-demo-")
    data_dir = os.path.join(tmp, "data")
    log_path = os.path.join(tmp, "server.log")
    print(f"[demo] 临时数据目录：{data_dir}（演示结束自动删除）")
    p, pid1 = start(data_dir, log_path)
    try:
        step("节拍 1/4：开盘点单（网页“开盘点单”按钮同款请求）")
        expected_claimable = [f"SL-20{i:02d}" for i in range(1, 11)]  # SL-2001..SL-2010
        s, b = api("POST", "/api/inventory/open", {"inv_no": INV})
        assert s == 200 and b["inventory"]["claimable"] == expected_claimable, b
        print(f"  {b['message']}；WAL seq={b['inventory']['seq']}；pid={pid1}")

        step("节拍 2/4：盘点中照常换签领签（工位 A：SL-1001 撕坏换签）")
        s, b = api("POST", "/api/replace", {"order_no": CLAIM_ORDER, "old_seal": "SL-1001"})
        assert s == 200 and b["new_seal"] == "SL-2001", b
        print(f"  换签成功：{b['old_seal']} -> {b['new_seal']}（本单 WAL 同步 {b['wal_synced']} 次，seq={b['seq']}）")
        print("  该 SL-2001 落在盘点窗口内，结单时将记为“盘中领用”。")

        step("节拍 3/4：一次提交实扫号结单，并模拟回执丢失（结单帧落盘后崩溃）")
        crashed = False
        try:
            api("POST", "/api/inventory/close",
                {"inv_no": INV, "scanned": SCANNED, "simulate_crash": True}, timeout=15)
        except Exception as e:
            crashed = True
            print(f"  客户端连接中断（{type(e).__name__}）——回执未送达，符合演练预期")
        assert crashed, "应当因进程崩溃而收不到响应"
        try:
            p.wait(timeout=15)
        except subprocess.TimeoutExpired:
            raise AssertionError("崩溃后进程未退出")
        print("  服务进程已退出；结单差异清单与停发集合在退出前已 fsync 落盘。")

        step("节拍 4/4：用同一 DATA_DIR 重启，重试取回首次清单")
        p, pid2 = start(data_dir, log_path)
        print(f"  服务已重启，新 pid={pid2}（Docker Compose 下由 restart 策略自动拉起）")
        s, b = api("GET", f"/api/inventory/{INV}")
        assert s == 200 and b["status"] == "closed", b
        first = b["result"]
        show_result(first)
        # POST 重试（哪怕换一批扫描号）也必须返回首次清单
        s, b2 = api("POST", "/api/inventory/close",
                    {"inv_no": INV, "scanned": ["SL-2003", "RETRY-JUNK"]})
        assert s == 200 and b2["replayed"] is True and b2["wal_synced"] == 0
        assert b2["result"]["scanned"] == SCANNED, "重试必须返回首次清单"
        print("  POST 重试：replayed=true、wal_synced=0，返回的仍是首次清单（未新写 WAL）。")

        print("\n=== 封签查询：停发状态 ===")
        for seal in ["SL-2003", "SL-2005", "SL-2001", "SL-2099"]:
            s, b = api("GET", f"/api/seals/{seal}")
            if b.get("where") == "stopped":
                print(f"  {seal}: 停发（by {b['stopped_by']}）")
            elif b.get("where") == "bound":
                print(f"  {seal}: 在绑 {b['instrument']}")
            elif b.get("where") == "pool_unused":
                print(f"  {seal}: 盒中未用可领")
            else:
                print(f"  {seal}: {b.get('where')}")
        assert api("GET", "/api/seals/SL-2003")[1]["where"] == "stopped"
        assert api("GET", "/api/seals/SL-2005")[1]["where"] == "stopped"

        print("\n=== 停发生效：后续换签取号自动跳过短缺号 ===")
        s, b = api("POST", "/api/replace", {"order_no": "JD-AFTER-2", "old_seal": "SL-1002"})
        print(f"  换 SL-1002 -> {b.get('new_seal')}（预期 SL-2002）")
        assert b.get("new_seal") == "SL-2002", b
        s, b = api("POST", "/api/replace", {"order_no": "JD-AFTER-3", "old_seal": "SL-1003"})
        print(f"  换 SL-1003 -> {b.get('new_seal')}（SL-2003 已停发，应跳过取 SL-2004）")
        assert b.get("new_seal") == "SL-2004", b

        s, html = None, None
        with urllib.request.urlopen(BASE + "/", timeout=10) as r:
            html = r.read().decode("utf-8")
        assert "交班盘点单" in html and "一键演示" in html
        print("\n  网页首页已包含盘点工作台（http://localhost:8080 经 Compose 映射）。")
        print("\n[demo] 全部节拍完成，断言通过 ✔")
    except AssertionError as e:
        failures.append(str(e))
        print(f"\n[demo] 断言失败：{e}")
    except Exception as e:
        failures.append(repr(e))
        print(f"\n[demo] 运行异常：{type(e).__name__}: {e}")
    finally:
        stop(p)
        shutil.rmtree(tmp, ignore_errors=True)

    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
