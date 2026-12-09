"""校样收件服务（FastAPI）。

职责：
- 本地收件：监听出图目录，完稿 PDF 落盘即按唯一稿号登记；
- 出图端：按稿号发布完稿 PDF；
- 待校清单：查询已登记稿号（SQLite 持久化，重启不丢），归档稿自动移出；
- 归档端：按已登记稿号把 PDF 原件原子移到同一数据卷的归档目录，
  核验原件标识（inode/sha256）与登记一致，失败报因并保留待校登记；
- 原件下载：按原稿号下载 PDF，归档前后均为逐字节原件；
- 恢复端：目录改名换 inode 后，在*原进程内*把 inotify 改挂新目录并补收漏单，
  新目录未建好时返回 409，可重试。
"""
from __future__ import annotations

import os
import re
import threading
from contextlib import asynccontextmanager

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from .archive import (
    ArchiveError,
    archive_manuscript,
    fingerprint,
    reconcile_archives,
    resolve_original,
)
from .pdfkit_lite import build_pdf
from .registry import Registry
from .watcher import InotifyWatcher

INBOX_DIR = os.path.abspath(os.environ.get("INBOX_DIR", "/data/inbox"))
DB_PATH = os.path.abspath(os.environ.get("DB_PATH", "/data/registry.db"))
# 归档目录默认取出图目录的同级 archive/：Compose 下即 /data/archive（与
# /data/inbox 同在 ./data 数据卷）；本机直跑把 INBOX_DIR 指到 ./data/inbox 时，
# 归档自动落在 ./data/archive，始终与出图目录同卷。可用 ARCHIVE_DIR 显式覆盖。
ARCHIVE_DIR = os.path.abspath(
    os.environ.get("ARCHIVE_DIR", os.path.join(os.path.dirname(INBOX_DIR), "archive"))
)
# 稿号规则：字母/数字/下划线/中划线，1-64 位；文件名固定为 <稿号>.pdf
MANUSCRIPT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_recovery_lock = threading.Lock()


def manuscript_from_filename(name: str) -> str | None:
    if not name.lower().endswith(".pdf"):
        return None
    stem = name[:-4]
    return stem if MANUSCRIPT_RE.match(stem) else None


def _fingerprint_if_new(manuscript: str, full_path: str) -> tuple[int | None, str | None]:
    """首次登记时记录原件 size/sha256；已登记稿不重复算指纹。"""
    if registry is not None and registry.is_known(manuscript):
        return None, None
    try:
        return fingerprint(full_path)
    except OSError:
        return None, None


class PublishRequest(BaseModel):
    manuscript: str = Field(..., description="唯一稿号")
    title: str = Field(default="Final Manuscript")


class RecoveryResponse(BaseModel):
    ok: bool
    new_dir: str
    new_dir_inode: int
    entries_seen: int = Field(..., description="实际枚举到的目录项数")
    pdf_entries: int
    first_seen: int = Field(..., description="靠补收首次登记的件数")
    already_known: int
    recovery_run_id: int
    note: str


registry: Registry | None = None
watcher: InotifyWatcher | None = None


def _on_file(full_path: str, name: str, inode: int | None, source: str) -> bool:
    """watcher 回调：落盘 PDF -> 按稿号登记，返回是否首次登记。"""
    manuscript = manuscript_from_filename(name)
    if manuscript is None:
        return False
    size, sha256 = _fingerprint_if_new(manuscript, full_path)
    return registry.register(
        manuscript=manuscript,
        source=source,
        file_path=full_path,
        inode=inode,
        size=size,
        sha256=sha256,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    global registry, watcher
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    os.makedirs(INBOX_DIR, exist_ok=True)
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    registry = Registry(DB_PATH)
    # 重启对账：补登“rename 已完成但归档确认行未写”的中断归档，
    # 把崩溃窗口收敛为“仍待校且原件在出图目录”或“已归档且可下载”两态。
    recovered = reconcile_archives(registry, INBOX_DIR, ARCHIVE_DIR)
    for item in recovered:
        print(f"[archive-reconcile] {item}", flush=True)
    watcher = InotifyWatcher(INBOX_DIR, _on_file)
    # 启动先全量扫描，把目录里已有的 PDF 补登记（重启场景：原有登记去重）
    names, _ = watcher.enumerate_dir()
    for idx, name in enumerate(names):
        manuscript = manuscript_from_filename(name)
        if manuscript is None:
            continue
        full = os.path.join(INBOX_DIR, name)
        try:
            ino = os.stat(full).st_ino
        except OSError:
            ino = None
        size, sha256 = _fingerprint_if_new(manuscript, full)
        if registry.register(
            manuscript=manuscript,
            source="startup_scan",
            reg_index=idx,
            file_path=full,
            inode=ino,
            size=size,
            sha256=sha256,
        ):
            pass
    watcher.start()
    yield
    watcher.stop()
    registry.close()


app = FastAPI(title="proof-inbox", version="1.1.0", lifespan=lifespan)


@app.exception_handler(ArchiveError)
async def _archive_error_handler(_request, exc: ArchiveError):
    # 统一错误体：detail 为可直接阅读的中文原因，reason 为稳定机器码
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.message,
            "ok": False,
            "reason": exc.code,
            **exc.extra,
        },
    )


