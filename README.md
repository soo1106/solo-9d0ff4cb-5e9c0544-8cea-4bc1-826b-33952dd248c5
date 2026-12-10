# 灰阶片试扫服务（trial-scan）

抽验灰阶片时，两条色带（上/下两行）的读数偶尔对不上。本服务复现问题现场，
帮助检定员查明**验片程序实际读的是哪张片**，从而决定是否重扫；并支持
**留样片暂存（2、3 号槽）与共享帧区在线缩容回收**，以及排查
**帧区缩短后旧映射直读已回收槽导致的 SIGBUS 退出**。

## 问题模型

- **采集进程**（`bin/acquire`，Linux ELF，常驻、PID 不变）逐张接收片号和
  上/下两行灰度：
  - 常规片轮流转用 **两个常规共享帧槽 0、1**（POSIX 共享内存，每页一个槽）：
    第 1 个常规片进槽 0、第 2 个进槽 1、第 3 个又进槽 0……每写一行，
    连同该行灰度一起写入**片号标签**。
  - 带 `retain` 标记的**留样片**按序存入开放的 **2、3 号留样槽**，
    **不占常规轮转**；同样可以停在上/下行之间（`hold` / continue），
    开放槽全部被占用后再送留样片返回 **409 满槽拒绝**。
- **验片进程**（`bin/inspect`，Linux ELF，常驻、PID 不变）按送验片号查
  片号目录，读该片**原来的槽**——即使槽内容已被后来的片部分/全部覆写；
  遇到已随缩容回收的槽，先读头区在线槽数做边界判断，只回
  `ERR reclaimed film=.. slot=..`，**不会直读、不会退出**。
- **未防护试读子进程**（`bin/probe`，一次性独立 ELF）持有**覆盖全部 4 个
  槽页的全槽映射**，按片号查到原槽后不做任何边界检查直接读：
  - 片未采集 → `ERR not-found`，服务报 `outcome:"not_found"`；
  - 原槽开放 → 返回两行**实读灰度与来源片号**（`outcome:"read"`）；
  - 原槽已回收（槽页被 `ftruncate` 收走）→ 直读触发 **SIGBUS（信号 7）**，
    子进程被内核终止，服务上报 `signal:"SIGBUS"`、`signal_no:7` 与**原槽号**。
- 两端都可以**停在上/下行之间**，另一端照常读写（API 的 `hold` / `continue`）。
- 试扫后按送验片号查询每行**实读灰度**和**来源片号**；任一行的来源不是
  送验片号，即标记**重扫**——即使灰度数值完全相同。

### 在线调槽与 SIGBUS 机理

共享帧区布局见 `elf/shared.h`：1 页头区（魔数、常规片计数 `seq`、
片号目录、`ret_open` 在线留样槽数）+ 4 个**各占 4096 字节页**的槽页。

- 默认 `ret_open=2`：槽 0..3 全部在帧区内，帧区 20 KB。
- `POST /v1/slots {"retention_open": n}`（`n=0..2`）在线调整：
  缩减**从尾部收槽**（2→1 收槽 3；1→0 再收槽 2；2→0 一次收 2、3），
  采集 ELF 先清零本次新裁的整槽页（**清空占用**），更新 `ret_open`，
  再按页 `ftruncate` 缩短共享帧区。
- 被收走的槽页落在文件新长度之外；任何仍持有全槽映射的旧进程直接解引用
  该页都会收到 **SIGBUS**——这正是 `probe` 子进程要复现并上报的现象。
  常驻验片/采集在命令路径上先做开放边界检查，因此调槽与查验期间
  **两个常驻进程 PID 始终不变**。
- 待裁槽上若有采集或验片正停在行间（全局各至多一张），缩容返回 **409**，
  避免常驻进程随后 `STEP` 直写/直读已收页而崩溃。
- 扩回（如 1→2）时 `ftruncate` 恢复全尺寸，新页为零；之后写入的新留样片
  按序补入空槽。旧片号的目录项仍指向原槽，于是再验旧片会读到**新片的
  来源标签**并判定重扫。

典型结局（11、12、13 依次常规曝光，验片端先读 11 的上行）：

