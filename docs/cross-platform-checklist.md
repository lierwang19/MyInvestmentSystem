# 跨平台工程检查清单（Linux / Windows / macOS）

> 本文档定位为**工程检查清单（Checklist）**而非无条件一刀切的教条；每一条均标明适用边界与本项目（Workstation Docker + Windows/macOS PyInstaller 桌面端）的核查要点。

---

## 1. 目录与路径分层

- [ ] **按逻辑拆分目录，而非强制物理合并**：明确区分安装目录、只读打包资源目录（如 `sys._MEIPASS` / `.app/Contents/Resources`）、当前工作目录（`cwd`）与可写用户目录（持久数据、配置、缓存、日志）。
- [ ] **遵循平台目录规范**：配置、缓存、持久数据不必共用同一物理目录（Linux XDG / macOS `~/Library/Application Support` & `Caches` / Windows `LOCALAPPDATA`，或显式约定的便携模式目录）。
- [ ] **集中管理路径定位**：`__file__` 可在统一路径定位层使用；业务代码禁止依赖固定相对层级（如 `Path(__file__).parents[2] / "data"`），也不得将只读脚本/资源与可写数据混在同一个根下。
- [ ] **只读安装目录兼容**：安装到 `C:\Program Files`、`/Applications/*.app` 等只读目录时，程序不得向安装目录写入数据、锁文件、日志或临时文件；PyInstaller 单文件临时解压目录绝不用于持久数据。
- [ ] **特殊路径验证**：安装路径与数据路径包含**中文字符、空格**或较长路径时，启动、日志、SQLite 打开、子进程调用与静态资源加载均正常。

---

## 2. 进程模型与子进程入口

- [ ] **函数优先，隔离显式化**：能用库/函数调用的逻辑优先直接调用；确需进程隔离（内存回收、崩溃隔离、独立超时/取消）时，统一走显式启动契约（子命令入口、`python -m package.worker` 或独立辅助可执行文件），避免业务代码到处拼接 `.py` 路径。
- [ ] **冻结态 `sys.executable` 契约**：冻结后的 `sys.executable` 指向应用自身而非 Python 解释器。禁止在业务代码里假设可执行任意 `-c` / `-m` / `.py` 脚本，除非启动器显式分发并校验脚本路径边界。
- [ ] **`multiprocessing` 安全启动**：如使用 `multiprocessing`，入口必须具备 `if __name__ == "__main__":` 保护并尽早调用 `multiprocessing.freeze_support()`，防止冻结态递归启动。
- [ ] **无控制台（GUI）模式兜底**：PyInstaller `console=False` 下 `sys.stdout` / `sys.stderr` 可能为 `None`，主进程与子命令入口均需重定向到日志或 `os.devnull`（避免 `.isatty()` / `.write()` 崩溃）；Windows 启动后台子进程按需设置 `CREATE_NO_WINDOW` 避免黑窗闪烁。

---

## 3. 平台差异隔离（按职责拆分）

- [ ] **按职责拆分适配模块**：避免把所有 OS 差异塞进单个巨型文件，按文件锁/原子写、进程生命周期、桌面原生交互等职责分别封装。
- [ ] **业务层不直接绑定单平台原语**：避免在通用业务模块直接导入或调用 `fcntl`、`os.killpg`、`os.getuid`、`O_DIRECTORY`/`dir_fd`、`inotify`、`os.startfile`、`msvcrt`、`ctypes.windll` 等。
- [ ] **外部命令契约化**：`ssh`、`curl`、`osascript`、`zenity`/`kdialog`、`powershell` 等并非绝对禁止，但必须明确**依赖发现、能力/版本检测、参数契约、超时与降级提示**。
- [ ] **原子替换边界清晰**：
  - 临时文件与目标文件必须在**同一文件系统**（通常同目录），再调用 `os.replace()`。
  - `os.replace()` 不等于断电持久性；关键状态/数据文件需显式 `fsync()`（POSIX 关键场景按需 `fsync` 父目录）。
  - Windows 因杀毒/索引/并发读句柄触发 `PermissionError` 时，仅做**带上限的短重试**；不得吞掉永久权限错误，也不得在 POSIX 上用拷贝回退弱化 fail-closed 语义。
