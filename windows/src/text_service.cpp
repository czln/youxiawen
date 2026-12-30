#include "tsf.h"
#include "composition.h"
#include "input.h"
#include "panel.h"
#include <commctrl.h>
#include <inputscope.h>

namespace yxw {
namespace {
constexpr GUID kInputScope{0x1713dd5a, 0x68e7, 0x4a5b, {0x9a,0xf6,0x59,0x2a,0x59,0x5c,0x77,0x8d}};

bool compartment(ITfContext* context, REFGUID key) {
    auto manager = query<ITfCompartmentMgr>(context);
    ComPtr<ITfCompartment> value;
    if (!manager || FAILED(manager->GetCompartment(key, &value)) || !value) return false;
    VARIANT data{};
    bool enabled = SUCCEEDED(value->GetValue(&data)) && data.vt == VT_I4 && data.lVal;
    VariantClear(&data);
    return enabled;
}

bool passwordWindow(HWND window) {
    wchar_t name[64]{};
    if (!window || !GetClassNameW(window, name, int(std::size(name)))) return true;
    if (!_wcsicmp(name, L"Edit") || !_wcsnicmp(name, L"RichEdit", 8))
        return (GetWindowLongPtrW(window, GWL_STYLE) & ES_PASSWORD) ||
               SendMessageW(window, EM_GETPASSWORDCHAR, 0, 0);
    return false;
}

bool documentHost(HWND focus, DWORD flags) {
    if (!(flags & TF_SS_TRANSITORY)) return true;
    // Chromium marks even ordinary editable documents as transitory. Keep
    // other transient stores (including shell compositions) local to Rime.
    if (!(flags & TS_SS_NOHIDDENTEXT)) return false;
    wchar_t name[64]{};
    if (!GetClassNameW(focus, name, int(std::size(name)))) return false;
    return !_wcsicmp(name, L"Chrome_WidgetWin_1") || !_wcsicmp(name, L"Chrome_WidgetWin_0") ||
           !_wcsicmp(name, L"Chrome_RenderWidgetHostHWND");
}

bool available(ITfContext* context, TF_STATUS* status = nullptr) {
    TF_STATUS flags{};
    if (!status) status = &flags;
    return context && !GetPropW(GetFocus(), L"Youxiawen.PreviewEditor") && !passwordWindow(GetFocus()) &&
           SUCCEEDED(context->GetStatus(status)) &&
           !(status->dwDynamicFlags & (TF_SD_READONLY | TF_SD_LOADING)) &&
           !compartment(context, GUID_COMPARTMENT_KEYBOARD_DISABLED) &&
           !compartment(context, GUID_COMPARTMENT_EMPTYCONTEXT);
}

// Inspect the host's input scope before contacting the broker or reading text.
// A desktop control can legitimately have no input-scope property.
bool normalScope(ITfContext* context, TfEditCookie cookie, ITfRange* selection) {
    ComPtr<ITfReadOnlyProperty> property;
    auto hr = context->GetAppProperty(kInputScope, &property);
    if (hr == S_FALSE || hr == E_NOTIMPL || (SUCCEEDED(hr) && !property)) return true;
    if (FAILED(hr)) return false;
    VARIANT value{};
    hr = property->GetValue(cookie, selection, &value);
    bool safe = SUCCEEDED(hr) && value.vt == VT_EMPTY;
    if (SUCCEEDED(hr) && value.vt == VT_UNKNOWN && value.punkVal) {
        auto scope = query<ITfInputScope>(value.punkVal);
        InputScope* values = nullptr;
        UINT count = 0;
        if (scope && SUCCEEDED(scope->GetInputScopes(&values, &count)) && (!count || values)) {
            safe = true;
            for (UINT i = 0; i < count; ++i) {
                switch (values[i]) {
                case IS_PASSWORD: case IS_PRIVATE: case IS_LOGINNAME: case IS_NUMERIC_PASSWORD:
                case IS_NUMERIC_PIN: case IS_ALPHANUMERIC_PIN: case IS_ALPHANUMERIC_PIN_SET:
                    safe = false;
                    break;
                default: break;
                }
            }
        }
        CoTaskMemFree(values);
    }
    VariantClear(&value);
    return safe;
}

ComPtr<ITfRange> selection(ITfContext* context, TfEditCookie cookie) {
    TF_SELECTION selected{};
    ULONG count = 0;
    ComPtr<ITfRange> range;
    if (SUCCEEDED(context->GetSelection(cookie, TF_DEFAULT_SELECTION, 1, &selected, &count)) && count)
        range.Attach(selected.range);
    return range;
}

std::wstring nearby(ITfRange* selection, TfEditCookie cookie, bool before) {
    ComPtr<ITfRange> part;
    if (FAILED(selection->Clone(&part)) ||
        FAILED(part->Collapse(cookie, before ? TF_ANCHOR_START : TF_ANCHOR_END))) return {};
    LONG shifted = 0;
    HRESULT hr = before ? part->ShiftStart(cookie, -600, &shifted, nullptr)
                        : part->ShiftEnd(cookie, 300, &shifted, nullptr);
    wchar_t buffer[600];
    ULONG length = 0;
    if (FAILED(hr) || !shifted ||
        FAILED(part->GetText(cookie, 0, buffer, before ? 600 : 300, &length))) return {};
    return {buffer, length};
}

bool insert(ITfContext* context, TfEditCookie cookie, const std::wstring& text) {
    auto target = query<ITfInsertAtSelection>(context);
    ComPtr<ITfRange> range;
    // Direct commits (e.g. punctuation) have no preedit composition. Let
    // TSF create its default one so Terminal sees OnEndComposition now.
    if (!target || FAILED(target->InsertTextAtSelection(cookie, 0,
            text.c_str(), LONG(text.size()), &range))) return false;
    if (range && SUCCEEDED(range->Collapse(cookie, TF_ANCHOR_END))) {
        TF_SELECTION caret{range.Get(), {TF_AE_NONE, FALSE}};
        context->SetSelection(cookie, 1, &caret);
    }
    return true;
}

// Only use geometry from this edit session. A rendered editor may have
// neither a current text layout nor a Win32 caret while it processes a commit.
class CaretLayout {
public:
    CaretLayout(ITfContext* context, TfEditCookie cookie, HWND focus) : cookie_(cookie), focus_(focus) {
        if (SUCCEEDED(context->GetActiveView(&view_)) && view_)
            haveViewport_ = view_->GetScreenExt(&viewport_) == S_OK;
    }
    RECT at(ITfRange* range) const {
        if (!range) return {};
        RECT rect{};
        BOOL clipped = FALSE;
        if (view_ && view_->GetTextExt(cookie_, range, &rect, &clipped) == S_OK)
            return !clipped && valid(rect) ? rect : RECT{};

        GUITHREADINFO info{};
        info.cbSize = sizeof(info);
        if (!GetGUIThreadInfo(GetCurrentThreadId(), &info) || !info.hwndCaret ||
            (info.hwndCaret != focus_ && !IsChild(focus_, info.hwndCaret))) return {};
        rect = info.rcCaret;
        SetLastError(ERROR_SUCCESS);
        if (!MapWindowPoints(info.hwndCaret, nullptr, reinterpret_cast<POINT*>(&rect), 2) &&
            GetLastError() != ERROR_SUCCESS) return {};
        return valid(rect) ? rect : RECT{};
    }
private:
    bool valid(RECT r) const {
        // A collapsed range can have zero width, including at a line edge.
        return r.right >= r.left && r.bottom > r.top && LONGLONG(r.bottom) - r.top <= 512 &&
               (!haveViewport_ || (!IsRectEmpty(&viewport_) && r.right >= viewport_.left &&
                r.left <= viewport_.right && r.bottom > viewport_.top && r.top < viewport_.bottom));
    }
    ComPtr<ITfContextView> view_;
    TfEditCookie cookie_;
    HWND focus_;
    RECT viewport_{};
    bool haveViewport_ = false;
};

class Service final : public ITfTextInputProcessorEx, public ITfKeyEventSink,
                      public ITfThreadMgrEventSink, public ITfThreadFocusSink,
                      public ITfTextEditSink, public ITfTextLayoutSink,
                      public ITfCompositionSink, private ModuleLock {
public:
    Service() : input_(moduleFolder(module)) {
        panel_.choose = [this](Key key) {
            if (!enabled_ || !context_ || !input_.state().composing() || GetFocus() != focus_) return;
            BOOL eaten = FALSE;
            processKey(context_.Get(), key, &eaten);
        };
    }
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID id, void** result) override {
        if (!result) return E_POINTER;
        *result = nullptr;
        if (id == IID_IUnknown || id == __uuidof(ITfTextInputProcessor) || id == kProcessorEx)
            *result = static_cast<ITfTextInputProcessorEx*>(this);
        else if (id == __uuidof(ITfKeyEventSink)) *result = static_cast<ITfKeyEventSink*>(this);
        else if (id == __uuidof(ITfThreadMgrEventSink)) *result = static_cast<ITfThreadMgrEventSink*>(this);
        else if (id == __uuidof(ITfThreadFocusSink)) *result = static_cast<ITfThreadFocusSink*>(this);
        else if (id == __uuidof(ITfTextEditSink)) *result = static_cast<ITfTextEditSink*>(this);
        else if (id == kTextLayoutSink) *result = static_cast<ITfTextLayoutSink*>(this);
        else if (id == __uuidof(ITfCompositionSink)) *result = static_cast<ITfCompositionSink*>(this);
        else return E_NOINTERFACE;
        AddRef();
        return S_OK;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs_; }
    ULONG STDMETHODCALLTYPE Release() override {
        auto count = --refs_;
        if (!count) delete this;
        return count;
    }