def _validate_manuscript_id(manuscript: str) -> None:
    if not MANUSCRIPT_RE.match(manuscript):
        raise HTTPException(400, f"invalid manuscript id: {manuscript!r}")


def _archive_payload(outcome) -> dict:
    rec = outcome.record
    return {
        "ok": True,
        "manuscript": rec["manuscript"],
        "status": "archived",
        "idempotent": outcome.idempotent,
        "recovered_after_restart": outcome.recovered,
        "archived_at": rec["archived_at"],
        "archive_dir": rec["archive_dir"],
        "archive_path": rec["archive_path"],
        "file_name": rec["file_name"],
        "bytes": rec["size"],
        "sha256": rec["sha256"],
        "inode": rec["archive_inode"] if rec["archive_inode"] is not None else rec["reg_inode"],
        "download_url": f"/manuscripts/{rec['manuscript']}/original",
        "message": (
            "归档完成：原件已移至同一数据卷归档目录，该稿号退出待校清单"
            if not outcome.idempotent
            else "该稿号此前已确认归档，返回原归档结果（重复归档幂等）"
        ),
    }


# ---------------- 出图端 ----------------
@app.post("/publish")
def publish(req: PublishRequest):
    """按唯一稿号发布完稿 PDF 到当前出图目录。"""
    if not MANUSCRIPT_RE.match(req.manuscript):
        raise HTTPException(400, "invalid manuscript id")
    # 稿号一旦登记（待校）或已归档即算“已用”：归档后原件虽移出出图目录，
    # 也绝不允许同稿号再次出图（唯一约束 + 归档记录双重保证）。
    if registry.is_known(req.manuscript):
        if registry.is_archived(req.manuscript):
            raise HTTPException(
                409,
                f"manuscript {req.manuscript!r} is already archived; "
                "archived manuscript ids are permanently used and cannot be published again",
            )
        raise HTTPException(
            409,
            f"manuscript {req.manuscript!r} is already registered in the pending list",
        )
    if not os.path.isdir(INBOX_DIR):
        # 目录已改名、新目录尚未建好：无法出图
        raise HTTPException(
            503,
            f"inbox directory unavailable (renamed, new one not ready): {INBOX_DIR}",
        )
    fname = f"{req.manuscript}.pdf"
    full = os.path.join(INBOX_DIR, fname)
    if os.path.exists(full):
        raise HTTPException(409, f"already published: {req.manuscript}")
    data = build_pdf(req.manuscript, req.title)
    # 原子发布：先写临时文件再 rename，监听端只在 close_write/moved_to 后处理
    tmp = os.path.join(INBOX_DIR, f".{fname}.tmp-{os.getpid()}")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.rename(tmp, full)
    return {"ok": True, "manuscript": req.manuscript, "path": full, "bytes": len(data)}


# ---------------- 待校清单 ----------------
@app.get("/manuscripts")
def list_manuscripts():
    """待校清单：按首次登记顺序返回全部*未归档*稿号及登记明细。"""
    rows = registry.list_pending()
    return {
        "count": len(rows),
        "manuscripts": [r["manuscript"] for r in rows],
        "archived_count": registry.count_archives(),
        "items": rows,
    }


@app.get("/manuscripts/{manuscript}")
def get_manuscript(manuscript: str):
    row = registry.get(manuscript)
    if row is None:
        raise HTTPException(404, f"not registered: {manuscript}")
    arc = registry.get_archive(manuscript)
    row["archived"] = arc is not None
    row["archive"] = arc
    return row


