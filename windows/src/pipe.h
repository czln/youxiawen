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
