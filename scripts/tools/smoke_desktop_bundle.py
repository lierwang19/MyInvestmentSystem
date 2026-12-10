#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Headless smoke test for a built InvestPro desktop executable (Windows / macOS / Linux).

Verifies:
1. Frozen subcommand dispatch (`--mis-compute --help`).
2. Startup against a fresh workspace containing spaces and non-ASCII characters.
3. Loopback `/health` bypassing any system HTTP proxy.
4. SPA index HTML with `no-cache` header, first `/assets/*.js` MIME type (`javascript`)
   and `immutable` caching, plus core read-only API endpoints.
5. Clean process shutdown without leaving the server running.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _request_graceful_shutdown(proc: subprocess.Popen, shutdown_file: Path | None) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        if shutdown_file is None:
            raise RuntimeError("shutdown_file is required for graceful shutdown on Windows")
        shutdown_file.write_text("stop\n", encoding="utf-8")
    else:
        proc.terminate()


def _verify_graceful_shutdown(proc: subprocess.Popen, shutdown_file: Path | None, port: int, timeout: float = 20.0) -> None:
    """Request graceful termination and raise if exit is non-zero, timed out, port stays open, or children survive."""
    _request_graceful_shutdown(proc, shutdown_file)
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Desktop process did not exit gracefully within {timeout:.1f}s") from exc
    if rc != 0:
        raise RuntimeError(f"Desktop process exited with non-zero status during graceful shutdown: {rc}")

    # Confirm the loopback TCP listener is closed.
    port_deadline = time.monotonic() + 5.0
    while time.monotonic() < port_deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                break
        time.sleep(0.2)
    else:
        raise RuntimeError(f"Port 127.0.0.1:{port} remained accepting connections after shutdown")

    # Confirm no lingering child processes remain in the process group (POSIX) or parented to proc.pid (Windows).
    if sys.platform != "win32":
        pg_deadline = time.monotonic() + 3.0
        while time.monotonic() < pg_deadline:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError(f"Surviving processes remained in POSIX process group {proc.pid} after shutdown")
    else:
        ps_cmd = (
            "$ErrorActionPreference = 'Stop'; "
            "try { "
            f"@(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {{ $_.ParentProcessId -eq {int(proc.pid)} }}).Count "
            "} catch { "
            "[Console]::Error.WriteLine($_.Exception.Message); exit 1 "
            "}"
        )
        probe = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        count_text = (probe.stdout or "").strip()
        stderr_text = (probe.stderr or "").strip()
        if probe.returncode != 0 or stderr_text or not count_text.isdigit():
            raise RuntimeError(
                f"Failed to verify child processes for PID {proc.pid} "
                f"(rc={probe.returncode}, stdout={count_text!r}, stderr={stderr_text!r})"
            )
        if int(count_text) > 0:
            raise RuntimeError(f"Found {count_text} surviving child process(es) of PID {proc.pid} after shutdown")


def _force_cleanup_process(proc: subprocess.Popen) -> None:
    """Unconditional best-effort cleanup for the process and its descendants."""
    if sys.platform == "win32":
        if proc.poll() is None:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=15,
            )
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        return

    import signal
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _dump_launcher_log(user_root: Path) -> None:
    log_path = user_root / "logs" / "desktop_launcher.log"
    if log_path.is_file():
        print("=== desktop_launcher.log (tail) ===", file=sys.stderr)
        text = log_path.read_text(encoding="utf-8", errors="replace")
        print(text[-4000:], file=sys.stderr)


