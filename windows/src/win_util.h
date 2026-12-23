#pragma once

#include <windows.h>
#include <filesystem>
#include <stdexcept>
#include <string>
#include <utility>

namespace yxw {
namespace fs = std::filesystem;

class Handle {
public:
    explicit Handle(HANDLE h = nullptr) : h_(h) {}
    ~Handle() { reset(); }
    Handle(const Handle&) = delete;
    Handle& operator=(const Handle&) = delete;
    Handle(Handle&& other) noexcept : h_(std::exchange(other.h_, nullptr)) {}
    Handle& operator=(Handle&& other) noexcept {
        reset(std::exchange(other.h_, nullptr));
        return *this;
    }
    HANDLE get() const { return h_; }
    explicit operator bool() const { return h_ && h_ != INVALID_HANDLE_VALUE; }
    void reset(HANDLE h = nullptr) {
        if (*this) CloseHandle(h_);
        h_ = h;
    }
private:
    HANDLE h_;
};

inline fs::path moduleFolder(HMODULE module = nullptr) {
    wchar_t path[32768]{};
    auto n = GetModuleFileNameW(module, path, DWORD(std::size(path)));
    if (!n || n >= std::size(path)) throw std::runtime_error("Module path unavailable");
    return fs::path(path).parent_path();
}

inline fs::path userFolder() {
    wchar_t path[32768]{};
    auto n = GetEnvironmentVariableW(L"LOCALAPPDATA", path, DWORD(std::size(path)));
    if (!n || n >= std::size(path) || !fs::path(path).is_absolute())
        throw std::runtime_error("Local application data unavailable");
    return fs::path(path) / L"Youxiawen";
}

// User dictionaries, model files and settings must never be evaluated with
// an administrator token inherited from an elevated editor. A packaged
// desktop terminal can be immersive without running in an AppContainer.
inline bool standardProcess() {
    HANDLE raw = nullptr;
    if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &raw)) return false;
    Handle token(raw);
    DWORD size = 0;
    TOKEN_ELEVATION elevated{};
    DWORD container = 0;
    return GetTokenInformation(raw, TokenElevation, &elevated, sizeof(elevated), &size)
        && !elevated.TokenIsElevated
        && GetTokenInformation(raw, TokenIsAppContainer, &container, sizeof(container), &size)
        && !container;
}
}  // namespace yxw
