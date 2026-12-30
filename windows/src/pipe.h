#pragma once

#include "protocol.h"
#include "win_util.h"

namespace yxw {
struct Endpoint {
    explicit Endpoint(const fs::path& home);
    std::wstring name, sid;
    fs::path executable;
    DWORD session = 0;
    bool matches(HANDLE pipe) const;
};

// Returns true only for an outstanding connect. An immediate connection
// signals the same event so the server can dispatch both cases identically.
inline bool beginPipeAccept(HANDLE pipe, HANDLE event, OVERLAPPED& io) {
    for (;;) {
        io = {};
        io.hEvent = event;
        if (ConnectNamedPipe(pipe, &io)) break;
        const auto error = GetLastError();
        if (error == ERROR_IO_PENDING) return true;
        if (error == ERROR_PIPE_CONNECTED) break;
        // A client can open AND close the instance between CreateNamedPipe
        // and ConnectNamedPipe. Reuse the listener without losing other sessions.
        if (error != ERROR_NO_DATA || !DisconnectNamedPipe(pipe))
            throw std::runtime_error("Cannot accept connection");
    }
    if (!SetEvent(event)) throw std::runtime_error("Cannot signal connection");
    return false;
}

class Channel {
public:
    explicit Channel(const fs::path& home) : endpoint_(home) {}
    bool connect(bool start = true);
    bool send(const Request& request, Reply& reply);
    void close() { pipe_.reset(); }
    bool connected() const { return bool(pipe_); }
private:
    Endpoint endpoint_;
    Handle pipe_;
    ULONGLONG retry_ = 0;
};
}  // namespace yxw