| 读下行的时机 | 上行来源 | 下行来源 | 结论 |
| --- | --- | --- | --- |
| 13 只覆写了上行 | 11 | 11 | 两行同属 11，不重扫 |
| 等 13 整帧写完 | 11 | 13 | 来源不符，**重扫**（灰度相同也报） |

留样回收生命周期（21→槽2、22→槽3；缩到 1 收槽3；probe 22 报 SIGBUS/槽3；
常驻验 22 报回收；扩回后新片 23 入槽3；再验 22）：

| 阶段 | probe/验片 22 的结果 |
| --- | --- |
| 槽 3 开放且属 22 | `read`，来源 [22,22] |
| 缩容收走槽 3 | probe：`sigbus` SIGBUS/7 + `slot:3`；常驻验片：`reclaimed:true, slot:3` |
| 扩回、新片 23 写入槽 3 后再验 22 | 两行来源 [23,23]，`rescan:true` |

## 目录结构

```
elf/        采集/验片/未防护试读 ELF 源码（shared.h 为页对齐可缩容布局）
bin/        预编译的 Linux ELF 样例（make 生成 acquire/inspect/probe）
service/    试扫 HTTP 服务（仅 Python 标准库）
tests/      端到端场景测试（test_scenarios.py 基线撕裂；test_retention.py 新特性）
scripts/    curl 演示脚本（demo.sh 基线两种结局；demo_retention.sh 留样全流程）
Dockerfile / docker-compose.yml
```

## 启动

Docker Compose：

```bash
docker compose up -d --build     # 服务监听 8080（构建阶段 make 出三个 ELF）
```

本地（需先编译 ELF）：