- [ ] **进程树终止语义明确**：
  - Unix 需先建独立进程组（`start_new_session=True` / `setpgid`）再调用 `os.killpg()`。
  - Windows 优先使用 Job Object（`KILL_ON_JOB_CLOSE`），64 位下显式声明 `ctypes` 的 `argtypes`/`restype` 并确认子进程正确纳管；`taskkill /T /F` 仅作尽力清理，不视为等价保证。

---

## 4. 编码、文本、CSV、SQLite、文件名与时区

- [ ] **显式声明编码（不要一律强行 UTF-8）**：
  - 项目自有文本文件与可控 Python 子进程（配合 `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8`）统一使用 UTF-8。
  - 外部系统命令可能输出本地代码页（如 Windows GBK / OEM）；调用方指定 `encoding="utf-8"` 不会改变生产方编码，须按生产方实际编码解码，或显式要求工具输出 UTF-8（必要时 `errors="replace"`）。
- [ ] **CSV 与 BOM 按消费方决定**：
  - Python `csv` 读写打开文件对象必须传 `newline=""`。
  - 是否带 UTF-8 BOM 取决于消费方：Windows PowerShell 5.1 含中文 `.ps1` 常需 UTF-8 BOM，PowerShell 7 一般无需；**`.bat` / `.cmd` 不得强制加 UTF-8 BOM（可能破坏首条命令）**；Inno Setup `.iss` 按编译器版本要求处理；给 Excel 直接打开的中文 CSV 可按需使用 `utf-8-sig`。
- [ ] **SQLite 路径、只读模式与连接生命周期**：
  - 本地路径构造只读 URI 时使用 `Path(p).resolve().as_uri() + "?mode=ro"` 且**必须传 `uri=True`**（确保空格、中文、`#`、`?`、`%` 正确转义）；Windows UNC 路径需单独验证。
  - 明确区分事务与关闭：`contextlib.closing(conn)` **只关闭连接、不提交事务**；`with conn:` **只提交/回滚事务、不关闭连接**。两者需按需组合或用 `try/finally` 确保关闭。
  - Windows 下未启用删除共享（delete sharing）的未关闭句柄会阻止删除或替换 `.db` / `-wal` / `-shm` 文件；恢复、重建、测试清理前务必关闭全部 SQLite 连接。
- [ ] **文件名与文件系统兼容性**：
  - 过滤非法字符（Windows `<>:"/\|?*` 及 ASCII 控制字符 `0x00–0x1F`）。
  - 规避 Windows **保留设备名**（`CON`、`PRN`、`AUX`、`NUL`、`COM1–9`、`LPT1–9`，含带扩展名形式如 `NUL.csv`）。
  - 去除**尾随点号与尾随空格**，控制文件名及总路径长度。
  - 兼顾 Windows NTFS 与 macOS 默认 APFS 的**大小写不敏感**重名冲突，以及 macOS 的 **Unicode 规范化（NFC/NFD）**差异。
- [ ] **时区处理**：
  - 业务日期与时间统一使用 `zoneinfo.ZoneInfo`；引入 `tzdata` 作为系统时区库缺失时的后备，并在打包配置中显式收集。
  - **不能依赖 `TZ` 环境变量获得跨平台一致的 IANA 时区行为**（Windows CRT 与 POSIX IANA 语义不一致；POSIX 进程内修改 `TZ` 后若需影响 `localtime()` 须调用 `time.tzset()`，Windows 无此函数）。

---

## 5. 本地回环网络、代理与安全边界

- [ ] **本地回环显式绕过代理**：应用内部访问 `127.0.0.1`、`localhost`、`::1` 必须绕过系统代理，并按各自 HTTP 客户端库分别配置（如 `urllib` 使用 `ProxyHandler({})`、`requests` / `httpx` 使用 `trust_env=False` 或显式 `proxies`）。
- [ ] **默认回环绑定与访问控制**：单机/桌面默认仅监听 `127.0.0.1`；开放局域网或外部访问时必须启用显式认证（如管理员令牌），禁止在非回环监听下默认放行无鉴权特权操作。
- [ ] **Origin / CORS 与端口兼容**：校验 `CORS` / `Origin` 时兼容自定义端口（如 `MIS_PORT`）；端口冲突时在所有平台（含 Windows/macOS 无控制台 GUI）弹出清晰错误提示，禁止静默退出。
- [ ] **单实例与退出清理**：桌面端具备单实例互斥锁（重复启动时唤起已有页面）；退出时优雅停止 Web 服务与后台 worker，并确认无残留孤儿进程。

