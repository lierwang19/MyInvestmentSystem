#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Local Read-Only Antigravity CLI (`agy`) HTTP Bridge for MyInvestmentSystem.
===========================================================================
Listens ONLY on 127.0.0.1:18200 (loopback).
Accepts:
  GET  /health   -> {"status": "ok", "agy_bin": "..."}
  POST /diagnose -> {"system_prompt": "...", "prompt": "..."} -> invokes `agy -p` in strict read-only sandbox plan mode.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HOST = os.environ.get("AGY_BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("AGY_BRIDGE_PORT", "18200"))
AGY_BIN = os.environ.get("AGY_BIN") or shutil.which("agy") or os.path.expanduser("~/.local/bin/agy")
TIMEOUT_SEC = int(os.environ.get("AGY_BRIDGE_TIMEOUT", "110"))
WORKDIR = os.environ.get("AGY_WORKDIR") or str(Path(__file__).resolve().parents[2])
MAX_WORKERS = int(os.environ.get("AGY_BRIDGE_MAX_CONCURRENCY", "4"))
def _token_file_path() -> Path:
    custom = (os.environ.get("AGY_BRIDGE_TOKEN_FILE") or "").strip()
    if custom:
        return Path(custom)
    return Path(WORKDIR) / "data/data_center/antigravity-bridge.token"


def _load_bridge_token(*, auto_create: bool = False) -> str:
    """Resolve bridge token: env (ANTIGRAVITY_BRIDGE_TOKEN > AGY_BRIDGE_TOKEN) -> .env -> shared 0600 token file."""
    for env_key in ("ANTIGRAVITY_BRIDGE_TOKEN", "AGY_BRIDGE_TOKEN"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val
    env_file = Path(WORKDIR) / ".env"
    if env_file.is_file():
        parsed: dict[str, str] = {}
        try:
            for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                k = k.strip()
                if k in ("ANTIGRAVITY_BRIDGE_TOKEN", "AGY_BRIDGE_TOKEN"):
                    cleaned = v.strip().strip('"').strip("'")
                    if cleaned:
                        parsed[k] = cleaned
        except OSError:
            pass
        for env_key in ("ANTIGRAVITY_BRIDGE_TOKEN", "AGY_BRIDGE_TOKEN"):
            if parsed.get(env_key):
                return parsed[env_key]
    token_file = _token_file_path()
    if token_file.is_file():
        try:
            st = token_file.stat()
            if st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0:
                logger.warning("Refusing bridge token file with insecure owner/mode: %s (mode=%o)", token_file, st.st_mode & 0o777)
                return ""
            val = token_file.read_text(encoding="utf-8", errors="ignore").strip()
            if val:
                return val
        except OSError:
            pass
    if auto_create:
        import secrets
        token_file.parent.mkdir(parents=True, exist_ok=True)
        generated = secrets.token_urlsafe(32)
        try:
            fd = os.open(str(token_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, (generated + "\n").encode("utf-8"))
            finally:
                os.close(fd)
            return generated
        except FileExistsError:
            try:
                return token_file.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                return ""
        except OSError:
            return ""
    return ""


BRIDGE_TOKEN = _load_bridge_token()

MAX_BODY_BYTES = 2_000_000
MAX_PROMPT_BYTES = 1_500_000
MAX_OUTPUT_BYTES = 2_000_000
READ_TIMEOUT_SEC = 15.0
ALLOWED_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

_SEMAPHORE = threading.Semaphore(2)
_CONN_SEMAPHORE = threading.BoundedSemaphore(MAX_WORKERS)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] agy-bridge: %(message)s",
)
logger = logging.getLogger("agy-bridge")


def _validate_loopback_host(host: str) -> str:
    normalized = str(host or "").strip().lower()
    if normalized not in ALLOWED_LOOPBACK_HOSTS:
        raise ValueError(f"AGY_BRIDGE_HOST must be loopback ({sorted(ALLOWED_LOOPBACK_HOSTS)}), got: {host!r}")
    return normalized


def _kill_process_group(proc: subprocess.Popen) -> bool:
    pgid = proc.pid
    for sig, wait_s in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            break
        except (PermissionError, OSError):
            try:
                proc.terminate() if sig == signal.SIGTERM else proc.kill()
            except OSError:
                pass
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            try:
                proc.poll()
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            except OSError:
                break
            time.sleep(0.05)
        else:
            continue
        break
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        return False
    try:
        os.killpg(pgid, 0)
        return False
    except ProcessLookupError:
        return True
    except OSError:
        return True


def _read_bounded_stream(stream, max_bytes: int, out_chunks: list[bytes], overflow_flag: list[bool]) -> None:
    total = 0
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            if total + len(chunk) > max_bytes:
                keep = max(0, max_bytes - total)
                if keep:
                    out_chunks.append(chunk[:keep])
                overflow_flag[0] = True
                break
            out_chunks.append(chunk)
            total += len(chunk)
    except OSError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _parse_agy_stream_output(raw_stdout: str) -> str:
    """Parse NDJSON output emitted by `agy --output-format stream-json`.

    Enforces strict NDJSON framing and requires a terminal `result` event with
    `status == "SUCCESS"` as the final event so truncated, trailing, or
    malformed protocol streams are never returned as a completed report.
    """
    has_result = False
    result_success = False
    result_response: str | None = None
    has_error = False
    result_error: str = ""
    deltas: list[str] = []

    def _reject_json_constant(token: str):
        raise ValueError(f"invalid JSON constant: {token}")

    # 按 NDJSON 协议换行符 '\n' 分割，避免 Python str.splitlines() 切开 JSON 字符串内合法的 U+2028/U+2029
    for raw_line in raw_stdout.split("\n"):
        line = raw_line.rstrip("\r").strip()
        if not line:
            continue
        try:
            obj = json.loads(line, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            raise RuntimeError(f"agy stream output contains malformed JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise RuntimeError("agy stream output contains non-object JSON frame")
        if has_result:
            raise RuntimeError("agy stream output has unexpected trailing event after terminal result")

        event = obj.get("event")
        if event == "result" and isinstance(obj.get("result"), dict):
            has_result = True
            res = obj["result"]
            status = str(res.get("status") or "").strip().upper()
            if status == "SUCCESS":
                result_success = True
                resp_text = res.get("response")
                if isinstance(resp_text, str) and resp_text.strip():
                    result_response = resp_text.strip()
            else:
                has_error = True
                err_msg = str(res.get("error") or "").strip()
                result_error = err_msg or f"agy returned non-success result (status={status or 'UNKNOWN'})"
        elif event == "step_update" and isinstance(obj.get("step_update"), dict):
            su = obj["step_update"]
            if su.get("step_type") == "agent_response" and isinstance(su.get("text_delta"), str):
                deltas.append(su["text_delta"])

    if has_error:
        raise RuntimeError(f"agy stream error: {result_error[:300]}")
    if not has_result or not result_success:
        raise RuntimeError("agy stream output missing terminal SUCCESS result event")
    if result_response:
        return result_response
    joined = "".join(deltas).strip()
    if joined:
        return joined
    raise RuntimeError("agy returned empty output")


def _run_agy(system_prompt: str, prompt: str) -> str:
    if not Path(AGY_BIN).is_file():
        raise FileNotFoundError("agy binary unavailable")

    combined = (
        f"{system_prompt.strip()}\n\n"
        "【硬性约束】严格只读分析：直接基于下面提供的 JSON 数据输出 Markdown 诊断报告，"
        "不要调用任何写文件、改库或执行命令工具，不要反复搜索代码库。\n\n"
        f"{prompt.strip()}"
    )
    if len(combined.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise ValueError(f"prompt exceeds {MAX_PROMPT_BYTES} UTF-8 bytes")

    # 通过 stdin stream-json 传递提示词，避免触发 Linux MAX_ARG_STRLEN 与进程命令行泄露账户快照
    # 注意：agy CLI 的 -p 是带值字符串参数，仅 stream-json 模式支持从 stdin 读取用户输入。
    payload_bytes = (
        json.dumps(
            {"event": "user", "message": {"content": combined}},
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")

    cmd = [
        AGY_BIN,
        "-p=",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--sandbox",
        "--mode",
        "plan",
        "--disable-slash-commands",
        "--print-timeout",
        f"{TIMEOUT_SEC}s",
    ]
    env = os.environ.copy()
    env.setdefault("PATH", f"{os.path.expanduser('~/.local/bin')}:/usr/local/bin:/usr/bin:/bin")

    proc = subprocess.Popen(
        cmd,
        cwd=WORKDIR,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    stdout_overflow = [False]
    stderr_overflow = [False]

    def _feed_stdin() -> None:
        try:
            if proc.stdin is not None:
                proc.stdin.write(payload_bytes)
                proc.stdin.flush()
        except OSError:
            pass
        finally:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

    t_in = threading.Thread(target=_feed_stdin, daemon=True)
    t_out = threading.Thread(target=_read_bounded_stream, args=(proc.stdout, MAX_OUTPUT_BYTES, stdout_chunks, stdout_overflow), daemon=True)
    t_err = threading.Thread(target=_read_bounded_stream, args=(proc.stderr, 262_144, stderr_chunks, stderr_overflow), daemon=True)
    t_in.start()
    t_out.start()
    t_err.start()

    try:
        returncode = proc.wait(timeout=TIMEOUT_SEC + 15)
    except subprocess.TimeoutExpired:
        pg_clean = _kill_process_group(proc)
        t_in.join(timeout=2.0)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        if not pg_clean or t_in.is_alive() or t_out.is_alive() or t_err.is_alive():
            raise RuntimeError("agy timed out and process group or I/O threads did not exit cleanly")
        raise TimeoutError("agy diagnosis timed out")

    t_in.join(timeout=2.0)
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    # 无论正常退出还是线程挂起，必须确认整个 CLI 进程组与 stdin/stdout/stderr 线程全部结束
    pg_clean = _kill_process_group(proc)
    if t_in.is_alive():
        t_in.join(timeout=1.0)
    if t_out.is_alive():
        t_out.join(timeout=1.0)
    if t_err.is_alive():
        t_err.join(timeout=1.0)
    if not pg_clean or t_in.is_alive() or t_out.is_alive() or t_err.is_alive():
        raise RuntimeError("agy process group or I/O threads did not exit cleanly")

    if stdout_overflow[0]:
        raise RuntimeError("agy output exceeded size limit")

    raw_out = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    raw_err = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
    if returncode != 0:
        if raw_err:
            logger.warning("agy stderr (rc=%s): %s", returncode, raw_err[:400])
        raise RuntimeError(f"agy exited with non-zero status ({returncode})")
    if not raw_out.strip():
        if raw_err:
            logger.warning("agy empty stdout, stderr: %s", raw_err[:400])
        raise RuntimeError("agy returned empty output")
    return _parse_agy_stream_output(raw_out)


class _DeadlineReader:
    """Wrap rfile so EVERY single underlying socket read enforces the same monotonic absolute deadline."""

    def __init__(self, raw_rfile, sock, deadline: float):
        self._rfile = raw_rfile
        self._sock = sock
        self._deadline = deadline
        self._buf = bytearray()

    def _arm_timeout(self) -> None:
        rem = self._deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("request read deadline exceeded")
        try:
            self._sock.settimeout(max(0.05, rem))
        except Exception:
            pass

    def _read_some(self, n: int) -> bytes:
        self._arm_timeout()
        fn = getattr(self._rfile, "read1", self._rfile.read)
        return fn(n)

    def readline(self, limit: int = -1) -> bytes:
        max_len = limit if (limit is not None and limit > 0) else 65536
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                take = min(nl + 1, max_len)
                out = bytes(self._buf[:take])
                del self._buf[:take]
                return out
            if len(self._buf) >= max_len:
                out = bytes(self._buf[:max_len])
                del self._buf[:max_len]
                return out
            chunk = self._read_some(min(4096, max_len - len(self._buf)))
            if not chunk:
                out = bytes(self._buf)
                self._buf.clear()
                return out
            self._buf.extend(chunk)

    def read1(self, size: int = -1) -> bytes:
        want = 65536 if (size is None or size < 0) else size
        if self._buf:
            out = bytes(self._buf[:want])
            del self._buf[:want]
            return out
        return self._read_some(want)

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunks = [bytes(self._buf)] if self._buf else []
            self._buf.clear()
            while True:
                chunk = self._read_some(65536)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)
        out = bytearray()
        if self._buf:
            take = min(size, len(self._buf))
            out.extend(self._buf[:take])
            del self._buf[:take]
        while len(out) < size:
            chunk = self._read_some(min(65536, size - len(out)))
            if not chunk:
                break
            out.extend(chunk)
        return bytes(out)

    def __getattr__(self, name: str):
        return getattr(self._rfile, name)


class BridgeHandler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        super().setup()
        self._req_deadline = time.monotonic() + READ_TIMEOUT_SEC
        self.rfile = _DeadlineReader(self.rfile, self.request, self._req_deadline)
        try:
            self.request.settimeout(READ_TIMEOUT_SEC)
        except Exception:
            pass

    def parse_request(self) -> bool:
        rem = getattr(self, "_req_deadline", time.monotonic() + READ_TIMEOUT_SEC) - time.monotonic()
        if rem <= 0:
            self.send_error(408, "request header deadline exceeded")
            return False
        try:
            self.request.settimeout(max(0.05, rem))
        except Exception:
            pass
        ok = super().parse_request()
        if ok and time.monotonic() > getattr(self, "_req_deadline", float("inf")):
            self.send_error(408, "request header deadline exceeded")
            return False
        return ok

    def log_message(self, fmt: str, *args) -> None:
        logger.info("%s - " + fmt, self.address_string(), *args)

    def _send_json(self, status: int, body: dict) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if len(raw) > MAX_OUTPUT_BYTES:
            raw = json.dumps(
                {"status": "error", "detail": "serialized response exceeds size limit"},
                ensure_ascii=False,
            ).encode("utf-8")
            status = 502
        try:
            self.request.settimeout(READ_TIMEOUT_SEC)
        except Exception:
            pass
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body_with_deadline(self, length: int, deadline: float) -> bytes:
        chunks: list[bytes] = []
        remaining_bytes = length
        read_fn = getattr(self.rfile, "read1", self.rfile.read)
        while remaining_bytes > 0:
            rem_time = deadline - time.monotonic()
            if rem_time <= 0:
                raise TimeoutError("request body read deadline exceeded")
            try:
                self.request.settimeout(max(0.05, rem_time))
            except Exception:
                pass
            chunk = read_fn(min(remaining_bytes, 65536))
            if not chunk:
                raise ValueError("unexpected EOF while reading request body")
            chunks.append(chunk)
            remaining_bytes -= len(chunk)
        return b"".join(chunks)

    def do_GET(self) -> None:
        if self.path.rstrip("/") == "/health":
            # 仅返回健康状态，不暴露宿主机可执行文件绝对路径
            self._send_json(200, {"status": "ok", "ready": Path(AGY_BIN).is_file()})
            return
        self._send_json(404, {"status": "error", "detail": "not found"})

    def do_POST(self) -> None:
        req_id = uuid.uuid4().hex[:12]
        if self.path.rstrip("/") != "/diagnose":
            self._send_json(404, {"status": "error", "detail": "not found", "request_id": req_id})
            return

        if BRIDGE_TOKEN:
            provided = (self.headers.get("X-Bridge-Token") or "").strip()
            if not provided or not hmac.compare_digest(provided, BRIDGE_TOKEN):
                self._send_json(401, {"status": "error", "detail": "unauthorized", "request_id": req_id})
                return

        # Validate Content-Length before allocating or reading
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(411, {"status": "error", "detail": "Content-Length header is required", "request_id": req_id})
            return
        try:
            length = int(raw_len.strip())
        except ValueError:
            self._send_json(400, {"status": "error", "detail": "invalid Content-Length", "request_id": req_id})
            return
        if length < 0:
            self._send_json(400, {"status": "error", "detail": "negative Content-Length", "request_id": req_id})
            return
        if length > MAX_BODY_BYTES:
            self._send_json(413, {"status": "error", "detail": f"payload exceeds {MAX_BODY_BYTES} bytes", "request_id": req_id})
            return

        # Read and validate full body under total request deadline BEFORE acquiring diagnosis slot
        read_deadline = getattr(self, "_req_deadline", time.monotonic() + READ_TIMEOUT_SEC)
        try:
            raw = self._read_body_with_deadline(length, read_deadline)
            payload = json.loads(raw.decode("utf-8"))
        except TimeoutError:
            self._send_json(408, {"status": "error", "detail": "request body read timeout", "request_id": req_id})
            return
        except Exception:
            self._send_json(400, {"status": "error", "detail": "invalid json body", "request_id": req_id})
            return

        if not isinstance(payload, dict):
            self._send_json(400, {"status": "error", "detail": "json body must be an object", "request_id": req_id})
            return

        raw_sys = payload.get("system_prompt", "")
        raw_prompt = payload.get("prompt", "")
        if raw_sys is not None and not isinstance(raw_sys, str):
            self._send_json(400, {"status": "error", "detail": "system_prompt must be a string", "request_id": req_id})
            return
        if not isinstance(raw_prompt, str) or not raw_prompt.strip():
            self._send_json(400, {"status": "error", "detail": "prompt must be a non-empty string", "request_id": req_id})
            return
        if len((raw_sys or "").encode("utf-8")) + len(raw_prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
            self._send_json(413, {"status": "error", "detail": f"prompt exceeds {MAX_PROMPT_BYTES} UTF-8 bytes", "request_id": req_id})
            return

        if not _SEMAPHORE.acquire(blocking=False):
            self._send_json(429, {"status": "error", "detail": "too many concurrent diagnosis requests", "request_id": req_id})
            return

        try:
            content = _run_agy(raw_sys or "", raw_prompt)
            self._send_json(200, {"status": "success", "content": content, "request_id": req_id})
        except TimeoutError:
            logger.warning("agy diagnosis timed out request_id=%s", req_id)
            self._send_json(504, {"status": "error", "detail": "diagnosis timed out", "request_id": req_id})
        except Exception as exc:
            # 绝不记录完整命令或提示词内容，仅输出错误类型与 request_id
            logger.error("agy diagnosis failed request_id=%s err_type=%s", req_id, type(exc).__name__)
            self._send_json(500, {"status": "error", "detail": "diagnosis failed", "request_id": req_id})
        finally:
            _SEMAPHORE.release()


class BoundedHTTPServer(HTTPServer):
    """HTTPServer with a bounded worker pool that rejects excess connections BEFORE spawning threads."""

    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, max_workers: int = MAX_WORKERS):
        super().__init__(server_address, RequestHandlerClass)
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="agy-bridge")

    def process_request(self, request, client_address) -> None:
        if not _CONN_SEMAPHORE.acquire(blocking=False):
            try:
                request.settimeout(2.0)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Connection: close\r\n\r\n"
                    b'{"status":"error","detail":"too many concurrent connections"}'
                )
            except Exception:
                pass
            finally:
                self.shutdown_request(request)
            return
        self._executor.submit(self._process_request_thread, request, client_address)

    def _process_request_thread(self, request, client_address) -> None:
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            _CONN_SEMAPHORE.release()

    def server_close(self) -> None:
        super().server_close()
        self._executor.shutdown(wait=False)


def _validate_auth_config() -> None:
    allow_unauth = os.environ.get("AGY_BRIDGE_ALLOW_UNAUTHENTICATED", "").strip().lower() in ("1", "true", "yes")
    if not BRIDGE_TOKEN and not allow_unauth:
        raise ValueError(
            "AGY_BRIDGE_TOKEN must be configured for production bridge startup "
            "(set AGY_BRIDGE_ALLOW_UNAUTHENTICATED=1 only for isolated local tests)"
        )


def main() -> None:
    global BRIDGE_TOKEN
    bind_host = _validate_loopback_host(HOST)
    allow_unauth = os.environ.get("AGY_BRIDGE_ALLOW_UNAUTHENTICATED", "").strip().lower() in ("1", "true", "yes")
    if not BRIDGE_TOKEN and not allow_unauth:
        BRIDGE_TOKEN = _load_bridge_token(auto_create=True)
    _validate_auth_config()
    server = BoundedHTTPServer((bind_host, PORT), BridgeHandler, max_workers=MAX_WORKERS)
    logger.info("Starting Antigravity read-only bridge on http://%s:%d (max_workers=%d, auth=%s)", bind_host, PORT, MAX_WORKERS, bool(BRIDGE_TOKEN))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
