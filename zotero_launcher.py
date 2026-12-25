import ctypes
from ctypes import wintypes
from pathlib import Path
import subprocess
import time

class ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]

def zotero_running(pid=None):
    """Fail closed on snapshot errors. Do not start a second instance."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    for function in (k.Process32FirstW, k.Process32NextW):
        function.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
        function.restype = wintypes.BOOL
    snapshot = k.CreateToolhelp32Snapshot(2, 0)
    if snapshot in (None, 0, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        if not k.Process32FirstW(snapshot, ctypes.byref(entry)):
            raise ctypes.WinError(ctypes.get_last_error())
        while True:
            if entry.szExeFile.casefold() == "zotero.exe" and (pid is None or entry.th32ProcessID == pid):
                return True
            if not k.Process32NextW(snapshot, ctypes.byref(entry)):
                error = ctypes.get_last_error()
                if error != 18:  # ERROR_NO_MORE_FILES
                    raise ctypes.WinError(error)
                return False
    finally:
        k.CloseHandle(snapshot)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="启动本机文献库，跟随本次启动的进程退出")
    parser.add_argument("--exe", type=Path, default=Path(r"<DRIVE>\Zotero\app\Zotero_win-x64\zotero.exe"))
    parser.add_argument("--profile", type=Path, default=Path(r"<DRIVE>\Zotero\profile"))
    parser.add_argument("--datadir", type=Path, default=Path(r"<DRIVE>\Zotero\data"))
    args = parser.parse_args(argv)
    try:
        if zotero_running():
            print("Zotero 已在运行，未重复启动或接管。")
            return 0
        exe = args.exe
        if not exe.is_absolute() or exe.name.casefold() != "zotero.exe" or not exe.is_file():
            print("未找到 Zotero 程序，请检查 --exe 绝对路径。")
            return 2
        for name, path in (("profile", args.profile), ("datadir", args.datadir)):
            if not path.is_absolute() or not path.is_dir():
                print(f"目录不存在，请检查 --{name} 绝对路径。")
                return 2
        proc = subprocess.Popen([str(exe), "-profile", str(args.profile), "-datadir", str(args.datadir)],
                                cwd=str(exe.parent), creationflags=subprocess.CREATE_NO_WINDOW)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                print("Zotero 在启动确认前退出。")
                return 3
            if zotero_running(proc.pid):
                # The dashboard monitors the launcher PID. Follow only our child.
                print("已确认本次启动的 Zotero 进程。", flush=True)
                return proc.wait()
            time.sleep(0.5)
        print("15 秒内未确认 Zotero 进程，未重试或终止任何进程。")
        return 4
    except OSError as exc:
        print(f"检查或启动 Zotero 失败，系统错误码 {getattr(exc, 'winerror', None) or exc.errno}。")
        return 5


if __name__ == "__main__":
    raise SystemExit(main())
