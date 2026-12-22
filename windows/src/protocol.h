#pragma once

#include <windows.h>
#include <algorithm>
#include <cstdint>
#include <string>
#include <string_view>

namespace yxw {
// One connection per input context. The service and TSF DLL can be different
// bitnesses, so only fixed-width fields and UTF-16 arrays cross the pipe.
constexpr uint32_t kProtocol = 0x59585704;
constexpr int kPageSize = 9;
enum class Action : uint32_t { hello, key, select, clear, suggest, poll, selectAbsolute };
enum class AiStatus : uint32_t { off, loading, ready, failed };

// An optional wakeup, not a data channel. Only a revision is posted. The
// client still has to read and validate the reply on its own existing pipe.
inline UINT predictionMessage() {
    static const UINT message = RegisterWindowMessageW(L"Youxiawen.PredictionReady.922a395d");
    return message;
}

struct Request {
    uint32_t version = kProtocol;
    Action action = Action::hello;
    uint32_t key = 0; // Action::suggest only: optional client HWND (32 significant bits).
    uint32_t revision = 0;
    wchar_t prefix[601]{};
    wchar_t suffix[301]{};
};

struct Neighbor {
    uint32_t page = 0, count = 0;
    wchar_t candidates[kPageSize][128]{};
};

struct Reply {
    uint32_t version = kProtocol;
    uint32_t handled = 0, count = 0, highlighted = 0, page = 0, last = 0;
    uint32_t revision = 0, pending = 0;
    AiStatus ai = AiStatus::off;
    wchar_t preedit[256]{}, commit[512]{}, candidates[kPageSize][128]{};
    wchar_t ghost[256]{}, first[256]{};
    uint32_t order[kPageSize] = {0, 1, 2, 3, 4, 5, 6, 7, 8};
    uint32_t cursor = 0, ranking = 0, prefetch = 0;
    Neighbor neighbors[2]{};
    uint32_t cuda = 0;

    bool composing() const { return preedit[0] || count; }
    bool hasCandidate(uint32_t absolute) const {
        const auto p = absolute / kPageSize, i = absolute % kPageSize;
        if (p == page) return i < count;
        for (auto& row : neighbors)
            if (p == row.page && i < row.count) return true;
        return false;
    }
    int rowCount() const { return int(count != 0) + !!neighbors[0].count + !!neighbors[1].count; }
    bool valid() const {
        if (version != kProtocol || count > kPageSize || highlighted >= std::max(1u, count) ||
            ai > AiStatus::failed || preedit[255] || commit[511] || ghost[255] || first[255] ||
            cursor > std::wstring_view(preedit).size() || page > INT32_MAX/kPageSize || ranking > 1 ||
            prefetch > 1 || pending > 1 || cuda > 1 || (cuda && ai != AiStatus::ready))
            return false;
        bool seen[kPageSize]{};
        for (uint32_t i = 0; i < count; ++i) {
            if (order[i] >= count || seen[order[i]] || candidates[i][127]) return false;
            seen[order[i]] = true;
        }
        for (const auto& row : neighbors) {
            if (!row.count) continue;
            if (!count || row.count > kPageSize || row.page == page ||
                row.page > page + 2 || page > row.page + 2) return false;
            for (uint32_t i = 0; i < row.count; ++i)
                if (row.candidates[i][127]) return false;
        }
        if (neighbors[1].count && (!neighbors[0].count || neighbors[0].page == neighbors[1].page)) return false;
        return true;
    }
};
static_assert(sizeof(wchar_t) == 2 && sizeof(Request) == 1820 && sizeof(Reply) == 9576);

template<size_t N>
void put(wchar_t (&dest)[N], std::wstring_view text) {
    size_t n = std::min(text.size(), N - 1);
    if (n && IS_HIGH_SURROGATE(text[n - 1])) --n;
    std::copy_n(text.data(), n, dest);
    dest[n] = 0;
}

inline std::string utf8(std::wstring_view s) {
    if (s.empty()) return {};
    int n = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, s.data(), int(s.size()),
                                nullptr, 0, nullptr, nullptr);
    std::string result(n, 0);
    if (n) WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, s.data(), int(s.size()),
                               result.data(), n, nullptr, nullptr);
    return result;
}

inline std::wstring wide(std::string_view s) {
    if (s.empty()) return {};
    int n = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, s.data(), int(s.size()), nullptr, 0);
    std::wstring result(n, 0);
    if (n) MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, s.data(), int(s.size()), result.data(), n);
    return result;
}
}  // namespace yxw
