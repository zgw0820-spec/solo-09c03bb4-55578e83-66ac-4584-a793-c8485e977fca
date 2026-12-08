# 交付说明：交班盘点（预印封签短缺停发）

日期：2026-12-08 ｜ 分支：main（工作区改动，未提交）

## 1. 需求对照与实现

| # | 交班清点要求 | 实现位置 | 验证 |
|---|---|---|---|
| 1 | 发现预印封签少了，及时停发缺的号 | 结单把漏扫的开单可领号写入 `stopped`；换签取号过滤停发号；`GET /api/seals/{号}` 返回 `where=stopped`；网页查询卡/盒表显示“停发·短缺” | inv_selftest A5/A8、B6；demo 节拍 4/5 |
| 2 | 检定员在双工位页开盘点单，清点完一次提交实扫号 | 盘点卡：`POST /api/inventory/open`、`POST /api/inventory/close {inv_no, scanned[]}`；页面含单号、实扫文本域、结单按钮与结果清单 | A00/A1/A4；网页 JS `node --check` 通过 |
| 3 | 同时只能一张盘点单在办；盘点期间照常换签 | Store 全局锁 + `inventories` 在办标记；第二张开单 `409 inventory_in_progress`；盘点不阻塞 `/api/replace`，换签帧正常落盘 | A2/A3、B1 |
| 4 | 以 WAL 落盘顺序核算 | 开单帧带 `seq` 快照；核算取 `orders` 中 `seq > open_seq` 的换签帧切窗口；WAL 帧头 CRC 与既有引擎一致 | A4（claimed seq=9 > open seq=8）、B3 |
| 5 | 开单时可领、结单前发出的记盘中领用；其余没扫到列短缺并停发 | `close_inventory` 分类：`claimed_during` / `present` / `shortages→stopped`，结果内嵌 `items` 与 `summary` | A4、B3、样例核算 |
| 6 | 扫到开单时已不可领或从未入盒的号列多扫 | 实扫号不在开单 `claimable` 集合即 `over_scans`，原因分 `already_issued` / `stopped_before_open` / `never_in_box` | A4（SL-1002/SL-9999）、B6（SL-1001）、样例（SL-1005/SL-2099） |
| 7 | 差异清单和停发状态一起落盘，封签查询显示停发 | 一张 `inventory_close` 帧同时含 `result`（四类清单）与 `result.stopped`；`_apply` 同帧恢复 `stopped` 映射；重启重放 | B7 二次重启耐久；样例 `wal-closed.log` 重放校验 |
| 8 | 重启后能继续办未结单的盘点 | `inventory_open` 帧持久化快照；`GET /api/inventory/current` 找无 close 的单；页面加载自动载入；杀进程重启后结单成功 | B1–B3；样例 `wal.log` |
| 9 | 结单已落盘，重试返回首次清单 | 按 `inv_no` 幂等：已结再 close 返回首次 `result`（`replayed=true, wal_synced=0`），即使扫描号不同；GET 同义 | A6、B6；demo 节拍 4 |
| 10 | Docker Compose 启动 + 样例网页演示三节拍 | `docker-compose.yml`（沿用，端口 8080→8000、`./data` 挂载、`restart: unless-stopped`）；网页盘点卡含“一键演示”；`samples/inventory-demo/` 两份 WAL + README；`scripts/demo_inventory.py` 脚本版 | 见第 3 节实测 |

## 2. 做成的功能

**后端（`app/store.py`、`app/main.py`）**

- 新增两类 WAL 帧：`inventory_open`（含开单可领号快照 `claimable`、备注、seq、ts）、
  `inventory_close`（含一次提交的扫描号、完整差异结果 `result`：
  `claimed_during / present / shortages / over_scans / stopped / items / summary`）。
- 盘点核算严格按 WAL `seq` 落盘顺序切“开单后—结单前”窗口；同一把进程锁内完成
  校验、核算、`write+fsync`、内存生效，与换签临界区互斥。
- 停发集合持久化并在重放时恢复；换签自动取号跳过停发号（全部余号均停发/无余号时
  仍返回 `no_stock` 并保留原绑定，行为与既有规则兼容）。
