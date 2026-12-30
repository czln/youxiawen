#include "input.h"
#include <cwctype>

namespace yxw {
namespace {
bool down(int vk) { return (GetKeyState(vk) & 0x8000) != 0; }

uint32_t symbol(Key key, bool composing) {
    if (key.shortcut) return 0;
    if (key.vk >= 'A' && key.vk <= 'Z') {
        if (key.caps) return 0;
        if (key.shift) return composing ? key.vk : 0;
        return key.vk + ('a' - 'A');
    }
    if (key.vk >= '0' && key.vk <= '9') {
        if (key.shift) return uint32_t(")!@#$%^&*("[key.vk - '0']);
        return composing ? key.vk : 0;
    }
    switch (key.vk) {
    case VK_OEM_COMMA: return key.shift ? '<' : ',';
    case VK_OEM_PERIOD: return key.shift ? '>' : '.';
    case VK_OEM_1: return key.shift ? ':' : ';';
    case VK_OEM_2: return key.shift ? '?' : '/';
    case VK_OEM_4: return key.shift ? '{' : '[';
    case VK_OEM_5: return key.shift ? '|' : '\\';
    case VK_OEM_6: return key.shift ? '}' : ']';
    case VK_OEM_7: return key.shift ? '"' : '\'';
    case VK_OEM_MINUS: return composing && !key.shift ? 0xff55 : 0;
    case VK_OEM_PLUS: return composing && !key.shift ? 0xff56 : 0;
    }
    if (!composing || key.shift) return 0;
    switch (key.vk) {
    case VK_SPACE: return ' ';
    case VK_RETURN: return 0xff0d;
    case VK_BACK: return 0xff08;
    case VK_DELETE: return 0xffff;
    case VK_LEFT: return 0xff51;
    case VK_RIGHT: return 0xff53;
    case VK_UP: return 0xff52;
    case VK_DOWN: return 0xff54;
    case VK_HOME: return 0xff50;
    case VK_END: return 0xff57;
    case VK_PRIOR: return 0xff55;
    case VK_NEXT: return 0xff56;
    default: return 0;
    }
}
}  // namespace

Key Key::current(WPARAM vk) {
    return {UINT(vk), down(VK_SHIFT),
            down(VK_CONTROL) || down(VK_MENU) || down(VK_LWIN) || down(VK_RWIN),
            (GetKeyState(VK_CAPITAL) & 1) != 0};
}

bool Input::wants(Key key, bool ghostVisible, unsigned pendingShifts) const {
    if (pendingShifts) {
        // Preflight cannot edit. Any tap cancels the current composition,
        // and an odd number of taps also switches the input language.
        const bool english = pendingShifts % 2 ? !english_ : english_;
        return !english && symbol(key, false) != 0;
    }
    if (english_ || key.shortcut) return false;
    if (key.candidate >= 0) return state_.hasCandidate(uint32_t(key.candidate));
    const bool suggestion = ghostVisible && *state_.ghost;
    if (key.vk == VK_TAB) return suggestion || (state_.composing() && !key.shift);
    if (key.vk == VK_ESCAPE) return (suggestion || state_.composing()) && !key.shift;
    return symbol(key, state_.composing()) != 0;
}

void Input::cancel() {
    ++revision_;
    manualSelection_ = false;
    state_ = {};
    commit_.clear();
    channel_.close();
}

bool Input::press(Key key, bool ghostVisible) {
    if (!wants(key, ghostVisible)) {
        failed_ = false;
        cancel();
        return false;
    }
    commit_.clear();
    failed_ = false;
    std::wstring prior = ghostVisible ? state_.ghost : L"";
    Request request;
    if (key.vk == VK_ESCAPE) {
        // Cancel composition in this field. Closing the whole client here
        // would reload the Rime schema on the very next keystroke.
        request.action = Action::clear;
    } else if (key.candidate >= 0) {
        auto index = uint32_t(key.candidate);
        if (index / kPageSize == state_.page) {
            request.action = Action::select;
            request.key = state_.order[index % kPageSize];
        } else {
            request.action = Action::selectAbsolute;
            request.key = index;
        }
    } else if (key.vk == VK_TAB) {
        if (prior.empty()) return true;  // Never leak Tab during composition.
        request.action = Action::clear;
        commit_ = key.shift && *state_.first ? state_.first : state_.ghost;
    } else {
        request.action = Action::key;
        request.key = symbol(key, state_.composing());
        if ((request.key == 0xff55 && !state_.page) || (request.key == 0xff56 && state_.last))
            return true; // An unavailable direction cannot change the row count or current order.
        // Resolve against the exact order currently displayed, even while
        // the model is producing another result.
        if (request.key >= '1' && request.key <= '9' && state_.count) {
            uint32_t index = request.key - '1';
            if (index >= state_.count) return true;
            request.action = Action::select;
            request.key = state_.order[index];
        } else if (request.key == ' ' && state_.count) {
            request.action = Action::select;
            request.key = state_.order[state_.highlighted];
        } else if ((key.vk == VK_UP || key.vk == VK_DOWN) && state_.count) {
            ++revision_;
            state_.highlighted = (state_.highlighted + (key.vk == VK_UP ? state_.count - 1 : 1)) % state_.count;
            manualSelection_ = true;
            state_.pending = state_.ranking = 0;
            state_.ghost[0] = 0;
            return true;
        }
    }
    ++revision_;
    manualSelection_ = key.vk == VK_PRIOR || key.vk == VK_NEXT || request.key == 0xff55 || request.key == 0xff56;
    Reply reply;
    if (!channel_.send(request, reply)) {
        failed_ = true;
        cancel();
        return false;
    }
    state_ = reply;
    if (key.vk != VK_TAB) commit_ = reply.commit;
    if (!commit_.empty() && !state_.composing() && prior.size() > commit_.size() &&
        prior.compare(0, commit_.size(), commit_) == 0) {
        auto rest = prior.substr(commit_.size());
        put(state_.ghost, rest);
        put(state_.first, rest);
    }
    return reply.handled || !commit_.empty() || state_.composing();
}

bool Input::wantsContext() const {
    return !english_ && !pending() && !manualSelection_ && !*state_.ghost &&
        (state_.ai == AiStatus::ready || state_.ai == AiStatus::loading)
        && state_.page == 0 && state_.highlighted == 0 &&
        (state_.prefetch || (state_.count && state_.preedit[1]) || !commit_.empty());
}

void Input::suggest(std::wstring_view prefix, std::wstring_view suffix, HWND notify) {
    if (!wantsContext() || !channel_.connected() || (state_.prefetch && prefix.empty() && suffix.empty())) return;
    Request r;
    r.action = Action::suggest;
    r.key = HandleToUlong(notify);
    r.revision = ++revision_;
    if (prefix.size() > 600) prefix.remove_prefix(prefix.size() - 600);
    if (!prefix.empty() && IS_LOW_SURROGATE(prefix.front())) prefix.remove_prefix(1);
    put(r.prefix, prefix);
    put(r.suffix, suffix);
    Reply out;
    if (!channel_.send(r, out)) {
        cancel();
        return;
    }
    state_.pending = out.pending;
    state_.ai = out.ai;
    state_.cuda = out.cuda;
    // Paint only one order for this spelling. Keep the original immediately
    // during model startup. Otherwise allow one short asynchronous ranking
    // window; the inline composition and keystrokes are never blocked.
    ranking_ = out.ranking != 0;
    state_.ranking = ranking_ && out.ai == AiStatus::ready;
    rankDeadline_ = std::chrono::steady_clock::now() + std::chrono::milliseconds(72);
    expires_ = GetTickCount64() + (out.ai == AiStatus::loading ? 30000 : 5000);
}

bool Input::poll() {
    if (!pending() || !channel_.connected()) return false;
    if (GetTickCount64() >= expires_) {
        state_.pending = state_.ranking = 0;
        return true;
    }
    Request request;
    request.action = Action::poll;
    request.revision = revision_;
    Reply out;
    if (!channel_.send(request, out)) {
        cancel();
        return true;
    }
    if (out.revision != revision_ || out.count != state_.count ||
        std::wstring_view(out.preedit) != state_.preedit) {
        state_.pending = state_.ranking = 0;
        return true;
    }
    const bool deferred = waitingForRank();
    ranking_ = out.ranking != 0;
    if (!deferred) {
        std::copy_n(state_.order, kPageSize, out.order);
        out.ranking = 0;
    } else if (std::chrono::steady_clock::now() >= rankDeadline_) {
        // Use the best result available at first paint (full, prefix only,
        // or unmodified Rime order). A later answer may only add ghost text.
        out.ranking = 0;
    } else if (out.ranking) {
        std::copy_n(state_.order, kPageSize, out.order);
    }
    state_ = out;
    return !pending() || (deferred && !waitingForRank());
}
}  // namespace yxw
