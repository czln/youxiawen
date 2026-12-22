#include "composition.h"

namespace yxw {
namespace {
bool setCaret(ITfContext* ctx, TfEditCookie cookie, ITfRange* span, LONG distanceFromEnd) {
    ComPtr<ITfRange> caret;
    if (FAILED(span->Clone(&caret)) || !caret ||
        FAILED(caret->Collapse(cookie, TF_ANCHOR_END))) return false;
    if (distanceFromEnd > 0) {
        LONG shifted = 0;
        if (FAILED(caret->ShiftStart(cookie, -distanceFromEnd, &shifted, nullptr)) ||
            shifted != -distanceFromEnd || FAILED(caret->Collapse(cookie, TF_ANCHOR_START))) return false;
    }
    TF_SELECTION sel{caret.Get(), {TF_AE_NONE, FALSE}};
    return SUCCEEDED(ctx->SetSelection(cookie, 1, &sel));
}

// OnEndEdit is read-only and focus notifications may arrive without a write
// lock. Transfer ownership of the old composition to its own cleanup session.
// A delayed cleanup can never address the next document's composition.
class Cleanup final : public ITfEditSession, private ModuleLock {
public:
    Cleanup(ITfContext* ctx, Composition&& composition, bool external)
        : ctx_(ctx), composition_(std::move(composition)), external_(external) {}
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID id, void** ptr) override {
        if (!ptr) return E_POINTER;
        *ptr = nullptr;
        if (id != IID_IUnknown && id != __uuidof(ITfEditSession)) return E_NOINTERFACE;
        *ptr = static_cast<ITfEditSession*>(this);
        AddRef();
        return S_OK;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs_; }
    ULONG STDMETHODCALLTYPE Release() override {
        ULONG refs = --refs_;
        if (!refs) delete this;
        return refs;
    }
    HRESULT STDMETHODCALLTYPE DoEditSession(TfEditCookie cookie) override {
        composition_.cancel(ctx_.Get(), cookie, external_, false, external_);
        return S_OK;
    }
private:
    std::atomic<ULONG> refs_{1};
    ComPtr<ITfContext> ctx_;
    Composition composition_;
    bool external_;
};
}  // namespace

ComPtr<ITfRange> Composition::range() const {
    ComPtr<ITfRange> span;
    if (handle_ && FAILED(handle_->GetRange(&span))) span.Reset();
    return span;
}

bool Composition::start(ITfContext* ctx, TfEditCookie cookie, ITfRange* selected, ITfCompositionSink* sink) {
    if (handle_) return true;
    auto compositions = query<ITfContextComposition>(ctx);
    if (!compositions || !selected) return false;
    BOOL empty = FALSE;
    if (FAILED(selected->IsEmpty(cookie, &empty))) return false;
    std::wstring saved;
    if (!empty) {
        // Preserve the original selection for Esc. Large or embedded selections
        // stay untouched until commit, with preedit shown by the fallback panel.
        wchar_t buffer[4097];
        ULONG size = 0;
        if (FAILED(selected->GetText(cookie, 0, buffer, DWORD(std::size(buffer)), &size)) ||
            !size || size >= std::size(buffer)) return false;
        saved.assign(buffer, size);
        if (saved.find(L'\ufffc') != std::wstring::npos) return false;
    }
    ComPtr<ITfComposition> started;
    if (FAILED(compositions->StartComposition(cookie, selected, sink, &started)) || !started) return false;
    original_ = std::move(saved);
    spelling_.clear();
    handle_ = std::move(started);
    return true;
}

bool Composition::update(ITfContext* ctx, TfEditCookie cookie, const std::wstring& text, size_t cursor) {
    auto span = range();
    if (!span || cursor > text.size()) return false;
    if (spelling_ != text) {
        if (FAILED(span->SetText(cookie, 0, text.data(), LONG(text.size())))) return false;
        spelling_ = text;
    }
    return setCaret(ctx, cookie, span.Get(), LONG(text.size() - cursor));
}

bool Composition::commit(ITfContext* ctx, TfEditCookie cookie, const std::wstring& text) {
    auto span = range();
    if (!span || FAILED(span->SetText(cookie, 0, text.data(), LONG(text.size())))) return false;
    auto finished = std::move(handle_);
    original_.clear();
    spelling_.clear();
    setCaret(ctx, cookie, span.Get(), 0);
    if (finished) finished->EndComposition(cookie);
    return true;
}

void Composition::cancel(ITfContext* ctx, TfEditCookie cookie, bool preserveCaret, bool terminated, bool checkText) {
    auto span = range();
    auto finished = std::move(handle_);
    if (!finished) return;
    bool restore = span && !spelling_.empty();
    if (restore && checkText) {
        // Never roll back unrelated text after an editor has replaced our span.
        wchar_t text[257];
        ULONG count = 0;
        restore = ctx && canInspectComposition(ctx, cookie, span.Get()) &&
                  SUCCEEDED(span->GetText(cookie, 0, text, DWORD(std::size(text)), &count)) &&
                  spelling_.size() == count && spelling_.compare(0, count, text, count) == 0;
    }
    ComPtr<ITfRange> savedCaret;
    if (restore && preserveCaret && ctx) {
        TF_SELECTION current{};
        ULONG fetched = 0;
        if (SUCCEEDED(ctx->GetSelection(cookie, TF_DEFAULT_SELECTION, 1, &current, &fetched)) && fetched)
            savedCaret.Attach(current.range);
    }
    if (restore && SUCCEEDED(span->SetText(cookie, 0, original_.c_str(), LONG(original_.size()))) && ctx) {
        TF_SELECTION sel{savedCaret ? savedCaret.Get() : span.Get(), {TF_AE_END, FALSE}};
        ctx->SetSelection(cookie, 1, &sel);
    }
    original_.clear();
    spelling_.clear();
    if (!terminated) finished->EndComposition(cookie);
}

void Composition::discard(ITfContext* ctx, TfClientId client, bool external) {
    if (!active() || !ctx) return;
    auto cleanup = new (std::nothrow) Cleanup(ctx, std::move(*this), external);
    if (!cleanup) return;
    HRESULT result = E_FAIL;
    ctx->RequestEditSession(client, cleanup, TF_ES_READWRITE | TF_ES_ASYNCDONTCARE, &result);
    cleanup->Release();
}
}  // namespace yxw