---

## 6. Web 壳桌面端缓存与反向代理一致性

- [ ] **入口 HTML 缓存策略适度**：`index.html` 通常使用 `Cache-Control: no-cache` 配合校验器（`ETag` / `Last-Modified`）即可；仅当明确需要禁止落盘存储时才使用 `no-store`，避免机械堆砌冗余指令。
- [ ] **静态资源集合一致性**：带内容哈希的资源（`/assets/*`）可长期 `immutable` 缓存；覆盖安装时清理旧的打包前端产物目录，防止新旧 chunk 混杂；若引入 Service Worker，需同步设计更新与淘汰机制。
- [ ] **分包加载失败兜底**：动态分包失败未必是 404（也可能是网络中断、MIME 错误或缓存损坏）。单次自动刷新仅作兜底（按构建入口标识防死循环），并尽量避免在用户正在编辑表单/上传文件时静默刷新丢失输入。
- [ ] **内置静态服务与 Nginx 行为对齐**：核对上传大小限制、长任务超时、SSE/流式响应无缓冲、Gzip 压缩、SPA fallback 路由以及静态文件 MIME 类型（特别注意 Windows 注册表异常可能导致 `.js`/`.mjs` 返回 `text/plain`）。

---

## 7. 依赖打包、平台基线与签名分发

- [ ] **最低支持基线明确**：记录最低支持的 OS 版本与 CPU 架构（如 Windows x64、macOS arm64/x64 与 `LSMinimumSystemVersion`），以及 Linux 分发时的 **glibc 基线**。
- [ ] **依赖与原生扩展完整打入**：对比服务端容器与桌面打包依赖清单；对含原生库或数据文件的包（如 `tzdata`、`certifi`、`curl_cffi`、`onnxruntime`、`rapidocr_onnxruntime`、`akshare`、`exchange_calendars`、`lxml` 等）核实动态库与资源文件完整收集，**关键依赖收集失败不得静默忽略**。
- [ ] **运行态默认行为与工作站一致**：逐项核对环境变量、定时调度器、后台 worker、自动备份开关、种子文件与只读默认配置；若有刻意差异（如无本地 GPU 模型、无 Linux systemd），应在界面与文档中给出明确提示而非隐式报错。
- [ ] **签名与公证**：规划 macOS 代码签名与公证（未公证阶段确认 ad-hoc 签名完整并提供 Gatekeeper 说明）以及 Windows 代码签名（说明 SmartScreen 提示）。

---

## 8. 三端 CI、升级迁移与干净机器验证

- [ ] **Runner 版本策略可控**：固定受支持 OS 版本 + 跟踪退役公告 + 定期/附加 `*-latest` 兼容性检查，与直接使用 `*-latest` 各有利弊，应显式权衡（注意固定 OS 标签也不等于镜像完全可复现）。
- [ ] **分层校验 + 产物冒烟**：常规提交跑单测与静态检查；打包/发版前**必须在各目标平台实测实际产物的启动、健康检查、关键模块导入、代表性 API 与优雅退出**，不以“打包命令退出码为 0”代替运行验证。
- [ ] **升级、迁移与回滚**：覆盖安装/卸载不得删除用户数据与配置；数据库 schema 迁移需幂等且升级前有备份手段；保留失败回滚说明。
- [ ] **干净机器端到端验证**：在无 Python / Node / Git / 开发环境变量的干净机器上完成：**安装 → 首次启动 → 核心业务链路 → 覆盖升级 → 退出无残留 → 卸载**（覆盖中文/空格路径与只读安装目录）。

---

## 9. 技术栈选型参考（建议，非强制规范）

- Go / Rust 单二进制并非天然零外部依赖（仍可能涉及 CGo、glibc 或系统动态库）；Tauri 仍依赖系统 WebView 与各平台安装包体系。
- Docker 适合服务端与标准化部署，但在桌面工作站上仍需权衡运行时安装、卷挂载、权限与维护成本。
- Python 除“单入口本地服务 + 前端 SPA”外，亦可采用原生 GUI（如 Qt 等）。**“单入口服务 + SPA + 可选重依赖降级”是本项目的既定架构约定**，不泛化为所有项目的唯一最佳实践。
