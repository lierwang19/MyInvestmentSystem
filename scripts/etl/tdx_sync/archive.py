"""Immutable official-source downloads and catalog, isolated from production DBs."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from http.client import HTTPException
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
import zipfile


PROJECT = Path(__file__).resolve().parents[3]
PRODUCTION_DBS = (PROJECT / "data/market.db", PROJECT / "data/user_data.db")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def protect_database(path):
    path = Path(path)
    for forbidden in PRODUCTION_DBS:
        if path.resolve() == forbidden.resolve():
            raise ValueError(f"Refusing production database: {path}")
        if path.exists() and forbidden.exists() and os.path.samefile(path, forbidden):
            raise ValueError(f"Refusing production database hard link: {path}")


@contextmanager
def writer_lock(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with (root / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another TDX pipeline is already running") from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def digest_file(path, algorithm="sha256"):
    digest = hashlib.new(algorithm)
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class DownloadNotReady(RuntimeError):
    pass


class ArchiveStore:
    def __init__(self, root, *, proxy=None, timeout=35, attempts=3, allow_http=False):
        if attempts < 1 or timeout <= 0:
            raise ValueError("Positive attempts and timeout required")
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        db = self.root / "catalog.sqlite"
        protect_database(db)
        self.conn = sqlite3.connect(db)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS downloads (
                source TEXT NOT NULL, source_key TEXT NOT NULL, sha256 TEXT NOT NULL,
                url TEXT NOT NULL, local_path TEXT NOT NULL, bytes INTEGER NOT NULL,
                md5 TEXT NOT NULL, etag TEXT, last_modified TEXT,
                downloaded_at TEXT NOT NULL, checked_at TEXT NOT NULL,
                PRIMARY KEY(source,source_key,sha256));
            CREATE TABLE IF NOT EXISTS current_downloads (
                source TEXT NOT NULL, source_key TEXT NOT NULL, sha256 TEXT NOT NULL,
                PRIMARY KEY(source,source_key),
                FOREIGN KEY(source,source_key,sha256) REFERENCES downloads(source,source_key,sha256));
            CREATE TABLE IF NOT EXISTS checks (
                id INTEGER PRIMARY KEY, source TEXT, source_key TEXT, url TEXT,
                checked_at TEXT NOT NULL, status TEXT NOT NULL, message TEXT);
        """)
        self.opener = build_opener(ProxyHandler({"http": proxy, "https": proxy})) if proxy else build_opener()
        self.timeout, self.attempts, self.allow_http = timeout, attempts, allow_http

    def close(self):
        self.conn.close()

    def current(self, source, key):
        row = self.conn.execute("""SELECT d.* FROM downloads d JOIN current_downloads c
            USING(source,source_key,sha256) WHERE c.source=? AND c.source_key=?""", (source, key)).fetchone()
        return dict(row) if row else None

    def available(self, source):
        return [dict(r) for r in self.conn.execute("""SELECT d.* FROM downloads d
            JOIN current_downloads c USING(source,source_key,sha256)
            WHERE c.source=? ORDER BY c.source_key""", (source,))]

    def _valid_cache(self, row):
        if not row:
            return False
        path = self.root / row["local_path"]
        return path.is_file() and path.stat().st_size == row["bytes"] and digest_file(path) == row["sha256"]

    def _check(self, source, key, url, status, message=""):
        with self.conn:
            self.conn.execute("INSERT INTO checks(source,source_key,url,checked_at,status,message) VALUES(?,?,?,?,?,?)",
                              (source, key, url, now(), status, message))

    def fetch(self, source, key, url, *, suffix=".zip", expected_md5=None,
              expected_size=None, validator=None, offline=False):
        if key in (".", "..") or not re.fullmatch(r"[a-z_]+", source) or not re.fullmatch(r"[A-Za-z0-9_.-]+", key):
            raise ValueError("Invalid archive source/key")
        if suffix not in (".zip", ".txt", ".html"):
            raise ValueError("Invalid archive suffix")
        if not url.startswith("https://") and not (self.allow_http and url.startswith("http://")):
            raise ValueError("HTTPS required")
        cached = self.current(source, key)
        valid_cache = self._valid_cache(cached)
        expected_match = (valid_cache and expected_md5 is not None and cached["md5"] == expected_md5
                          and (expected_size is None or cached["bytes"] == expected_size))
        if offline or expected_match:
            if not valid_cache or (expected_md5 is not None and not expected_match) or (expected_size is not None and cached["bytes"] != expected_size):
                raise DownloadNotReady(f"No verified matching offline archive: {source}/{key}")
            if validator:
                validator(self.root / cached["local_path"])
            self._check(source, key, url, "cached")
            return dict(cached, transfer="cached")
        headers = {"User-Agent": "MyInvestmentSystem-TDX-Validation/1", "Accept-Encoding": "identity", "Cache-Control": "no-cache"}
        if valid_cache and cached["url"] == url and (expected_md5 is None or expected_match):
            if cached["etag"]:
                headers["If-None-Match"] = cached["etag"]
            if cached["last_modified"]:
                headers["If-Modified-Since"] = cached["last_modified"]
        error = None
        for attempt in range(self.attempts):
            staging = self.root / "staging"
            staging.mkdir(exist_ok=True)
            fd, tempname = tempfile.mkstemp(prefix="download-", dir=staging)
            os.close(fd)
            temp = Path(tempname)
            try:
                try:
                    response = self.opener.open(Request(url, headers=headers), timeout=self.timeout)
                except HTTPError as exc:
                    if exc.code == 304 and valid_cache:
                        if (expected_md5 is not None and cached["md5"] != expected_md5) or (expected_size is not None and cached["bytes"] != expected_size):
                            raise ValueError("Server reports unchanged but financial manifest hash changed")
                        self._check(source, key, url, "not_modified")
                        with self.conn:
                            self.conn.execute("UPDATE downloads SET checked_at=? WHERE source=? AND source_key=? AND sha256=?",
                                              (now(), source, key, cached["sha256"]))
                        return dict(cached, transfer="not_modified")
                    if exc.code == 404:
                        raise DownloadNotReady(f"Official file not published/found: {url}") from exc
                    raise
                with response:
                    if response.status != 200:
                        raise ValueError(f"Unexpected HTTP status: {response.status}")
                    response_headers = response.headers
                    with temp.open("wb") as f:
                        while block := response.read(1024 * 1024):
                            f.write(block)
                        f.flush()
                        os.fsync(f.fileno())
                    declared = response.headers.get("Content-Length")
                    if declared is not None and temp.stat().st_size != int(declared):
                        raise ValueError("Truncated HTTP response")
                if expected_size is not None and temp.stat().st_size != expected_size:
                    raise ValueError("Financial manifest size mismatch")
                sha256, md5 = digest_file(temp), digest_file(temp, "md5")
                if expected_md5 is not None and md5 != expected_md5:
                    raise ValueError("Financial manifest MD5 mismatch")
                if suffix == ".zip":
                    with zipfile.ZipFile(temp) as archive:
                        if archive.testzip() is not None:
                            raise ValueError("ZIP CRC mismatch")
                if validator:
                    validator(temp)
                relative = Path("raw") / source / key / (sha256 + suffix)
                destination = self.root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temp, destination)
                record = dict(source=source, source_key=key, sha256=sha256, url=url,
                    local_path=str(relative), bytes=destination.stat().st_size, md5=md5,
                    etag=response_headers.get("ETag"), last_modified=response_headers.get("Last-Modified"),
                    downloaded_at=now(), checked_at=now())
                with self.conn:
                    self.conn.execute("""INSERT INTO downloads
                        (source,source_key,sha256,url,local_path,bytes,md5,etag,last_modified,downloaded_at,checked_at)
                        VALUES(:source,:source_key,:sha256,:url,:local_path,:bytes,:md5,:etag,:last_modified,:downloaded_at,:checked_at)
                        ON CONFLICT(source,source_key,sha256) DO UPDATE SET
                        checked_at=excluded.checked_at,etag=excluded.etag,last_modified=excluded.last_modified""", record)
                    self.conn.execute("""INSERT INTO current_downloads VALUES(?,?,?)
                        ON CONFLICT(source,source_key) DO UPDATE SET sha256=excluded.sha256""", (source, key, sha256))
                self._check(source, key, url, "downloaded", sha256)
                return dict(record, transfer="downloaded")
            except DownloadNotReady as exc:
                self._check(source, key, url, "not_ready", str(exc))
                raise
            except (OSError, URLError, HTTPException, ValueError, zipfile.BadZipFile) as exc:
                error = exc
                if attempt + 1 < self.attempts:
                    time.sleep(min(2 ** attempt, 4))
            finally:
                temp.unlink(missing_ok=True)
        self._check(source, key, url, "failed", str(error))
        raise RuntimeError(f"Download failed: {source}/{key}: {error}") from error


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix="report-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2, default=str)
            f.write("\n")
        os.replace(filename, path)
    finally:
        Path(filename).unlink(missing_ok=True)
