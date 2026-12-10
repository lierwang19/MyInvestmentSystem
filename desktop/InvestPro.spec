# -*- mode: python ; coding: utf-8 -*-
import importlib.util
import sys
from pathlib import Path
from PyInstaller.utils.hooks import (
    collect_all,
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)

ROOT = Path(SPECPATH).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIN_ICON = ROOT / "desktop" / "icon.ico"
MAC_ICON = ROOT / "desktop" / "icon.icns"


def _collect_tree(src_dir: Path, dst_prefix: str, *, skip_dirs=(), skip_files=()):
    """Collect data files while skipping __pycache__, tests, lock files, and macOS ._* AppleDouble files."""
    items = []
    if not src_dir.is_dir():
        return items
    for p in sorted(src_dir.rglob("*")):
        if not p.is_file():
            continue
        name = p.name
        if name.startswith("._") or name.endswith((".pyc", ".pyo", ".lock")) or name == ".DS_Store":
            continue
        rel = p.relative_to(src_dir)
        if any(part in ("__pycache__", *skip_dirs) for part in rel.parts):
            continue
        if name in skip_files:
            continue
        dst_dir = str(Path(dst_prefix) / rel.parent).replace("\\", "/")
        items.append((str(p), dst_dir))
    return items


datas = [
    (str(ROOT / "stock_industry_base.csv"), "."),
    (str(ROOT / "desktop" / "icon.png"), "desktop"),
    (str(ROOT / "desktop" / "seed_data"), "desktop/seed_data"),
    (str(ROOT / "web" / "frontend" / "dist"), "web/frontend/dist"),
]
datas += _collect_tree(ROOT / "config", "config")
datas += _collect_tree(ROOT / "scripts", "scripts", skip_dirs=("tests",))
datas += _collect_tree(ROOT / "operations", "operations", skip_dirs=("systemd",), skip_files=("test_backup_store.py",))

hiddenimports = (
    collect_submodules("web.backend")
    + [m for m in collect_submodules("operations") if not m.endswith("test_backup_store")]
    + collect_submodules("uvicorn")
    + collect_submodules("fastapi")
    + collect_submodules("starlette")
    + collect_submodules("pydantic")
    + collect_submodules("pytdx3")
    + collect_submodules("pystray")
    + collect_submodules("apscheduler")
    + collect_submodules("pypinyin")
    + [
        "python_multipart",
        "multipart",
        "PIL",
        "PIL.Image",
        "PIL.ImageDraw",
        "PIL.PngImagePlugin",
        "PIL.IcoImagePlugin",
        "PIL.JpegImagePlugin",
        "sqlite3",
        "zoneinfo",
        "tzdata",
        "tzlocal",
        "yaml",
        "requests",
        "certifi",
        "openpyxl",
        "et_xmlfile",
        "xlrd",
        "pytz",
        "dateutil",
        "bs4",
        "soupsieve",
        "html5lib",
        "lxml",
        "pandas",
        "numpy",
        "pydantic_core",
        "anyio._backends._asyncio",
        "h11",
        "tushare",
        "simplejson",
        "websocket",
        "cv2",
        "onnxruntime",
        "pyclipper",
        "shapely",
        "curl_cffi",
        "akshare",
    ]
)
if sys.platform == "darwin":
    hiddenimports += ["AppKit", "Foundation", "objc", "PyObjCTools", "PyObjCTools.MachSignals"]

frontend_index = ROOT / "web" / "frontend" / "dist" / "index.html"
if not frontend_index.is_file():
    raise RuntimeError(f"[InvestPro.spec] Missing built frontend entrypoint: {frontend_index}")

binaries = []
_STRICT_REQUIRED_COLLECT_ALL = ("tzdata", "certifi", "pypinyin")
_FILTERED_REQUIRED_COLLECT_ALL = ("uvicorn", "pystray", "apscheduler", "exchange_calendars", "akshare")
_COLLECTED: dict[str, tuple[list, list, list]] = {}

for pkg in _STRICT_REQUIRED_COLLECT_ALL:
    if importlib.util.find_spec(pkg) is None:
        raise RuntimeError(f"[InvestPro.spec] Missing required package: {pkg!r}")
    d, b, h = collect_all(pkg, on_error="raise")
    _COLLECTED[pkg] = (d, b, h)
    datas += d
    binaries += b
    hiddenimports += h