def run_smoke(exe: Path, timeout: float) -> None:
    if not exe.is_file():
        raise SystemExit(f"Executable not found: {exe}")

    with tempfile.TemporaryDirectory(prefix="investpro_smoke_", ignore_cleanup_errors=True) as tmp_base:
        # Exercise both whitespace and non-ASCII characters in the writable user root.
        user_root = Path(tmp_base) / "smoke 测试数据"
        user_root.mkdir(parents=True, exist_ok=True)
        shutdown_file = Path(tmp_base) / "shutdown.flag" if sys.platform == "win32" else None
        port = _pick_free_port()
        env = os.environ.copy()
        env["MIS_PROJECT_ROOT"] = str(user_root)
        env["MIS_PORT"] = str(port)
        env["MIS_NO_BROWSER"] = "1"
        env["MIS_NO_DIALOGS"] = "1"
        if shutdown_file is not None:
            env["MIS_SHUTDOWN_FILE"] = str(shutdown_file)

        # 1. Frozen subcommand dispatch
        sub = subprocess.run(
            [str(exe), "--mis-compute", "--help"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if sub.returncode != 0:
            raise RuntimeError(f"--mis-compute --help failed ({sub.returncode}): {sub.stderr or sub.stdout}")
        print("[smoke] --mis-compute --help OK")

        # 2. Launch desktop server in fresh workspace (isolated process group on POSIX)
        popen_kwargs: dict = {
            "env": env,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform != "win32":
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen([str(exe)], **popen_kwargs)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base_url = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + timeout
            last_err = ""
            ready = False
            while time.monotonic() < deadline:
                rc = proc.poll()
                if rc is not None:
                    raise RuntimeError(f"Desktop process exited prematurely with code {rc}")
                try:
                    with opener.open(f"{base_url}/health", timeout=3) as resp:
                        if resp.status == 200:
                            payload = json.loads(resp.read(4096).decode("utf-8"))
                            if payload.get("system") == "MyInvestmentSystem":
                                ready = True
                                break
                            last_err = f"unexpected /health payload: {payload!r}"
                except Exception as exc:
                    last_err = str(exc)
                time.sleep(0.5)
            if not ready:
                raise RuntimeError(f"Timed out waiting for {base_url}/health ({last_err})")
            print(f"[smoke] /health OK on port {port}")

            # 3. Verify seeded workspace files under non-ASCII/space path
            for rel in ("data", "logs", "config", "stock_industry_base.csv"):
                if not (user_root / rel).exists():
                    raise RuntimeError(f"Expected seeded path missing: {user_root / rel}")
            print("[smoke] workspace seeding (space + CJK path) OK")

            # 4. Verify index.html caching and module asset MIME / immutable header
            with opener.open(f"{base_url}/", timeout=10) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"GET / returned {resp.status}")
                cc = (resp.headers.get("Cache-Control") or "").lower()
                if "no-cache" not in cc:
                    raise RuntimeError(f"GET / missing no-cache header: {cc!r}")
                html = resp.read().decode("utf-8", errors="replace")
                if 'id="app"' not in html:
                    raise RuntimeError("GET / HTML missing id=\"app\" mount node")
            match = re.search(r'src="(/assets/[^"]+\.js)"', html)
            if not match:
                raise RuntimeError("GET / HTML missing /assets/*.js entry script")
            asset_path = match.group(1)
            with opener.open(f"{base_url}{asset_path}", timeout=10) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"GET {asset_path} returned {resp.status}")
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "javascript" not in ctype:
                    raise RuntimeError(f"GET {asset_path} returned non-JS Content-Type: {ctype!r}")
                acc = (resp.headers.get("Cache-Control") or "").lower()
                if "immutable" not in acc:
                    raise RuntimeError(f"GET {asset_path} missing immutable Cache-Control: {acc!r}")
            print(f"[smoke] SPA index & asset {asset_path} ({ctype}) OK")

            # 5. Verify core read-only endpoints + unknown /api 404 (not SPA fallback)
            for ep in ("/api/accounts-db", "/api/settings", "/api/market/source-status"):
                with opener.open(f"{base_url}{ep}", timeout=15) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"GET {ep} returned {resp.status}")
                    json.loads(resp.read().decode("utf-8"))
                print(f"[smoke] GET {ep} OK")

            try:
                with opener.open(f"{base_url}/api/__nonexistent_smoke_route__", timeout=10) as resp:
                    raise RuntimeError(f"Expected 404 for unknown API route, got {resp.status}")
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise RuntimeError(f"Expected 404 for unknown API route, got {exc.code}")
            print("[smoke] unknown /api/* 404 guard OK")

            # 6. Verify graceful shutdown (exit code 0, listener closed, no surviving descendants)
            _verify_graceful_shutdown(proc, shutdown_file, port)
            print("[smoke] graceful shutdown OK")
        except Exception:
            _dump_launcher_log(user_root)
            raise
        finally:
            _force_cleanup_process(proc)


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke test built InvestPro desktop binary.")
    parser.add_argument("--exe", required=True, type=Path, help="Path to built InvestPro executable")
    parser.add_argument("--timeout", type=float, default=60.0, help="Health-check startup timeout in seconds")
    args = parser.parse_args()
    run_smoke(args.exe.resolve(), args.timeout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