    HRESULT STDMETHODCALLTYPE Activate(ITfThreadMgr* manager, TfClientId id) override {
        return ActivateEx(manager, id, 0);
    }
    HRESULT STDMETHODCALLTYPE ActivateEx(ITfThreadMgr* manager, TfClientId id, DWORD flags) override {
        if (!manager || manager_) return E_INVALIDARG;
        manager_ = manager;
        client_ = id;
        auto extended = query<ITfThreadMgrEx>(manager);
        DWORD active = 0;
        if (extended && FAILED(extended->GetActiveFlags(&active))) return S_OK;
        flags |= active;
        // Windows Terminal is a desktop console even when TSF marks its
        // packaged process immersive. Other immersive hosts stay disabled.
        if ((flags & (TF_TMF_SECUREMODE | TF_TMF_UIELEMENTENABLEDONLY)) ||
            ((flags & TF_TMF_IMMERSIVEMODE) && !(flags & TF_TMF_CONSOLE)) ||
            !standardProcess()) return S_OK;
        console_ = (flags & TF_TMF_CONSOLE) != 0;
        passShift_ = (flags & TF_TMF_COMLESS) && !console_;
        auto keys = query<ITfKeystrokeMgr>(manager);
        auto source = query<ITfSource>(manager);
        HRESULT hr = !keys || !source ? E_NOINTERFACE : source->AdviseSink(__uuidof(ITfThreadMgrEventSink),
                static_cast<ITfThreadMgrEventSink*>(this), &documentCookie_);
        if (SUCCEEDED(hr)) hr = source->AdviseSink(__uuidof(ITfThreadFocusSink),
                static_cast<ITfThreadFocusSink*>(this), &focusCookie_);
        if (SUCCEEDED(hr)) hr = keys->AdviseKeyEventSink(client_, this, TRUE);
        if (FAILED(hr)) {
            Deactivate();
            return hr;
        }
        enabled_ = true;
        timer_ = CreateWindowExW(0, L"STATIC", nullptr, 0, 0, 0, 0, 0, HWND_MESSAGE, nullptr, nullptr, nullptr);
        if (timer_ && !SetWindowSubclass(timer_, timerProc, 1, reinterpret_cast<DWORD_PTR>(this))) {
            DestroyWindow(timer_);
            timer_ = nullptr;
        }
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE Deactivate() override {
        bool active = std::exchange(enabled_, false);
        detach();
        if (timer_) {
            RemoveWindowSubclass(timer_, timerProc, 1);
            DestroyWindow(timer_);
            timer_ = nullptr;
        }
        if (active) {
            auto keys = query<ITfKeystrokeMgr>(manager_.Get());
            if (keys) keys->UnadviseKeyEventSink(client_);
        }
        auto source = query<ITfSource>(manager_.Get());
        if (source && documentCookie_ != TF_INVALID_COOKIE) source->UnadviseSink(documentCookie_);
        if (source && focusCookie_ != TF_INVALID_COOKIE) source->UnadviseSink(focusCookie_);
        documentCookie_ = focusCookie_ = TF_INVALID_COOKIE;
        manager_.Reset();
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE OnSetFocus(BOOL foreground) override {
        if (!foreground) detach();
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE OnSetThreadFocus() override { return S_OK; }
    HRESULT STDMETHODCALLTYPE OnKillThreadFocus() override { detach(); return S_OK; }
    HRESULT STDMETHODCALLTYPE OnInitDocumentMgr(ITfDocumentMgr*) override { return S_OK; }
    HRESULT STDMETHODCALLTYPE OnUninitDocumentMgr(ITfDocumentMgr*) override { return S_OK; }
    HRESULT STDMETHODCALLTYPE OnSetFocus(ITfDocumentMgr*, ITfDocumentMgr*) override { detach(); return S_OK; }
    HRESULT STDMETHODCALLTYPE OnPushContext(ITfContext*) override { detach(); return S_OK; }
    HRESULT STDMETHODCALLTYPE OnPopContext(ITfContext*) override { detach(); return S_OK; }
    HRESULT STDMETHODCALLTYPE OnCompositionTerminated(TfEditCookie cookie, ITfComposition* object) override {
        if (composition_.owns(object)) {
            composition_.cancel(context_.Get(), cookie, true, true, true);
            clear();
        }
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE OnEndEdit(ITfContext* ctx, TfEditCookie cookie, ITfEditRecord* record) override {
        if (ctx == context_.Get() && !ownEdit_ && (input_.visible() || input_.pending())) {
            // External edits may change text in place without moving the
            // caret. Never accept an earlier prediction into the new text.
            BOOL changed = FALSE;
            ComPtr<IEnumTfRanges> ranges;
            ComPtr<ITfRange> range;
            ULONG count = 0;
            auto selected = selection(ctx, cookie);
            if (!record || !available(ctx) || !selected || !normalScope(ctx, cookie, selected.Get())) {
                clear();
            } else if (FAILED(record->GetSelectionStatus(&changed)) || changed ||
                FAILED(record->GetTextAndPropertyUpdates(TF_GTP_INCL_TEXT, nullptr, 0, &ranges)) ||
                !ranges || FAILED(ranges->Next(1, &range, &count)) || count) clear(true);
        }
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE OnLayoutChange(ITfContext* ctx, TfLayoutCode code, ITfContextView*) override {
        if (!enabled_ || !timer_ || ctx != context_.Get() || !input_.visible()) return S_OK;
        if (code == TF_LC_DESTROY) {
            layoutRetries_ = 0;
            caret_ = end_ = {};
            panel_.hide();
        } else if (layoutRetries_ != kLayoutAttempts) {
            // Notifications can arrive inside the host's lock. Coalesce them
            // and read the active view on the next message-loop tick.
            layoutRetries_ = kLayoutAttempts;
            SetTimer(timer_, 1, 10, nullptr);
        }
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE OnTestKeyDown(ITfContext* ctx, WPARAM vk, LPARAM l, BOOL* eaten) override {
        if (!eaten) return E_POINTER;
        *eaten = FALSE;
        if (!enabled_ || !available(ctx)) { clear(); return S_OK; }
        if (context_ && (context_.Get() != ctx || focus_ != GetFocus())) detach();
        if (pendingShift_ && (pendingShift_.Get() != ctx || pendingFocus_ != GetFocus())) clear();
        auto key = Key::current(vk);
        if (key.shiftKey()) {
            // IMM hosts may not translate a consumed VK_PROCESSKEY release.
            // Let both Shift messages pass; defer the edit until after testing.
            if (passShift_ && timer_) {
                if (!(l & (1L << 30))) {
                    shift_ = !key.shortcut;
                    shiftFocus_ = GetFocus();
                }
                return S_OK;
            }
            if (!(l & (1L << 30))) shift_ = !key.shortcut;
            *eaten = shift_;
            return S_OK;
        }
        shift_ = false;
        *eaten = input_.wants(key, panel_.ghostVisible(), pendingTaps_);
        if (!*eaten && !pendingTaps_) clear();
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE OnKeyDown(ITfContext* ctx, WPARAM vk, LPARAM l, BOOL* eaten) override {
        if (!eaten) return E_POINTER;
        auto key = Key::current(vk);
        if (key.shiftKey()) {
            if (passShift_ && timer_) return OnTestKeyDown(ctx, vk, l, eaten);
            if (!(l & (1L << 30))) shift_ = enabled_ && !key.shortcut && available(ctx);
            *eaten = shift_;
            return S_OK;
        }
        shift_ = false;
        // Some hosts dispatch the next key before our posted messages.
        // Apply earlier taps here, outside preflight, before starting pinyin.
        while (pendingTaps_ && pendingShift_.Get() == ctx) finishShift(shiftSerial_);
        return processKey(ctx, key, eaten);
    }
    HRESULT STDMETHODCALLTYPE OnTestKeyUp(ITfContext* ctx, WPARAM vk, LPARAM, BOOL* eaten) override {
        if (!eaten) return E_POINTER;
        auto key = Key::current(vk);
        if (passShift_ && timer_) {
            *eaten = FALSE;
            // A repeated test of the same release must not post a second toggle.
            if (!std::exchange(shift_, false) || !key.shiftKey() || key.shortcut ||
                !enabled_ || ownEdit_ || !available(ctx) || shiftFocus_ != GetFocus()) return S_OK;
            // Separate taps can arrive before the host pumps posted messages.
            // Share a generation only while they target the same editor.
            if (pendingShift_.Get() != ctx || pendingFocus_ != shiftFocus_) {
                ++shiftSerial_;
                pendingFocus_ = shiftFocus_;
                pendingShift_ = ctx;
                pendingTaps_ = 0;
            }
            if (PostMessageW(timer_, kToggleShift, shiftSerial_, 0)) ++pendingTaps_;
            else if (!pendingTaps_) pendingShift_.Reset();
            return S_OK;
        }
        *eaten = enabled_ && shift_ && key.shiftKey() && !key.shortcut && available(ctx);
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE OnKeyUp(ITfContext* ctx, WPARAM vk, LPARAM l, BOOL* eaten) override {
        auto hr = OnTestKeyUp(ctx, vk, l, eaten);
        if (SUCCEEDED(hr) && *eaten) {
            shift_ = false;
            return processKey(ctx, {VK_SHIFT}, eaten);
        }
        return hr;
    }
    HRESULT STDMETHODCALLTYPE OnPreservedKey(ITfContext*, REFGUID, BOOL* eaten) override {
        if (!eaten) return E_POINTER;
        *eaten = FALSE;
        return S_OK;
    }

private:
    class Edit;
    static constexpr int kLayoutAttempts = 5;
    HRESULT processKey(ITfContext*, Key, BOOL*);
    void refreshLayout();
    static constexpr UINT kToggleShift = WM_APP + 23;
    void finishShift(WPARAM serial) {
        if (serial != shiftSerial_ || !pendingTaps_) return;
        auto ctx = pendingShift_;
        if (--pendingTaps_ == 0) pendingShift_.Reset();
        if (!enabled_ || ownEdit_ || !pendingFocus_ || pendingFocus_ != GetFocus() ||
            GetForegroundWindow() != GetAncestor(pendingFocus_, GA_ROOT)) return;
        ComPtr<ITfDocumentMgr> doc;
        ComPtr<ITfContext> top;
        if (!manager_ || FAILED(manager_->GetFocus(&doc)) || !doc ||
            FAILED(doc->GetTop(&top)) || top.Get() != ctx.Get()) return;
        BOOL handled = FALSE;
        processKey(ctx.Get(), {VK_SHIFT}, &handled);
    }
    void clear(bool external = false) {
        pendingTaps_ = 0;
        pendingShift_.Reset();
        shift_ = false;
        clearInput(external);
    }
    void clearInput(bool external = false) {
        layoutRetries_ = 0;
        caret_ = end_ = {};
        if (timer_) KillTimer(timer_, 1);
        panel_.hide();
        input_.cancel();
        composition_.discard(context_.Get(), client_, external);
    }
    void detach() {
        clear();
        auto source = query<ITfSource>(context_.Get());
        if (source && editCookie_ != TF_INVALID_COOKIE) source->UnadviseSink(editCookie_);
        if (source && layoutCookie_ != TF_INVALID_COOKIE) source->UnadviseSink(layoutCookie_);
        editCookie_ = layoutCookie_ = TF_INVALID_COOKIE;
        context_.Reset();
        focus_ = nullptr;
    }
    void attach(ITfContext* ctx) {
        if (ctx == context_.Get() && focus_ == GetFocus()) return;
        if (context_) detach();
        focus_ = GetFocus();
        context_ = ctx;
        auto source = query<ITfSource>(ctx);
        if (source) {
            source->AdviseSink(__uuidof(ITfTextEditSink), static_cast<ITfTextEditSink*>(this), &editCookie_);
            source->AdviseSink(kTextLayoutSink, static_cast<ITfTextLayoutSink*>(this), &layoutCookie_);
        }
    }
    bool edit(ITfContext* ctx, TfEditCookie cookie, Key key) {
        auto selected = selection(ctx, cookie);
        TF_STATUS status{};
        if (!selected || !normalScope(ctx, cookie, selected.Get()) || !available(ctx, &status) ||
            ctx != context_.Get() || focus_ != GetFocus()) {
            if (ctx == context_.Get()) composition_.cancel(ctx, cookie);
            clear();
            return false;
        }
        if (key.shiftKey()) {
            composition_.cancel(ctx, cookie);
            // A later Shift may already be held or queued for this editor.
            clearInput();
            input_.toggleEnglish();
            auto current = selection(ctx, cookie);
            panel_.mode(focus_, CaretLayout(ctx, cookie, focus_).at(current.Get()), input_.english());
            return true;
        }
        if (!input_.press(key, panel_.ghostVisible())) {
            composition_.cancel(ctx, cookie);
            clear();
            return false;
        }
        auto text = input_.commit();
        // A terminal only owns the current composition. Don't read command
        // context, send it to the model, or compete with shell completion.
        bool predict = !console_ && input_.wantsContext() && editCookie_ != TF_INVALID_COOKIE && timer_ &&
                       documentHost(focus_, status.dwStaticFlags);
        auto target = composition_.active() ? composition_.range() : selected;
        if (!target) { clear(); return false; }
        std::wstring prefix, suffix;
        if (predict) {
            // Use the outside edges of the marked range. Raw pinyin is never
            // mistaken for committed context, even with the caret in its middle.
            prefix = nearby(target.Get(), cookie, true);
            suffix = nearby(target.Get(), cookie, false);
            midLine_ = !suffix.empty() && suffix.front() != L'\r' && suffix.front() != L'\n';
        }
        if (!text.empty()) {
            bool ok = composition_.active() ? composition_.commit(ctx, cookie, text) : insert(ctx, cookie, text);
            if (!ok) { composition_.cancel(ctx, cookie); clear(); return false; }
            if (!enabled_ || context_.Get() != ctx || focus_ != GetFocus()) { clear(); return true; }
            selected = selection(ctx, cookie);
        }
        const auto& state = input_.state();
        if (*state.preedit) {
            if (composition_.start(ctx, cookie, selected.Get(), this) &&
                !composition_.update(ctx, cookie, state.preedit, state.cursor))
                composition_.cancel(ctx, cookie);
        } else if (composition_.active()) {
            composition_.cancel(ctx, cookie);
        }
        if (!enabled_ || ctx != context_.Get() || focus_ != GetFocus()) { clear(); return true; }
        if (predict) input_.suggest(prefix + text, suffix, timer_);
        if (!state.composing() && composition_.active()) composition_.cancel(ctx, cookie);
        // The caret returned during a write can still be the pre-commit one.
        // Show candidates immediately, but locate completions after the lock.
        caret_ = end_ = {};
        layoutRetries_ = input_.visible() ? kLayoutAttempts : 0;
        if (state.composing()) locate(ctx, cookie, selected.Get());
        display();
        return true;
    }
    void locate(ITfContext* ctx, TfEditCookie cookie, ITfRange* selected) {
        CaretLayout layout(ctx, cookie, focus_);
        auto span = composition_.range();
        if (span) {
            ComPtr<ITfRange> end;
            if (SUCCEEDED(span->Clone(&end)) && end && SUCCEEDED(end->Collapse(cookie, TF_ANCHOR_END)))
                end_ = layout.at(end.Get());
            if (SUCCEEDED(span->Collapse(cookie, TF_ANCHOR_START))) caret_ = layout.at(span.Get());
        } else if (!composition_.active()) {
            end_ = caret_ = layout.at(selected);
        }
        if (caret_.bottom > caret_.top && end_.bottom > end_.top) layoutRetries_ = 0;
        else if (caret_.bottom <= caret_.top) caret_ = end_;
    }
    void display() {
        panel_.update(focus_, caret_, input_.state(), end_, !composition_.active(), midLine_);
        if (timer_) {
            if (input_.pending() || input_.visible()) {
                int delay = input_.pending() ? input_.pollDelay() : 100;
                if (layoutRetries_) delay = std::min(delay, 10 << (kLayoutAttempts - layoutRetries_));
                SetTimer(timer_, 1, delay, nullptr);
            } else KillTimer(timer_, 1);
        }
    }
    static LRESULT CALLBACK timerProc(HWND hwnd, UINT msg, WPARAM w, LPARAM l, UINT_PTR, DWORD_PTR data) {
        auto self = reinterpret_cast<Service*>(data);
        if (msg == kToggleShift) {
            ComPtr<Service> keep(self);
            try { self->finishShift(w); } catch (...) { self->clear(); }
            return 0;
        }
        if ((msg != WM_TIMER || w != 1) && !self->input_.notification(msg, w))
            return DefSubclassProc(hwnd, msg, w, l);
        if (self->ownEdit_) return 0;
        if (!self->enabled_ || self->focus_ != GetFocus() || !available(self->context_.Get()) ||
            GetForegroundWindow() != GetAncestor(self->focus_, GA_ROOT)) {
            self->clear();
            return 0;
        }
        try {
            const bool changed = self->input_.poll();
            if (changed && *self->input_.state().ghost) self->layoutRetries_ = kLayoutAttempts;
            if (changed || self->layoutRetries_) {
                if (self->composition_.active() && !self->input_.state().composing()) {
                    self->clear();
                } else {
                    if (self->layoutRetries_ && self->input_.visible()) {
                        --self->layoutRetries_;
                        self->refreshLayout();
                    }
                    self->display();
                }
            }
            if (!self->input_.pending() && !self->input_.visible()) KillTimer(hwnd, 1);
        } catch (...) { self->clear(); }
        return 0;
    }

    std::atomic<ULONG> refs_{1};
    ComPtr<ITfThreadMgr> manager_;
    ComPtr<ITfContext> context_;
    TfClientId client_ = 0;
    DWORD documentCookie_ = TF_INVALID_COOKIE, focusCookie_ = TF_INVALID_COOKIE, editCookie_ = TF_INVALID_COOKIE;
    DWORD layoutCookie_ = TF_INVALID_COOKIE;
    int layoutRetries_ = 0;
    bool enabled_ = false, shift_ = false, ownEdit_ = false, midLine_ = false;
    bool console_ = false, passShift_ = false;
    ComPtr<ITfContext> pendingShift_;
    HWND shiftFocus_ = nullptr, pendingFocus_ = nullptr;
    WPARAM shiftSerial_ = 0;
    unsigned pendingTaps_ = 0;
    HWND timer_ = nullptr, focus_ = nullptr;
    RECT caret_{}, end_{};
    Composition composition_;
    Input input_;
    Panel panel_;
};

class Service::Edit final : public ITfEditSession, private ModuleLock {
public:
    Edit(Service* owner, ITfContext* ctx, Key key) : owner_(owner), ctx_(ctx), key_(key) {}
    Edit(Service* owner, ITfContext* ctx) : owner_(owner), ctx_(ctx), key_{}, layoutOnly_(true) {}
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID id, void** result) override {
        if (!result) return E_POINTER;
        *result = nullptr;
        if (id != IID_IUnknown && id != __uuidof(ITfEditSession)) return E_NOINTERFACE;
        *result = static_cast<ITfEditSession*>(this);
        AddRef();
        return S_OK;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs_; }
    ULONG STDMETHODCALLTYPE Release() override {
        auto count = --refs_;
        if (!count) delete this;
        return count;
    }
    HRESULT STDMETHODCALLTYPE DoEditSession(TfEditCookie cookie) override {
        try {
            if (layoutOnly_) {
                if (ctx_ == owner_->context_ && owner_->focus_ == GetFocus()) {
                    auto caret = selection(ctx_.Get(), cookie);
                    if (caret) {
                        if (canInspectComposition(ctx_.Get(), cookie, caret.Get()))
                            owner_->locate(ctx_.Get(), cookie, caret.Get());
                        else owner_->clear();
                    }
                }
            } else handled = owner_->edit(ctx_.Get(), cookie, key_);
            return S_OK;
        } catch (...) { owner_->clear(); return E_FAIL; }
    }
    bool handled = false;
private:
    std::atomic<ULONG> refs_{1};
    ComPtr<Service> owner_;
    ComPtr<ITfContext> ctx_;
    Key key_;
    bool layoutOnly_ = false;
};

void Service::refreshLayout() {
    // A denied read lock must never reuse geometry from a previous edit.
    caret_ = end_ = {};
    auto ctx = context_;
    if (!ctx) return;
    auto session = new (std::nothrow) Edit(this, ctx.Get());
    if (!session) return;
    HRESULT result = E_FAIL;
    ownEdit_ = true;
    ctx->RequestEditSession(client_, session, TF_ES_SYNC | TF_ES_READ, &result);
    ownEdit_ = false;
    session->Release();
}

HRESULT Service::processKey(ITfContext* ctx, Key key, BOOL* eaten) {
    if (!eaten) return E_POINTER;
    *eaten = FALSE;
    if (!enabled_ || ownEdit_ || !available(ctx) ||
        (!key.shiftKey() && !input_.wants(key, panel_.ghostVisible()))) {
        clear();
        return S_OK;
    }
    attach(ctx);
    auto session = new (std::nothrow) Edit(this, ctx, key);
    if (!session) return E_OUTOFMEMORY;
    HRESULT status = E_FAIL;
    ownEdit_ = true;
    auto hr = ctx->RequestEditSession(client_, session, TF_ES_SYNC | TF_ES_READWRITE, &status);
    ownEdit_ = false;
    if (FAILED(hr) || FAILED(status)) clear();
    else *eaten = session->handled;
    session->Release();
    return S_OK;
}
}  // namespace

bool canInspectComposition(ITfContext* ctx, TfEditCookie cookie, ITfRange* span) {
    // A previously valid range can have become private by the time an
    // external edit or an asynchronous termination callback is delivered.
    return available(ctx) && normalScope(ctx, cookie, span);
}

HRESULT createProcessor(REFIID iid, void** result) try {
    auto service = new Service;
    auto hr = service->QueryInterface(iid, result);
    service->Release();
    return hr;
} catch (...) {
    return E_FAIL;
}
}  // namespace yxw