for pkg in _FILTERED_REQUIRED_COLLECT_ALL:
    if importlib.util.find_spec(pkg) is None:
        raise RuntimeError(f"[InvestPro.spec] Missing required package: {pkg!r}")
    # These packages contain optional third-party backend/driver submodules (e.g. uvloop, mongodb, _appindicator)
    # that legitimately fail to import on target desktop OSes; validate essential collected outputs explicitly below.
    d, b, h = collect_all(pkg)
    if not h:
        raise RuntimeError(f"[InvestPro.spec] collect_all({pkg!r}) produced no submodules")
    _COLLECTED[pkg] = (d, b, h)
    datas += d
    binaries += b
    hiddenimports += h

if not any(Path(src).name == "cacert.pem" for src, _ in _COLLECTED["certifi"][0]):
    raise RuntimeError("[InvestPro.spec] certifi collection missing cacert.pem")
if not any(Path(src).name == "Shanghai" and "Asia" in dst.replace("\\", "/") for src, dst in _COLLECTED["tzdata"][0]):
    raise RuntimeError("[InvestPro.spec] tzdata collection missing Asia/Shanghai zoneinfo")
if not any(src.endswith(".json") for src, _ in _COLLECTED["pypinyin"][0]):
    raise RuntimeError("[InvestPro.spec] pypinyin collection missing JSON dictionary assets")
if not _COLLECTED["akshare"][0]:
    raise RuntimeError("[InvestPro.spec] akshare collection missing package data assets")
if sys.platform == "win32" and "pystray._win32" not in _COLLECTED["pystray"][2]:
    raise RuntimeError("[InvestPro.spec] pystray collection missing Windows backend pystray._win32")
if sys.platform == "darwin" and "pystray._darwin" not in _COLLECTED["pystray"][2]:
    raise RuntimeError("[InvestPro.spec] pystray collection missing macOS backend pystray._darwin")

if importlib.util.find_spec("rapidocr_onnxruntime") is not None:
    d, b, h = collect_all("rapidocr_onnxruntime", on_error="raise")
    if not any(src.endswith(".onnx") for src, _ in d) or not any(src.endswith(".yaml") for src, _ in d):
        raise RuntimeError("[InvestPro.spec] rapidocr_onnxruntime collection missing .onnx models or .yaml config")
    datas += d
    binaries += b
    hiddenimports += h
else:
    print("[InvestPro.spec] INFO: optional package 'rapidocr_onnxruntime' not installed, skipping")

def _is_standalone_shared_lib(path: Path) -> bool:
    """Return True for shared libraries collected by collect_dynamic_libs (excluding Python ABI extension modules)."""
    name_lower = path.name.lower()
    if name_lower.endswith((".pyd", ".abi3.so")) or ".cpython-" in name_lower:
        return False
    suffixes_lower = [s.lower() for s in path.suffixes]
    return path.suffix.lower() in (".dll", ".dylib", ".so") or ".so" in suffixes_lower


for pkg in ("onnxruntime", "curl_cffi", "py_mini_racer", "akracer"):
    spec = importlib.util.find_spec(pkg)
    if spec is None or not spec.origin:
        print(f"[InvestPro.spec] INFO: optional package {pkg!r} not installed, skipping native assets")
        continue
    d = collect_data_files(pkg)
    b = collect_dynamic_libs(pkg)
    pkg_dir = Path(spec.origin).parent
    has_shared_libs = pkg_dir.is_dir() and any(
        f.is_file() and _is_standalone_shared_lib(f)
        for f in pkg_dir.rglob("*")
    )
    if has_shared_libs and not b:
        raise RuntimeError(f"[InvestPro.spec] collect_dynamic_libs({pkg!r}) returned empty despite shared libs in {pkg_dir}")
    datas += d
    binaries += b

for dist_pkg in ("APScheduler",):
    meta = copy_metadata(dist_pkg)
    if not meta:
        raise RuntimeError(f"[InvestPro.spec] copy_metadata({dist_pkg!r}) returned empty")
    datas += meta

a = Analysis(
    [str(ROOT / "desktop" / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=list(dict.fromkeys(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib.tests", "pytest"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [("X utf8", None, "OPTION")],
    exclude_binaries=True,
    name="InvestPro",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(WIN_ICON) if (sys.platform == "win32" and WIN_ICON.is_file()) else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="InvestPro",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="InvestPro.app",
        icon=str(MAC_ICON) if MAC_ICON.is_file() else None,
        bundle_identifier="com.investpro.myinvestmentsystem",
        info_plist={
            "CFBundleName": "InvestPro",
            "CFBundleDisplayName": "InvestPro",
            "CFBundleShortVersionString": "1.0.1",
            "CFBundleVersion": "1.0.1",
            "LSMinimumSystemVersion": "13.0",
            "NSHighResolutionCapable": True,
            "LSUIElement": True,
            "NSAppleEventsUsageDescription": "InvestPro 需要调用系统文件夹选择框以选择通达信目录。",
        },
    )
