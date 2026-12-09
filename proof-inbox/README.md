# proof-inbox · 校样收件服务

校样员从待校清单找新稿。本服务是一个本地 FastAPI 收件服务：

- **出图端** `POST /publish`：按唯一稿号生成并发布完稿 PDF；
- **收件**：监听出图目录，PDF 落盘即按稿号登记进待校清单（inotify 实时 + 周期全量兜底）；
- **待校清单** `GET /manuscripts`：SQLite 持久化，进程重启后原有登记继续可查，同一稿号只登记一次；
- **归档端** `POST /manuscripts/{id}/archive`：校样签完后按已登记稿号把 PDF 原件**原子移到同一数据卷的归档目录**，稿号退出待校清单；归档前核验同名文件的 inode / size / sha256 与登记一致，原件缺失或标识不符时报明原因并保留待校登记；重复归档返回原结果（幂等），已归档稿号永久占用、不能再次出图；
- **原件下载** `GET /manuscripts/{id}/original`（及多个等价路径）：按原稿号下载 PDF，归档前后均与原件**逐字节一致**；
- **恢复端** `POST /recover`：出图目录被改名、新目录在原路径重建后，在**原进程内**把 inotify 监听从旧目录 inode 改挂到新目录 inode，并全量补收漏单；新目录未建好时报 `409`，建好后可直接重试。

归档的崩溃一致性：归档 = 同卷 `rename`（原子、保留 inode）+ SQLite `archives` 确认行。归档途中强退并挂回原卷重启时，启动对账 `reconcile_archives` 会把“rename 已完成但确认行未写”的中断件按身份核对后补登确认，因此稿件只可能处于两种合法状态之一：**仍待校且原件仍在出图目录**，或**已归档且可下载原件**。

## 目录结构

