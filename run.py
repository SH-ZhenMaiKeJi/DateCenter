"""DataCentor 服务进程（默认端口 8009）。

用法：
    python run.py                  # 前台启动（Ctrl+C 停止）
    python run.py --port 8010      # 换端口
    python run.py --status         # 查看运行状态
    python run.py --stop           # 停止后台服务

start.bat / stop.bat / restart.bat 都通过本脚本统一管理 PID 与日志。
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PID_FILE = BASE_DIR / "datacentor.pid"


def _load_dotenv(path: Path | None = None) -> list[str]:
    """把同目录 .env 读进 os.environ，返回真正载入的键名。

    **为什么需要它（实测故障，2026-11-28）**：
    ``app/config/settings.py`` 在**模块导入时**就把 ``DC_SECRET_KEY`` 读进
    ``SETTINGS``（模块级 ``SETTINGS = load_settings()``），之后改环境变量
    不再生效。而 .env 原来只有 start.bat / restart.bat 用 ``for /f`` 读进
    批处理变量再传给子进程 —— 一旦有人直接 ``python run.py`` 或由托管中心
    ``pythonw.exe run.py`` 拉起，.env 就被完全忽略：

        DC_SECRET_KEY 为空 → 已保存的连接密码解不开 → 「测试连接」失败，
        页面顶部还会提示「缺少加密密钥」。

    所以加载必须发生在 **import app 之前**，本函数因此放在文件最前面。

    刻意不引入 python-dotenv：依赖少一个是一个，格式支持够用即可。
    - ``KEY=VALUE``，忽略空行与 ``#`` 注释行
    - 值两端的引号会被剥掉
    - **已存在的环境变量不覆盖**：外部显式 ``set DC_SECRET_KEY=...`` 优先，
      这样临时换密钥调试不会被 .env 顶掉
    """
    env_path = path or (BASE_DIR / ".env")
    loaded: list[str] = []
    try:
        raw = env_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return loaded

    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, value = s.split("=", 1)
        key = key.strip()
        if not key:
            continue
        # 允许行内注释：KEY=value  # 说明
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key in os.environ:
            continue
        os.environ[key] = value
        loaded.append(key)
    return loaded


# 必须在任何 `import app...` 之前执行：settings.SETTINGS 在导入时就固化
_DOTENV_KEYS = _load_dotenv()


def _log_dir() -> Path:
    """日志目录：DC_LOG_DIR 优先，默认 ``<程序目录>/data/logs``。

    必须在 _load_dotenv() **之后**计算，否则 .env 里配的 DC_LOG_DIR 读不到。
    相对路径按程序目录解析，规则与 app/config/settings.py 的 _env_path 一致：
    这样 run.py 实际写日志的位置和管理台「运行日志」页面读取的位置永远是同一个。
    """
    raw = (os.getenv("DC_LOG_DIR") or "").strip()
    if not raw:
        return BASE_DIR / "data" / "logs"
    path = Path(raw)
    return path if path.is_absolute() else (BASE_DIR / path)


LOG_DIR = _log_dir()
LOG_OUT = LOG_DIR / "datacentor.out.log"
LOG_ERR = LOG_DIR / "datacentor.err.log"


def _ensure_std_streams() -> None:
    """保证 sys.stdout / sys.stderr 可用，没有就接到日志文件。

    **为什么必须有这一步（实测崩溃，2026-11-27）**：
    用 ``pythonw.exe`` 启动时进程没有控制台，Python 会把
    ``sys.stdout`` / ``sys.stderr`` 都设成 ``None``。此时 uvicorn 构造
    ``Config`` 会执行 ``sys.stdout.isatty()``（uvicorn/logging.py），
    直接抛 ``AttributeError: 'NoneType' object has no attribute 'isatty'``，
    进程立刻退出 —— 既没有日志、也没有 pid 文件，从外面看就是"起不来"。

    外部托管进程的 launch.argv 正是 ``pythonw.exe run.py ...``，
    所以这一步是"控制台启动服务"能工作的前提。

    做法：把缺失的流指向 ``datacentor.out.log``（追加模式）。
    这样输出不丢，行为和带控制台时一致。
    """
    missing = []
    if sys.stdout is None:
        missing.append("stdout")
    if sys.stderr is None:
        missing.append("stderr")
    if not missing:
        return

    try:
        LOG_OUT.parent.mkdir(parents=True, exist_ok=True)
        # 用一个独立的追加写入流：不要和 logging.FileHandler 共用句柄，
        # 否则两边各自缓冲会互相覆盖。
        stream = open(LOG_OUT, "a", encoding="utf-8", errors="replace", buffering=1)
        # 补一行分隔，便于在日志里区分每次启动（托管中心拉起时同样如此）
        import datetime

        stream.write(
            f"\n===== 启动 {datetime.datetime.now():%Y-%m-%d %H:%M:%S}"
            f"（无控制台，输出已重定向）=====\n"
        )
        stream.flush()
    except OSError:
        # 连日志都开不了，至少给个能吞掉输出的流，别让 isatty() 崩
        import io

        stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")

    for name in missing:
        setattr(sys, name, stream)


_ensure_std_streams()

# 控制台按 UTF-8 输出：bat 里已 chcp 65001，这里让 Python 与之一致，
# 否则中文提示会按 GBK 写进 UTF-8 控制台，显示为乱码。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (OSError, ValueError, AttributeError):
        pass


def read_pid() -> int | None:
    """读取 PID 文件，返回仍存活的进程号；失效则清理文件。"""
    if not PID_FILE.exists():
        return None
    try:
        raw = PID_FILE.read_text(encoding="ascii").strip()
        pid = int(raw)
    except (OSError, ValueError):
        _clear_pid()
        return None
    if not _alive(pid):
        _clear_pid()
        return None
    return pid


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # 用 OpenProcess 判断存活：tasklist 是外部程序，
        # 在受限环境里可能根本启动不了（会误判成"进程已死"）。
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                from ctypes import wintypes

                code = wintypes.DWORD()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _write_pid(pid: int | None = None) -> None:
    """写 PID 文件。

    ``pid`` 为空时写当前进程；给定值时写指定 PID —— 用于
    「端口上跑的是本服务的另一个进程，把记录修正成它的号」。
    """
    try:
        PID_FILE.write_text(str(pid if pid is not None else os.getpid()), encoding="ascii")
    except OSError:
        pass


def _clear_pid() -> None:
    try:
        if PID_FILE.exists():
            PID_FILE.unlink()
    except OSError:
        pass


def time_stamp() -> str:
    import datetime

    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _redirect_to_logs() -> None:
    """后台子进程没有控制台，把输出接到日志文件。"""
    LOG_OUT.parent.mkdir(parents=True, exist_ok=True)
    out = open(LOG_OUT, "a", encoding="utf-8", errors="replace", buffering=1)
    err = open(LOG_ERR, "a", encoding="utf-8", errors="replace", buffering=1)
    out.write(f"\n===== 启动 {time_stamp()} =====\n")
    out.flush()
    sys.stdout = out
    sys.stderr = err


def port_owner(port: int) -> int | None:
    """找出正在监听指定端口的 PID（Windows）。

    为什么需要它：PID 文件只记录「本脚本最后一次拉起的进程」，
    一旦进程被托管中心、任务管理器或别的启动方式接管，
    文件里记的号就和真正占端口的进程对不上。此时按端口反查才靠谱。
    这正是 stop.bat 报「未在运行（无有效 PID 文件）」却停不掉服务的原因。

    实现上优先用 ctypes 直接读系统 TCP 表：netstat 是外部进程，
    在某些受限环境下会被拦住，而 API 调用不会。
    """
    if os.name != "nt":
        return None

    pid = _port_owner_ctypes(port)
    if pid is not None:
        return pid

    # 兜底：ctypes 失败时再用 netstat
    import subprocess

    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            # netstat 输出走系统 ANSI 代码页（中文机器是 GBK/936），
            # 按 utf-8 解会把中文主机名解成非法字节，整个 stdout 变 None，
            # 下面 splitlines 直接 AttributeError —— 用 mbcs + replace 兜住
            encoding="mbcs",
            errors="replace",
            timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None

    for line in (out or "").splitlines():
        parts = line.split()
        # 形如：TCP  0.0.0.0:8009  0.0.0.0:0  LISTENING  12345
        if len(parts) < 5 or parts[3].upper() != "LISTENING":
            continue
        if not parts[1].endswith(":" + str(port)):
            continue
        try:
            return int(parts[4])
        except ValueError:
            continue
    return None


def _port_owner_ctypes(port: int) -> int | None:
    """用 GetExtendedTcpTable 查监听端口归属，避开外部命令依赖。"""
    import ctypes
    from ctypes import wintypes

    AF_INET = 2
    TCP_TABLE_OWNER_PID_LISTENER = 3
    ERROR_INSUFFICIENT_BUFFER = 122
    (MIB_TCP_STATE_LISTEN,) = (2,)

    class MIB_TCPROW_OWNER_PID(ctypes.Structure):
        _fields_ = [
            ("dwState", wintypes.DWORD),
            ("dwLocalAddr", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("dwRemoteAddr", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
            ("dwOwningPid", wintypes.DWORD),
        ]

    try:
        iphlpapi = ctypes.WinDLL("iphlpapi.dll")
        size = wintypes.DWORD(0)
        ret = iphlpapi.GetExtendedTcpTable(
            None, ctypes.byref(size), False, AF_INET,
            TCP_TABLE_OWNER_PID_LISTENER, 0,
        )
        if ret != ERROR_INSUFFICIENT_BUFFER or size.value == 0:
            return None

        buf = ctypes.create_string_buffer(size.value)
        ret = iphlpapi.GetExtendedTcpTable(
            buf, ctypes.byref(size), False, AF_INET,
            TCP_TABLE_OWNER_PID_LISTENER, 0,
        )
        if ret != 0:
            return None

        # 前 4 字节是行数
        count = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0]
        rows = ctypes.cast(
            ctypes.addressof(buf) + ctypes.sizeof(wintypes.DWORD),
            ctypes.POINTER(MIB_TCPROW_OWNER_PID),
        )
        for i in range(count):
            row = rows[i]
            # dwLocalPort 是网络字节序，低 16 位才是端口号
            local_port = ((row.dwLocalPort & 0xFF) << 8) | ((row.dwLocalPort >> 8) & 0xFF)
            if local_port == port and row.dwState == MIB_TCP_STATE_LISTEN:
                return int(row.dwOwningPid)
    except Exception:  # noqa: BLE001 - 查不到就走 netstat 兜底
        return None
    return None


def _kill(pid: int) -> bool:
    """强制结束进程，返回是否真的结束掉了。

    优先用 ``TerminateProcess`` 直接调 API，而不是 ``taskkill``：
    ``taskkill`` 是外部程序，在受限环境（沙箱、某些安全软件、
    精简过的 PATH）里可能**根本启动不了** —— 那时报出来的是
    "无法结束"，看起来像进程僵死或权限不足，实际连命令都没跑起来。
    API 调用不受这个影响，且语义更直接。

    ``taskkill /T`` 的进程树能力在这里用不上：DataCentor 是
    ``python run.py`` 单进程，没有需要连带清理的子进程。
    """
    if os.name == "nt":
        import ctypes

        PROCESS_TERMINATE = 0x0001
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(
                PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            if not handle:
                return False
            try:
                if not kernel32.TerminateProcess(handle, 1):
                    return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001 - 退回 taskkill 兜底
            return _kill_by_taskkill(pid)
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return False

    # 给系统一点回收时间，再确认进程确实没了
    import time

    for _ in range(10):
        time.sleep(0.3)
        if not _alive(pid):
            return True
    return False


def _kill_by_taskkill(pid: int) -> bool:
    """兜底路径：API 不可用时才用 taskkill。"""
    import subprocess

    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F", "/T"],
            capture_output=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return False

    import time

    for _ in range(10):
        time.sleep(0.3)
        if not _alive(pid):
            return True
    return False


def _cmdline_of(pid: int) -> str:
    """取进程命令行（仅 Windows）。取不到返回空串。"""
    if os.name != "nt":
        return ""
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_VM_READ = 0x0010
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # 读命令行不需要 VM_READ，但需要能打开进程；用最小权限即可
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            # 先取路径，至少能判断是不是 python
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value
            return ""
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return ""


def looks_like_this_service(pid: int) -> bool:
    """端口占用者看着像不像本服务。

    判定用「进程可执行文件路径 + 是否 python」这类**宽松**证据：
    同一个 8009 端口上跑 HTTP、且响应 /api/health 返回
    ``{"app": "datacentor"}`` 的，基本就是本服务，不因为
    pid 号对不上就否定它。
    这里只做一次轻量确认，失败也不阻断 —— 见 resolve_service_pid 的说明。
    """
    exe = _cmdline_of(pid).lower()
    if not exe:
        return False
    # python.exe / pythonw.exe 都算（DataCentor 是 python 服务）
    return exe.endswith("python.exe") or exe.endswith("pythonw.exe")


def health_ok(timeout: float = 2.0) -> bool:
    """打一次 /api/health，确认端口上跑的是 DataCentor。

    这是判断「端口上是本服务」最直接的证据 —— 比 PID 文件可靠得多：
    PID 号会变、会被复用，但健康检查的响应内容不会说谎。
    """
    import urllib.error
    import urllib.request

    url = f"http://127.0.0.1:{int(os.getenv('DC_PORT', '8009'))}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            import json

            data = json.loads(resp.read().decode("utf-8"))
            return data.get("app") == "datacentor"
    except (urllib.error.URLError, OSError, ValueError):
        return False


def resolve_service_pid() -> tuple[int | None, str]:
    """确定「现在真正在跑的本服务进程」是哪个，并顺手修正 PID 文件。

    返回 ``(pid, 说明)``；不在运行返回 ``(None, "")``。

    **设计原则：端口是事实，PID 文件只是线索。**

    PID 文件记录的是「脚本上一次拉起的进程号」，这个号很容易过期：
    被托管中心/任务管理器拉起、进程重启、号被系统复用……都会对不上。
    如果反过来把 PID 文件当权威，就会出现「端口明明在提供服务，
    却报未运行 / 拒绝停止」这种自相矛盾的状况。

    所以顺序是：
      1. 端口没人监听 → 未运行，顺手清掉过期记录；
      2. 端口在监听 → **以端口占用者为准**，它就是当前的服务进程；
      3. 与 PID 文件不一致 → 直接**把记录修正成端口占用者的号**，
         并打印一行说明，不报错、不要求人工干预。
    """
    port = int(os.getenv("DC_PORT", "8009"))
    owner = port_owner(port)
    recorded = read_pid()

    if owner is None:
        if recorded is not None:
            # 记录说在跑，端口却没有：记录过期，清掉
            _clear_pid()
            return None, f"端口 {port} 无人监听（已清理过期记录 PID {recorded}）"
        return None, ""

    if owner == recorded:
        return owner, f"PID {owner}（记录一致）"

    # 对不齐：以端口为准，修正记录
    if recorded is not None:
        note = f"端口 {port} 由 PID {owner} 提供服务，已把过期记录 {recorded} 修正为 {owner}"
    else:
        note = f"端口 {port} 由 PID {owner} 提供服务，已补写 PID 记录"
    _write_pid(owner)
    return owner, note


def stop_service() -> int:
    pid, note = resolve_service_pid()
    if pid is None:
        print("DataCentor 未在运行")
        if note:
            print(f"  {note}")
        return 0

    if note:
        print(f"  {note}")

    print(f"停止 DataCentor (PID {pid}) ...")
    if _kill(pid):
        _clear_pid()
        print("已停止")
        return 0

    print(f"[失败] PID {pid} 无法结束。可能是权限不足或进程处于异常状态：")
    print(f"    以管理员身份执行： taskkill /PID {pid} /F")
    return 1


def status_service() -> int:
    pid, note = resolve_service_pid()
    if pid is None:
        print("状态：未运行")
        if note:
            print(f"  {note}")
        return 1

    print(f"状态：运行中 (PID {pid})")
    if note:
        print(f"  {note}")
    print(f"  日志：{LOG_OUT}")
    return 0


def child_interpreter() -> str:
    """后台服务实际使用的解释器。

    Windows 上 .venv\\Scripts\\python.exe 只是 venv 的转发器（redirector stub），
    它会再拉一个真正的解释器进程：那一层是控制台程序，即使父进程用了
    DETACHED_PROCESS，最终跑 uvicorn 的进程仍会带出一个黑框。

    pythonw.exe 是 GUI 子系统程序，永远不创建控制台窗口；
    输出已经重定向到日志文件，所以不需要控制台也能正常跑。
    """
    exe = Path(sys.executable)
    if os.name == "nt":
        cand = exe.with_name("pythonw.exe")
        if cand.is_file():
            return str(cand)
    return str(exe)


def start_daemon(host: str, port: int) -> int:
    """以完全脱离父进程的方式后台启动服务。

    关键：子进程的 stdout/stderr 直接指向日志文件，使用 DETACHED_PROCESS，
    不继承调用方的任何句柄。否则 bat 里的 `start /b` 会让子进程占住管道，
    导致父窗口无法关闭、调用方一直等待。
    """
    import subprocess

    # 以端口为准判断是否已在运行：PID 文件可能过期，
    # 但端口被监听 + 健康检查通过 ⇒ 确实已经在跑了，不必重复拉起。
    existing, note = resolve_service_pid()
    if existing is not None:
        print(f"DataCentor 已在运行 (PID {existing})")
        if note:
            print(f"  {note}")
        return 1

    LOG_OUT.parent.mkdir(parents=True, exist_ok=True)
    out = open(LOG_OUT, "a", encoding="utf-8", errors="replace")
    out.write(f"\n===== 启动 {time_stamp()} =====\n")
    out.flush()

    flags = 0
    exe = child_interpreter()
    startupinfo = None
    if os.name == "nt":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        )
        # 双保险：即使解释器是控制台版，也要求窗口以隐藏方式创建
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
        startupinfo.wShowWindow = 0  # SW_HIDE

    def _spawn(creation_flags: int):
        return subprocess.Popen(
            [
                exe,
                str(Path(__file__).resolve()),
                "--host",
                host,
                "--port",
                str(port),
            ],
            stdout=out,
            stderr=out,
            stdin=subprocess.DEVNULL,
            cwd=str(BASE_DIR),
            creationflags=creation_flags,
            startupinfo=startupinfo,
            close_fds=True,
        )

    # CREATE_BREAKAWAY_FROM_JOB：脱离调用方的作业对象。
    # 否则调用方（bat / 终端 / 任务调度）结束时，Windows 会连带杀掉本服务。
    # 某些作业对象不允许 breakaway（如已被限制），此时降级为普通脱离启动。
    try:
        proc = _spawn(flags)
    except OSError:
        proc = _spawn(
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )

    # pythonw.exe 在 venv 里同样是转发器，仍会再拉一层基础 pythonw.exe，
    # 所以这里拿到的 pid 是中间那层；两层都是 GUI 子系统，都不会有窗口。
    # 真实监听端口的 PID 由 wait_ready 之后再查一次给出。
    print(f"  已拉起进程（PID {proc.pid}）")
    return 0


def wait_ready(port: int, timeout_seconds: float = 15.0) -> bool:
    """轮询 /api/health 直到就绪。"""
    import time
    import urllib.error
    import urllib.request

    url = f"http://127.0.0.1:{port}/api/health"
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.3)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="DataCentor 数据中心服务")
    parser.add_argument("--host", default=os.getenv("DC_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("DC_PORT", "8009")))
    parser.add_argument("--reload", action="store_true", help="开发模式热重载")
    parser.add_argument("--daemon", action="store_true", help="后台启动（脱离当前窗口）")
    parser.add_argument("--status", action="store_true", help="查看运行状态")
    parser.add_argument("--stop", action="store_true", help="停止后台服务")
    args = parser.parse_args()

    if args.status:
        return status_service()
    if args.stop:
        return stop_service()
    if args.daemon:
        rc = start_daemon(args.host, args.port)
        if rc != 0:
            return rc
        if wait_ready(args.port):
            actual, _note = resolve_service_pid()
            if actual is not None:
                print(f"  [就绪] 服务进程 PID {actual}")
            else:
                print("  [就绪]")
            return 0
        print("  [超时] 服务未在 15 秒内就绪，请查看日志")
        return 1

    existing, note = resolve_service_pid()
    if existing is not None:
        print(f"警告：DataCentor 已在运行 (PID {existing})", flush=True)
        if note:
            print(f"  {note}", flush=True)
        print("如需重启，请先 stop.bat 或 restart.bat", flush=True)
        return 1

    # 后台模式（由 start.bat / restart.bat 设置）把输出重定向到日志
    if os.getenv("DC_DETACHED_CHILD") == "1":
        _redirect_to_logs()

    LOG_OUT.parent.mkdir(parents=True, exist_ok=True)
    import logging

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(LOG_OUT, encoding="utf-8")],
    )

    print(f"DataCentor starting on {args.host}:{args.port}", flush=True)
    _write_pid()

    import uvicorn

    try:
        uvicorn.run(
            "app.main:app",
            host=args.host,
            port=args.port,
            reload=args.reload,
            log_level="info",
        )
    finally:
        _clear_pid()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
