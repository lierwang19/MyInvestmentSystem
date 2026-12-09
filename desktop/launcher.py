# -*- coding: utf-8 -*-
"""InvestPro native desktop launcher (Windows .exe & macOS .app).

Runs FastAPI + built Vue SPA + background data_center_worker locally on 127.0.0.1:8080
with zero Docker/Python/Git prerequisites.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser


def _bundle_root() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parents[1]


def _is_protected_windows_dir(path: Path) -> bool:
    """Return True if path is under Windows system/Program Files directories."""
    resolved = str(path.resolve()).lower().rstrip("\\/")
    protected = [
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("SystemRoot", r"C:\Windows"),
    ]
    for base in protected:
        if not base:
            continue
        norm = str(Path(base).resolve()).lower().rstrip("\\/")
        if resolved == norm or resolved.startswith(norm + "\\") or resolved.startswith(norm + "/"):
            return True
    return False


def _is_dir_writable(path: Path) -> bool:
    probe = path / f".mis_write_probe_{os.getpid()}"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _default_user_data_root() -> Path:
    env_root = os.environ.get("MIS_PROJECT_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    if sys.platform == "win32":
        if getattr(sys, "frozen", False):
            exe_dir = Path(sys.executable).resolve().parent
            if not _is_protected_windows_dir(exe_dir) and _is_dir_writable(exe_dir):
                return exe_dir
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "InvestPro"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "InvestPro"
    return Path.home() / ".local" / "share" / "InvestPro"


def _seed_user_workspace(bundle: Path, user_root: Path) -> None:
    """Ensure writable data/, logs/, config/, and stock_industry_base.csv exist in user_root."""
    (user_root / "data").mkdir(parents=True, exist_ok=True)
    (user_root / "logs").mkdir(parents=True, exist_ok=True)

    src_config = bundle / "config"
    dst_config = user_root / "config"
    if src_config.is_dir():
        dst_config.mkdir(parents=True, exist_ok=True)
        for src_file in src_config.rglob("*"):
            if not src_file.is_file():
                continue
            rel = src_file.relative_to(src_config)
            dst_file = dst_config / rel
            if not dst_file.exists():
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)

    src_ind = bundle / "stock_industry_base.csv"
    dst_ind = user_root / "stock_industry_base.csv"
    if src_ind.is_file() and not dst_ind.exists():
        shutil.copy2(src_ind, dst_ind)

    seed_data = bundle / "desktop" / "seed_data"
    if seed_data.is_dir():
        for fname in ("incon.dat", "tdxhy.cfg"):
            src_f = seed_data / fname
            dst_f = user_root / "data" / fname
            if src_f.is_file() and not dst_f.exists():
                shutil.copy2(src_f, dst_f)


def _configure_env(bundle: Path, user_root: Path) -> None:
    os.environ["PYTHONUTF8"] = "1"
    os.environ["PYTHONIOENCODING"] = "utf-8"
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    os.environ["MIS_PROJECT_ROOT"] = str(user_root)
    os.environ["MIS_FRONTEND_DIST"] = str(bundle / "web" / "frontend" / "dist")
    os.environ["MIS_DESKTOP_MODE"] = "1"
    os.environ["SERVE_FRONTEND_DIST"] = "1"
    os.environ.setdefault("SINGLE_USER_MODE", "1")
    os.environ.setdefault("ALLOW_UNAUTHENTICATED_PRIVILEGED_OPS", "true")
    os.environ.setdefault("DATA_CENTER_SKIP_AUTO_BACKUP", "1")
    os.environ.setdefault("DATA_CENTER_BACKUP_ROOT", str(user_root / "data" / "backups" / "data-center"))
    if sys.platform != "win32":
        # Windows UCRT expects POSIX TZ strings rather than IANA names like "Asia/Shanghai";
        # setting an unrecognized IANA TZ on Windows shifts time.localtime() to UTC+0.
        os.environ.setdefault("TZ", "Asia/Shanghai")
        if hasattr(time, "tzset"):
            try:
                time.tzset()
            except Exception:
                pass

    for p in (
        str(bundle),
        str(bundle / "scripts" / "etl"),
        str(bundle / "scripts" / "scoring"),
        str(bundle / "scripts" / "strategy"),
        str(bundle / "scripts" / "tools"),
        str(user_root),
    ):
        if p not in sys.path:
            sys.path.insert(0, p)


def _ensure_stdio_for_subcommand() -> None:
    """PyInstaller console=False sets sys.stdout/stderr to None when not redirected; bind to devnull."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")


