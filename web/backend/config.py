# -*- coding: utf-8 -*-
"""
Shared configuration constants for the backend.
Centralizes PROJECT_ROOT and database paths to avoid redundant calculation
in every API module.
"""
import os
import sys
import logging

logger = logging.getLogger(__name__)

# Project root: honor MIS_PROJECT_ROOT in packaged desktop mode, else go up 3 levels from web/backend/config.py
PROJECT_ROOT = os.environ.get("MIS_PROJECT_ROOT") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Bundled code root: in PyInstaller frozen builds scripts/ live under sys._MEIPASS (_internal/), not user_root.
CODE_ROOT = (
    os.path.abspath(getattr(sys, "_MEIPASS"))
    if getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None)
    else os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)


def resolve_bundled_path(*parts: str) -> str:
    """Resolve a bundled read-only script/asset path (prefers sys._MEIPASS when frozen, then CODE_ROOT, then PROJECT_ROOT)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and meipass:
        cand = os.path.join(meipass, *parts)
        if os.path.exists(cand):
            return cand
    code_cand = os.path.join(CODE_ROOT, *parts)
    if os.path.exists(code_cand):
        return code_cand
    return os.path.join(PROJECT_ROOT, *parts)

# Runtime data directory (mounted as a Docker volume; keeps DB + WAL files together)
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
os.makedirs(DATA_DIR, exist_ok=True)


def resolve_db_path(filename: str, root: str = PROJECT_ROOT) -> str:
    """Resolve the canonical DB location under ``<root>/data``.

    New location is ``data/<filename>`` so the SQLite file and its WAL/SHM
    sidecars always live in the same (Docker-mounted) directory. Falls back
    to the legacy project-root location with a warning, so existing
    deployments keep working until the files are moved.
    """
    data_dir = os.path.join(root, "data")
    new_path = os.path.join(data_dir, filename)
    if os.path.exists(new_path):
        return new_path
    legacy_path = os.path.join(root, filename)
    if os.path.exists(legacy_path):
        logger.warning(
            "检测到旧位置数据库 %s，建议将其移动到 %s "
            "(data/ 目录已挂载为 Docker 卷，可避免 WAL 文件丢失)",
            legacy_path, new_path,
        )
        return legacy_path
    return new_path


# Database paths
USER_DB_PATH = resolve_db_path("user_data.db")
REFERENCE_DB_PATH = resolve_db_path("reference_data.db")
MARKET_DB_PATH = resolve_db_path("market.db")

# B1: 启动时打印实际使用的数据库路径。若看到"不存在，首次使用时创建"
# 而你明明有旧数据，说明升级时忘了把 DB 移到 data/（见 CLAUDE.md 迁移步骤），
# 此时不要写入，先停服迁移，否则会产生空库分叉。
for _label, _p in (
    ("user_data.db", USER_DB_PATH),
    ("reference_data.db", REFERENCE_DB_PATH),
    ("market.db", MARKET_DB_PATH),
):
    logger.info("%s -> %s（%s）", _label, _p,
                "已存在" if os.path.exists(_p) else "不存在，首次使用时自动创建")

# Data file paths
STOCK_INDUSTRY_CSV = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
MARKET_ENRICHED_CSV = os.path.join(PROJECT_ROOT, "market_enriched.csv")

# Config directory
CONFIG_DIR = os.path.join(PROJECT_ROOT, "config")
SCORING_YAML = os.path.join(CONFIG_DIR, "scoring.yaml")

# Logs directory
LOGS_DIR = os.path.join(PROJECT_ROOT, "logs")
