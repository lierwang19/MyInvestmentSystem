import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop import launcher
from web.backend import config as backend_config


class DesktopLauncherAndWindowsCompatTest(unittest.TestCase):
    def test_remaps_user_root_script_path_to_bundle(self):
        orig_cwd = os.getcwd()
        orig_argv = list(sys.argv)
        orig_path = list(sys.path)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / "_internal"
            user_root = root / "app"
            script = bundle / "scripts" / "etl" / "sample.py"
            script.parent.mkdir(parents=True)
            user_root.mkdir(parents=True)
            marker = user_root / "ran.txt"
            script.write_text(
                f"from pathlib import Path; import sys; Path({str(marker)!r}).write_text(' '.join(sys.argv[1:]), encoding='utf-8')\n",
                encoding="utf-8",
            )

            try:
                launcher._run_bundled_script(
                    bundle, user_root, user_root / "scripts" / "etl" / "sample.py", ["--ok", "1"]
                )
                self.assertEqual(marker.read_text(encoding="utf-8"), "--ok 1")
            finally:
                os.chdir(orig_cwd)
                sys.argv[:] = orig_argv
                sys.path[:] = orig_path

    def test_rejects_script_outside_bundle_and_user_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / "_internal"
            user_root = root / "app"
            outside = root / "evil.py"
            bundle.mkdir()
            user_root.mkdir()
            outside.write_text("print('nope')\n", encoding="utf-8")

            with self.assertRaises(SystemExit) as ctx:
                launcher._run_bundled_script(bundle, user_root, outside, [])
            self.assertIn("outside app/data root", str(ctx.exception))

    def test_configure_env_adds_bundled_script_dirs_to_sys_path(self):
        orig_path = list(sys.path)
        orig_env = dict(os.environ)
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "_internal"
            user_root = Path(tmp) / "app"
            bundle.mkdir()
            user_root.mkdir()
            try:
                launcher._configure_env(bundle, user_root)
                for sub in ("etl", "scoring", "strategy", "tools"):
                    self.assertIn(str(bundle / "scripts" / sub), sys.path)
            finally:
                sys.path[:] = orig_path
                os.environ.clear()
                os.environ.update(orig_env)

    def test_dispatch_rejects_unknown_cli_flag(self):
        orig_argv = list(sys.argv)
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "_internal"
            user_root = Path(tmp) / "app"
            bundle.mkdir()
            user_root.mkdir()
            try:
                sys.argv[:] = ["InvestPro.exe", "--unknown-flag"]
                with self.assertRaises(SystemExit) as ctx:
                    launcher._dispatch_subcommand_if_needed(bundle, user_root)
                self.assertIn("Unsupported", str(ctx.exception))
            finally:
                sys.argv[:] = orig_argv

    def test_ensure_stdio_for_subcommand_replaces_none_streams(self):
        orig_out, orig_err = sys.stdout, sys.stderr
        new_out = new_err = None
        try:
            sys.stdout = None
            sys.stderr = None
            launcher._ensure_stdio_for_subcommand()
            new_out, new_err = sys.stdout, sys.stderr
            self.assertIsNotNone(new_out)
            self.assertIsNotNone(new_err)
            print("safe-subcommand-output")
        finally:
            sys.stdout, sys.stderr = orig_out, orig_err
            for s in (new_out, new_err):
                if s is not None and s not in (orig_out, orig_err):
                    s.close()

    def test_resolve_bundled_path_prefers_meipass_when_frozen(self):
        with tempfile.TemporaryDirectory() as tmp:
            meipass = Path(tmp) / "_internal"
            target = meipass / "scripts" / "etl" / "make_market_enriched_from_db.py"
            target.parent.mkdir(parents=True)
            target.write_text("# stub\n", encoding="utf-8")
            with patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", str(meipass), create=True):
                resolved = backend_config.resolve_bundled_path("scripts", "etl", "make_market_enriched_from_db.py")
            self.assertEqual(resolved, str(target))

    def test_etl_financials_default_project_root_honors_mis_project_root(self):
        from scripts.etl import etl_financials
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"MIS_PROJECT_ROOT": tmp}, clear=False):
                self.assertEqual(etl_financials._default_project_root(), Path(tmp).resolve())

    def test_installer_iss_has_utf8_bom_and_qualified_system_tools(self):
        iss = Path(__file__).resolve().parents[1] / "desktop" / "installer.iss"
        raw = iss.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "installer.iss must include UTF-8 BOM for Inno Setup")
        text = raw.decode("utf-8-sig")
        self.assertIn("{sys}\\tasklist.exe", text)
        self.assertIn("{sys}\\find.exe", text)
        self.assertIn("[InstallDelete]", text)

    def test_backup_user_db_windows_config_reader_rejects_symlinks(self):
        from scripts.tools import backup_user_db
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            (cfg_dir / "scoring.yaml").write_text("ok: true\n", encoding="utf-8")
            outside = root / "secret.yaml"
            outside.write_text("secret: 1\n", encoding="utf-8")
            link = cfg_dir / "link.yaml"
            link.symlink_to(outside)

            with patch.object(backup_user_db.sys, "platform", "win32"):
                self.assertEqual(backup_user_db._read_whitelisted_config_bytes(root, "config/scoring.yaml"), b"ok: true\n")
                self.assertIsNone(backup_user_db._read_whitelisted_config_bytes(root, "config/link.yaml"))

    def test_upload_windows_branch_saves_csv_without_dir_fd(self):
        import asyncio
        from fastapi import UploadFile
        from web.backend.api import upload as upload_api

        with tempfile.TemporaryDirectory() as tmp:
            csv_bytes = b"col_a,col_b\n1,2\n"
            fake_file = UploadFile(filename="sample.csv", file=io.BytesIO(csv_bytes))
            with (
                patch.object(upload_api, "UPLOAD_DIR", tmp),
                patch.object(upload_api.sys, "platform", "win32"),
                patch.object(upload_api, "open_verified_dir_fd", side_effect=AssertionError("must not call dir_fd on win32")),
            ):
                res = asyncio.run(upload_api.upload_file(file=fake_file, file_type="market"))
            self.assertEqual(res["status"], "success")
            self.assertTrue(Path(res["path"]).is_file())
            self.assertEqual(Path(res["path"]).read_bytes(), csv_bytes)

    def test_risk_resolve_active_base_csv_uses_market_resolver(self):
        from web.backend.api import market as market_api, risk as risk_api
        with tempfile.TemporaryDirectory() as tmp:
            committed = Path(tmp) / "committed.csv"
            committed.write_text("ts_code\n000001.SZ\n", encoding="utf-8")
            with patch.object(market_api, "resolve_committed_industry_csv", return_value=str(committed)) as mock_fn:
                got = risk_api._resolve_active_base_csv()
            mock_fn.assert_called_once()
            self.assertEqual(got, str(committed))

    def test_show_error_dialog_macos_passes_argv_without_interpolation(self):
        with patch.object(launcher.sys, "platform", "darwin"), patch.object(launcher.subprocess, "run") as mock_run:
            launcher._show_error_dialog('Title "1"', 'Line 1\nLine "2"')
        mock_run.assert_called_once()
        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[0], "osascript")
        self.assertEqual(cmd[1], "-e")
        self.assertIn("on run argv", cmd[2])
        self.assertEqual(cmd[3:], ["--", 'Title "1"', 'Line 1\nLine "2"'])

    def test_validate_storage_component_rejects_windows_reserved_and_trailing_dot(self):
        from fastapi import HTTPException
        from web.backend.upload_security import validate_storage_component

        for bad in ("CON", "con", "nul.csv", "PRN.txt", "AUX", "COM1", "lpt9.xlsx", "acct.", "a.."):
            with self.subTest(bad=bad):
                with self.assertRaises(HTTPException):
                    validate_storage_component(bad, "account_id")
        for good in ("A-01", "acct_2026.csv", "console", "com10"):
            with self.subTest(good=good):
                self.assertEqual(validate_storage_component(good, "account_id"), good)

    def test_sglang_opener_bypasses_proxy_only_for_loopback(self):
        from web.backend.services import sglang_client

        for url in ("http://127.0.0.1:18100/v1/models", "http://localhost:11434/v1/chat", "http://[::1]:18100/v1/models"):
            self.assertIs(sglang_client._opener_for_url(url), sglang_client._LOCAL_NO_REDIRECT_OPENER)
        self.assertIs(sglang_client._opener_for_url("https://api.deepseek.com/v1/chat/completions"), sglang_client._NO_REDIRECT_OPENER)

    def test_macos_folder_picker_passes_initial_dir_via_argv(self):
        from types import SimpleNamespace
        from web.backend.api import system as system_api

        with tempfile.TemporaryDirectory(prefix='tdx "dir" ') as tmp:
            fake = SimpleNamespace(returncode=0, stdout=f"{tmp}/\n", stderr="")
            with patch.object(system_api.sys, "platform", "darwin"), patch.object(system_api.subprocess, "run", return_value=fake) as mock_run:
                selected = system_api._open_native_directory_picker(tmp)
            self.assertEqual(selected, tmp.rstrip("/"))
            cmd = mock_run.call_args.args[0]
            self.assertEqual(cmd[0], "osascript")
            self.assertIn("on run argv", cmd[2])
            self.assertEqual(cmd[3:], ["--", tmp])

    def test_investpro_spec_parses_and_checks_required_packages(self):
        import ast
        spec_text = (Path(__file__).resolve().parents[1] / "desktop" / "InvestPro.spec").read_text(encoding="utf-8")
        ast.parse(spec_text, filename="InvestPro.spec")
        for pkg in ("pypinyin", "onnxruntime", "curl_cffi", "py_mini_racer", "LSMinimumSystemVersion"):
            self.assertIn(pkg, spec_text)
        self.assertIn('on_error="raise"', spec_text)

    def test_macos_signal_handler_uses_single_arg_mach_signals_for_sigterm(self):
        import signal
        import types
        registered = []
        fake_mach = types.SimpleNamespace(signal=lambda sig, fn: registered.append((sig, fn)))
        fake_pkg = types.ModuleType("PyObjCTools")
        fake_pkg.MachSignals = fake_mach
        called = []
        with (
            patch.object(launcher.sys, "platform", "darwin"),
            patch.dict(sys.modules, {"PyObjCTools": fake_pkg, "PyObjCTools.MachSignals": fake_mach}),
            patch.object(signal, "signal") as mock_py_sig,
        ):
            launcher._install_shutdown_signal_handlers(lambda: called.append(True), use_mach_runloop=True)
        self.assertEqual(len(registered), 1)
        self.assertEqual(registered[0][0], signal.SIGTERM)
        # MachSignals callbacks receive a single (signum,) argument.
        registered[0][1](signal.SIGTERM)
        self.assertEqual(called, [True])
        mock_py_sig.assert_not_called()

    def test_run_desktop_app_reports_silent_uvicorn_return_and_stops_tray_via_setup(self):
        import threading
        import types

        server_release = threading.Event()
        tray_stopped = []
        dialogs = []

        class FakeConfig:
            def __init__(self, *args, **kwargs):
                pass

        class FakeServer:
            def __init__(self, _config):
                self.should_exit = False
                self.started = False

            def run(self):
                # Wait until tray.run() is about to invoke setup(), then return silently like Uvicorn 0.27 lifespan failure.
                server_release.wait(timeout=5)
                self.should_exit = True

        class FakeIcon:
            def __init__(self, *args, **kwargs):
                self.visible = False

            def run(self, setup=None):
                server_release.set()
                # Give server thread a moment to finish before setup() runs (exercises the pre-setup shutdown race).
                import time
                time.sleep(0.15)
                if setup is not None:
                    setup(self)

            def stop(self):
                tray_stopped.append(True)

        class FakeMenu:
            SEPARATOR = object()
            def __init__(self, *args, **kwargs):
                pass

        fake_uvicorn = types.SimpleNamespace(Config=FakeConfig, Server=FakeServer)
        fake_main = types.SimpleNamespace(app=object())
        fake_pystray = types.SimpleNamespace(Icon=FakeIcon, Menu=FakeMenu, MenuItem=lambda *a, **kw: None)
        fake_worker = types.SimpleNamespace(run_loop=lambda **kw: kw["stop_event"].wait(timeout=5))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "logs").mkdir()
            with (
                patch.dict(os.environ, {"MIS_NO_BROWSER": "1"}, clear=False),
                patch.dict(sys.modules, {"uvicorn": fake_uvicorn, "web.backend.main": fake_main, "pystray": fake_pystray}),
                patch("operations.data_center_worker.run_loop", side_effect=fake_worker.run_loop),
                patch.object(launcher, "_create_tray_image", return_value=object()),
                patch.object(launcher, "_install_shutdown_signal_handlers"),
                patch.object(launcher, "_show_error_dialog", side_effect=lambda t, m: dialogs.append((t, m))),
            ):
                rc = launcher._run_desktop_app(root, "127.0.0.1", 18088, "http://127.0.0.1:18088", "http://127.0.0.1:18088/health")
        self.assertEqual(rc, 1)
        self.assertTrue(tray_stopped, "tray.stop() must be invoked from setup() when shutdown fired before setup")
        self.assertEqual(len(dialogs), 1)
        self.assertIn("异常退出", dialogs[0][0])

    def test_smoke_verify_graceful_shutdown_fails_on_timeout(self):
        import subprocess
        from unittest.mock import MagicMock
        from scripts.tools import smoke_desktop_bundle as smoke

        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.wait.side_effect = subprocess.TimeoutExpired(cmd="InvestPro", timeout=0.1)
        with patch.object(smoke.sys, "platform", "linux"):
            with self.assertRaises(RuntimeError) as ctx:
                smoke._verify_graceful_shutdown(fake_proc, None, 18099, timeout=0.1)
        self.assertIn("did not exit gracefully", str(ctx.exception))
        fake_proc.terminate.assert_called_once()

    def test_smoke_windows_child_probe_uses_error_action_stop_and_fails_on_error(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from scripts.tools import smoke_desktop_bundle as smoke

        with tempfile.TemporaryDirectory() as tmp:
            flag = Path(tmp) / "shutdown.flag"
            fake_proc = MagicMock(pid=4321)
            fake_proc.poll.return_value = None
            fake_proc.wait.return_value = 0

            class _ClosedSock:
                def __enter__(self):
                    return self
                def __exit__(self, *exc):
                    return False
                def settimeout(self, _t):
                    pass
                def connect_ex(self, _addr):
                    return 111

            # Non-zero exit must raise and command must specify -ErrorAction Stop.
            fail_rc = SimpleNamespace(returncode=1, stdout="", stderr="CIM denied")
            with (
                patch.object(smoke.sys, "platform", "win32"),
                patch.object(smoke.socket, "socket", return_value=_ClosedSock()),
                patch.object(smoke.subprocess, "run", return_value=fail_rc) as mock_run,
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    smoke._verify_graceful_shutdown(fake_proc, flag, 18099, timeout=1.0)
            self.assertIn("Failed to verify child processes", str(ctx.exception))
            self.assertIn("-ErrorAction Stop", mock_run.call_args.args[0][3])

            # Exit code 0 with "0" stdout but non-empty stderr must still fail.
            fail_stderr = SimpleNamespace(returncode=0, stdout="0\n", stderr="non-terminating error")
            with (
                patch.object(smoke.sys, "platform", "win32"),
                patch.object(smoke.socket, "socket", return_value=_ClosedSock()),
                patch.object(smoke.subprocess, "run", return_value=fail_stderr),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    smoke._verify_graceful_shutdown(fake_proc, flag, 18099, timeout=1.0)
            self.assertIn("Failed to verify child processes", str(ctx.exception))

    def test_configure_env_skips_iana_tz_on_windows_and_log_time_is_shanghai(self):
        orig_path = list(sys.path)
        orig_env = dict(os.environ)
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "_internal"
            user_root = Path(tmp) / "app"
            bundle.mkdir()
            user_root.mkdir()
            try:
                os.environ.pop("TZ", None)
                with patch.object(launcher.sys, "platform", "win32"):
                    launcher._configure_env(bundle, user_root)
                self.assertNotIn("TZ", os.environ)
            finally:
                sys.path[:] = orig_path
                os.environ.clear()
                os.environ.update(orig_env)
        tm = launcher._shanghai_log_time(0.0)
        self.assertEqual((tm.tm_year, tm.tm_mon, tm.tm_mday, tm.tm_hour, tm.tm_min), (1970, 1, 1, 8, 0))

    def test_spec_is_standalone_shared_lib_distinguishes_extensions(self):
        import ast
        spec_path = Path(__file__).resolve().parents[1] / "desktop" / "InvestPro.spec"
        tree = ast.parse(spec_path.read_text(encoding="utf-8"), filename=str(spec_path))
        fn_node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_is_standalone_shared_lib")
        ns = {"Path": Path}
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), str(spec_path), "exec"), ns)
        is_shared = ns["_is_standalone_shared_lib"]

        for lib in ("libmini_racer.so", "armlibmini_racer.glibc.so", "libonnxruntime.so.1.27.0", "libonnxruntime.dylib", "mini_racer.dll"):
            self.assertTrue(is_shared(Path(lib)), f"expected standalone shared lib: {lib}")
        for ext in ("_wrapper.abi3.so", "onnxruntime_pybind11_state.cpython-311-darwin.so", "_wrapper.pyd", "config.yaml"):
            self.assertFalse(is_shared(Path(ext)), f"expected non-standalone file: {ext}")


if __name__ == "__main__":
    unittest.main()