def _run_bundled_script(bundle: Path, user_root: Path, script_path: Path, args: list[str]) -> None:
    """Execute a bundled Python script in-process with proper sys.path and cwd."""
    import runpy

    resolved = script_path.resolve()
    bundle_res = bundle.resolve()
    user_res = user_root.resolve()
    if not resolved.is_file() and resolved.is_relative_to(user_res):
        rel = resolved.relative_to(user_res)
        remapped = (bundle_res / rel).resolve()
        if remapped.is_relative_to(bundle_res) and remapped.is_file():
            resolved = remapped
    if not (resolved.is_relative_to(bundle_res) or resolved.is_relative_to(user_res)):
        raise SystemExit(f"Refusing to execute script outside app/data root: {resolved}")
    if not resolved.is_file():
        raise SystemExit(f"Bundled script not found: {resolved}")

    script_dir = str(resolved.parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    os.chdir(str(user_root))
    sys.argv = [str(resolved), *args]
    runpy.run_path(str(resolved), run_name="__main__")


def _dispatch_subcommand_if_needed(bundle: Path, user_root: Path) -> bool:
    """Allow frozen executable to act as a Python runner for worker/compute/script subprocesses."""
    if len(sys.argv) < 2:
        return False
    cmd = sys.argv[1]
    if cmd == "--mis-compute":
        _ensure_stdio_for_subcommand()
        _configure_env(bundle, user_root)
        from operations import data_center_compute
        raise SystemExit(data_center_compute.main(sys.argv[2:]) or 0)
    if cmd == "--mis-tdx-target":
        _ensure_stdio_for_subcommand()
        _configure_env(bundle, user_root)
        target = sys.argv[2] if len(sys.argv) >= 3 else ""
        extra = sys.argv[3:]
        os.environ["TDX_DISABLE_NOTIFICATIONS"] = "1"
        os.environ["TDX_RUNTIME_VERSION"] = "frozen-desktop"
        if target == "financial":
            script = bundle / "scripts" / "etl" / "tdx_sync" / "sync_official.py"
            _run_bundled_script(bundle, user_root, script, ["--financial-only", *extra])
        elif target in ("official", "desktop"):
            script = bundle / "scripts" / "tools" / "tdx_observation.py"
            _run_bundled_script(bundle, user_root, script, ["run", "--channel", target, *extra])
        else:
            raise SystemExit(f"Unsupported desktop TDX target: {target}")
        raise SystemExit(0)
    if cmd == "--mis-sync-industry":
        _ensure_stdio_for_subcommand()
        _configure_env(bundle, user_root)
        script = bundle / "scripts" / "etl" / "sync_industry_pytdx3.py"
        _run_bundled_script(bundle, user_root, script, sys.argv[2:])
        raise SystemExit(0)
    if cmd.lower().endswith(".py"):
        _ensure_stdio_for_subcommand()
        _configure_env(bundle, user_root)
        cand = Path(cmd)
        if not cand.is_absolute():
            cand = bundle / cand
        _run_bundled_script(bundle, user_root, cand, sys.argv[2:])
        raise SystemExit(0)
    # macOS LaunchServices may pass -psn_... when launching .app via Finder
    if sys.platform == "darwin" and cmd.startswith("-psn_"):
        return False
    _ensure_stdio_for_subcommand()
    raise SystemExit(f"Unsupported InvestPro command-line argument: {cmd}")


def _open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def _wait_and_open_browser(url: str, health_url: str, timeout_sec: int = 45) -> None:
    import json
    # Bypass system HTTP proxies (Clash/V2Ray/etc.) for localhost loopback health check.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            with opener.open(health_url, timeout=2) as resp:
                if 200 <= resp.status < 400:
                    body = resp.read(1024).decode("utf-8", errors="ignore")
                    data = json.loads(body)
                    if isinstance(data, dict) and data.get("system") == "MyInvestmentSystem":
                        webbrowser.open(url)
                        return
        except Exception:
            pass
        time.sleep(0.5)


def _attach_windows_kill_on_close_job():
    """Best-effort Windows Job Object so child/grandchild subprocesses die automatically when InvestPro exits."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        JobObjectExtendedLimitInformation = 9
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            job, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
        )
        if ok and kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()):
            return job
        kernel32.CloseHandle(job)
    except Exception:
        pass
    return None


def _show_error_dialog(title: str, message: str) -> None:
    suppress_gui = os.environ.get("MIS_NO_DIALOGS", "").strip().lower() in ("1", "true", "yes", "on")
    if not suppress_gui and sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
            return
        except Exception:
            pass
    elif not suppress_gui and sys.platform == "darwin":
        try:
            script = (
                "on run argv\n"
                "  activate\n"
                "  display dialog (item 2 of argv) with title (item 1 of argv) "
                'buttons {"确定"} default button 1 with icon stop\n'
                "end run"
            )
            subprocess.run(["osascript", "-e", script, "--", title, message], timeout=60, check=False)
            return
        except Exception:
            pass
    if sys.stderr is not None:
        try:
            print(f"[{title}] {message}", file=sys.stderr)
        except Exception:
            pass


def _is_port_available(host: str, port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def _create_tray_image():
    from PIL import Image, ImageDraw

    icon_path = _bundle_root() / "desktop" / "icon.png"
    if icon_path.is_file():
        try:
            return Image.open(icon_path).convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
        except Exception:
            pass

    img = Image.new("RGBA", (64, 64), (15, 23, 42, 255))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([8, 8, 56, 56], radius=12, fill=(37, 99, 235, 255))
    draw.rectangle([18, 36, 26, 48], fill=(255, 255, 255, 255))
    draw.rectangle([29, 28, 37, 48], fill=(255, 255, 255, 255))
    draw.rectangle([40, 18, 48, 48], fill=(255, 255, 255, 255))
    return img


def _acquire_single_instance_lock(user_root: Path):
    """Acquire non-blocking exclusive lock so only one InvestPro desktop instance runs at a time."""
    from web.backend import file_lock

    lock_path = user_root / "data" / ".desktop_instance.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fp = open(lock_path, "a+b")
    try:
        file_lock.flock(fp, file_lock.LOCK_EX | file_lock.LOCK_NB)
        return fp
    except BlockingIOError:
        fp.close()
        return None
    except OSError as exc:
        fp.close()
        if getattr(exc, "winerror", None) in (32, 33, 36):
            return None
        raise


def main() -> int:
    import multiprocessing
    multiprocessing.freeze_support()

    bundle = _bundle_root()
    user_root = _default_user_data_root()

    if _dispatch_subcommand_if_needed(bundle, user_root):
        return 0

    _seed_user_workspace(bundle, user_root)
    _configure_env(bundle, user_root)

    host = "127.0.0.1"
    raw_port = os.environ.get("MIS_PORT", "8080").strip()
    try:
        port = int(raw_port) if raw_port else 8080
        if not (1 <= port <= 65535):
            port = 8080
    except ValueError:
        port = 8080
    app_url = f"http://{host}:{port}"
    health_url = f"{app_url}/health"
    os.environ.setdefault("CORS_ORIGINS", f"http://127.0.0.1:{port},http://localhost:{port}")

    instance_lock = _acquire_single_instance_lock(user_root)
    if instance_lock is None:
        # 已有实例在运行：直接唤起浏览器打开现有页面后退出，禁止多开
        webbrowser.open(app_url)
        return 0

    if not _is_port_available(host, port):
        try:
            from web.backend import file_lock
            file_lock.flock(instance_lock, file_lock.LOCK_UN)
        except Exception:
            pass
        try:
            instance_lock.close()
        except Exception:
            pass
        _show_error_dialog(
            "InvestPro 启动失败",
            f"本地端口 {port} 已被其他程序占用。\n请关闭占用端口 {port} 的程序，或设置环境变量 MIS_PORT 后重试。",
        )
        return 1

    job_handle = _attach_windows_kill_on_close_job()
    try:
        return _run_desktop_app(user_root, host, port, app_url, health_url)
    finally:
        if job_handle is not None and sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.kernel32.CloseHandle(job_handle)
            except Exception:
                pass
        try:
            from web.backend import file_lock
            file_lock.flock(instance_lock, file_lock.LOCK_UN)
        except Exception:
            pass
        try:
            instance_lock.close()
        except Exception:
            pass


def _install_shutdown_signal_handlers(callback, *, use_mach_runloop: bool = False) -> None:
    """Register SIGTERM/SIGINT handlers; use PyObjCTools.MachSignals for SIGTERM only when entering macOS run loop."""
    import signal

    if sys.platform == "darwin" and use_mach_runloop:
        sigterm = getattr(signal, "SIGTERM", None)
        if sigterm is not None:
            try:
                from PyObjCTools import MachSignals

                MachSignals.signal(sigterm, lambda _signum: callback())
            except Exception:
                try:
                    signal.signal(sigterm, lambda _signum, _frame: callback())
                except (OSError, ValueError):
                    pass
        return

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, lambda _signum, _frame: callback())
            except (OSError, ValueError):
                pass


def _shanghai_log_time(timestamp: float | None = None):
    """Format launcher log records in Asia/Shanghai on every platform without relying on CRT TZ."""
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo

    try:
        tz = ZoneInfo("Asia/Shanghai")
    except Exception:
        tz = timezone(timedelta(hours=8))
    if timestamp is None:
        return datetime.now(tz).timetuple()
    return datetime.fromtimestamp(timestamp, tz=tz).timetuple()


def _run_desktop_app(user_root: Path, host: str, port: int, app_url: str, health_url: str) -> int:
    log_file = user_root / "logs" / "desktop_launcher.log"
    # Windowed PyInstaller executables (console=False) set sys.stdout/stderr to None;
    # redirect to the log file so Uvicorn/libraries calling .isatty() or write() never crash.
    log_stream = open(log_file, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = log_stream
    if sys.stderr is None:
        sys.stderr = log_stream

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    formatter.converter = _shanghai_log_time
    handlers: list[logging.Handler] = [logging.FileHandler(log_file, encoding="utf-8")]
    if sys.stdout is not log_stream:
        handlers.append(logging.StreamHandler(sys.stdout))
    for handler in handlers:
        handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=handlers)
    logger = logging.getLogger("invest.desktop")

    def _close_log_stream() -> None:
        try:
            logging.shutdown()
        except Exception:
            pass
        try:
            if sys.stdout is log_stream:
                sys.stdout = open(os.devnull, "w", encoding="utf-8")
            if sys.stderr is log_stream:
                sys.stderr = open(os.devnull, "w", encoding="utf-8")
            log_stream.close()
        except Exception:
            pass

    try:
        import uvicorn
        from web.backend.main import app as fastapi_app
    except Exception as exc:
        logger.exception("Failed to initialize InvestPro backend application")
        _close_log_stream()
        _show_error_dialog(
            "InvestPro 启动失败",
            f"后端服务初始化失败：{exc}\n\n请查看日志：{log_file}",
        )
        return 1

    config = uvicorn.Config(fastapi_app, host=host, port=port, log_level="info", log_config=None)
    server = uvicorn.Server(config)
    server_errors: list[BaseException] = []
    worker_stop_event = threading.Event()
    tray_holder: list = []
    tray_ready = [False]
    shutdown_lock = threading.Lock()

    def _request_shutdown() -> None:
        worker_stop_event.set()
        server.should_exit = True
        with shutdown_lock:
            tray = tray_holder[0] if (tray_holder and tray_ready[0]) else None
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass

    def _on_tray_setup(icon) -> None:
        icon.visible = True
        with shutdown_lock:
            if not tray_holder:
                tray_holder.append(icon)
            tray_ready[0] = True
            should_stop = worker_stop_event.is_set()
        if should_stop:
            try:
                icon.stop()
            except Exception:
                pass

    def _run_server() -> None:
        try:
            server.run()
            if not worker_stop_event.is_set():
                reason = (
                    "后端服务未能完成启动（请检查端口占用、数据库或初始化日志）"
                    if not getattr(server, "started", False)
                    else "后端服务在未收到退出请求的情况下意外结束"
                )
                server_errors.append(RuntimeError(reason))
                logger.error("Uvicorn server returned unexpectedly (started=%s)", getattr(server, "started", False))
        except BaseException as exc:
            server_errors.append(exc)
            logger.exception("Uvicorn server exited with error")
        finally:
            _request_shutdown()

    server_thread = threading.Thread(target=_run_server, name="uvicorn-server", daemon=True)
    server_thread.start()

    if threading.current_thread() is threading.main_thread():
        _install_shutdown_signal_handlers(_request_shutdown)

    shutdown_file_raw = os.environ.get("MIS_SHUTDOWN_FILE", "").strip()
    if shutdown_file_raw:
        shutdown_file = Path(shutdown_file_raw)

        def _watch_shutdown_file() -> None:
            while not worker_stop_event.wait(0.2):
                if shutdown_file.exists():
                    logger.info("Shutdown sentinel detected: %s", shutdown_file)
                    _request_shutdown()
                    return

        threading.Thread(target=_watch_shutdown_file, name="shutdown-sentinel", daemon=True).start()

    def _run_worker():
        try:
            from operations import data_center_worker
            data_center_worker.run_loop(
                poll_interval=10,
                tick_interval=900,
                install_signals=False,
                stop_event=worker_stop_event,
            )
        except Exception:
            logger.exception("Background data_center_worker exited unexpectedly")

    worker_thread = threading.Thread(target=_run_worker, name="data-center-worker", daemon=True)
    worker_thread.start()

    if os.environ.get("MIS_NO_BROWSER", "").strip().lower() not in ("1", "true", "yes", "on"):
        threading.Thread(
            target=_wait_and_open_browser,
            args=(app_url, health_url),
            name="browser-opener",
            daemon=True,
        ).start()

    logger.info("InvestPro desktop started at %s (data root: %s)", app_url, user_root)

    try:
        import pystray

        def on_open(_icon, _item):
            webbrowser.open(app_url)

        def on_open_data(_icon, _item):
            _open_folder(user_root / "data")

        def on_quit(_icon, _item):
            _request_shutdown()

        menu = pystray.Menu(
            pystray.MenuItem("打开 InvestPro", on_open, default=True),
            pystray.MenuItem("打开数据目录 (放 market.db)", on_open_data),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", on_quit),
        )
        tray = pystray.Icon("InvestPro", _create_tray_image(), "InvestPro 智能投资系统", menu)
        with shutdown_lock:
            tray_holder.append(tray)
            should_run_tray = not worker_stop_event.is_set()
        if should_run_tray:
            if threading.current_thread() is threading.main_thread():
                _install_shutdown_signal_handlers(_request_shutdown, use_mach_runloop=True)
            tray.run(setup=_on_tray_setup)
    except Exception:
        if threading.current_thread() is threading.main_thread():
            _install_shutdown_signal_handlers(_request_shutdown, use_mach_runloop=False)
        logger.info("System tray unavailable, running in console mode (Ctrl+C to exit)")
        try:
            while server_thread.is_alive() and not worker_stop_event.is_set():
                time.sleep(0.5)
        except KeyboardInterrupt:
            _request_shutdown()

    _request_shutdown()
    server_thread.join(timeout=5)
    worker_thread.join(timeout=3)
    exit_code = 1 if server_errors else 0
    _close_log_stream()
    if server_errors:
        _show_error_dialog(
            "InvestPro 异常退出",
            f"后端服务异常停止：{server_errors[0]}\n\n请查看日志：{log_file}",
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