- 新 API：`POST /api/inventory/open`、`POST /api/inventory/close`（支持
  `simulate_crash` 落盘后退出）、`GET /api/inventory/current`、
  `GET /api/inventory/{inv_no}`；`GET /api/seals/{号}` 增加 `where=stopped`；
  `/api/state` 增加 `inventory.current / orders / stopped`，pool 项增加 `stopped`，
  并新增 `pool_claimable`。
- 全部新状态由 WAL 重放推导，不引入额外文件或数据库；半写截断恢复对新帧同样生效
  （帧格式与 CRC 校验复用原引擎）。

**网页（`app/static/index.html`，单文件、无新依赖）**

- 新增“交班盘点单”工作台：单号、开盘点单、在办状态与可领号快照 chips、
  实扫号多行输入（兼容换行/逗号/空格/顿号分隔）、填入演示清单、
  提交结单、结单并模拟回执丢失（自动等待重启并重试取清单）、重试取首次清单、
  一键编排演示。
- 结单结果区：汇总 pills + 短缺停发红牌、在盒相符绿牌、盘中领用明细表
  （号/换签单/仪表/WAL 序号）、多扫明细表（号/判定原因）；重试时显示“首次清单”标记。
- 新增“封签查询”卡（停发/在绑/作废/盒中未用/未入册五种呈现）；
  封签盒表对停发号显示“停发·短缺”；新增“盘点单台账”表（行点击载入清单/续办）；
  顶栏增加账面余号/可领号与在办盘点单；页面加载自动续办未结单。

**样例与测试/文档**

- `samples/inventory-demo/wal.log`（未结现场：开单+盘中领签）、
  `samples/inventory-demo/wal-closed.log`（已结现场：短缺 SL-2003/SL-2005、
  多扫 SL-1005/SL-2099）及 `README.md` 分步演示指引。
- `scripts/make_inventory_sample.py` 可重新生成两份样例；
  `scripts/demo_inventory.py` 自动起真实 uvicorn，跑完三节拍并内置断言。
- `tests/inventory_selftest.py` 新增 44 项端到端断言；原 `tests/selftest.py` 20 项保持全绿。
- `README.md` 增补盘点规则表、API、WAL 类型、样例与测试说明；本文件为交付报告。

## 3. 实测结果（2026-12-08，本沙箱真实执行）

环境：Linux 7.0，Python 3.11.2；系统 Python 无 pip/fastapi 且无 Docker，
故在 `/tmp/venv` 自建虚拟环境并安装 `fastapi 0.165.2`、`uvicorn 0.56.0`
（与 `requirements.txt` 的下限兼容）。所有测试均起真实 uvicorn 子进程 + 临时 DATA_DIR。

| 试跑项 | 命令 | 结果 |
|---|---|---|
| 后端语法 | `python -m py_compile app/store.py app/main.py scripts/*.py tests/inventory_selftest.py` | 通过 |
| 网页脚本语法 | 抽取内联 `<script>` 后 `node --check` | `JS syntax OK` |
| 原换签回归 | `python3 tests/selftest.py` | **通过 20 项，失败 0**（含并发、回执丢失重启、半写截断、盒空） |
| 盘点端到端 | `python3 tests/inventory_selftest.py` | **通过 44 项，失败 0**（A00–A8、B1–B7） |
| 网页三节拍脚本演示 | `python3 scripts/demo_inventory.py` | **全部断言通过 ✔**：开单快照 10 号 → 盘中领 SL-2001 → 结单 crash（`RemoteDisconnected`、进程退出）→ 重启 pid 333→339 → GET/POST 取回首次清单（重试 `wal_synced=0`）→ SL-2003/SL-2005 查询停发 → 后续换签 SL-1002→SL-2002、SL-1003→**SL-2004（跳过停发 SL-2003）** |
| 样例生成 | `python3 scripts/make_inventory_sample.py` | 生成 `wal.log`（1397B，未结）与 `wal-closed.log`（3658B，已结，summary `{claimable:10, claimed_during:1, present:7, shortage:2, over_scan:2, stopped:2}`） |
| 样例重放 | 复制两份样例到临时 DATA_DIR 用 Store 重放 | `wal.log` → current=open，含 JD-SAMPLE-001；`wal-closed.log` → INV-SAMPLE-001 closed，shortages `[SL-2003, SL-2005]`，stopped 映射恢复，SL-2003 查询 `where=stopped` |
| 页面服务 | E2E 中 `GET /`（uvicorn 实服） | 200 且含“交班盘点单”“/api/inventory/close”“封签查询”“一键演示”标记（A00、demo 末尾断言） |

