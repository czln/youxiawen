#include "pipe.h"
#include <sddl.h>
#include <vector>

namespace yxw {
namespace {
std::wstring processSid(HANDLE process) {
    HANDLE raw = nullptr;
    if (!OpenProcessToken(process, TOKEN_QUERY, &raw))
        throw std::runtime_error("No Windows user");
    Handle token(raw);
    DWORD bytes = 0;
    GetTokenInformation(raw, TokenUser, nullptr, 0, &bytes);
    std::vector<BYTE> data(bytes);
    if (!GetTokenInformation(raw, TokenUser, data.data(), bytes, &bytes))
        throw std::runtime_error("Cannot identify user");
    LPWSTR value = nullptr;
    if (!ConvertSidToStringSidW(reinterpret_cast<TOKEN_USER*>(data.data())->User.Sid, &value))
        throw std::runtime_error("Invalid SID");
    std::wstring result(value);
    LocalFree(value);
    return result;
}

bool launch(const fs::path& path) {
    STARTUPINFOW si{};
    si.cb = sizeof(si);
    PROCESS_INFORMATION pi{};
    std::wstring args = L"\"" + path.wstring() + L"\"";
    if (!CreateProcessW(path.c_str(), args.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW,
                        nullptr, path.parent_path().c_str(), &si, &pi)) return false;
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return true;
}
}  // namespace

Endpoint::Endpoint(const fs::path& home)
    : sid(processSid(GetCurrentProcess())), executable(home / L"YouxiawenEngine.exe") {
    if (!ProcessIdToSessionId(GetCurrentProcessId(), &session))
        throw std::runtime_error("No interactive session");
    // Separate portable builds and the installed copy. This hash is only a
    // name discriminator, server identity is checked independently below.
    uint64_t hash = 14695981039346656037ull;
    for (auto ch : home.native()) hash = (hash ^ ch) * 1099511628211ull;
    name = L"\\\\.\\pipe\\Youxiawen-" + sid + L"-" + std::to_wstring(session) +
           L"-" + std::to_wstring(hash);
}

bool Endpoint::matches(HANDLE pipe) const try {
    ULONG pid = 0, serverSession = 0;
    if (!GetNamedPipeServerProcessId(pipe, &pid) || !GetNamedPipeServerSessionId(pipe, &serverSession) ||
        serverSession != session) return false;
    Handle process(OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid));
    wchar_t image[32768]{};
    DWORD size = DWORD(std::size(image));
    return process && processSid(process.get()) == sid && QueryFullProcessImageNameW(process.get(), 0, image, &size) &&
           CompareStringOrdinal(image, int(size), executable.c_str(), -1, TRUE) == CSTR_EQUAL;
} catch (...) {
    return false;
}

bool Channel::connect(bool start) {
    if (pipe_) return true;
    if (GetTickCount64() < retry_) return false;
    bool started = false;
    const auto deadline = GetTickCount64() + 600;
    do {
        Handle pipe(CreateFileW(endpoint_.name.c_str(), GENERIC_READ | GENERIC_WRITE, 0, nullptr,
                                OPEN_EXISTING, FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT |
                                SECURITY_IDENTIFICATION, nullptr));
        if (pipe) {
            DWORD mode = PIPE_READMODE_MESSAGE;
            if (!endpoint_.matches(pipe.get()) ||
                !SetNamedPipeHandleState(pipe.get(), &mode, nullptr, nullptr)) break;
            pipe_ = std::move(pipe);
            return true;
        }
        DWORD error = GetLastError();
        if (error == ERROR_PIPE_BUSY) {
            WaitNamedPipeW(endpoint_.name.c_str(), 25);
        } else if (error == ERROR_FILE_NOT_FOUND && start) {
            if (!started && !launch(endpoint_.executable)) break;
            started = true;
            Sleep(8);
        } else break;
    } while (GetTickCount64() < deadline);
    if (start) retry_ = GetTickCount64() + 2000;
    return false;
}

bool Channel::send(const Request& request, Reply& reply) {
    bool cold = !pipe_;
    if (!connect()) return false;
    Handle done(CreateEventW(nullptr, TRUE, FALSE, nullptr));
    if (!done) return false;
    OVERLAPPED io{};
    io.hEvent = done.get();
    DWORD size = 0;
    BOOL ok = TransactNamedPipe(pipe_.get(), const_cast<Request*>(&request), sizeof(request),
                                &reply, sizeof(reply), &size, &io);
    if (!ok && GetLastError() == ERROR_IO_PENDING) {
        if (WaitForSingleObject(done.get(), cold ? 500 : 120) != WAIT_OBJECT_0) {
            // The stack buffers must stay alive until the cancellation has completed.
            CancelIoEx(pipe_.get(), &io);
            // Completion can win the race with cancellation. Preserve the
            // reply in that case, without sending a duplicate key.
            ok = GetOverlappedResult(pipe_.get(), &io, &size, TRUE);
        } else {
            ok = GetOverlappedResult(pipe_.get(), &io, &size, FALSE);
        }
    }
    if (!ok || size != sizeof(reply) || !reply.valid()) {
        close();
        reply = {};
        return false;
    }
    return true;
}
}  // namespace yxw
