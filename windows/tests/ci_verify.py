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

class TokenUser(c.Structure):
    _fields_ = [("Sid", w.LPVOID), ("Attributes", w.DWORD)]


class TokenDefaultDacl(c.Structure):
    _fields_ = [("DefaultDacl", w.LPVOID)]


class ProcessInfo(c.Structure):
    _fields_ = [("hProcess", w.HANDLE), ("hThread", w.HANDLE),
                ("dwProcessId", w.DWORD), ("dwThreadId", w.DWORD)]

def api(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.restype, fn.argtypes = result, args
    return fn

open_token = api(adv, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, P(w.HANDLE))
get_token = api(adv, "GetTokenInformation", w.BOOL, w.HANDLE, w.DWORD, w.LPVOID, w.DWORD, P(w.DWORD))
set_token = api(adv, "SetTokenInformation", w.BOOL, w.HANDLE, w.DWORD, w.LPVOID, w.DWORD)
sid_len = api(adv, "GetLengthSid", w.DWORD, w.LPVOID)
init_acl = api(adv, "InitializeAcl", w.BOOL, w.LPVOID, w.DWORD, w.DWORD)
allow_ace = api(adv, "AddAccessAllowedAce", w.BOOL, w.LPVOID, w.DWORD, w.DWORD, w.LPVOID)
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


def set_private_default_dacl(token):
    # A LUA token can inherit a runner's administrator-only default DACL.
    # Give only the same token user access to newly created test objects
    # (e.g. anonymous subprocess pipes); no existing ACL, account, privilege,
    # security policy, or system object is modified.
    length = w.DWORD()
    if get_token(token, 1, None, 0, c.byref(length)) or c.get_last_error() != 122:
        raise RuntimeError("Unexpected TokenUser query result")
    data = c.create_string_buffer(length.value)
    check(get_token(token, 1, data, length, c.byref(length)))
    user = c.cast(data, P(TokenUser)).contents
    # sizeof(ACL) + sizeof(ACCESS_ALLOWED_ACE) - sizeof(DWORD) + SID length.
    acl = c.create_string_buffer(8 + 8 + sid_len(user.Sid))
    check(init_acl(acl, len(acl), 2))  # ACL_REVISION
    check(allow_ace(acl, 2, 0x10000000, user.Sid))  # GENERIC_ALL, current user only
    default = TokenDefaultDacl(c.cast(acl, w.LPVOID))
    check(set_token(token, 6, c.byref(default), c.sizeof(default)))  # TokenDefaultDacl


def verify(args):
    result = subprocess.run(
        [sys.executable, "-c", "import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())"],
        input=b"ci-pipe-check", capture_output=True, timeout=10, check=True)
    if result.stdout != b"ci-pipe-check":
        raise RuntimeError("Standard-token subprocess pipe round-trip failed")
    print("Standard-token subprocess pipe round-trip passed", flush=True)
    # All writable fixtures are created by the standard-token process in its
    # own user Temp directory; the built packages are read-only test inputs.
    scratch = Path(os.environ["LOCALAPPDATA"]) / "Temp"
    scratch.mkdir(exist_ok=True)
    return subprocess.call([sys.executable, "-X", "utf8", "-B", str(Path(__file__).with_name("verify.py")), *args, "--scratch-dir", str(scratch)])


def main():
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("CI-only verifier; use verify.py directly on a standard desktop account")
    args = sys.argv[1:]
    token = w.HANDLE()
    check(open_token(current(), 0x008B, c.byref(token)))  # query, duplicate, assign-primary, adjust-default
    try:
        is_elevated = elevated(token)
        if args and args[0] == "--child":
            if is_elevated:
                raise RuntimeError("Child is still elevated; refusing to test")
            print("Verified child TokenElevation=0", flush=True)
            return verify(args[1:])
        print("Hosted runner TokenElevation:", int(is_elevated), flush=True)
        if not is_elevated:
            return verify(args)
        restricted = w.HANDLE()
        # LUA_TOKEN | DISABLE_MAX_PRIVILEGE. No new login or account.
        check(restrict(token, 0x5, 0, None, 0, None, 0, None, c.byref(restricted)))
        try:
            if elevated(restricted):
                raise RuntimeError("Restricted token is still elevated; refusing to test")
            set_private_default_dacl(restricted)
            command = c.create_unicode_buffer(subprocess.list2cmdline([sys.executable, "-X", "utf8", "-B", str(Path(__file__).resolve()), "--child", *args]))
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
                print("Standard-token verifier exit code:", status.value, flush=True)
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
