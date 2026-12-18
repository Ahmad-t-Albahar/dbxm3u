"""Run the test suite on a hidden Windows desktop.

Creates a separate desktop with CreateDesktop, starts the tests there, waits,
then prints their output. Any window a test opens appears on that hidden
desktop, never on the user's screen, and cannot take keyboard focus from them.

Usage:
    uv run python run_hidden_desktop_tests.py              # whole suite
    uv run python run_hidden_desktop_tests.py test_main_window_hidden
Exit code is the test run's exit code.
"""
import ctypes
import msvcrt
import os
import subprocess
import sys
import tempfile
import uuid
from ctypes import wintypes

TIMEOUT_SECONDS = 300

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

GENERIC_ALL = 0x10000000
STARTF_USESTDHANDLES = 0x00000100
CREATE_NO_WINDOW = 0x08000000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
WAIT_TIMEOUT = 0x00000102


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD), ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


user32.CreateDesktopW.restype = wintypes.HANDLE
user32.CreateDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
                                  wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
user32.CloseDesktop.argtypes = [wintypes.HANDLE]
kernel32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                                    wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                    ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION)]
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def inheritable_handle(fd):
    handle = msvcrt.get_osfhandle(fd)
    os.set_handle_inheritable(handle, True)
    return handle


def main(argv):
    project_dir = os.path.dirname(os.path.abspath(__file__))
    test_args = ["-v", *argv] if argv else ["discover", "-v", "-s", project_dir, "-p", "test_*.py"]
    cmdline = subprocess.list2cmdline([sys.executable, "-m", "unittest", *test_args])

    desktop_name = f"dbxm3u-tests-{uuid.uuid4().hex[:8]}"
    hdesk = user32.CreateDesktopW(desktop_name, None, None, 0, GENERIC_ALL, None)
    if not hdesk:
        raise ctypes.WinError(ctypes.get_last_error())

    log_fd, log_path = tempfile.mkstemp(prefix="dbxm3u-tests-", suffix=".log")
    null_fd = os.open(os.devnull, os.O_RDONLY)
    try:
        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(si)
        si.lpDesktop = f"WinSta0\\{desktop_name}"
        si.dwFlags = STARTF_USESTDHANDLES
        si.hStdInput = inheritable_handle(null_fd)
        si.hStdOutput = inheritable_handle(log_fd)
        si.hStdError = si.hStdOutput
        pi = PROCESS_INFORMATION()

        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        env_block = "".join(f"{k}={v}\0" for k, v in env.items()) + "\0"
        env_buf = ctypes.create_unicode_buffer(env_block, len(env_block))

        print(f"Running tests on hidden desktop {desktop_name} ...", flush=True)
        ok = kernel32.CreateProcessW(None, ctypes.create_unicode_buffer(cmdline), None, None, True,
                                     CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT, env_buf,
                                     project_dir, ctypes.byref(si), ctypes.byref(pi))
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if kernel32.WaitForSingleObject(pi.hProcess, TIMEOUT_SECONDS * 1000) == WAIT_TIMEOUT:
                kernel32.TerminateProcess(pi.hProcess, 1)
                kernel32.WaitForSingleObject(pi.hProcess, 10000)
                print(f"TIMED OUT after {TIMEOUT_SECONDS} seconds; test process stopped.", flush=True)
            code = wintypes.DWORD()
            kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
        finally:
            kernel32.CloseHandle(pi.hThread)
            kernel32.CloseHandle(pi.hProcess)
    finally:
        os.close(null_fd)
        os.close(log_fd)
        user32.CloseDesktop(hdesk)

    with open(log_path, encoding="utf-8", errors="replace") as f:
        sys.stdout.write(f.read())
    os.remove(log_path)
    print(f"Exit code: {code.value}")
    return code.value


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