# ---------------- 归档 ----------------
class ArchiveRequest(BaseModel):
    # 主字段为 manuscript（与 /publish 一致）；同时容忍 id / manuscript_id 写法
    manuscript: str | None = Field(default=None, description="已登记的稿号")
    id: str | None = None
    manuscript_id: str | None = None

    def resolve(self) -> str:
        return self.manuscript or self.id or self.manuscript_id or ""


def _do_archive(manuscript: str) -> dict:
    _validate_manuscript_id(manuscript)
    outcome = archive_manuscript(registry, manuscript, INBOX_DIR, ARCHIVE_DIR)
    return _archive_payload(outcome)


def _archive_from_body(req: ArchiveRequest | None, query_manuscript: str | None) -> dict:
    manuscript = query_manuscript or (req.resolve() if req is not None else "")
    if not manuscript:
        raise HTTPException(400, "missing manuscript id (body.manuscript or ?manuscript=)")
    return _do_archive(manuscript)


@app.post("/manuscripts/{manuscript}/archive")
@app.put("/manuscripts/{manuscript}/archive")
def archive_by_path(manuscript: str):
    """按已登记稿号归档原件（REST 路径式）。

    成功后原件同卷原子移到 ``ARCHIVE_DIR/<稿号>.pdf``，稿号退出待校清单；
    重复调用返回首次归档的原结果（``idempotent=true``）。
    """
    return _do_archive(manuscript)


@app.post("/archive")
def archive_by_body(
    req: ArchiveRequest | None = Body(default=None),
    manuscript: str | None = Query(default=None, description="稿号（也可用查询参数）"),
):
    """按已登记稿号归档原件（请求体式，与 /publish 风格一致；兼容 ?manuscript=）。"""
    return _archive_from_body(req, manuscript)


@app.post("/archives")
def archive_create_collection(
    req: ArchiveRequest | None = Body(default=None),
    manuscript: str | None = Query(default=None),
):
    """归档别名：POST /archives，请求体 {"manuscript": "..."}（在归档集合上创建记录）。"""
    return _archive_from_body(req, manuscript)


@app.post("/manuscripts/archive")
def archive_by_manuscripts_body(
    req: ArchiveRequest | None = Body(default=None),
    manuscript: str | None = Query(default=None),
):
    """归档别名：POST /manuscripts/archive，请求体 {"manuscript": "..."}。"""
    return _archive_from_body(req, manuscript)


@app.post("/archives/{manuscript}")
def archive_by_archives_path(manuscript: str):
    """归档别名路径：POST /archives/{稿号}。"""
    return _do_archive(manuscript)


@app.get("/archives")
def list_archives():
    """已归档稿号及归档明细（重启后仍有效）。"""
    rows = registry.list_archives()
    return {"count": len(rows), "archives": rows, "manuscripts": [r["manuscript"] for r in rows]}


@app.get("/archives/{manuscript}")
def get_archive_record(manuscript: str):
    arc = registry.get_archive(manuscript)
    if arc is None:
        if registry.get(manuscript) is None:
            raise HTTPException(404, f"not registered: {manuscript}")
        raise HTTPException(409, f"manuscript {manuscript} is registered but not archived")
    return arc


# ---------------- 原件下载 ----------------
def _serve_original(manuscript: str) -> FileResponse:
    _validate_manuscript_id(manuscript)
    path, status, arc = resolve_original(registry, manuscript, INBOX_DIR)
    if not os.path.isfile(path):
        if status == "archived":
            # 确认归档后原件理应在归档目录；缺失属于卷/数据异常，明确报因
            raise ArchiveError(
                "archived_original_missing",
                f"该稿号已归档，但归档原件缺失: {path}",
                status_code=409,
                extra={"manuscript": manuscript, "archive_path": path},
            )
        raise ArchiveError(
            "original_missing",
            f"原件缺失: {path}；稿号 {manuscript} 仍在待校清单",
            status_code=409,
            extra={"manuscript": manuscript, "path": path},
        )
    headers = {
        "X-Manuscript-Id": manuscript,
        "X-Original-Status": status,  # archived=归档目录原件；pending=出图目录原件
        "Cache-Control": "no-store",
    }
    if arc is not None:
        headers["X-SHA256"] = arc["sha256"]
        headers["X-Archive-At"] = arc["archived_at"]
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=f"{manuscript}.pdf",
        headers=headers,
    )


