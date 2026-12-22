#pragma once

#include "protocol.h"
#include <rime_api.h>
#include <filesystem>

namespace yxw {
class RimeEngine {
public:
    RimeEngine(const std::filesystem::path& dll, const std::filesystem::path& shared,
               const std::filesystem::path& user);
    ~RimeEngine();
    RimeEngine(const RimeEngine&) = delete;
    bool deploy();
    void keepSchemaLoaded();
    RimeSessionId open();
    void close(RimeSessionId id) { api_->destroy_session(id); }
    Reply process(RimeSessionId id, const Request& request);
    std::string input(RimeSessionId id) const;
private:
    HMODULE library_ = nullptr;
    RimeApi* api_ = nullptr;
    RimeSessionId cacheSession_ = 0;
    std::string shared_, user_;
};
}  // namespace yxw
