# 压力表封签换签（双工位）+ 交班盘点

检定员的封签撕坏了，从封签盒里取一张预印封签换上。本系统提供双工位换签页，
用一条 WAL（预写日志）记录保证“作废旧号 + 绑定新号”一起生效、落盘后才回执。

交班清点发现预印封签短缺时，检定员在同一双工位页**开盘点单 → 清点完一次提交实扫号 → 结单**：
系统以 WAL 落盘顺序核算，把开单时可领、结单前被换签发出的号记为**盘中领用**，
没扫到的可领号列为**短缺并立即停发**（差异清单与停发状态同一 WAL 帧落盘，封签查询显示停发、
后续取号自动跳过），扫到开单时已不可领或从未入盒的号列为**多扫**。
同时只允许一张盘点单在办，盘点期间换签照常；重启可续办未结单，结单重试永远返回首次清单。

## 快速开始

```bash
docker compose up --build     # 打开 http://localhost:8080
```

本地裸跑（开发/自测，需 Python 3.10+ 与 requirements）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

预置数据在 `seed/preset.json`：5 台仪表（PG-001~005，绑定 SL-1001~1005）、
封签盒 10 张预印号（SL-2001~2010）。首次启动自动播种进 WAL，之后全部状态由 WAL 重放推导。

## 网页能试什么

- **两工位各自换签**：填旧封签号 + 换签单号。
- **两工位并发换同一旧号**：一键同时提交 A、B 两单，只准一单成功；
  另一单收到 `already_replaced`，响应里带换出的新号和胜出的单号。
- **凭原单重试**：同一单号同一旧号重发，取回当次的新号（哪怕该号后来又换过），
  且不产生新的 WAL 同步。
- **换签并模拟回执丢失**：服务端 WAL 落盘后立刻崩溃，回执永远送不到；
  Docker `restart` 策略拉起后，页面自动凭单号查到盘上记录。
- **重启服务**：演示重启后续办，盘上完整换签全部找回。
- **模拟半写退出**：WAL 尾部留半条帧后崩溃，重启时截断丢弃，可继续换签。
- **交班盘点全流程**（盘点卡）：开盘点单（快照开单时可领号，同时仅一张在办）→
  盘点期间在工位 A/B 照常换签领号 → 一次提交实扫号结单，页面直接展示
  **盘中领用 / 短缺·停发 / 多扫 / 在盒相符** 四张清单；
  可一键“填入演示扫描清单”，或点 **“一键演示”** 自动跑完整脚本。
- **盘点结单并模拟回执丢失**：结单帧（差异清单+停发集合）fsync 后进程崩溃，
  页面自动等待 Docker 重启并凭单号重试取回**首次清单**；也可用盘点台账行复查。
- **封签查询显示停发**：新增封签查询卡，`SL-2003` 等短缺号显示红色“停发（盘点单…）”，
  封签盒表同步显示“停发·短缺”；之后换签取号自动跳过停发号。
- **盘点重启续办**：未结盘点单在重启后由 `GET /api/inventory/current` 找回，
  页面加载即提示并可继续提交结单（样例 `samples/inventory-demo/wal.log` 即此现场）。
- 顶栏实时显示：WAL 有效记录数、**本进程实际 fsync 次数**、文件大小、
  上次启动重放条数 / 丢弃半写字节数、封签盒账面余号 / 可领号、当前在办盘点单；
  每单结果显示**等锁耗时、全程耗时、本单 WAL 同步次数**。

## 规则与对应实现