```
proof-inbox/
├── app/
│   ├── main.py          # FastAPI：出图/清单/归档/下载/恢复/诊断接口、生命周期
│   ├── archive.py       # 归档核心：身份核验、同卷原子 rename、幂等确认、重启对账
│   ├── watcher.py       # ctypes 直调 inotify：监听、detached、reattach、兜底扫描
│   ├── registry.py      # SQLite 登记（稿号唯一约束）+ 归档确认表 + 恢复运行记录
│   └── pdfkit_lite.py   # 零依赖最小 PDF 生成器
├── examples/
│   ├── demo.sh          # 端到端可运行样例（换目录 + 边出图边恢复），31 项断言
│   ├── archive_demo.sh  # 归档端到端样例（字节一致/拒绝原因/并发/强退重启对账），131 项断言
│   └── diagnose_inode.sh# strace / inode 排障脚本（容器内可用）
├── Dockerfile           # 含 strace，便于现场排障
├── docker-compose.yml
└── requirements.txt
```

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up -d --build
curl -s localhost:8000/health | jq
bash examples/demo.sh            # 收件/换目录/恢复完整端到端样例（31 项断言）
bash examples/archive_demo.sh     # 归档/下载/身份核验/并发/强退重启对账（131 项断言）
```

数据持久化在宿主机 `./data`（`inbox/` 出图目录 + `archive/` 归档目录 + `registry.db`），
`inbox/` 与 `archive/` 是同一 bind mount（同一数据卷）下的同级目录，归档用同卷
`rename(2)` 原子完成。

### 本机直跑（无 docker 的环境）

```bash
python3 -m pip install --target /tmp/pi-deps -r requirements.txt
MODE=local PI_DEPS=/tmp/pi-deps bash examples/demo.sh
MODE=local PI_DEPS=/tmp/pi-deps bash examples/archive_demo.sh
```

本机直跑时 `INBOX_DIR` 指向 `./data/inbox`，`ARCHIVE_DIR` 缺省取其同级
`./data/archive`，无需额外配置；也可用环境变量 `ARCHIVE_DIR` 显式指定
（必须与 `INBOX_DIR` 同一文件系统，否则归档接口返回 `503 archive_volume_mismatch`）。

## API

| 方法/路径 | 说明 |
| --- | --- |
| `POST /publish` `{manuscript, title?}` | 发布完稿 PDF 到出图目录，原子写（临时文件 + rename）。稿号已登记/已归档 `409`（已归档稿号永久占用），目录缺失 `503` |
| `GET /manuscripts` | 待校清单：按首次登记顺序返回全部**未归档**稿号及登记明细（含 `archived_count`） |
| `GET /manuscripts/{id}` | 单个稿号登记信息，附加 `archived` 与 `archive` 归档明细 |
| `POST /manuscripts/{id}/archive`（亦接受 `PUT`） | 按已登记稿号归档：核验身份后同卷原子移动到 `ARCHIVE_DIR/<id>.pdf`，写归档确认行，稿号退出待校清单。成功 `200`；未登记 `404`；原件缺失 `409 reason=original_missing`；标识不符 `409 reason=identity_mismatch`；重复归档 `200 且 idempotent=true` 返回原结果 |
| `POST /archive` `{manuscript}`、`POST /archives/{id}`、`POST /archives`、`POST /manuscripts/archive` | 归档的等价入口（请求体式/集合式），行为与上一行完全一致 |
| `GET /manuscripts/{id}/original`（别名 `/pdf`、`/download`、`/file`；`GET /archive/{id}`、`/archives/{id}/original|pdf`、`/original/{id}`、`/download/{id}`、`/downloads/{id}`、`GET /download?manuscript=`、`GET /archive?manuscript=`） | 按原稿号下载 PDF 原件，`FileResponse` 原样吐字节，归档前后均与原件逐字节一致；响应头含 `Content-Disposition: attachment; filename="<id>.pdf"`、`X-Original-Status: archived|pending`、归档件另带 `X-SHA256` |
| `GET /archives` | 已归档稿号及归档明细（归档时间、路径、字节数、sha256、inode、恢复标记） |
| `GET /archives/{id}` | 单个归档确认记录；已登记未归档 `409`，未登记 `404` |
| `POST /recover` | 原进程内恢复收件并补收。新目录不存在返回 `409` 可重试 |
| `GET /recoveries` | 历次恢复运行报告 |
| `GET /health` | 监听状态：路径当前 inode、watch 绑定 inode、是否 detached、inode 是否错配；归档目录、是否同卷、待校/已归档计数 |

归档错误体统一为 `{"detail": "<可直接阅读的中文原因>", "ok": false, "reason": "<机器码>", ...明细}`，
失败时不移动、不删除任何文件，`registrations` 登记行原样保留，稿号继续出现在 `GET /manuscripts`。

### 归档一致性与崩溃恢复（关键设计）

登记时即在 `registrations` 记录原件的 `inode` 与内容指纹 `size/sha256`（首次登记才计算，
已存在登记绝不回写）。归档流程在 `app/archive.py` 中串行化（归档锁不阻塞出图/登记）：

1. 查登记；已存在 `archives` 确认行 → 直接返回原记录（幂等）；
2. 确认 `ARCHIVE_DIR` 与 `INBOX_DIR` 同一文件系统（同一数据卷）；
3. 移动前核验：当前同名文件 `stat` 的 inode 必须等于登记 inode（若有），
   `size/sha256` 必须等于登记指纹（若有）；任一不符即 `409 identity_mismatch` 并附双方标识；
   文件不存在即 `409 original_missing`；
4. `renameat2(RENAME_NOREPLACE)`（不支持时回退 `rename`）原子移动，目标已有异名文件绝不覆盖；
   随后 fsync 两个目录；同卷 rename **保留 inode**，归档件标识与登记一致；
5. 写 `archives` 行并提交——这是“已归档”的唯一持久标记，待校清单用 `NOT EXISTS` 剔除该稿号。

崩溃窗口与重启对账（`lifespan` 启动时先跑 `reconcile_archives`，再建 watcher/扫描）：

| 强退时机 | 重启后现场 | 对账动作 | 最终状态 |
| --- | --- | --- | --- |
| rename 之前 | 原件在 `inbox/<id>.pdf`，无确认行 | 无（启动扫描去重） | 仍待校、原件在出图目录，可正常归档 |
| rename 之后、确认行之前 | 原件在 `archive/<id>.pdf`，无确认行 | 按 inode/sha256 核验通过 → 补登 `archives`（note 标 `recovered by startup reconciliation`） | 已归档、可下载、字节一致 |
| 确认行之后 | `archives` 行与归档件都在 | 跳过 | 已确认归档重启仍有效；重复归档返回原结果 |

对账时若归档目录中出现身份与登记不符的文件，会尝试把它移回出图目录恢复“待校+原件在”；
无登记的外来 PDF 原样保留。SQLite 唯一约束 + 进程内归档锁保证并发/重复归档只产生一条确认、
只移动一次；归档临界区之外，`/publish` 与 inotify/兜底扫描照常工作（E2E 中 8 路并行归档与
12 路并发发布、4 路同稿归档同时进行，全部成功且无重复）。

恢复报告字段口径：

- `entries_seen`：恢复时对新目录**实际枚举到的目录项总数**（含非 PDF 文件/子目录）；
- `pdf_entries`：其中 PDF 项数；
- `first_seen`：靠本次补收**首次登记**的件数（已登记的不重复计数）；
- `already_known = pdf_entries - first_seen`。

## 漏单根因与 inode 定位

`inotify_add_watch` 绑定的是路径解析那一刻的**目录 inode**，不是路径名字符串：

1. `mv inbox inbox.old` 只改目录项名字，inode 不变，watch 仍挂在旧 inode 上；服务收到 `IN_MOVE_SELF` 后进入 `detached`，不再把旧 inode 上的新事件入清单；
2. 原路径 `mkdir inbox` 得到一个**新 inode**，但服务不会自动跟随，于是新目录里的稿件全部漏收；
3. 定位手段：
   - `GET /health` 直接对比 `path_inode_now` 与 `watch.bound_dir_inode`，`inode_mismatch=true` 即实锤；
   - `cat /proc/<pid>/fdinfo/<inotify-fd>` 可看到每个 watch 的 `wd` 与 `ino`；
   - `strace -f -e trace=inotify_add_watch,inotify_rm_watch,fstatat,newfstatat -p <pid>`（镜像内已装 strace，脚本见 `examples/diagnose_inode.sh`）。
4. `POST /recover` 在原进程内执行：`rm_watch(旧 wd)` → 全量枚举新目录补收 → `add_watch(新路径)`。inotify fd 全程不重建，事件线程不中断；补收期间到达的实时事件与枚举结果由 SQLite 唯一约束去重，因此**积压未补完时新稿同样能登记，且每稿只登记一次**。

## 实测结果（本机 Linux 6.8 / Python 3.11，真实 uvicorn + inotify 进程）

`MODE=local bash examples/demo.sh`，**31 项断言全部通过**，覆盖：

- 正常出图 m-001/m-002 实时登记；
- 目录改名后服务进入 `detached`，改名后投进旧目录的 m-099 始终不入清单；
- 新目录未建时 `POST /recover` 返回 `409`，建好后重试成功；
- 漏收稿 m-003/004/005 由恢复补收首次登记（`first_seen=3`），恢复报告 `entries_seen=5`（3 PDF + readme.txt + subdir），与实际枚举一致；
- 边出图边恢复：后台 m-100..m-107 与恢复并发，全部登记、无重复、无丢失；
- 恢复后 m-200 经新 watch 实时登记；
- 进程重启后登记仍在（SQLite），重复发布同稿号 `409`；
- 连续 3 次“改名→新建→恢复”后，`/proc/<pid>/fdinfo` 中 watch 数稳定为 1，无 watch 泄漏；
- 服务生成的 PDF 经 pypdf 校验为合法单页 PDF。

fdinfo 实测证据（恢复前后）：

```
正常态:   inotify wd:1 ino:c26a8b   # watch 与路径同 inode
改名后:   inotify wd:1 ino:c26a8b   # 仍绑旧 inode
新目录:   路径 inode=12749311, watch 仍是 ino:c26a8b   # 错配 = 漏单
/recover: inotify wd:2 ino:c289ff   # 改挂新 inode，旧 watch 随即消失
```

## 归档功能实测结果（本机 Linux 6.8 / Python 3.11，真实 uvicorn + SQLite + inotify）

`MODE=local PI_DEPS=/tmp/pi-deps bash examples/archive_demo.sh`，**131 项断言全部通过**；
同一次改动后 `examples/demo.sh` 仍为 **31/31 通过**（无回归）。覆盖：

- 正常归档 `arc-001`：响应字段（`idempotent=false`、`bytes`、`sha256`、`archive_path`）与落盘一致；
  归档后 `inbox/arc-001.pdf` 消失、`archive/arc-001.pdf` 存在且 **inode 与登记相同**（同卷 rename 保留标识）；
- 归档前下载、归档后经 `/manuscripts/{id}/original` 与别名 `GET /archive/{id}` 下载，均与出图目录原件
  `cmp` 逐字节一致，sha256 等于登记指纹；响应头 `Content-Disposition` / `X-Original-Status` / `X-SHA256` 正确；
- 重复归档（路径式与 `POST /archive` 体式）均 `200 idempotent=true`，返回**同一 `archived_at` 与 sha256**；
  已归档稿号再次 `POST /publish` 返回 `409`；待校清单剔除、`GET /manuscripts/{id}` 与 `GET /archives` 可查；
- 原件缺失：删除 `inbox/<id>.pdf` 后归档 `409 reason=original_missing`，中文原因含路径，登记保留、清单仍含该稿、
  归档目录无文件、下载同样 `409`；
- 标识不符：同卷改名替换（inode 变化）与同 inode 截断覆写（size/sha256 变化）两种构造均被 `409 identity_mismatch`
  拒绝，错误体附登记/当前双方 inode、size、sha256；原文件不被移动，登记指纹不被周期扫描回写，稿号保留待校；
- 并发：8 路并行归档全部 `200` 且下载逐字节一致；归档同时后台发布 `arc-p00..p11` 全部登记入清单；
  同一稿号 4 路并发归档恰好 1 次首次确认、其余返回原结果，`archives` 表与归档目录均只有 1 份；
- 强退重启三态：① 手动制造“rename 已完成、确认行未写”窗口后 `kill -9` 并同卷重启，启动日志出现
  `[archive-reconcile] ... action=finalized_after_crash`，稿号转为已归档、下载逐字节一致、再归档幂等；
  ② rename 前 `kill -9` 重启，稿号仍待校、原件仍在出图目录且字节一致，随后 API 归档成功；
  ③ 已确认归档后 `kill -9` 重启，归档状态与原 `archived_at` 仍在、重复归档返回原结果、下载一致。

## 设计要点与取舍

- **不引入 watchdog/inotify 第三方库**：直接用 ctypes 调 libc，依赖只有 FastAPI/uvicorn，便于在精简镜像里审计实际系统调用。
- **detached 后不自动重挂**：题目要求恢复必须由显式 API 在原进程内触发；周期兜底扫描在 detached 期间也跳过，避免在新目录未就绪时产生歧义行为。
- **去重落在持久层**：`registrations.manuscript` 唯一约束，无论事件、兜底扫描还是恢复补收，同稿号只有第一次 insert 生效；归档确认另设 `archives.manuscript` 主键，重复归档以原行为准。
- **恢复串行化**：`_recovery_lock` 非阻塞获取，并发恢复请求返回 `409`。
- **归档崩溃安全靠“原子 rename + 确认行 + 启动对账”**：不做跨目录复制（避免半成品文件与双份状态），归档锁只串行化归档动作本身，出图与登记不经过该锁；身份核验同时使用 inode 与内容指纹，兼容“同 inode 被截断覆写”的替换。
- **下载不转码**：`FileResponse` 直接发送归档/出图目录中的原文件字节，保证逐字节一致；下载接口对待校稿也开放，便于归档前比对。

## 未完成 / 受限事项

- 本交付环境**没有 docker CLI / daemon、没有 root**，因此 Compose 构建与 `archive_demo.sh` 的 compose 模式未在本机实跑；
  已用真实 uvicorn 进程（与容器内同一启动命令 `uvicorn app.main:app`、同一 SQLite/inotify 代码路径）完成
  `archive_demo.sh` 131 项与 `demo.sh` 31 项断言；`docker-compose.yml` 已用 PyYAML 校验，
  `ARCHIVE_DIR=/data/archive` 与 `./data:/data` 挂载保证两目录同卷。有 Docker 的机器上
  `docker compose up -d --build && bash examples/archive_demo.sh` 可直接复现（脚本 compose 模式用
  `docker compose kill` + `up -d` 模拟强退重启）；strace 排障脚本同样需在有 Docker 的机器上运行。
- 监听基于 Linux inotify，不适用其他平台（题目环境即 Linux）。
- 当前只监听一层目录，不递归子目录（子目录项会计入 `entries_seen` 但其中 PDF 不登记）。
- PDF 为内置极简生成器，满足“按稿号出完稿 PDF”的演示需要；生产排版需替换为真实排版引擎。
- 归档目录按 `<稿号>.pdf` 单文件存放，不做保留期/多版本管理；稿号规则已限制为 `[A-Za-z0-9_-]`，不存在路径穿越。
