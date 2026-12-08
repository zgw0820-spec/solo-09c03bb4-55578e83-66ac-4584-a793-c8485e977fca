"""换签 + 交班盘点存储引擎：WAL（预写日志）+ 内存状态。

wal.log 由一串帧组成，每帧格式：
    [4 字节小端 payload 长度][4 字节 crc32(payload)][payload(JSON)]

启动恢复时逐帧校验，遇到半写/校验失败的尾记录即截断丢弃，
已落盘的完整记录全部重放回来（包括回执没来得及送到的）。

业务：
- 换签：只有真正改变状态的“换签成功”才写 WAL 并 fsync；
  幂等重放、冲突退回、缺号保留均不产生新的 WAL 同步。
- 盘点：inventory_open 记录开单时“可领号”快照；盘点期间换签照常，
  其 WAL 帧序号落在开单/结单之间，按落盘顺序核算盘中领用；
  inventory_close 一帧同时落盘差异清单与短缺停发集合，
  重放后停发状态自动恢复；结单按盘点单号幂等，重试永远返回首次清单。
"""
from __future__ import annotations

import json
import os
import struct
import threading
import time
import zlib
from pathlib import Path

FRAME_HEADER = struct.Struct("<II")  # (payload_len, crc32)
MAX_PAYLOAD = 1_000_000