盘点自测关键实测输出（节选自 `tests/inventory_selftest.py`）：

```
A4 汇总：可领4/实扫4/领用1/相符2/短缺1/多扫2/停发1
  {"claimable": 4, "scanned": 4, "claimed_during": 1, "present": 2,
   "shortage": 1, "over_scan": 2, "stopped": 1}
A4 盘中领用=SL-2001 且关联换签单 JD-INV-1（claimed seq=9 > open seq=8）
A4 没扫到的 SL-2003 列短缺并进入停发集合
A6 重试返回的是首次扫描清单（而非本次入参）；全局 fsync 次数未增加
A8b SL-1003 换签跳过停发的 SL-2003，取 SL-2004
B2 重启后未结盘点单仍在，开单快照可领 4 号（pid 变化）
B6 结单崩溃重启后：短缺 SL-2004、多扫 SL-1001；POST 重试 replayed=true 且返回首次清单
[inventory_selftest] 通过 44 项，失败 0 项
[selftest] 通过 20 项，失败 0 项
```

## 4. 在有 Docker 的环境按此验收

```bash
cd /workspace
docker compose up --build        # http://localhost:8080
# 浏览器打开后：盘点卡 → 开盘点单 → 工位 A 换 SL-1001 →
# 回盘点卡点“填入演示扫描清单” → “结单并模拟回执丢失” →
# 页面自动重启重试显示首次清单 → 封签查询 SL-2003 看停发
# 或直接：python3 scripts/demo_inventory.py（裸机脚本版，自动崩溃/重启）
```

也可先用样例 WAL 验证重启续办/已结重试（步骤见 `samples/inventory-demo/README.md`）。

## 5. 余项与说明

1. **本沙箱无 Docker**（无 `docker`/`docker-compose` 二进制、无 `/var/run/docker.sock`、
   无 root 安装能力），因此未在本机实际执行 `docker compose up --build`。
   `Dockerfile` 与 `docker-compose.yml` 本次**未改动**，镜像运行命令就是自测所用的
   `uvicorn app.main:app --host 0.0.0.0 --port 8000`（自测以同一命令起子进程验证）；
   新增代码均在 `app/` 与 `seed/` 内，会被现有 `COPY app ./app`、`COPY seed ./seed` 打入镜像。
   建议交付环境用第 4 节做一次 Compose 实跑验收（崩溃自动拉起依赖 `restart: unless-stopped`，
   与既有换签回执丢失演示同一机制，已由子进程重启测试覆盖逻辑）。
2. 未做真实浏览器点击自动化（环境无浏览器）；页面 JS 已通过 Node 语法检查，
   前端调用的全部 HTTP 序列均由两个 E2E 脚本以真实服务器覆盖；建议人工按 README“用法 C”点一遍。
3. 沿用单进程单实例设计：盘点在办约束与核算靠进程内全局锁 + 本地 WAL。
   多实例横向扩展需把锁/WAL 换成外部事务存储（如 PostgreSQL），不在本次范围。
4. 本次未提供“取消/作废在办盘点单”和“解除停发（短缺号找回后恢复可领）”入口——
   需求未要求；当前停发为盘点结单的终态事实，重开新盘点时历史停发号不会进入可领快照。
   如业务需要，可再加 `inventory_cancel` 帧与 `unseal` 管理端点。
5. 仓库 git 索引在交付前即为“归档初始提交 + 工作区新文件”的状态（任务环境所致）；
   按约定未主动提交 git，所有改动均在工作区，`data/`、`__pycache__/` 已被 `.gitignore` 忽略。