| 规则 | 实现 |
|---|---|
| 新号从未用过的号里取 | 封签盒按序取第一张 `unused` |
| 作废旧号+绑定新号一起生效 | 二者写进**同一条** WAL 记录，一次 fsync 落盘 |
| 落盘后才回执 | 先 `write+fsync` WAL，再改内存、再回响应 |
| 盒里没余号保留原绑定 | 不写 WAL、不改状态、单号不消耗，返回 `no_stock` |
| 两工位同旧号只准一单 | 进程内全局锁串行化临界区；后到单查 `voided` 得 `already_replaced`+新号 |
| 原单重试取回当次新号 | 台账按单号幂等，命中直接返回历史记录 |
| 旧单改填另一个封签号退回 | 单号已存在但旧号不符 → `409 order_mismatch` |
| 重启找回完整换签（含回执没送到的） | 启动时重放 WAL 全部有效帧 |
| 丢弃半写尾记录后继续 | 逐帧校验长度+CRC32，第一个坏帧处 `ftruncate` |
| 同时只能一张盘点单在办 | `inventory_open` 后内存置在办；再次开单返回 `409 inventory_in_progress` 并带回当前单 |
| 开单时可领号快照 | `inventory_open` 帧内嵌 `claimable`（账面 unused 且未停发），重启后原样恢复 |
| 盘点期间照常换签 | 盘点不加业务阻塞；换签帧与开/结单帧共用 WAL，按 `seq` 落盘顺序切窗口 |
| 盘中领用核算 | 开单 seq 之后、结单之前的 `replace`，其 `new_seal` 落在开单可领集合 → `claimed_during`（带单号/仪表/seq） |
| 短缺并停发 | 开单可领中既未发出、也不在实扫清单的号 → `shortages`，写入同一 `inventory_close` 帧的 `stopped`；内存 `stopped` 映射随帧重放 |
| 封签查询显示停发 | `GET /api/seals/{号}` 命中停发集合返回 `where=stopped, status=stopped_issuance` 与盘点单号；网页查询卡/盒表显示停发 |
| 停发号不再被发出 | 换签自动取号时过滤 `stopped`，跳过短缺号取后续可用号；全部余号均停发时返回 `no_stock` |
| 多扫判定 | 实扫号不在开单可领集合 → `over_scans`，原因细分 `already_issued`（开单前已发出）/`stopped_before_open`（此前已停发）/`never_in_box`（从未入盒） |
| 差异清单+停发一起落盘 | 一张 `inventory_close` 帧内嵌完整 `result`（四类清单 + `stopped` + 汇总），一次 fsync |
| 结单重试返回首次清单 | 盘点单号幂等：已结单再 `POST /api/inventory/close`（哪怕扫描号不同）返回首次 `result`，`replayed=true, wal_synced=0`；`GET /api/inventory/{单}` 同理 |
| 重启续办未结盘点 | 只有 `inventory_open` 没有 `close` 的单，`/api/inventory/current` 可查，页面加载自动载入，提交即结 |
| 结单回执丢失后重启重试 | close 支持 `simulate_crash`：帧 fsync 后 `os._exit`；Compose 重启策略拉起后凭单号 GET/POST 取回清单 |

## WAL 格式

