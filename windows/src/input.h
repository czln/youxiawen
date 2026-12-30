#pragma once
#include "pipe.h"
#include <chrono>

namespace yxw {
struct Key {
    UINT vk;
    bool shift = false, shortcut = false, caps = false;
    int candidate = -1; // Absolute display index supplied only by our own popup.
    static Key current(WPARAM vk);
    static Key pick(int index) { return {0, false, false, false, index}; }
    bool shiftKey() const { return vk == VK_SHIFT || vk == VK_LSHIFT || vk == VK_RSHIFT; }
};

class Input {
public:
    explicit Input(const fs::path& home) : channel_(home) {}
    bool wants(Key key, bool ghostVisible = true, unsigned pendingShifts = 0) const;
    bool press(Key key, bool ghostVisible = true);
    void cancel();
    void toggleEnglish() { cancel(); english_ = !english_; }
    bool english() const { return english_; }
    bool wantsContext() const;
    void suggest(std::wstring_view prefix, std::wstring_view suffix, HWND notify = nullptr);
    bool notification(UINT message, WPARAM revision) const {
        return pending() && revision == revision_ && message && message == predictionMessage();
    }
    bool poll();
    bool pending() const { return state_.pending != 0; }
    bool waitingForRank() const { return pending() && state_.ranking; }
    // A late rank can finish in the worker after we have frozen the order.
    bool rankInFlight() const { return pending() && ranking_; }
    int pollDelay() const { return waitingForRank() ? 10 : 25; }
    const Reply& state() const { return state_; }
    const std::wstring& commit() const { return commit_; }
    bool visible() const { return state_.composing() || *state_.ghost; }
    bool failed() const { return failed_; }
private:
    Channel channel_;
    Reply state_;
    std::wstring commit_;
    bool english_ = false, failed_ = false;
    uint32_t revision_ = 0;
    ULONGLONG expires_ = 0;
    std::chrono::steady_clock::time_point rankDeadline_{};
    bool manualSelection_ = false, ranking_ = false;
};
}  // namespace yxw
