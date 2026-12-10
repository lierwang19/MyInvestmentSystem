import base64
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import web.backend.api.system as system_api
import web.backend.database as db_module


def _make_user_conn():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT, description TEXT, updated_at TEXT)"
    )
    return conn


class TdxClientDirTest(unittest.TestCase):
    def test_set_tdx_client_dir_saves_and_probes_files(self):
        conn = _make_user_conn()

        @contextmanager
        def fake_db():
            yield conn

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "incon.dat").write_bytes(b"test")
            hy = root / "T0002" / "hq_cache"
            hy.mkdir(parents=True)
            (hy / "tdxhy.cfg").write_text("0|000001|T01\n", encoding="utf-8")

            with patch.object(db_module, "get_db", fake_db):
                res = system_api.set_tdx_client_dir({"client_dir": str(root)})

            self.assertEqual(res["status"], "success")
            self.assertEqual(res["client_dir"], str(root))
            self.assertTrue(res["incon_found"])
            self.assertTrue(res["tdxhy_found"])
            row = conn.execute(
                "SELECT value FROM system_settings WHERE key = 'tdx_local_client_dir'"
            ).fetchone()
            self.assertEqual(row[0], str(root))
        conn.close()

    def test_set_tdx_client_dir_clears_setting(self):
        conn = _make_user_conn()

        @contextmanager
        def fake_db():
            yield conn

        with patch.object(db_module, "get_db", fake_db):
            res = system_api.set_tdx_client_dir({"client_dir": ""})

        self.assertEqual(res["status"], "success")
        self.assertEqual(res["client_dir"], "")
        row = conn.execute(
            "SELECT value FROM system_settings WHERE key = 'tdx_local_client_dir'"
        ).fetchone()
        self.assertEqual(row[0], "")
        conn.close()

    def test_browse_tdx_client_dir_returns_selected_and_probes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "incon.dat").write_bytes(b"test")

            with (
                patch.dict(os.environ, {"DATA_CENTER_IN_CONTAINER": "0"}, clear=False),
                patch.object(os.path, "exists", return_value=False),
                patch.object(system_api, "_open_native_directory_picker", return_value=str(root)),
            ):
                res = system_api.browse_tdx_client_dir({"initial_dir": str(root)})

            self.assertEqual(res["status"], "success")
            self.assertFalse(res["cancelled"])
            self.assertEqual(res["client_dir"], str(root))
            self.assertTrue(res["incon_found"])
            self.assertFalse(res["tdxhy_found"])

    def test_browse_tdx_client_dir_cancelled(self):
        with (
            patch.dict(os.environ, {"DATA_CENTER_IN_CONTAINER": "0"}, clear=False),
            patch.object(os.path, "exists", return_value=False),
            patch.object(system_api, "_open_native_directory_picker", return_value=None),
        ):
            res = system_api.browse_tdx_client_dir({})

        self.assertEqual(res["status"], "success")
        self.assertTrue(res["cancelled"])
        self.assertEqual(res["client_dir"], "")

    def test_browse_tdx_client_dir_blocked_in_container(self):
        with patch.dict(os.environ, {"DATA_CENTER_IN_CONTAINER": "1"}, clear=False):
            with self.assertRaises(HTTPException) as ctx:
                system_api.browse_tdx_client_dir({})
        self.assertEqual(ctx.exception.status_code, 400)

    def test_browse_tdx_client_dir_timeout_returns_408(self):
        with (
            patch.dict(os.environ, {"DATA_CENTER_IN_CONTAINER": "0"}, clear=False),
            patch.object(os.path, "exists", return_value=False),
            patch.object(
                system_api,
                "_open_native_directory_picker",
                side_effect=subprocess.TimeoutExpired(cmd="powershell", timeout=120),
            ),
        ):
            with self.assertRaises(HTTPException) as ctx:
                system_api.browse_tdx_client_dir({})
        self.assertEqual(ctx.exception.status_code, 408)

    def test_browse_tdx_client_dir_concurrent_returns_409(self):
        held_lock = threading.Lock()
        held_lock.acquire()
        try:
            with (
                patch.dict(os.environ, {"DATA_CENTER_IN_CONTAINER": "0"}, clear=False),
                patch.object(os.path, "exists", return_value=False),
                patch.object(system_api, "_get_tdx_dir_picker_lock", return_value=held_lock),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    system_api.browse_tdx_client_dir({})
            self.assertEqual(ctx.exception.status_code, 409)
        finally:
            held_lock.release()

    def test_windows_picker_command_and_unicode(self):
        fake_proc = MagicMock(returncode=0, stdout="D:\\通达信\\new_tdx\n", stderr="")
        tricky_dir = "D:\\quote' $(whoami)"
        with (
            patch.object(system_api.sys, "platform", "win32"),
            patch.object(system_api.subprocess, "run", return_value=fake_proc) as mock_run,
        ):
            selected = system_api._open_native_directory_picker(tricky_dir)

        self.assertEqual(selected, "D:\\通达信\\new_tdx")
        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[:4], ["powershell", "-NoProfile", "-STA", "-EncodedCommand"])
        decoded = base64.b64decode(cmd[4]).decode("utf-16le")
        self.assertNotIn(tricky_dir, decoded)
        self.assertEqual(mock_run.call_args.kwargs["env"]["MIS_BROWSE_INITIAL_DIR"], tricky_dir)

    def test_macos_picker_root_escape_and_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = MagicMock(returncode=0, stdout="/\n", stderr="")
            with (
                patch.object(system_api.sys, "platform", "darwin"),
                patch.object(system_api.subprocess, "run", return_value=fake_root) as mock_run,
            ):
                self.assertEqual(system_api._open_native_directory_picker(tmp), "/")
                self.assertIn("POSIX file (item 1 of argv)", mock_run.call_args.args[0][2])
                self.assertEqual(mock_run.call_args.args[0][3:], ["--", tmp])

            fake_cancel = MagicMock(returncode=1, stdout="", stderr="execution error: User canceled. (-128)")
            with (
                patch.object(system_api.sys, "platform", "darwin"),
                patch.object(system_api.subprocess, "run", return_value=fake_cancel),
            ):
                self.assertIsNone(system_api._open_native_directory_picker(""))

    def test_linux_picker_cancel_vs_error_and_fallback(self):
        fake_cancel = MagicMock(returncode=1, stdout="", stderr="")
        with (
            patch.object(system_api.sys, "platform", "linux"),
            patch.object(shutil, "which", side_effect=lambda name: "/usr/bin/zenity" if name == "zenity" else None),
            patch.object(system_api.subprocess, "run", return_value=fake_cancel),
        ):
            self.assertIsNone(system_api._open_native_directory_picker(""))

        fake_zenity_err = MagicMock(returncode=1, stdout="", stderr="Gtk-WARNING: cannot open display: :0")
        fake_kdialog_ok = MagicMock(returncode=0, stdout="/home/user/tdx\n", stderr="")
        with (
            patch.object(system_api.sys, "platform", "linux"),
            patch.object(shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
            patch.object(system_api.subprocess, "run", side_effect=[fake_zenity_err, fake_kdialog_ok]),
        ):
            self.assertEqual(system_api._open_native_directory_picker(""), "/home/user/tdx")

        with (
            patch.object(system_api.sys, "platform", "linux"),
            patch.object(shutil, "which", side_effect=lambda name: "/usr/bin/zenity" if name == "zenity" else None),
            patch.object(system_api.subprocess, "run", return_value=fake_zenity_err),
        ):
            with self.assertRaises(RuntimeError):
                system_api._open_native_directory_picker("")

        # Shared deadline across zenity -> kdialog fallback
        monotonic_vals = iter([100.0, 100.0, 180.0])  # zenity consumes 80s -> kdialog gets 40s remaining
        with (
            patch.object(system_api.sys, "platform", "linux"),
            patch.object(shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
            patch.object(system_api.time, "monotonic", side_effect=lambda: next(monotonic_vals)),
            patch.object(system_api.subprocess, "run", side_effect=[fake_zenity_err, fake_kdialog_ok]) as mock_run,
        ):
            self.assertEqual(system_api._open_native_directory_picker(""), "/home/user/tdx")
            self.assertAlmostEqual(mock_run.call_args_list[0].kwargs["timeout"], 120.0)
            self.assertAlmostEqual(mock_run.call_args_list[1].kwargs["timeout"], 40.0)

    def test_http_routes_enforce_strict_admin_auth(self):
        app = FastAPI()
        app.include_router(system_api.router, prefix="/api")
        client = TestClient(app)

        with patch.dict(
            os.environ,
            {"ADMIN_TOKEN": "secret-token", "ALLOW_UNAUTHENTICATED_PRIVILEGED_OPS": "false"},
            clear=False,
        ):
            r1 = client.put("/api/system/tdx-client-dir", json={"client_dir": ""})
            r2 = client.post("/api/system/tdx-client-dir/browse", json={})

        self.assertEqual(r1.status_code, 401)
        self.assertEqual(r2.status_code, 401)


if __name__ == "__main__":
    unittest.main()
