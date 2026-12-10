# -*- coding: utf-8 -*-
"""第一批基础设施/安全加固的回归测试。

覆盖：
1. SINGLE_USER_MODE=1 显式开启局域网免令牌模式，优先于非空 ADMIN_TOKEN；
2. strategy.py 拒绝空 config_path 与 ../ 路径穿越；
3. restore_system_data 拦截超限膨胀 Zip Bomb 且不残留 .restore-tmp；
4. migrate_stock_pool_score_columns 幂等补列。
"""
import asyncio
import io
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException

from web.backend import database, migrate
from web.backend.api import strategy as strategy_api
from web.backend.api import system as system_api
from web.backend.security import (
    is_admin_auth_enabled,
    require_admin_token,
    validate_admin_token,
)


# ── 1. SINGLE_USER_MODE=1 显式免令牌，优先于非空 ADMIN_TOKEN ──────────────────

def test_single_user_mode_with_token_disables_auth(monkeypatch):
    """运维意图：工作站同时设置 SINGLE_USER_MODE 与 ADMIN_TOKEN，
    SINGLE_USER_MODE=1 表示局域网显式开启免输令牌模式，不得被 token 反向废除。"""
    monkeypatch.setenv("ADMIN_TOKEN", "s3cret-token")
    monkeypatch.setenv("SINGLE_USER_MODE", "1")

    assert is_admin_auth_enabled() is False
    assert require_admin_token(None) is None
    assert validate_admin_token("wrong-token") is None
    assert require_admin_token("s3cret-token") is None


def test_no_token_single_user_mode_passes(monkeypatch):
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("SINGLE_USER_MODE", "1")

    assert is_admin_auth_enabled() is False
    assert validate_admin_token(None) is None


# ── 2. strategy.py config_path 校验 ───────────────────────────────────────────

def _insert_strategy(strategy_id: str, config_path):
    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO strategies(id, name, status, config_path) VALUES (?,?,?,?)",
            (strategy_id, strategy_id, "active", config_path),
        )
        conn.commit()


def test_strategy_rejects_empty_and_traversal_config_path(tmp_path, monkeypatch):
    _insert_strategy("empty_cfg", "")
    _insert_strategy("none_cfg", None)
    _insert_strategy("evil_cfg", "../outside.yaml")

    for strategy_id in ("empty_cfg", "none_cfg"):
        with pytest.raises(HTTPException) as exc:
            strategy_api.get_strategy_config(strategy_id)
        assert exc.value.status_code == 400
        assert "config_path is empty" in exc.value.detail
        with pytest.raises(HTTPException) as put_exc:
            strategy_api.update_strategy_config(
                strategy_id, strategy_api.StrategyConfigUpdate(config_yaml="a: 1"))
        assert put_exc.value.status_code == 400

    for call in (
        lambda: strategy_api.get_strategy_config("evil_cfg"),
        lambda: strategy_api.update_strategy_config(
            "evil_cfg", strategy_api.StrategyConfigUpdate(config_yaml="a: 1")),
    ):
        with pytest.raises(HTTPException) as exc:
            call()
        assert exc.value.status_code == 400

    # 穿越目标绝不能被创建/写入
    escaped = Path(strategy_api.PROJECT_ROOT).resolve().parent / "outside.yaml"
    assert not escaped.exists()


def test_strategy_normal_relative_config_path_still_works(tmp_path, monkeypatch):
    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(tmp_path))
    cfg_dir = tmp_path / "config" / "strategies"
    cfg_dir.mkdir(parents=True)
    initial_yaml = (
        "buy_rules:\n"
        "  entry:\n"
        "    max_pb: 2.0\n"
        "    max_pe: 20.0\n"
        "    market_pb_halt: 2.5\n"
        "  batch:\n"
        "    high_pb_threshold: 1.5\n"
        "    high_pb_drop_pct: 15.0\n"
        "    low_pb_drop_pct: 25.0\n"
        "  position_limits:\n"
        "    max_industry_pct: 5.0\n"
        "    max_total_position_pct: 90.0\n"
        "    min_portfolio_count: 30\n"
        "sell_rules:\n"
        "  method: from_1y_low\n"
        "  from_1y_low:\n"
        "    thresholds:\n"
        "      - rise_pct: 100\n"
        "        sell_ratio: 0.5\n"
        "        label: 翻倍减半\n"
    )
    updated_yaml = initial_yaml.replace("market_pb_halt: 2.5", "market_pb_halt: 2.4")
    (cfg_dir / "ok.yaml").write_text(initial_yaml, encoding="utf-8")
    _insert_strategy("ok_cfg", "config/strategies/ok.yaml")

    data = strategy_api.get_strategy_config("ok_cfg")["data"]
    assert data["config"]["buy_rules"]["entry"]["market_pb_halt"] == 2.5

    result = strategy_api.update_strategy_config(
        "ok_cfg",
        strategy_api.StrategyConfigUpdate(
            config_yaml=updated_yaml,
            expected_hash=data["config_hash"],
        ),
    )
    assert result["status"] == "success"
    assert (cfg_dir / "ok.yaml").read_text(encoding="utf-8") == updated_yaml