`wal.log` 由帧组成：`[4B 小端 payload 长度][4B crc32(payload)][payload(JSON)]`。
记录类型：`instrument` / `pool_seal`（播种）、`replace`（换签）、
`inventory_open`（盘点开单，含可领号快照 `claimable`）、
`inventory_close`（盘点结单，含完整差异 `result` 与停发集合 `stopped`）。
只有换签成功、盘点开单/结单（首次）才写 WAL；因此幂等重试、冲突退回、缺号保留、
已结盘点重试的 `wal_synced` 都是 0。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/replace` | 换签。体：`{order_no, old_seal, simulate_crash?}` |
| GET | `/api/orders/{order_no}` | 查换签单（含重启找回的） |
| POST | `/api/inventory/open` | 开盘点单。体：`{inv_no, note?}`；已有在办单返回 409 |
| POST | `/api/inventory/close` | 提交实扫号结单。体：`{inv_no, scanned:[...], simulate_crash?}`；已结单重试返回首次清单 |
| GET | `/api/inventory/current` | 当前在办盘点单（无则 `status:"none"`），重启续办入口 |
| GET | `/api/inventory/{inv_no}` | 查盘点单：在办返回开单快照；已结返回首次差异清单 |
| GET | `/api/seals/{seal_no}` | 封签溯源：当前绑定 / 作废去向 / 盒中未用 / **停发** |
| GET | `/api/state` | 仪表、封签盒（含 stopped 标记）、换签台账、盘点台账与停发集合、WAL 统计 |
| GET | `/api/health` | 健康检查（含 pid，用于判断重启） |
| POST | `/admin/kill` | 进程退出（重启续办演示） |
| POST | `/admin/torn` | 写半条帧后退出（半写恢复演示） |

## 半写退出样例

`samples/torn-wal/wal.log` 是预生成的现场：播种 + 两笔完整换签 + 尾部半条帧。
把它复制为 `data/wal.log` 再启动即可看到恢复过程，详见 `samples/torn-wal/README.md`。
重新生成：`python3 scripts/make_torn_sample.py`。

## 交班盘点样例与网页演示

`samples/inventory-demo/` 提供两份预生成 WAL（生成器 `scripts/make_inventory_sample.py`，
说明见 `samples/inventory-demo/README.md`）：

- `wal.log`：**未结盘点现场**（开单 + 盘点中领签 SL-2001），复制为 `data/wal.log` 启动后，
  网页自动载入在办单，填扫描清单即可结单，验证“重启后续办”；
- `wal-closed.log`：**已结现场**（短缺 SL-2003/SL-2005 停发、多扫 SL-1005/SL-2099），
  启动后 `GET /api/inventory/INV-SAMPLE-001` 即返回首次清单，封签查询显示停发。

全新库的网页验收路径（盘点中领签 → 结单落盘后回执丢失 → 重启重试）：
`docker compose up --build` 后打开 http://localhost:8080，
按 `samples/inventory-demo/README.md` 的“用法 C”逐步操作，或直接点盘点卡
**“一键演示”** 按钮。脚本版自动起服务/崩溃/重启/断言：

```bash
python3 scripts/demo_inventory.py
```

## 自测

```bash
python3 tests/selftest.py             # 换签主链路端到端：20 项断言
python3 tests/inventory_selftest.py  # 交班盘点端到端：44 项断言
```

`tests/selftest.py` 起真实 uvicorn 子进程跑 20 项断言：正常换签、幂等重试、改号退回、
双工位并发、回执丢失后重启找回、半写截断续办、盒空保留绑定、封签溯源、二次重启台账完整。

`tests/inventory_selftest.py` 跑 44 项断言：开单快照、单在办约束、同单幂等开单、
盘点中换签按 WAL 序号核算盘中领用、短缺/多扫/相符分类、清单与停发同帧落盘、
封签查询停发、取号跳过停发号、结单重试返回首次清单且零新同步、
未结单杀进程重启后续办、结单崩溃后重启 GET/POST 重试取回首次清单、二次重启耐久、网页 UI 标记。

## 交付说明

本次盘点功能的需求对照、改动清单、**实测结果**与余项见 [`DELIVERY.md`](DELIVERY.md)。

## 目录

```
app/main.py            FastAPI 端点（换签 + 盘点；同步端点 + 线程池 + 全局锁）
app/store.py           WAL 引擎、换签规则与盘点核算/停发/幂等
app/static/index.html  双工位换签页 + 盘点工作台 + 封签查询 + 台账
seed/preset.json       预置仪表与封签号
samples/torn-wal/      半写退出样例
samples/inventory-demo/ 盘点未结/已结两份 WAL 样例与演示指引
scripts/make_torn_sample.py
scripts/make_inventory_sample.py   生成盘点样例 WAL
scripts/demo_inventory.py          盘点全流程脚本演示（含崩溃重启断言）
tests/selftest.py                  换签端到端自测（20 项）
tests/inventory_selftest.py        盘点端到端自测（44 项）
Dockerfile / docker-compose.yml
```

说明：单进程单实例设计（双工位共用后端）。若要多实例横向扩展，
需要把锁和 WAL 换成外部存储（如 PostgreSQL 事务），不在本演示范围内。