```bash
make                             # 产出 bin/acquire、bin/inspect、bin/probe
python3 service/app.py           # PORT 环境变量可改端口，默认 8080
```

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/v1/films` | 送采一张片：`{"film_no":11,"upper":[8个0..65535],"lower":[...],"hold":false}`；`hold:true` 时采集端停在上下行之间；**加 `"retain":true`（或 `retained/retention/sample` 等别名）标留样**，按序入开放的 2/3 槽，满槽 409 |
| POST | `/v1/acquisition/continue` | 采集端补写暂停片的下行 |
| GET | `/v1/films` | 已送采的片（含槽号、`retain` 标记、已写行） |
| POST | `/v1/inspections` | 送验：`{"film_no":11,"hold":true}` 读上行后停住；查已回收槽旧片返回 200 且 `reclaimed:true, slot:<原槽号>` |
| POST | `/v1/inspections/{片号}/continue` | 验片端读下行，完成验片 |
| GET | `/v1/inspections/{片号}` | 按送验片号查每行实读灰度、来源片号与 `rescan` 标记（回收时为 `reclaimed` 视图） |
| GET | `/v1/inspections` | 全部验片记录 |
| GET | `/v1/slots` | 各槽开放状态、类型、当前行片号标签，以及 `acquire_pid`/`inspect_pid`（与 `pids`） |
| POST/PUT | `/v1/slots` | 在线设置开放留样槽数：`{"retention_open":0..2}`；兼容字段 `retention_slots/open_retention/open/count/n` 与路径 `/v1/slots/config`、`/v1/slots/resize`、`/v1/slots/retention`、`/v1/slots/open` |
| POST | `/v1/probe` | 按片号未防护试读（独立 probe 子进程）：`{"film_no":22}` → `outcome` 为 `read`/`not_found`/`sigbus`；SIGBUS 时含 `signal:"SIGBUS"`、`signal_no:7`、`slot`、`probe_pid` |
| GET | `/v1/probe?film_no=22` | 同上（GET 形式）；另有别名 `POST /v1/probes`、`/v1/raw-read`、`/v1/raw_read`、`/v1/inspections/raw`、`/v1/inspections/{片号}/probe` |
| POST | `/v1/reset` | 清空帧区与全部记录，重启两个常驻进程（PID 会变；调槽/查验本身不变） |

`GET /v1/slots` 响应示例（默认状态）：

```json
{
  "retention_open": 2,
  "open_retention_slots": [2, 3],
  "open_slots": [0, 1, 2, 3],
  "slots": [
    {"slot": 0, "open": true, "kind": "regular", "upper_film": 0, "lower_film": 0},
    {"slot": 1, "open": true, "kind": "regular", "upper_film": 0, "lower_film": 0},
    {"slot": 2, "open": true, "kind": "retention", "upper_film": 21, "lower_film": 21},
    {"slot": 3, "open": true, "kind": "retention", "upper_film": 22, "lower_film": 22}
  ],
  "acquire_pid": 1055,
  "inspect_pid": 1057,
  "pids": {"acquire": 1055, "inspect": 1057},
  "acquisition_held": null,
  "inspection_held": null
}
```

`POST /v1/probe` 对已回收槽的响应示例：

```json
{
  "film_no": 22,
  "outcome": "sigbus",
  "signal": "SIGBUS",
  "signal_no": 7,
  "slot": 3,
  "open": false,
  "terminated_by_signal": true,
  "probe_pid": 1077,
  "resident_acquire_pid": 1055,
  "resident_inspect_pid": 1057,
  "rows": [],
  "message": "未防护试读子进程（pid=1077）直读原槽 3 时被 SIGBUS（信号 7）终止：……"
}
```

常驻验片查回收槽旧片的响应示例：

```json
{
  "film_no": 22,
  "complete": false,
  "rescan": null,
  "rows": [],
  "slot": 3,
  "reclaimed": true,
  "status": "slot_reclaimed",
  "message": "片 22 的原槽 3 已回收（共享帧区已缩短）；常驻验片进程未直读该槽，PID 不变"
}
```

验片结果示例（场景 B）：

```json
{
  "film_no": 11,
  "complete": true,
  "rescan": true,
  "rows": [
    {"row": "upper", "slot": 0, "source_film_no": 11, "gray": [100,101,102,103,104,105,106,107]},
    {"row": "lower", "slot": 0, "source_film_no": 13, "gray": [200,201,202,203,204,205,206,207]}
  ]
}
```

约束：每行固定 8 个灰度采样点（0..65535）；片号目录容量 64；
同一时刻采集端、验片端各只能有一张片停在上下行之间（违反返回 409）；
留样槽开放数只接受 0..2 的整数（否则 400）。

## 复现全部场景

```bash
./scripts/demo.sh              # 基线两种撕裂结局 A/B（需服务已启动）
./scripts/demo_retention.sh    # 留样入槽/调容/SIGBUS/扩回复用重扫（含断言）
make test                      # 编译 ELF 并跑两套端到端测试（100+ 断言）
```

- `tests/test_scenarios.py`：基线场景 A/B/C（撕裂两种结局、暂停语义与错误处理）。
- `tests/test_retention.py`：R1 留样排序/满槽/PID；R2 缩容保护 + SIGBUS 上报 +
  常驻回收上报 + 未采集；R3 采集/验片行间暂停保护；R4 回收→排查→扩回→
  新片复用→按新来源重扫完整生命周期；R5 缩 0 扩回补位与参数校验/别名；
  R6 API 别名与常规槽撕裂续读在新布局下的保持。

## 说明

- 帧区用 POSIX 共享内存（`/dev/shm/gsb_trial_scan`），采集进程为属主，
  启动时重建为全尺寸干净状态（`ret_open=2`）；验片/probe 只读挂接。
- 每个槽独占一个 4096 字节页，缩容按整页 `ftruncate`：这是“旧全槽映射
  直读回收槽必得 SIGBUS”可稳定复现的前提；非页对齐的尾部截断只会让
  越界字节落在末页内被清零，不会产生信号。
- 服务把对常驻进程的命令串行化，撕裂/回收效果完全由 API 调用顺序决定，
  因此各结局可稳定复现。
- 每个槽的上/下行各有独立的片号标签：覆写只动一行时，
  另一行的标签仍是旧片号——这正是判定“哪一行属于别片”的依据。
- 调槽与验片只向常驻进程发命令，不重启它们；只有 `POST /v1/reset`
  会重建帧区并重启两个常驻进程。