# ── 3. restore_system_data Zip Bomb 拦截 ──────────────────────────────────────

class _ZipUpload:
    """最小 UploadFile 替身：read(size) 与真实 UploadFile 语义一致。"""

    def __init__(self, payload: bytes):
        self.payload = payload
        self.filename = "backup.zip"

    async def read(self, size=-1):
        if size is None or size < 0:
            return self.payload
        return self.payload[:size]


def _prepare_restore_root(monkeypatch, tmp_path) -> Path:
    root = tmp_path / "proj"
    (root / "data").mkdir(parents=True)
    monkeypatch.setattr(system_api, "PROJECT_ROOT", str(root))
    monkeypatch.setattr(system_api, "USER_DB_PATH", str(root / "data" / "user_data.db"))
    return root


def test_restore_rejects_zip_bomb_and_leaves_no_tmp(monkeypatch, tmp_path):
    root = _prepare_restore_root(monkeypatch, tmp_path)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # 560 MiB 全零成员：压缩后极小，解压后超过 512 MiB 累计上限
        with zf.open("config/bomb.yaml", "w") as f:
            for _ in range(560):
                f.write(b"\x00" * (1024 * 1024))

    result = asyncio.run(system_api.restore_system_data(_ZipUpload(buf.getvalue())))

    assert result["status"] == "error"
    assert "解压体积超出安全上限" in result["message"]
    # 不留 .restore-tmp / .restore-bak，也不落盘炸弹成员
    assert [p for p in root.rglob("*") if ".restore-" in p.name] == []
    assert not (root / "config" / "bomb.yaml").exists()


def test_restore_accepts_small_config_backup(monkeypatch, tmp_path):
    root = _prepare_restore_root(monkeypatch, tmp_path)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("config/app.yaml", "key: value\n")

    result = asyncio.run(system_api.restore_system_data(_ZipUpload(buf.getvalue())))

    assert result["status"] == "success"
    assert (root / "config" / "app.yaml").read_text(encoding="utf-8") == "key: value\n"
    assert [p for p in root.rglob("*") if ".restore-" in p.name] == []


# ── 4. migrate_stock_pool_score_columns 幂等补列 ──────────────────────────────

_OLD_STOCK_POOL_DDL = """
CREATE TABLE stock_pool (
    ts_code TEXT PRIMARY KEY,
    name TEXT,
    industry TEXT,
    pb REAL,
    pe REAL,
    anchor_pb REAL,
    score REAL,
    updated_at TEXT
)
"""


def _stock_pool_columns() -> set:
    with database.get_db() as conn:
        return {row[1] for row in conn.execute("PRAGMA table_info(stock_pool)")}


def test_migrate_stock_pool_score_columns_idempotent():
    with database.get_db() as conn:
        conn.execute("DROP TABLE IF EXISTS stock_pool")
        conn.execute(_OLD_STOCK_POOL_DDL)
        conn.commit()

    migrate.migrate_stock_pool_score_columns()   # 第一次补列
    first = _stock_pool_columns()
    migrate.migrate_stock_pool_score_columns()   # 第二次必须无副作用
    assert _stock_pool_columns() == first
    assert {"pb_score", "pe_score", "dist_score"} <= first


def test_migrate_stock_pool_score_columns_skips_missing_table():
    with database.get_db() as conn:
        conn.execute("DROP TABLE IF EXISTS stock_pool")
        conn.commit()

    migrate.migrate_stock_pool_score_columns()   # 表不存在时静默跳过，不报错也不建空表
    with database.get_db() as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stock_pool'"
        ).fetchone()
    assert exists is None
