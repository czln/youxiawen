#pragma once

#include "protocol.h"
#include <rime_api.h>
#include <filesystem>
#include <optional>

namespace yxw {
class RimeEngine {
public:
    struct Session {
        RimeSessionId id = 0;
        std::optional<size_t> wordCaret;
        explicit operator bool() const { return id != 0; }
    };
    RimeEngine(const std::filesystem::path& dll, const std::filesystem::path& shared,
               const std::filesystem::path& user);
    ~RimeEngine();
    RimeEngine(const RimeEngine&) = delete;
    bool deploy();
    void keepSchemaLoaded();
    Session open();
    void close(const Session& session) { api_->destroy_session(session.id); }
    Reply process(Session& session, const Request& request);
    std::string input(const Session& session) const;
private:
    void translateWholeWord(Session& session);
    HMODULE library_ = nullptr;
    RimeApi* api_ = nullptr;
    Session cacheSession_;
    std::string shared_, user_;
};
}  // namespace yxw
