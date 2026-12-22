"""Run the existing package verifier with a genuinely non-elevated CI token.

The hosted Windows runner is often elevated. The application deliberately
refuses elevated input engines. Do not change that guard, UAC or any account.
"""
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import subprocess
import sys
import tempfile

adv = c.WinDLL("advapi32", use_last_error=True)
kernel = c.WinDLL("kernel32", use_last_error=True)
P = c.POINTER

class StartupInfo(c.Structure):
    _fields_ = [("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR),
                ("lpTitle", w.LPWSTR), ("dwX", w.DWORD), ("dwY", w.DWORD),
                ("dwXSize", w.DWORD), ("dwYSize", w.DWORD), ("dwXCountChars", w.DWORD),
                ("dwYCountChars", w.DWORD), ("dwFillAttribute", w.DWORD), ("dwFlags", w.DWORD),
                ("wShowWindow", w.WORD), ("cbReserved2", w.WORD), ("lpReserved2", P(w.BYTE)),
                ("hStdInput", w.HANDLE), ("hStdOutput", w.HANDLE), ("hStdError", w.HANDLE)]

class ProcessInfo(c.Structure):
    _fields_ = [("hProcess", w.HANDLE), ("hThread", w.HANDLE),
                ("dwProcessId", w.DWORD), ("dwThreadId", w.DWORD)]

def api(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.restype, fn.argtypes = result, args
    return fn

open_token = api(adv, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, P(w.HANDLE))
get_token = api(adv, "GetTokenInformation", w.BOOL, w.HANDLE, w.DWORD, w.LPVOID, w.DWORD, P(w.DWORD))
restrict = api(adv, "CreateRestrictedToken", w.BOOL, w.HANDLE, w.DWORD, w.DWORD, w.LPVOID,
               w.DWORD, w.LPVOID, w.DWORD, w.LPVOID, P(w.HANDLE))
launch = api(adv, "CreateProcessAsUserW", w.BOOL, w.HANDLE, w.LPCWSTR, w.LPWSTR,
             w.LPVOID, w.LPVOID, w.BOOL, w.DWORD, w.LPVOID, w.LPCWSTR, P(StartupInfo), P(ProcessInfo))
current = api(kernel, "GetCurrentProcess", w.HANDLE)
close = api(kernel, "CloseHandle", w.BOOL, w.HANDLE)
wait = api(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
exit_code = api(kernel, "GetExitCodeProcess", w.BOOL, w.HANDLE, P(w.DWORD))
terminate = api(kernel, "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)


def check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


def elevated(token):
    state, length = w.DWORD(), w.DWORD()
    check(get_token(token, 20, c.byref(state), c.sizeof(state), c.byref(length)))  # TokenElevation
    return bool(state.value)


def verify(args):
    return subprocess.call([sys.executable, "-X", "utf8", "-B", str(Path(__file__).with_name("verify.py")), *args])


def main():
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("CI-only verifier; use verify.py directly on a standard desktop account")
    args = sys.argv[1:]
    token = w.HANDLE()
    check(open_token(current(), 0x000B, c.byref(token)))  # query, duplicate, assign-primary
    try:
        is_elevated = elevated(token)
        if args and args[0] == "--child":
            if is_elevated:
                raise RuntimeError("Child is still elevated; refusing to test")
            with open(args[1], "w", encoding="utf-8") as log:
                print("Verified child TokenElevation=0", file=log, flush=True)
                return subprocess.call([sys.executable, "-X", "utf8", "-B", str(Path(__file__).with_name("verify.py")), *args[2:]], stdout=log, stderr=subprocess.STDOUT)
        print("Hosted runner TokenElevation:", int(is_elevated), flush=True)
        if not is_elevated:
            return verify(args)
        restricted = w.HANDLE()
        # LUA_TOKEN | DISABLE_MAX_PRIVILEGE. No new login or account.
        check(restrict(token, 0x5, 0, None, 0, None, 0, None, c.byref(restricted)))
        try:
            if elevated(restricted):
                raise RuntimeError("Restricted token is still elevated; refusing to test")
            with tempfile.TemporaryDirectory(dir=Path.cwd() / "build/windows", prefix="ci-standard-") as tmp:
                log = Path(tmp) / "verify.log"
                command = c.create_unicode_buffer(subprocess.list2cmdline([sys.executable, "-X", "utf8", "-B", str(Path(__file__).resolve()), "--child", str(log), *args]))
                startup = StartupInfo()
                startup.cb = c.sizeof(startup)
                process = ProcessInfo()
                check(launch(restricted, sys.executable, command, None, None, False, 0, None, str(Path.cwd()), c.byref(startup), c.byref(process)))
                try:
                    if wait(process.hProcess, 600_000) != 0:
                        terminate(process.hProcess, 1)
                        raise RuntimeError("Standard-token verification timed out")
                    status = w.DWORD()
                    check(exit_code(process.hProcess, c.byref(status)))
                    if log.exists():
                        print(log.read_text(encoding="utf-8", errors="replace"), flush=True)
                    else:
                        raise RuntimeError("No standard-token verification log")
                    return status.value
                finally:
                    close(process.hThread)
                    close(process.hProcess)
        finally:
            close(restricted)
    finally:
        close(token)


if __name__ == "__main__":
    raise SystemExit(main())
