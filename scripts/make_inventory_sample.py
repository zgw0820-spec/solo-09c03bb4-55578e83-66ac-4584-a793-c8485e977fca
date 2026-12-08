#!/usr/bin/env python3
"""生成“交班盘点”样例 WAL：samples/inventory-demo/

产出两份现场（都用正式预置 seed/preset.json：5 台仪表 + 盒内 SL-2001~2010）：

1. wal.log         —— 未结盘点现场：
   播种 → 开盘点单 INV-SAMPLE-001（开单可领快照 SL-2001~2010）
   → 盘点期间工位换签 JD-SAMPLE-001（SL-1001 → SL-2001，即“盘中领用”SL-2001）
   → 不结单。启动后网页盘点卡会自动发现该在办单，可继续提交实扫结单（重启续办）。

2. wal-closed.log  —— 已结单现场（模拟“结单落盘后回执丢失、重启重试取清单”后的盘上状态）：
   在上面基础上一次提交实扫号并结单：
   实扫 = SL-2002/2004/2006/2007/2008/2009/2010（在盒相符）
        + SL-1005（仪表绑定号，从未入盒 → 多扫）
        + SL-2099（从未入盒 → 多扫）
   故意漏扫 SL-2003、SL-2005 → 短缺并停发。
   启动后 GET /api/inventory/INV-SAMPLE-001 直接返回首次清单，SL-2003/SL-2005 查询显示停发。

重新生成：python3 scripts/make_inventory_sample.py
"""
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.store import Store  # noqa: E402

OUT = os.path.join(ROOT, "samples", "inventory-demo")
PRESET = os.path.join(ROOT, "seed", "preset.json")
INV_NO = "INV-SAMPLE-001"
SCANNED = [
    "SL-2002", "SL-2004", "SL-2006", "SL-2007", "SL-2008", "SL-2009", "SL-2010",
    "SL-1005",   # 多扫：PG-005 当前绑定的封签号，从未进入封签盒
    "SL-2099",   # 多扫：从未入盒的号
]


def build_scene(data_dir: str, closed: bool) -> str:
    store = Store(data_dir, PRESET)
    code, body = store.open_inventory(INV_NO, note="交班清点样例")
    assert code == 200 and body["status"] == "open", body
    code, body = store.replace("JD-SAMPLE-001", "SL-1001", time.perf_counter())
    assert code == 200 and body["new_seal"] == "SL-2001", body
    if closed:
        code, body = store.close_inventory(INV_NO, SCANNED)
        assert code == 200 and not body["replayed"], body
        print("  结单汇总:", body["result"]["summary"])
        print("  短缺停发:", body["result"]["shortages"])
        print("  多扫:", [(o["seal"], o["reason"]) for o in body["result"]["over_scans"]])
    store._wal.close()
    return os.path.join(data_dir, "wal.log")


def main():
    os.makedirs(OUT, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="inv-sample-")
    try:
        print("[1/2] 生成未结盘点现场 wal.log …")
        open_wal = build_scene(os.path.join(tmp, "scene-open"), closed=False)
        dst_open = os.path.join(OUT, "wal.log")
        shutil.copy(open_wal, dst_open)
        print(f"  -> {dst_open}（{os.path.getsize(dst_open)} 字节）")

        print("[2/2] 生成已结单现场 wal-closed.log …")
        closed_wal = build_scene(os.path.join(tmp, "scene-closed"), closed=True)
        dst_closed = os.path.join(OUT, "wal-closed.log")
        shutil.copy(closed_wal, dst_closed)
        print(f"  -> {dst_closed}（{os.path.getsize(dst_closed)} 字节）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
