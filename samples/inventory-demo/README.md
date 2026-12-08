# 交班盘点样例（盘点中领签 · 结单回执丢失 · 重启重试）

本目录是交班盘点功能的配套样例，由 `python3 scripts/make_inventory_sample.py` 生成，
全部用正式预置 `seed/preset.json`（5 台仪表 PG-001~005 绑定 SL-1001~1005；
封签盒 10 张预印号 SL-2001~2010）构建。

## 两个 WAL 现场

| 文件 | 现场内容 | 用来演示 |
|---|---|---|
| `wal.log` | 播种 15 帧 → 开盘点单 `INV-SAMPLE-001`（开单可领快照 SL-2001~2010，seq=16）→ 盘点中换签 `JD-SAMPLE-001`（SL-1001→SL-2001，seq=17）→ **未结单** | 重启后继续办未结盘点 |
| `wal-closed.log` | 在上面基础上追加 `inventory_close` 帧（seq=18），实扫 9 个号并完成核算 | 结单已落盘后重启，重试返回首次清单、停发状态恢复 |

已结现场的核算结果（与网页“填入演示扫描清单”一致）：

- 盘中领用：`SL-2001`（换签单 `JD-SAMPLE-001`，WAL seq=17，落在开单 seq=16 之后）
- 在盒相符：`SL-2002 / SL-2004 / SL-2006 / SL-2007 / SL-2008 / SL-2009 / SL-2010`
- **短缺·停发**：`SL-2003`、`SL-2005`（开单可领、结单前未发出、实扫漏扫）
- **多扫**：`SL-1005`（仪表 PG-005 绑定号，从未入盒）、`SL-2099`（从未入盒）

## 用法 A：用未结现场演示“重启后续办”

```bash
# Docker Compose（推荐）
rm -rf data && mkdir -p data
cp samples/inventory-demo/wal.log data/wal.log
docker compose up --build
# 打开 http://localhost:8080
```

网页打开后，盘点卡会自动提示“发现未结盘点单 INV-SAMPLE-001（重启后续办）”，
单号已填好、开单快照 10 个可领号已展示。点击 **“填入演示扫描清单”** 再点
**“提交实扫并结单”**，即可看到上面的差异清单；`封签查询` 输入 `SL-2003` 显示“停发”，
封签盒表里 SL-2003/SL-2005 显示红色“停发·短缺”。

本地裸跑等价方式：

```bash
rm -rf data && mkdir data && cp samples/inventory-demo/wal.log data/wal.log
/tmp/venv/bin/python -m uvicorn app.main:app --port 8000   # 或 python3 -m uvicorn ...
```

## 用法 B：用已结现场演示“结单落盘 + 重启重试取首次清单”

```bash
rm -rf data && mkdir -p data
cp samples/inventory-demo/wal-closed.log data/wal.log
docker compose up --build
```

启动后无需操作即可验证：

```bash
curl -s http://localhost:8080/api/inventory/INV-SAMPLE-001 | python3 -m json.tool
curl -s http://localhost:8080/api/seals/SL-2003 | python3 -m json.tool   # where=stopped
# 再重试一次结单（故意换一批扫描号），返回的仍是首次清单、wal_synced=0
curl -s -X POST http://localhost:8080/api/inventory/close \
  -H 'Content-Type: application/json' \
  -d '{"inv_no":"INV-SAMPLE-001","scanned":["SL-2003","JUNK"]}' | python3 -m json.tool
```

网页上点盘点台账里的 `INV-SAMPLE-001` 行，也会载入同一份首次清单。

## 用法 C：全新库从网页完整走一遍三个节拍（推荐录屏/验收）

1. `rm -rf data && docker compose up --build`，打开 http://localhost:8080；
2. 盘点卡点 **“开盘点单”**（默认单号 `INV-DEMO-01`）——快照 SL-2001~2010；
3. 到上方 **工位 A**：单号 `JD-A-0001`（或任意）、旧封签 `SL-1001`，点 **换签**
   ——领到 `SL-2001`，这就是“盘点中领签”；
4. 回盘点卡点 **“填入演示扫描清单”**，再点红色 **“结单并模拟回执丢失”**：
   服务在结单帧 fsync 后退出，页面提示回执未送达并自动等待重启；
   Docker `restart: unless-stopped` 拉起后，页面自动 `GET /api/inventory/INV-DEMO-01`
   取回**首次清单**（短缺 SL-2003/SL-2005 停发，多扫 SL-1005/SL-2099）；
5. 在 **封签查询** 框查 `SL-2003` → 红色“停发”；再到工位 A 换 `SL-1002` 得 `SL-2002`、
   换 `SL-1003` 得 `SL-2004`——取号自动跳过停发的 `SL-2003`。

也可以直接点盘点卡上的 **“一键演示：开单→盘中领签→结单丢回执→重启重试”**
（面向全新 `./data`；重跑前清空 `data/`）。

脚本版（自动起服务、崩溃、重启、断言）：

```bash
python3 scripts/demo_inventory.py
```

重新生成样例：

```bash
python3 scripts/make_inventory_sample.py
```