# 多个等价路径，均返回与原件逐字节一致的 PDF（FileResponse 不做任何转码）
@app.get("/manuscripts/{manuscript}/original")
@app.get("/manuscripts/{manuscript}/pdf")
@app.get("/manuscripts/{manuscript}/download")
@app.get("/manuscripts/{manuscript}/file")
@app.get("/archive/{manuscript}")
@app.get("/archive/{manuscript}/download")
@app.get("/archives/{manuscript}/original")
@app.get("/archives/{manuscript}/pdf")
@app.get("/original/{manuscript}")
@app.get("/download/{manuscript}")
@app.get("/downloads/{manuscript}")
def download_original(manuscript: str):
    """按原稿号下载 PDF 原件。

    已归档稿下载归档目录中的原件；待校稿下载出图目录中的当前原件。
    同一 inode 的同一次 rename 保证归档前后字节完全一致。
    """
    return _serve_original(manuscript)


@app.get("/download")
def download_by_query(manuscript: str = Query(..., description="稿号")):
    """查询参数式下载：GET /download?manuscript=<稿号>。"""
    return _serve_original(manuscript)


@app.get("/archive")
def archive_download_by_query(manuscript: str = Query(..., description="稿号")):
    """查询参数式原件下载：GET /archive?manuscript=<稿号>（已归档原件）。"""
    return _serve_original(manuscript)


# ---------------- 恢复端 ----------------
@app.post("/recover", response_model=RecoveryResponse)
def recover():
    """原进程内恢复收件：改挂新目录 inode 并补收漏单。

    新目录还没建好时返回 409，建好后重试即可。恢复结果以
    “补收首次登记件数 first_seen”和“实际枚举目录项数 entries_seen”为准。
    """
    if not _recovery_lock.acquire(blocking=False):
        raise HTTPException(409, "another recovery is in progress")
    try:
        if not os.path.isdir(INBOX_DIR):
            raise HTTPException(
                409,
                f"new inbox directory not ready yet: {INBOX_DIR}; "
                "create it and retry this request",
            )
        try:
            report = watcher.reattach()
        except FileNotFoundError as exc:
            raise HTTPException(409, str(exc)) from exc

        run_id = registry.record_recovery(
            new_dir=INBOX_DIR,
            entries_seen=report["entries_seen"],
            pdf_entries=report["pdf_entries"],
            first_seen=report["first_seen"],
            already_known=report["pdf_entries"] - report["first_seen"],
        )
        return RecoveryResponse(
            ok=True,
            new_dir=INBOX_DIR,
            new_dir_inode=os.stat(INBOX_DIR).st_ino,
            entries_seen=report["entries_seen"],
            pdf_entries=report["pdf_entries"],
            first_seen=report["first_seen"],
            already_known=report["pdf_entries"] - report["first_seen"],
            recovery_run_id=run_id,
            note="recovery completed in-place; watch reattached to new inode",
        )
    finally:
        _recovery_lock.release()


@app.get("/recoveries")
def list_recoveries():
    return {"count": len(registry.list_recoveries()), "runs": registry.list_recoveries()}


# ---------------- 诊断 ----------------
@app.get("/health")
def health():
    st = watcher.status()
    path_exists = os.path.exists(INBOX_DIR)
    path_inode = os.stat(INBOX_DIR).st_ino if path_exists else None
    archive_exists = os.path.isdir(ARCHIVE_DIR)
    same_volume = None
    if path_exists and archive_exists:
        same_volume = os.stat(INBOX_DIR).st_dev == os.stat(ARCHIVE_DIR).st_dev
    return {
        "ok": True,
        "inbox_path": INBOX_DIR,
        "archive_path": ARCHIVE_DIR,
        "path_exists": path_exists,
        "path_inode_now": path_inode,
        "archive_exists": archive_exists,
        "archive_same_volume_as_inbox": same_volume,
        "watch": {
            "watch_fd": st.watch_fd,
            "bound_dir_inode": st.dir_inode,
            "detached": st.detached,
            "reason": st.reason,
        },
        "inode_mismatch": (
            path_inode is not None
            and st.dir_inode is not None
            and path_inode != st.dir_inode
        ),
        "registered_total": registry.count_registrations(),
        "registered": registry.count_pending(),
        "pending": registry.count_pending(),
        "archived": registry.count_archives(),
        "strace_hint": (
            "strace -f -e trace=inotify_add_watch,inotify_rm_watch,fstatat,newfstatat "
            "-p <pid>   # 观察 watch 绑定的目录 inode"
        ),
    }
