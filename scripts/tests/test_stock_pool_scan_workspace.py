"""选股运行目录回归：镜像根目录与单文件挂载均不能用于临时输出。"""
import sys
from pathlib import Path
from types import SimpleNamespace

from unittest.mock import patch
import tempfile
import unittest
from fastapi import HTTPException

from web.backend.api import stock_pool


def check_scan_workspace(tmp_path, monkeypatch, rebuild_fails):
    root = tmp_path / "image"
    root.mkdir()
    (root / "risk_basics.csv").write_text("ts_code\n000001.SZ\n")
    (root / "stock_industry_base.csv").write_text("ts_code\n000001.SZ\n")
    stale = root / "market_enriched.csv"
    stale.write_text("stale")
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(stock_pool, "PROJECT_ROOT", str(root))
    monkeypatch.setattr(stock_pool, "USER_DB_PATH", str(data / "user_data.db"))
    generated = []
    scored = []

    def rebuild(base_path, enriched_path):
        path = Path(enriched_path)
        assert path.parent.parent == data
        generated.append(path)
        if rebuild_fails:
            raise HTTPException(status_code=500, detail="rebuild failed")
        path.write_text("fresh")

    def score(**kwargs):
        assert Path(kwargs["enriched_path"]).read_text() == "fresh"
        scored.append(kwargs)
        return {"total": 1, "pool_count": 1}

    monkeypatch.setattr(stock_pool, "_rebuild_enriched_csv", rebuild)
    monkeypatch.setitem(sys.modules, "scoring", SimpleNamespace(run_scoring=score))
    if rebuild_fails:
        with unittest.TestCase().assertRaises(HTTPException):
            stock_pool.scan_stock_pool()
        assert not scored
    else:
        assert stock_pool.scan_stock_pool()["count"] == 1
    assert generated and not generated[0].parent.exists()
    assert stale.read_text() == "stale"


class ScanWorkspaceTests(unittest.TestCase):
    def test_scan_workspace(self):
        for fails in (False, True):
            with self.subTest(rebuild_fails=fails), tempfile.TemporaryDirectory() as tmp:
                with MonkeyPatches() as patches:
                    check_scan_workspace(Path(tmp), patches, fails)


class MonkeyPatches:
    def __enter__(self):
        from contextlib import ExitStack
        self.stack = ExitStack()
        return self

    def setattr(self, target, name, value):
        self.stack.enter_context(patch.object(target, name, value))

    def setitem(self, target, name, value):
        self.stack.enter_context(patch.dict(target, {name: value}))

    def __exit__(self, *args):
        return self.stack.__exit__(*args)