class Store:
    def __init__(self, data_dir: str, preset_path: str):
        self.lock = threading.Lock()
        self.data_dir = Path(data_dir)
        self.wal_path = self.data_dir / "wal.log"
        # 内存状态（全部由 WAL 重放/新写入推导）
        self.instruments: dict[str, dict] = {}  # 仪表号 -> {"seal","model"}
        self.seal_index: dict[str, str] = {}    # 当前绑定封签 -> 仪表号
        self.pool: dict[str, str] = {}          # 预印封签 -> "unused" | "used"
        self.orders: dict[str, dict] = {}       # 换签单号 -> 换签记录（不可变历史）
        self.voided: dict[str, dict] = {}       # 已作废旧签 -> {"by_order","new_seal","ts"}
        # 盘点
        self.inventories: dict[str, dict] = {}  # 盘点单号 -> {"open": 开单帧, "close": 结单帧|None}
        self.stopped: dict[str, dict] = {}      # 停发封签号 -> {"inv_no","ts","reason"}
        # 统计
        self.wal_records = 0                    # WAL 中有效记录总数（含重放）
        self.sync_count = 0                     # 本进程实际 fsync 次数
        self.recovery = {"applied": 0, "discarded_bytes": 0, "torn": False, "seeded": False}
        self._open(preset_path)

    # ---------------- 持久化 ----------------

    def _open(self, preset_path: str) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.wal_path.exists() and self.wal_path.stat().st_size > 0:
            self._replay()
            self._wal = open(self.wal_path, "ab", buffering=0)
        else:
            self._wal = open(self.wal_path, "wb", buffering=0)
            self._seed(preset_path)

    def _replay(self) -> None:
        """重放完整帧；第一个坏帧处截断，丢弃半写尾记录。"""
        size = self.wal_path.stat().st_size
        good_end = 0
        torn = False
        with open(self.wal_path, "rb") as f:
            while True:
                header = f.read(FRAME_HEADER.size)
                if len(header) == 0:
                    break  # 正好读到帧边界，干净结束
                if len(header) < FRAME_HEADER.size:
                    torn = True
                    break
                length, crc = FRAME_HEADER.unpack(header)
                if not (0 < length <= MAX_PAYLOAD):
                    torn = True
                    break
                payload = f.read(length)
                if len(payload) < length or (zlib.crc32(payload) & 0xFFFFFFFF) != crc:
                    torn = True
                    break
                self._apply(json.loads(payload.decode("utf-8")))
                self.wal_records += 1
                self.recovery["applied"] += 1
                good_end = f.tell()
        if torn and good_end < size:
            with open(self.wal_path, "r+b") as f:
                f.truncate(good_end)
            self.recovery["torn"] = True
            self.recovery["discarded_bytes"] = size - good_end

    def _seed(self, preset_path: str) -> None:
        preset = json.loads(Path(preset_path).read_text(encoding="utf-8"))
        for inst in preset["instruments"]:
            self._apply(self._append({"type": "instrument", "code": inst["code"],
                                      "seal": inst["seal"], "model": inst.get("model", "")}))
        for seal in preset["pool"]:
            self._apply(self._append({"type": "pool_seal", "seal": seal}))
        self.recovery["seeded"] = True

    @staticmethod
    def _encode(rec: dict) -> bytes:
        payload = json.dumps(rec, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return FRAME_HEADER.pack(len(payload), zlib.crc32(payload) & 0xFFFFFFFF) + payload

    def _append(self, rec: dict) -> dict:
        """写 WAL 并 fsync，落盘成功后才算数。调用方须持锁。"""
        self.wal_records += 1
        rec = dict(rec)
        rec["seq"] = self.wal_records
        self._wal.write(self._encode(rec))
        os.fsync(self._wal.fileno())
        self.sync_count += 1
        return rec

    def _apply(self, rec: dict) -> None:
        t = rec["type"]
        if t == "instrument":
            self.instruments[rec["code"]] = {"seal": rec["seal"], "model": rec.get("model", "")}
            self.seal_index[rec["seal"]] = rec["code"]
        elif t == "pool_seal":
            self.pool.setdefault(rec["seal"], "unused")
        elif t == "replace":
            inst, old, new = rec["instrument"], rec["old_seal"], rec["new_seal"]
            self.pool[new] = "used"
            self.seal_index.pop(old, None)
            self.seal_index[new] = inst
            if inst in self.instruments:
                self.instruments[inst]["seal"] = new
            self.voided[old] = {"by_order": rec["order_no"], "new_seal": new, "ts": rec["ts"]}
            self.orders[rec["order_no"]] = rec
        elif t == "inventory_open":
            # 开单快照（含开单时可领号清单）；未结单前重启也能据此续办
            self.inventories[rec["inv_no"]] = {"open": rec, "close": None}
        elif t == "inventory_close":
            inv = self.inventories.setdefault(
                rec["inv_no"], {"open": None, "close": None})
            inv["close"] = rec
            # 差异清单与停发状态在同一帧内落盘，重放时一起恢复
            for seal in rec.get("result", {}).get("stopped", []):
                self.stopped[seal] = {
                    "inv_no": rec["inv_no"], "ts": rec.get("ts", 0),
                    "reason": "shortage"}

    # ---------------- 业务操作 ----------------

    def replace(self, order_no: str, old_seal: str, t0: float) -> tuple[int, dict]:
        """换签主流程。返回 (HTTP 状态码, 响应体)。"""
        with self.lock:
            wait_ms = (time.perf_counter() - t0) * 1000
            base = {"order_no": order_no, "old_seal": old_seal, "wait_ms": round(wait_ms, 2)}

            # 1) 单号幂等：原单重试 -> 取回当次新号（哪怕该号后来又换过）
            existing = self.orders.get(order_no)
            if existing is not None:
                if existing["old_seal"] != old_seal:
                    return 409, {**base, "status": "order_mismatch", "wal_synced": 0,
                                 "message": "该换签单已用于另一个封签号，退回",
                                 "existing": {"old_seal": existing["old_seal"],
                                              "new_seal": existing["new_seal"]}}
                return 200, {**base, "status": "ok", "replayed": True, "wal_synced": 0,
                             "instrument": existing["instrument"],
                             "new_seal": existing["new_seal"],
                             "message": "原单重试，取回当次的新号"}

            # 2) 旧签必须还是某台仪表的当前绑定
            inst = self.seal_index.get(old_seal)
            if inst is None:
                v = self.voided.get(old_seal)
                if v is not None:
                    # 另一工位已抢先换过：本单不成功，但能查到换出的号
                    return 409, {**base, "status": "already_replaced", "wal_synced": 0,
                                 "message": "该旧封签已被其他换签单换过",
                                 "replaced_by": v["by_order"], "new_seal": v["new_seal"]}
                return 404, {**base, "status": "unknown_seal", "wal_synced": 0,
                             "message": "旧封签号不在任何仪表的当前绑定上"}

            # 3) 盒里没余号 -> 保留原绑定，不写 WAL，单号不消耗
            #    盘点认定短缺并停发的号即使账面仍是 unused 也不得再发出
            unused = [s for s, st in self.pool.items() if st == "unused"]
            new_seal = next((s for s in unused if s not in self.stopped), None)
            if new_seal is None:
                return 409, {**base, "status": "no_stock", "wal_synced": 0,
                             "message": "盒里没余号，保留原绑定", "instrument": inst,
                             "unused_but_stopped": [s for s in unused if s in self.stopped]}

            # 4) 作废旧号 + 绑定新号：同一条 WAL 记录，一次落盘，一起生效
            rec = self._append({"type": "replace", "order_no": order_no, "instrument": inst,
                                "old_seal": old_seal, "new_seal": new_seal, "ts": time.time()})
            self._apply(rec)
            return 200, {**base, "status": "ok", "replayed": False, "wal_synced": 1,
                         "instrument": inst, "new_seal": new_seal, "seq": rec["seq"]}

    # ---------------- 交班盘点 ----------------

    def _claimable_now_locked(self) -> list[str]:
        """当前“可领”的盒内预印号：账面 unused 且未被盘点停发（保持 WAL 插入顺序）。"""
        return [s for s, st in self.pool.items()
                if st == "unused" and s not in self.stopped]

    def _active_inventory_locked(self) -> dict | None:
        for inv in self.inventories.values():  # 按开单先后
            if inv["close"] is None:
                return inv["open"]
        return None

    def open_inventory(self, inv_no: str, note: str = "") -> tuple[int, dict]:
        """开盘点单：快照开单时可领号并写 WAL。同时只允许一张在办。"""
        with self.lock:
            existing = self.inventories.get(inv_no)
            if existing is not None:
                if existing["close"] is None:
                    return 200, {"status": "open", "replayed": True, "wal_synced": 0,
                                 "inventory": existing["open"],
                                 "message": "该盘点单已在办，返回开单时快照（幂等）"}
                return 409, {"status": "inventory_closed", "wal_synced": 0,
                             "inv_no": inv_no,
                             "message": "该盘点单已结单，不能用同一单号重开",
                             "result": existing["close"]["result"]}
            current = self._active_inventory_locked()
            if current is not None:
                return 409, {"status": "inventory_in_progress", "wal_synced": 0,
                             "current": current,
                             "message": f"已有在办盘点单 {current['inv_no']}，结单后才能开新单"}
            claimable = self._claimable_now_locked()
            rec = self._append({"type": "inventory_open", "inv_no": inv_no,
                                "ts": time.time(), "claimable": claimable, "note": note})
            self._apply(rec)
            return 200, {"status": "open", "replayed": False, "wal_synced": 1,
                         "inventory": rec, "message": f"盘点单 {inv_no} 已开，开单时可领 {len(claimable)} 号"}

    def close_inventory(self, inv_no: str, scanned: list[str]) -> tuple[int, dict]:
        """提交实扫号并结单：按 WAL 落盘顺序核算差异，清单+停发一帧落盘。

        结单已落盘后的任何重试都返回首次清单，不再写 WAL。
        """
        with self.lock:
            inv = self.inventories.get(inv_no)
            if inv is None:
                return 404, {"status": "inventory_not_found", "wal_synced": 0,
                             "inv_no": inv_no, "message": "盘点单不存在，请先开盘点单"}
            close_rec = inv["close"]
            if close_rec is not None:
                return 200, {"status": "closed", "replayed": True, "wal_synced": 0,
                             "inv_no": inv_no, "result": close_rec["result"],
                             "close_seq": close_rec["seq"],
                             "message": "结单已落盘，重试返回首次差异清单"}

            open_rec = inv["open"]
            claimable = list(open_rec.get("claimable", []))
            claimable_set = set(claimable)
            open_seq = open_rec.get("seq", 0)

            # 实扫号归一化：去空白、去重并保留首次出现顺序
            raw = [str(x).strip() for x in (scanned or []) if str(x).strip()]
            scanned_list: list[str] = []
            seen: set[str] = set()
            duplicates: list[str] = []
            for s in raw:
                if s in seen:
                    duplicates.append(s)
                    continue
                seen.add(s)
                scanned_list.append(s)
            scanned_set = set(scanned_list)

            # 1) 盘中领用：开单时可领、且在开单帧之后由换签 WAL 发出（严格按落盘序号）
            issued = [{"seal": o["new_seal"], "order_no": o["order_no"],
                       "instrument": o["instrument"], "seq": o["seq"], "ts": o["ts"]}
                      for o in self.orders.values()
                      if o.get("seq", 0) > open_seq and o.get("new_seal") in claimable_set]
            issued.sort(key=lambda x: x["seq"])
            issued_set = {i["seal"] for i in issued}
            issued_by = {i["seal"]: i for i in issued}

            # 2) 开单可领号的去向：盘中领用 / 在盒扫到相符 / 没扫到=短缺停发
            items: list[dict] = []
            present: list[str] = []
            shortages: list[str] = []
            for s in claimable:
                if s in issued_set:
                    it = {"seal": s, "category": "claimed_during", "label": "盘中领用",
                          **issued_by[s]}
                    if s in scanned_set:
                        it["scanned_also"] = True  # 已合法领出却仍被扫到，保留痕迹
                    items.append(it)
                elif s in scanned_set:
                    present.append(s)
                    items.append({"seal": s, "category": "present", "label": "在盒相符"})
                else:
                    shortages.append(s)
                    items.append({"seal": s, "category": "shortage", "label": "短缺·停发"})

            # 3) 多扫：扫到开单时已不可领，或从未入盒的号
            over_scans: list[dict] = []
            for s in scanned_list:
                if s in claimable_set:
                    continue
                if s in self.stopped:
                    reason, reason_text = "stopped_before_open", "开单前已停发（此前盘点认定短缺），开单时已不可领"
                elif s in self.pool:
                    reason, reason_text = "already_issued", "该预印号开单时已发出（盒内状态为已用），开单时已不可领"
                else:
                    reason, reason_text = "never_in_box", "该号从未进入封签盒（不是盒内预印号）"
                over_scans.append({"seal": s, "reason": reason, "reason_text": reason_text})
                items.append({"seal": s, "category": "over_scan", "label": "多扫",
                              "reason": reason, "reason_text": reason_text})

            result = {
                "inv_no": inv_no,
                "open_seq": open_seq,
                "opened_at": open_rec.get("ts"),
                "closed_at": time.time(),
                "claimable": claimable,
                "claimable_count": len(claimable),
                "scanned": scanned_list,
                "scanned_raw_count": len(raw),
                "scanned_count": len(scanned_list),
                "duplicates": duplicates,
                "claimed_during": issued,
                "present": present,
                "shortages": shortages,
                "over_scans": over_scans,
                "stopped": list(shortages),
                "items": items,
                "summary": {
                    "claimable": len(claimable),
                    "scanned": len(scanned_list),
                    "claimed_during": len(issued),
                    "present": len(present),
                    "shortage": len(shortages),
                    "over_scan": len(over_scans),
                    "stopped": len(shortages),
                },
            }
            # 差异清单 + 停发集合写进同一帧，一次 fsync 一起落盘
            rec = self._append({"type": "inventory_close", "inv_no": inv_no,
                                "ts": result["closed_at"], "scanned": scanned_list,
                                "result": result})
            self._apply(rec)
            return 200, {"status": "closed", "replayed": False, "wal_synced": 1,
                         "inv_no": inv_no, "result": result, "seq": rec["seq"],
                         "message": (f"盘点结单：盘中领用 {len(issued)}，短缺停发 {len(shortages)}，"
                                     f"多扫 {len(over_scans)}，在盒相符 {len(present)}")}

    def get_inventory(self, inv_no: str) -> tuple[int, dict]:
        with self.lock:
            inv = self.inventories.get(inv_no)
            if inv is None:
                return 404, {"inv_no": inv_no, "status": "inventory_not_found"}
            if inv["close"] is not None:
                cr = inv["close"]
                return 200, {"status": "closed", "inv_no": inv_no,
                             "result": cr["result"], "close_seq": cr["seq"],
                             "closed_at": cr.get("ts")}
            return 200, {"status": "open", "inv_no": inv_no, "inventory": inv["open"]}

    def current_inventory(self) -> tuple[int, dict]:
        with self.lock:
            cur = self._active_inventory_locked()
            if cur is None:
                return 200, {"status": "none", "inventory": None}
            return 200, {"status": "open", "inventory": cur}

    # ---------------- 查询 ----------------

    def get_order(self, order_no: str) -> tuple[int, dict]:
        with self.lock:
            rec = self.orders.get(order_no)
            if rec is None:
                return 404, {"order_no": order_no, "status": "not_found"}
            return 200, {"status": "ok", "order": rec}

    def seal_info(self, seal: str) -> tuple[int, dict]:
        with self.lock:
            if seal in self.stopped:
                st = self.stopped[seal]
                return 200, {"seal": seal, "where": "stopped",
                             "status": "stopped_issuance",
                             "message": "该预印封签盘点短缺，已停发（换签取号自动跳过）",
                             "stopped_by": st["inv_no"], "stopped_at": st["ts"],
                             "reason": st.get("reason", "shortage"),
                             "pool_status": self.pool.get(seal)}
            if seal in self.seal_index:
                return 200, {"seal": seal, "where": "bound",
                             "instrument": self.seal_index[seal]}
            if seal in self.voided:
                return 200, {"seal": seal, "where": "voided", "void": self.voided[seal]}
            if seal in self.pool:
                return 200, {"seal": seal, "where": "pool_unused"}
            return 404, {"seal": seal, "where": "unknown"}

    def stats(self) -> dict:
        with self.lock:
            inv_orders = []
            for no, inv in self.inventories.items():
                op, cl = inv["open"], inv["close"]
                inv_orders.append({
                    "inv_no": no,
                    "status": "closed" if cl is not None else "open",
                    "open_seq": op.get("seq") if op else None,
                    "close_seq": cl["seq"] if cl is not None else None,
                    "opened_at": op.get("ts") if op else None,
                    "closed_at": cl.get("ts") if cl is not None else None,
                    "claimable": op.get("claimable", []) if op else [],
                    "summary": cl["result"]["summary"] if cl is not None else None,
                    "shortages": cl["result"]["shortages"] if cl is not None else [],
                    "over_scans": cl["result"]["over_scans"] if cl is not None else [],
                    "claimed_during": cl["result"]["claimed_during"] if cl is not None else [],
                })
            return {
                "pid": os.getpid(),
                "instruments": [{"code": c, "seal": d["seal"], "model": d["model"]}
                                for c, d in self.instruments.items()],
                "pool": [{"seal": s, "status": st,
                          "stopped": s in self.stopped} for s, st in self.pool.items()],
                "pool_remaining": sum(1 for st in self.pool.values() if st == "unused"),
                "pool_claimable": len(self._claimable_now_locked()),
                "orders": [dict(o) for o in self.orders.values()],
                "inventory": {
                    "current": self._active_inventory_locked(),
                    "orders": inv_orders,
                    "stopped": [{"seal": s, **info} for s, info in self.stopped.items()],
                },
                "wal": {"records": self.wal_records,
                        "sync_count": self.sync_count,
                        "size_bytes": self.wal_path.stat().st_size,
                        "recovery": dict(self.recovery)},
            }

    # ---------------- 故障演练 ----------------

    def hard_crash(self) -> None:
        """已落盘后立刻崩溃：回执永远送不到客户端。"""
        os._exit(1)

    def torn_exit(self) -> None:
        """模拟半写退出：写半条帧并 fsync 后崩溃，留给恢复流程截断。"""
        ghost = {"type": "replace", "order_no": "GHOST-NEVER-COMMITTED",
                 "instrument": "PG-XXX", "old_seal": "SL-9999",
                 "new_seal": "SL-9998", "ts": time.time()}
        frame = self._encode(ghost)
        half = frame[:FRAME_HEADER.size + len(frame) // 3]  # 头完整、payload 只写了一半
        with self.lock:
            self._wal.write(half)
            os.fsync(self._wal.fileno())
        os._exit(1)
