"""稿号归档核心：身份核验、同卷原子移动、幂等确认与重启对账。

一致性模型（对应“归档途中强退并挂回原卷重启”的硬约束）：

归档由两个持久动作组成，且顺序固定：

1. ``rename(inbox/<id>.pdf -> archive/<id>.pdf)``：两个目录在*同一数据卷*
   （同一文件系统）上，``rename(2)`` 是原子的，并且保留 inode；
2. 写入 ``archives`` 确认行（SQLite，fsync 提交）——这是“已归档”的唯一
   持久标记，待校清单用 ``NOT EXISTS`` 把该稿号剔除。

于是任何时刻强退，重启后只可能落在题目要求的两种状态之一：

- rename 之前崩溃：原件仍在出图目录、无确认行 -> 仍待校、原件在；
- rename 之后、确认行之前崩溃：原件已在归档目录 -> 启动时
  :func:`reconcile_archives` 按 inode/sha256 核对身份后补登确认行，
  变为已归档且可下载；
- 确认行之后崩溃：archives 行已在，重启直接仍是已归档，重复归档返回原结果。

归档失败（原件缺失、同名文件标识不符等）发生在任何移动之前，登记行原样保留，
稿号继续留在待校清单。
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import threading
from dataclasses import dataclass
from typing import Optional

from .registry import Registry

# 与 main.MANUSCRIPT_RE 同口径（此处不导入 main，避免循环导入）
MANUSCRIPT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PDF_SUFFIX = ".pdf"
_CHUNK = 1024 * 1024

# 串行化*归档动作*本身（含核验/移动/确认）。注意：出图与登记不获取此锁，
# 因此归档期间其他稿件照常 publish、inotify/扫描照常登记。
_archive_op_lock = threading.Lock()

# ---- renameat2(2) + RENAME_NOREPLACE：归档位已有同名文件时绝不覆盖 ----
# 直接调用 libc 的 renameat2（glibc 2.28+，python:3.11-slim 自带），
# 各架构的系统调用号由 libc 处理。
_RENAME_NOREPLACE = 0x1
_libc = ctypes.CDLL("libc.so.6", use_errno=True)
_libc.renameat2.restype = ctypes.c_int
_libc.renameat2.argtypes = [
    ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint,
]
_AT_FDCWD = -100


class ArchiveError(Exception):
    """归档被拒绝或无法完成；``code`` 为稳定机器可读原因，``message`` 可直接展示。"""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 409,
        extra: Optional[dict] = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.extra = extra or {}


@dataclass
class ArchiveOutcome:
    record: dict          # archives 行（原结果）
    idempotent: bool      # True=此前已归档，本次返回原结果
    recovered: bool = False  # True=本次由启动对账补确认


def manuscript_pdf_name(manuscript: str) -> str:
    return f"{manuscript}{PDF_SUFFIX}"


def fingerprint(path: str) -> tuple[int, str]:
    """流式计算 (字节数, sha256)，不把大 PDF 整体读入内存。"""
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_CHUNK)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def fsync_dir(path: str) -> None:
    """fsync 目录项，确保 rename 的目录变更落盘（进程强退无所谓，掉电更稳）。"""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def ensure_same_volume(archive_dir: str, inbox_dir: str) -> None:
    """归档目录与出图目录必须在同一文件系统（同一数据卷）。"""
    os.makedirs(archive_dir, exist_ok=True)
    try:
        inbox_dev = os.stat(inbox_dir).st_dev
        archive_dev = os.stat(archive_dir).st_dev
    except FileNotFoundError as exc:
        raise ArchiveError(
            "inbox_unavailable",
            f"出图目录不存在，无法归档: {inbox_dir}",
            status_code=503,
        ) from exc
    if inbox_dev != archive_dev:
        raise ArchiveError(
            "archive_volume_mismatch",
            f"归档目录 {archive_dir} 与出图目录 {inbox_dir} 不在同一数据卷/文件系统"
            f"（dev {archive_dev} != {inbox_dev}）；同卷 rename 才能原子归档，"
            "请把 ARCHIVE_DIR 配置到 ./data 同一挂载下",
            status_code=503,
            extra={"inbox_dir": inbox_dir, "archive_dir": archive_dir},
        )


def _rename_noreplace(src: str, dst: str) -> None:
    """原子 rename，且目标已存在时失败（不覆盖）。不支持的内核/文件系统回退普通 rename。"""
    try:
        rc = _libc.renameat2(
            _AT_FDCWD, os.fsencode(src), _AT_FDCWD, os.fsencode(dst),
            _RENAME_NOREPLACE,
        )
        if rc == 0:
            return
        err = ctypes.get_errno()
        if err in (getattr(os, "ENOSYS", 38), getattr(os, "EINVAL", 22),
                   getattr(os, "EOPNOTSUPP", 95)):
            # 回退：调用方已先确认目标不存在
            os.rename(src, dst)
            return
        raise OSError(err, os.strerror(err))
    except AttributeError:
        os.rename(src, dst)


def _identity_matches(reg: dict, path: str, st: os.stat_result) -> tuple[bool, dict]:
    """核验当前同名文件是否就是登记的原件。

    标识优先级：登记 inode（基线登记时记录的文件标识，同卷 rename 保留 inode）
    + 登记时内容指纹 size/sha256（防止同 inode 被截断覆写/换内容）。
    任一不符即判定“同名文件标识与登记不符”。
    """
    checks: dict = {
        "registered_inode": reg.get("inode"),
        "current_inode": st.st_ino,
        "inode_match": None,
        "registered_size": reg.get("size"),
        "current_size": st.st_size,
        "size_match": None,
        "registered_sha256": reg.get("sha256"),
        "current_sha256": None,
        "sha256_match": None,
    }
    ok = True
    reg_inode = reg.get("inode")
    if reg_inode is not None:
        checks["inode_match"] = (st.st_ino == reg_inode)
        if not checks["inode_match"]:
            ok = False
    reg_size = reg.get("size")
    if reg_size is not None:
        checks["size_match"] = (st.st_size == reg_size)
        if not checks["size_match"]:
            ok = False
    return ok, checks


def _verify_before_move(reg: dict, path: str) -> tuple[int, str, os.stat_result]:
    """移动前核验原件存在且身份与登记一致；不符则抛 ArchiveError（不动任何文件）。"""
    try:
        st = os.stat(path)
    except FileNotFoundError as exc:
        raise ArchiveError(
            "original_missing",
            f"待归档原件缺失：找不到 {path}；稿号 {reg['manuscript']} 的待校登记保留",
            status_code=409,
            extra={"manuscript": reg["manuscript"], "path": path},
        ) from exc
    except OSError as exc:
        raise ArchiveError(
            "original_unreadable",
            f"原件无法读取: {path}: {exc}; 待校登记保留",
            status_code=409,
        ) from exc

    ok, checks = _identity_matches(reg, path, st)
    size, sha = fingerprint(path)
    checks["current_sha256"] = sha
    reg_sha = reg.get("sha256")
    if reg_sha:
        checks["sha256_match"] = (sha == reg_sha)
        if not checks["sha256_match"]:
            ok = False
    if not ok:
        reasons = []
        if checks["inode_match"] is False:
            reasons.append(
                f"inode 不符（登记 {checks['registered_inode']} / 当前 {checks['current_inode']}）"
            )
        if checks["size_match"] is False:
            reasons.append(
                f"大小不符（登记 {checks['registered_size']} / 当前 {checks['current_size']}）"
            )
        if checks["sha256_match"] is False:
            reasons.append(
                f"sha256 不符（登记 {str(reg_sha)[:16]}… / 当前 {sha[:16]}…）"
            )
        raise ArchiveError(
            "identity_mismatch",
            f"同名文件的标识与登记不符，已拒绝归档并保留待校登记："
            f"稿号 {reg['manuscript']}，文件 {path}；" + "；".join(reasons),
            status_code=409,
            extra={
                "manuscript": reg["manuscript"],
                "path": path,
                "checks": checks,
                "reason_detail": "same-name file identity does not match registration",
            },
        )
    return size, sha, st


def archive_manuscript(
    registry: Registry,
    manuscript: str,
    inbox_dir: str,
    archive_dir: str,
) -> ArchiveOutcome:
    """按已登记稿号归档原件。成功返回 :class:`ArchiveOutcome`。

    重复归档（archives 已有确认行）直接返回原记录，``idempotent=True``，
    不再移动文件、不改变任何结果。
    """
    if not MANUSCRIPT_RE.match(manuscript):
        raise ArchiveError("invalid_manuscript", f"非法稿号: {manuscript!r}", 400)

    with _archive_op_lock:
        reg = registry.get(manuscript)
        if reg is None:
            raise ArchiveError(
                "not_registered",
                f"稿号未登记，不能归档: {manuscript}（请先出图/收件登记）",
                status_code=404,
                extra={"manuscript": manuscript},
            )

        existing = registry.get_archive(manuscript)
        if existing is not None:
            # 重复归档返回原结果：archived_at/路径/指纹全部以首次确认为准
            return ArchiveOutcome(record=existing, idempotent=True)

        inbox_path = os.path.join(inbox_dir, manuscript_pdf_name(manuscript))
        archive_path = os.path.join(archive_dir, manuscript_pdf_name(manuscript))
        ensure_same_volume(archive_dir, inbox_dir)

        inbox_present = os.path.exists(inbox_path)
        archive_present = os.path.exists(archive_path)

        if inbox_present:
            # 常规路径：核验出图目录原件 -> 同卷原子 rename
            size, sha, st = _verify_before_move(reg, inbox_path)
            if archive_present:
                # 归档位已有同名文件：只有“身份与登记一致”才可能是上次中断的
                # rename（rename 已完成但确认行未写），走补确认；否则拒绝覆盖。
                try:
                    arc_st = os.stat(archive_path)
                except OSError as exc:
                    raise ArchiveError(
                        "archive_target_unreadable",
                        f"归档位同名文件无法读取: {archive_path}: {exc}", 409,
                    ) from exc
                arc_ok, _ = _identity_matches(reg, archive_path, arc_st)
                arc_size, arc_sha = fingerprint(archive_path)
                if reg.get("sha256") and arc_sha != reg["sha256"]:
                    arc_ok = False
                if not arc_ok or arc_size != size:
                    raise ArchiveError(
                        "archive_target_conflict",
                        f"归档目录已存在同名但标识不符的文件 {archive_path}，"
                        "为避免覆盖原件已中止；待校登记保留",
                        status_code=409,
                        extra={"manuscript": manuscript, "archive_path": archive_path},
                    )
                # 归档位文件即移动后的原件（inbox 里竟还有一份？不应发生）：
                # 移除 inbox 残留以保证“原件只在归档目录”，但不覆盖归档件。
                try:
                    if os.path.samefile(inbox_path, archive_path):
                        # 硬链接/同一 inode 不可能出现在两个路径且 rename 已发生；
                        # samefile 为真说明是硬链接，删掉出图目录这一名即可
                        os.unlink(inbox_path)
                    else:
                        # 两份不同内容/不同 inode：归档位身份已核验通过，
                        # inbox 这份是多余同名件——拒绝自动删除，交人工处理
                        raise ArchiveError(
                            "duplicate_inbox_copy",
                            f"归档位已有核验通过的原件，且出图目录仍存在另一份同名文件 "
                            f"{inbox_path}，为避免误删已中止；待校登记保留",
                            status_code=409,
                        )
                except FileNotFoundError:
                    pass
                final_path = archive_path
                final_st = arc_st
            else:
                try:
                    _rename_noreplace(inbox_path, archive_path)
                except OSError as exc:
                    raise ArchiveError(
                        "archive_move_failed",
                        f"移动原件到归档目录失败: {inbox_path} -> {archive_path}: {exc}; "
                        "原件仍在出图目录，待校登记保留",
                        status_code=500,
                        extra={"manuscript": manuscript},
                    ) from exc
                fsync_dir(inbox_dir)
                fsync_dir(archive_dir)
                final_path = archive_path
                try:
                    final_st = os.stat(final_path)
                except OSError:
                    final_st = st
        elif archive_present:
            # 崩溃恢复窗口：rename 已完成（或上一次请求在写确认行前失败），
            # 出图目录已无原件、归档位有件。核验身份后补写确认行。
            size, sha, final_st = _verify_before_move(reg, archive_path)
            final_path = archive_path
        else:
            raise ArchiveError(
                "original_missing",
                f"待归档原件缺失：出图目录 {inbox_path} 与归档目录 {archive_path} 均无 "
                f"{manuscript_pdf_name(manuscript)}；报明原因并保留待校登记",
                status_code=409,
                extra={
                    "manuscript": manuscript,
                    "inbox_path": inbox_path,
                    "archive_path": archive_path,
                    "registered_inode": reg.get("inode"),
                },
            )

        record = registry.insert_archive(
            manuscript=manuscript,
            archive_dir=archive_dir,
            archive_path=final_path,
            file_name=manuscript_pdf_name(manuscript),
            size=size,
            sha256=sha,
            reg_inode=reg.get("inode"),
            archive_inode=getattr(final_st, "st_ino", None),
            note="archived via API",
        )
        return ArchiveOutcome(record=record, idempotent=False)


def reconcile_archives(
    registry: Registry,
    inbox_dir: str,
    archive_dir: str,
) -> list[dict]:
    """启动对账：处理“rename 已完成但 archives 确认行缺失”的中断归档。

    返回处理报告列表（供启动日志/测试断言）。对归档目录中每个 ``<稿号>.pdf``：

    - 已有确认行：跳过（已确认归档重启后仍有效）；
    - 有登记且身份（inode/sha256）相符：补登确认行 -> 重启后即“已归档可下载”；
    - 身份不符：把文件移回出图目录（若原位空闲），恢复“仍待校且原件在出图目录”；
    - 无登记：非本服务归档产物，原样保留不动。
    """
    report: list[dict] = []
    if not os.path.isdir(archive_dir):
        return report
    for name in sorted(os.listdir(archive_dir)):
        if not name.lower().endswith(PDF_SUFFIX):
            continue
        manuscript = name[: -len(PDF_SUFFIX)]
        if not MANUSCRIPT_RE.match(manuscript):
            continue
        arc_path = os.path.join(archive_dir, name)
        if registry.get_archive(manuscript) is not None:
            continue
        reg = registry.get(manuscript)
        if reg is None:
            report.append({
                "manuscript": manuscript, "action": "ignored_unregistered",
                "path": arc_path,
            })
            continue
        try:
            st = os.stat(arc_path)
            size, sha = fingerprint(arc_path)
        except OSError as exc:
            report.append({
                "manuscript": manuscript, "action": "error", "path": arc_path,
                "error": str(exc),
            })
            continue

        ok, _checks = _identity_matches(reg, arc_path, st)
        if reg.get("sha256") and sha != reg["sha256"]:
            ok = False

        if not ok:
            inbox_path = os.path.join(inbox_dir, name)
            restored = False
            if not os.path.exists(inbox_path):
                try:
                    os.rename(arc_path, inbox_path)
                    fsync_dir(archive_dir)
                    fsync_dir(inbox_dir)
                    restored = True
                except OSError as exc:
                    report.append({
                        "manuscript": manuscript, "action": "identity_mismatch_restore_failed",
                        "path": arc_path, "error": str(exc),
                    })
            report.append({
                "manuscript": manuscript,
                "action": "restored_to_inbox" if restored else "identity_mismatch_left_in_archive",
                "path": arc_path,
            })
            continue

        record = registry.insert_archive(
            manuscript=manuscript,
            archive_dir=archive_dir,
            archive_path=arc_path,
            file_name=name,
            size=size,
            sha256=sha,
            reg_inode=reg.get("inode"),
            archive_inode=st.st_ino,
            note="recovered by startup reconciliation after interrupted archive",
        )
        report.append({
            "manuscript": manuscript,
            "action": "finalized_after_crash",
            "path": arc_path,
            "archive": record,
        })
    return report


def resolve_original(
    registry: Registry, manuscript: str, inbox_dir: str
) -> tuple[str, str, Optional[dict]]:
    """解析稿号当前原件位置，返回 (绝对路径, 状态 archived|pending, 归档行或 None)。"""
    reg = registry.get(manuscript)
    if reg is None:
        raise ArchiveError(
            "not_registered", f"稿号未登记: {manuscript}", status_code=404,
            extra={"manuscript": manuscript},
        )
    arc = registry.get_archive(manuscript)
    if arc is not None:
        return arc["archive_path"], "archived", arc
    return os.path.join(inbox_dir, manuscript_pdf_name(manuscript)), "pending", None
