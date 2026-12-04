"""Offline backend tests with disposable databases, including during collection."""
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
from urllib.parse import unquote, urlsplit

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def pytest_configure(config):
    # Collection imports API modules which capture these paths as constants.
    # Redirect them before importing any application modules or collecting tests.
    temp = tempfile.TemporaryDirectory(prefix="myinvestment-tests-")
    config._investment_test_temp = temp
    root = Path(temp.name)
    from web.backend import config as app_config
    app_config.DATA_DIR = str(root)
    app_config.USER_DB_PATH = str(root / "user_data.db")
    app_config.REFERENCE_DB_PATH = str(root / "reference_data.db")
    app_config.MARKET_DB_PATH = str(root / "market.db")

    from web.backend import database
    database.DB_PATH = app_config.USER_DB_PATH
    database.REFERENCE_DB_PATH = app_config.REFERENCE_DB_PATH
    database.MARKET_DB_PATH = app_config.MARKET_DB_PATH

    connect = sqlite3.connect

    def safe_connect(path, *args, **kwargs):
        name = os.fsdecode(path)
        if name != ":memory:" and not (kwargs.get("uri") and name.startswith("file:") and
                                       ("mode=memory" in name or name.startswith("file::memory:"))):
            target = unquote(urlsplit(name).path) if kwargs.get("uri") and name.startswith("file:") else name
            resolved = Path(target).resolve()
            coverage_artifact = (
                resolved.parent == PROJECT_ROOT / "test-results"
                and (resolved.name == ".coverage" or resolved.name.startswith(".coverage."))
            )
            if (resolved == PROJECT_ROOT or PROJECT_ROOT in resolved.parents) and not coverage_artifact:
                raise RuntimeError("测试禁止连接工作区数据库；请使用 tmp_path 或内存数据库")
        return connect(path, *args, **kwargs)

    config._investment_original_connect = connect
    sqlite3.connect = safe_connect

    connect_orig = socket.socket.connect
    connect_ex_orig = socket.socket.connect_ex
    bind_orig = socket.socket.bind
    _local_test_ports = set()

    def record_local_test_port(self, address, *args, **kwargs):
        bind_orig(self, address, *args, **kwargs)
        if isinstance(address, tuple) and len(address) == 2 and address[0] in ("127.0.0.1", "localhost"):
            try:
                _local_test_ports.add(self.getsockname()[1])
            except OSError:
                pass

    def make_no_network(original):
        def no_network(self, address, *args, **kwargs):
            if (isinstance(address, tuple) and len(address) == 2
                    and address[0] in ("127.0.0.1", "localhost")
                    and address[1] in _local_test_ports):
                return original(self, address, *args, **kwargs)
            raise RuntimeError("后端测试默认离线；请 mock 外部行情、HTTP 或其他网络调用")

        return no_network

    config._investment_original_socket_bind = bind_orig
    config._investment_original_socket_connect = connect_orig
    config._investment_original_socket_connect_ex = connect_ex_orig
    socket.socket.bind = record_local_test_port
    socket.socket.connect = make_no_network(connect_orig)
    socket.socket.connect_ex = make_no_network(connect_ex_orig)


@pytest.fixture(autouse=True)
def isolated_user_database(tmp_path, monkeypatch):
    from web.backend import database
    path = tmp_path / "user_data.db"
    ref_path = tmp_path / "reference_data.db"
    monkeypatch.setattr(database, "DB_PATH", str(path))
    monkeypatch.setattr(database, "REFERENCE_DB_PATH", str(ref_path))
    monkeypatch.setenv("SINGLE_USER_MODE", "")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    conn = sqlite3.connect(path)
    try:
        database._create_tables(conn)
    finally:
        conn.close()


def pytest_unconfigure(config):
    if hasattr(config, "_investment_original_connect"):
        sqlite3.connect = config._investment_original_connect
        socket.socket.bind = config._investment_original_socket_bind
        socket.socket.connect = config._investment_original_socket_connect
        socket.socket.connect_ex = config._investment_original_socket_connect_ex
    if hasattr(config, "_investment_test_temp"):
        config._investment_test_temp.cleanup()
