"""压力表封签换签服务（双工位共用单实例后端）。

同步端点 + 线程池 + 全局锁：两工位并发请求在临界区串行化，
保证“同一旧号只准一单成功”。

交班盘点：盘点单开/结单与换签共用同一条 WAL，按落盘序号核算；
同一时刻只允许一张盘点单在办，盘点期间换签照常。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from .store import Store

DATA_DIR = os.environ.get("DATA_DIR", "data")
PRESET = os.environ.get("PRESET", "seed/preset.json")
STATIC = Path(__file__).parent / "static"

app = FastAPI(title="压力表封签换签 · 交班盘点")
store = Store(DATA_DIR, PRESET)


class ReplaceIn(BaseModel):
    order_no: str = Field(min_length=1, max_length=64)
    old_seal: str = Field(min_length=1, max_length=64)
    simulate_crash: bool = False  # 演练：落盘后崩溃，回执不送达


class InventoryOpenIn(BaseModel):
    inv_no: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=200)


class InventoryCloseIn(BaseModel):
    inv_no: str = Field(min_length=1, max_length=64)
    scanned: list[str] = Field(default_factory=list)  # 一次提交的实扫号
    simulate_crash: bool = False  # 演练：结单帧落盘后崩溃，回执不送达


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "pid": os.getpid()}


@app.post("/api/replace")
def replace(inp: ReplaceIn):
    t0 = time.perf_counter()
    code, body = store.replace(inp.order_no.strip(), inp.old_seal.strip(), t0)
    if code == 200 and not body.get("replayed") and inp.simulate_crash:
        store.hard_crash()  # WAL 已落盘，回执不再发出
    body["total_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    return JSONResponse(body, status_code=code)


@app.get("/api/orders/{order_no}")
def get_order(order_no: str):
    code, body = store.get_order(order_no)
    return JSONResponse(body, status_code=code)


# ---------------- 交班盘点 ----------------

@app.post("/api/inventory/open")
def inventory_open(inp: InventoryOpenIn):
    t0 = time.perf_counter()
    code, body = store.open_inventory(inp.inv_no.strip(), inp.note.strip())
    body["total_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    return JSONResponse(body, status_code=code)


@app.post("/api/inventory/close")
def inventory_close(inp: InventoryCloseIn):
    t0 = time.perf_counter()
    code, body = store.close_inventory(inp.inv_no.strip(), inp.scanned)
    if code == 200 and not body.get("replayed") and inp.simulate_crash:
        store.hard_crash()  # 结单（差异清单+停发）已落盘，回执不再发出
    body["total_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    return JSONResponse(body, status_code=code)


@app.get("/api/inventory/current")
def inventory_current():
    # 注意：此路由须在 /api/inventory/{inv_no} 之前声明
    code, body = store.current_inventory()
    return JSONResponse(body, status_code=code)


@app.get("/api/inventory/{inv_no}")
def get_inventory(inv_no: str):
    code, body = store.get_inventory(inv_no)
    return JSONResponse(body, status_code=code)


@app.get("/api/seals/{seal_no}")
def get_seal(seal_no: str):
    code, body = store.seal_info(seal_no)
    return JSONResponse(body, status_code=code)


@app.get("/api/state")
def state():
    return store.stats()


@app.post("/admin/kill")
def kill():
    """让进程退出（Docker restart 策略会把它拉起来），演示重启后续办。"""
    threading.Timer(0.3, store.hard_crash).start()
    return {"ok": True, "message": "进程将在 0.3s 后退出"}


@app.post("/admin/torn")
def torn():
    """模拟半写退出：WAL 尾部留半条帧后崩溃，恢复时应被截断丢弃。"""
    threading.Timer(0.3, store.torn_exit).start()
    return {"ok": True, "message": "进程将在写入半条帧后退出"}
