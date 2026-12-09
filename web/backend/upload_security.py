import os
import re
from pathlib import Path

from fastapi import HTTPException, UploadFile


MAX_GENERIC_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_IMAGE_UPLOAD_BYTES = 10 * 1024 * 1024

_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def validate_storage_component(value: str, field_name: str = "value") -> str:
    normalized = (value or "").strip()
    if not normalized:
        raise HTTPException(status_code=400, detail=f"{field_name} 不能为空")
    if not _SAFE_COMPONENT_RE.fullmatch(normalized):
        raise HTTPException(status_code=400, detail=f"{field_name} 包含非法字符")
    if normalized in {".", ".."} or normalized.endswith("."):
        raise HTTPException(status_code=400, detail=f"{field_name} 非法")
    stem = normalized.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        raise HTTPException(status_code=400, detail=f"{field_name} 不能使用系统保留文件名")
    return normalized


def ensure_within_root(root: str, candidate: str) -> str:
    root_raw = Path(root)
    if root_raw.is_symlink():
        raise HTTPException(status_code=400, detail="非法文件路径")
    root_path = root_raw.resolve()
    cand_raw = Path(candidate)

    # Reject any symlink component beneath root (even if target resolves inside root).
    try:
        rel_parts = cand_raw.relative_to(root_raw).parts
    except ValueError:
        try:
            rel_parts = cand_raw.relative_to(root_path).parts
        except ValueError:
            rel_parts = None

    if rel_parts is not None:
        probe = root_path
        for part in rel_parts:
            if part in ("", "."):
                continue
            if part == "..":
                raise HTTPException(status_code=400, detail="非法文件路径")
            probe = probe / part
            if probe.is_symlink():
                raise HTTPException(status_code=400, detail="非法文件路径")
    elif cand_raw.is_symlink():
        raise HTTPException(status_code=400, detail="非法文件路径")

    candidate_path = cand_raw.resolve()
    if candidate_path != root_path and root_path not in candidate_path.parents:
        raise HTTPException(status_code=400, detail="非法文件路径")
    return str(candidate_path)


def open_verified_dir_fd(root: str, rel_parts: tuple[str, ...] = (), *, create: bool = False) -> int:
    """Open and return a directory fd anchored at root (rejecting symlinked root or any symlinked component)."""
    root_raw = Path(root)
    if root_raw.is_symlink():
        raise HTTPException(status_code=400, detail="非法文件路径")
    if create:
        os.makedirs(root_raw, exist_ok=True)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        cur_fd = os.open(str(root_raw), dir_flags)
    except OSError:
        raise HTTPException(status_code=400, detail="非法文件路径")
    try:
        for part in rel_parts:
            safe_part = validate_storage_component(part, "path")
            if create:
                try:
                    os.mkdir(safe_part, 0o755, dir_fd=cur_fd)
                except FileExistsError:
                    pass
            try:
                next_fd = os.open(safe_part, dir_flags, dir_fd=cur_fd)
            except OSError:
                raise HTTPException(status_code=400, detail="非法文件路径")
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise


async def read_limited_upload(file: UploadFile, max_bytes: int, label: str = "上传文件") -> bytes:
    try:
        data = await file.read(max_bytes + 1)
    except TypeError:
        # 兼容不接受 size 参数的简化 UploadFile 桩（如 AST 提取测试里的 fake upload）：
        # 整读后再按同一上限判断，语义不变。
        data = await file.read()
    if len(data) > max_bytes:
        raise HTTPException(status_code=413, detail=f"{label}过大，最大允许 {max_bytes // (1024 * 1024)}MB")
    return data
