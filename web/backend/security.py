import hmac
import os
from typing import Optional

from fastapi import Header, HTTPException


ADMIN_TOKEN_HEADER = "X-Admin-Token"


def is_single_user_mode() -> bool:
    value = os.environ.get("SINGLE_USER_MODE", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def get_admin_token() -> str:
    return os.environ.get("ADMIN_TOKEN", "").strip()


def is_admin_auth_enabled() -> bool:
    if is_single_user_mode():
        return False
    return bool(get_admin_token())


def is_protected_write_request(method: str, path: str) -> bool:
    if method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
        return False
    return path.startswith("/api/")


def validate_admin_token(token: Optional[str]) -> None:
    if is_single_user_mode():
        return
    expected = get_admin_token()
    if not expected:
        return
    # 定长比较，防计时攻击。转 bytes 比较：str 版 compare_digest 只接受 ASCII，
    # 非 ASCII 输入会抛 TypeError 变成 500；按字节比较则一律走 401。
    try:
        ok = hmac.compare_digest((token or "").encode("utf-8"), expected.encode("utf-8"))
    except (TypeError, ValueError):
        ok = False
    if not ok:
        raise HTTPException(status_code=401, detail="需要管理员令牌")


def is_privileged_ops_unauth_allowed() -> bool:
    """高危运维接口（备份/恢复/日志/宿主机任务）默认 fail-closed，
    仅当运维显式设置 ALLOW_UNAUTHENTICATED_PRIVILEGED_OPS=true 时才允许无令牌访问。"""
    value = os.environ.get("ALLOW_UNAUTHENTICATED_PRIVILEGED_OPS", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def validate_strict_admin_token(token: Optional[str]) -> None:
    """高危运维接口强制鉴权：不受 SINGLE_USER_MODE 豁免，缺 ADMIN_TOKEN 时默认拒绝。"""
    expected = get_admin_token()
    if not expected:
        if is_privileged_ops_unauth_allowed():
            return
        raise HTTPException(
            status_code=503,
            detail="高危运维接口已禁用：未配置 ADMIN_TOKEN（如确需内网免密请在宿主机显式启用 ALLOW_UNAUTHENTICATED_PRIVILEGED_OPS=true）",
        )
    try:
        ok = hmac.compare_digest((token or "").encode("utf-8"), expected.encode("utf-8"))
    except (TypeError, ValueError):
        ok = False
    if not ok:
        raise HTTPException(status_code=401, detail="需要管理员令牌")


def require_admin_token(x_admin_token: Optional[str] = Header(default=None)) -> None:
    validate_admin_token(x_admin_token)


def require_strict_admin_token(x_admin_token: Optional[str] = Header(default=None)) -> None:
    validate_strict_admin_token(x_admin_token)
