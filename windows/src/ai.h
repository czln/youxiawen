#pragma once
#include "protocol.h"
#include "win_util.h"

#include <atomic>
#include <condition_variable>
#include <memory>
#include <mutex>
#include <thread>

namespace yxw {
struct Prediction {
    Request context;
    Reply result;
    std::string pinyin;
    uint64_t settings = 0;
    ULONG clientPid = 0;
    void notify() const;
    uint32_t order[kPageSize]{}, provisional[kPageSize]{};
    bool ranking = false;
    std::atomic_bool rankReady{false}, provisionalReady{false}, superseded{false};
    std::atomic_bool complete{false};
};

// Only the worker thread starts or talks to Python. Rime never waits for it.
class AiQueue {
public:
    AiQueue();
    ~AiQueue();
    AiStatus status() const;
    bool rerankEnabled() const { return rerank_; }
    bool cuda() const { return cuda_; }
    uint64_t version() const { return version_.load(); }
    void submit(const std::shared_ptr<Prediction>& job);
private:
    void run();
    const fs::path config_ = userFolder() / L"settings.json";
    std::atomic<uint64_t> version_{0};
    std::mutex mutex_;
    std::condition_variable wake_;
    std::atomic_bool stop_{false};
    std::atomic<AiStatus> status_{AiStatus::off};
    std::atomic_bool rerank_{false}, cuda_{false};
    std::weak_ptr<Prediction> latest_, active_;
    std::thread thread_;
};
}  // namespace yxw
