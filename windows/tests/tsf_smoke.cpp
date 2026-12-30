// Real Windows TSF manager + document + edit locks, backed only by synthetic
// text. By default load the in-process server directly, without switching
// input sources. --registered tests TSF routing. --context-ai tests access
// to surrounding text without a foreground window. --layout-ai additionally
// requires a foreground test window. Both use an isolated local model.
// --comless-shift exercises deferred Shift in a foreground window without a model.
#include "tsf.h"
#include "terminal_context.h"
#include "panel.h"
#include "pipe.h"
#include "win_util.h"
#include <chrono>
#include <inputscope.h>
#include <iostream>

using namespace yxw;
namespace {
void check(bool ok, const char* message) {
    if (!ok) throw std::runtime_error(message);
}
void success(HRESULT hr, const char* message) {
    if (FAILED(hr)) {
        std::cerr << "HRESULT " << std::hex << unsigned(hr) << '\n';
        throw std::runtime_error(message);
    }
}
constexpr GUID kScope{0x1713dd5a, 0x68e7, 0x4a5b, {0x9a,0xf6,0x59,0x2a,0x59,0x5c,0x77,0x8d}};

class Store final : public ITextStoreACP, public ITfInputScope {
public:
    HWND hwnd = nullptr;
    std::wstring text = L"开头旧词结尾";
    TS_SELECTION_ACP range{2, 4, {TS_AE_END, FALSE}};
    InputScope scope = IS_DEFAULT;
    bool readonly = false, transitory = false;
    ULONG reads = 0;
    RECT caret{80, 90, 81, 110}, viewport{50, 50, 800, 400};
    HRESULT layout = S_OK;
    bool clipped = false;
    unsigned layoutQueries = 0;
    ComPtr<ITextStoreACPSink> sink;
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID iid, void** out) override {
        *out = nullptr;
        if (iid == IID_IUnknown || iid == __uuidof(ITextStoreACP)) *out = static_cast<ITextStoreACP*>(this);
        else if (iid == __uuidof(ITfInputScope)) *out = static_cast<ITfInputScope*>(this);
        else return E_NOINTERFACE;
        AddRef();
        return S_OK;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs; }
    ULONG STDMETHODCALLTYPE Release() override {
        auto count = --refs;
        if (!count) delete this;
        return count;
    }
    HRESULT STDMETHODCALLTYPE AdviseSink(REFIID, IUnknown* listener, DWORD) override {
        sink = query<ITextStoreACPSink>(listener);
        return sink ? S_OK : E_NOINTERFACE;
    }
    HRESULT STDMETHODCALLTYPE UnadviseSink(IUnknown*) override { sink.Reset(); return S_OK; }
    HRESULT STDMETHODCALLTYPE RequestLock(DWORD flags, HRESULT* hr) override {
        *hr = sink->OnLockGranted(flags);
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetStatus(TS_STATUS* status) override {
        *status = {readonly ? DWORD(TS_SD_READONLY) : 0,
                   TS_SS_NOHIDDENTEXT | (transitory ? DWORD(TS_SS_TRANSITORY) : 0)};
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE QueryInsert(LONG start, LONG end, ULONG, LONG* a, LONG* b) override {
        *a = start; *b = end; return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetSelection(ULONG, ULONG count, TS_SELECTION_ACP* out, ULONG* n) override {
        *n = count ? 1 : 0;
        if (count) *out = range;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE SetSelection(ULONG count, const TS_SELECTION_ACP* in) override {
        if (count) range = *in;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetText(LONG start, LONG end, WCHAR* plain, ULONG cap, ULONG* n,
                                      TS_RUNINFO* runs, ULONG maxRuns, ULONG* used, LONG* next) override {
        ++reads;
        if (end == -1) end = LONG(text.size());
        if (start < 0 || end < start || end > LONG(text.size())) return TS_E_INVALIDPOS;
        ULONG amount = ULONG(end - start);
        if (cap) amount = std::min(cap, amount);
        if (plain && cap) text.copy(plain, amount, start);
        if (n) *n = cap ? amount : 0;
        if (maxRuns && amount) runs[0] = {amount, TS_RT_PLAIN};
        if (used) *used = maxRuns && amount ? 1 : 0;
        *next = start + amount;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE SetText(DWORD, LONG start, LONG end, const WCHAR* s, ULONG size,
                                      TS_TEXTCHANGE* change) override {
        if (readonly) return TS_E_READONLY;
        text.replace(start, end - start, s, size);
        *change = {start, end, start + LONG(size)};
        range.acpStart = range.acpEnd = change->acpNewEnd;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE InsertTextAtSelection(DWORD flags, const WCHAR* s, ULONG size, LONG* start,
                                                    LONG* end, TS_TEXTCHANGE* change) override {
        auto a = range.acpStart, b = range.acpEnd;
        if (start) *start = a;
        if (end) *end = (flags & TS_IAS_QUERYONLY) ? b : a + LONG(size);
        if (flags & TS_IAS_QUERYONLY) return S_OK;
        return SetText(0, a, b, s, size, change);
    }
    HRESULT STDMETHODCALLTYPE GetFormattedText(LONG, LONG, IDataObject**) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE GetEmbedded(LONG, REFGUID, REFIID, IUnknown**) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE QueryInsertEmbedded(const GUID*, const FORMATETC*, BOOL*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE InsertEmbedded(DWORD, LONG, LONG, IDataObject*, TS_TEXTCHANGE*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE InsertEmbeddedAtSelection(DWORD, IDataObject*, LONG*, LONG*, TS_TEXTCHANGE*) override {
        return E_NOTIMPL;
    }
    HRESULT STDMETHODCALLTYPE RequestSupportedAttrs(DWORD, ULONG n, const TS_ATTRID* attrs) override {
        wantsScope = false;
        for (ULONG i = 0; i < n; ++i) wantsScope |= attrs[i] == kScope;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE RequestAttrsAtPosition(LONG, ULONG n, const TS_ATTRID* ids, DWORD flags) override {
        return RequestSupportedAttrs(flags, n, ids);
    }
    HRESULT STDMETHODCALLTYPE RequestAttrsTransitioningAtPosition(LONG, ULONG, const TS_ATTRID*, DWORD) override {
        wantsScope = false;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE FindNextAttrTransition(LONG, LONG halt, ULONG, const TS_ATTRID*, DWORD,
                                                     LONG* next, BOOL* found, LONG* offset) override {
        *next = halt; *found = FALSE; *offset = 0; return S_OK;
    }
    HRESULT STDMETHODCALLTYPE RetrieveRequestedAttrs(ULONG cap, TS_ATTRVAL* attrs, ULONG* fetched) override {
        *fetched = 0;
        if (cap && wantsScope) {
            attrs->idAttr = kScope;
            attrs->dwOverlapId = 0;
            attrs->varValue.vt = VT_UNKNOWN;
            attrs->varValue.punkVal = static_cast<ITfInputScope*>(this);
            AddRef();
            *fetched = 1;
        }
        wantsScope = false;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetEndACP(LONG* end) override { *end = LONG(text.size()); return S_OK; }
    HRESULT STDMETHODCALLTYPE GetActiveView(TsViewCookie* view) override { *view = 1; return S_OK; }
    HRESULT STDMETHODCALLTYPE GetACPFromPoint(TsViewCookie, const POINT*, DWORD, LONG*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE GetTextExt(TsViewCookie, LONG, LONG, RECT* rect, BOOL* cut) override {
        ++layoutQueries;
        *rect = caret; *cut = clipped; return layout;
    }
    HRESULT STDMETHODCALLTYPE GetScreenExt(TsViewCookie, RECT* rect) override {
        *rect = viewport; return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetWnd(TsViewCookie, HWND* win) override { *win = hwnd; return S_OK; }
    HRESULT STDMETHODCALLTYPE GetInputScopes(InputScope** values, UINT* n) override {
        *values = static_cast<InputScope*>(CoTaskMemAlloc(sizeof(InputScope)));
        **values = scope; *n = 1; return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetPhrase(BSTR**, UINT*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE GetRegularExpression(BSTR*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE GetSRGS(BSTR*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE GetXML(BSTR*) override { return E_NOTIMPL; }
private:
    ULONG refs = 1;
    bool wantsScope = false;
};

// Windows refuses foreground sink registration for an uninstalled TIP.
// Only substitute the keyboard registration point, leaving the document,
// focus sinks, input scope properties, ranges and edit-session locks to TSF.
class TestHost final : public ITfThreadMgr, public ITfKeystrokeMgr {
public:
    explicit TestHost(ITfThreadMgr* manager) : manager_(manager) {}
    ComPtr<ITfKeyEventSink> keys;
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID id, void** out) override {
        if (id == __uuidof(ITfKeystrokeMgr)) *out = static_cast<ITfKeystrokeMgr*>(this);
        else if (id == IID_IUnknown || id == __uuidof(ITfThreadMgr)) *out = static_cast<ITfThreadMgr*>(this);
        else return manager_->QueryInterface(id, out);
        AddRef();
        return S_OK;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs_; }
    ULONG STDMETHODCALLTYPE Release() override { return --refs_; }
    HRESULT STDMETHODCALLTYPE AdviseKeyEventSink(TfClientId, ITfKeyEventSink* sink, BOOL foreground) override {
        if (!foreground || keys) return E_INVALIDARG;
        keys = sink;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE UnadviseKeyEventSink(TfClientId) override { keys.Reset(); return S_OK; }
    HRESULT STDMETHODCALLTYPE GetForeground(CLSID*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE TestKeyDown(WPARAM, LPARAM, BOOL*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE TestKeyUp(WPARAM, LPARAM, BOOL*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE KeyDown(WPARAM, LPARAM, BOOL*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE KeyUp(WPARAM, LPARAM, BOOL*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE GetPreservedKey(ITfContext*, const TF_PRESERVEDKEY*, GUID*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE IsPreservedKey(REFGUID, const TF_PRESERVEDKEY*, BOOL*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE PreserveKey(TfClientId, REFGUID, const TF_PRESERVEDKEY*, const WCHAR*, ULONG) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE UnpreserveKey(REFGUID, const TF_PRESERVEDKEY*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE SetPreservedKeyDescription(REFGUID, const WCHAR*, ULONG) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE GetPreservedKeyDescription(REFGUID, BSTR*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE SimulatePreservedKey(ITfContext*, REFGUID, BOOL*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE Activate(TfClientId*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE Deactivate() override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE CreateDocumentMgr(ITfDocumentMgr**) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE EnumDocumentMgrs(IEnumTfDocumentMgrs**) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE GetFocus(ITfDocumentMgr** out) override { return manager_->GetFocus(out); }
    HRESULT STDMETHODCALLTYPE SetFocus(ITfDocumentMgr*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE AssociateFocus(HWND, ITfDocumentMgr*, ITfDocumentMgr**) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE IsThreadFocus(BOOL* focus) override { return manager_->IsThreadFocus(focus); }
    HRESULT STDMETHODCALLTYPE GetFunctionProvider(REFCLSID, ITfFunctionProvider**) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE EnumFunctionProviders(IEnumTfFunctionProviders**) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE GetGlobalCompartment(ITfCompartmentMgr**) override { return E_NOTIMPL; }
private:
    ITfThreadMgr* manager_;
    ULONG refs_ = 1;
};

void pump(HWND hwnd, bool pause = true) {
    MSG msg{};
    while (PeekMessageW(&msg, nullptr, 0, 0, PM_REMOVE)) {
        check(msg.message != WM_QUIT && IsWindow(hwnd), "Test canceled");
        if (msg.message < WM_KEYFIRST || msg.message > WM_KEYLAST) DispatchMessageW(&msg);
    }
    if (pause) Sleep(10);
}

// Only look at popups owned by this synthetic editor on this thread.
struct PopupProbe { HWND owner; bool ghost; RECT bounds{}; };
BOOL CALLBACK findPopup(HWND hwnd, LPARAM data) {
    auto& p = *reinterpret_cast<PopupProbe*>(data);
    constexpr auto flags = WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE;
    const auto style = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
    if (GetWindow(hwnd, GW_OWNER) == p.owner && IsWindowVisible(hwnd) &&
        (style & flags) == flags && bool(style & WS_EX_TRANSPARENT) == p.ghost) GetWindowRect(hwnd, &p.bounds);
    return TRUE;
}
RECT popupBounds(HWND editor, bool ghost) {
    PopupProbe probe{editor, ghost};
    EnumThreadWindows(GetCurrentThreadId(), findPopup, reinterpret_cast<LPARAM>(&probe));
    return probe.bounds;
}
bool popupVisible(HWND editor, bool ghost) {
    auto rect = popupBounds(editor, ghost);
    return !IsRectEmpty(&rect);
}

// Earlier input tests deliberately select other homophones, which Rime
// learns. Find 是 in the unranked list before typing without a message pump.
UINT shiKey(const fs::path& home) {
    Input probe(home);
    for (auto c : std::string("SHI")) check(probe.press({UINT(c)}), "Find layout fixture candidate");
    const auto& state = probe.state();
    for (UINT i = 0; i < state.count; ++i)
        if (std::wstring_view(state.candidates[i]) == L"是") return i ? '1' + i : VK_SPACE;
    throw std::runtime_error("Missing layout fixture candidate");
}

// Opt-in foreground test. Real TSF edit locks, model replies and popup
// windows, with a synthetic document whose layout can lag a commit.
void ghostLayout(Store* store, const std::function<bool(UINT)>& key, const fs::path& home) {
    auto window = store->hwnd;
    auto focus = GetFocus();
    check(focus && GetAncestor(focus, GA_ROOT) == window, "Layout test focus");
    auto wait = [&](auto ready, ULONGLONG timeout) {
        auto until = GetTickCount64() + timeout;
        do {
            pump(window);
            check(GetForegroundWindow() == window && GetFocus() == focus, "Layout test lost focus");
            if (ready()) return true;
        } while (GetTickCount64() < until);
        return false;
    };
    pump(window);
    DestroyCaret(); // A rendered editor need not have a Win32 caret.
    auto notify = [&] {
        success(store->sink->OnLayoutChange(TS_LC_CHANGE, 1), "Notify layout change");
    };
    auto visible = [&] { return popupVisible(window, true); };
    auto hidden = [&] { return !visible(); };
    auto nearCaret = [&] {
        auto rect = popupBounds(window, true);
        return !IsRectEmpty(&rect) && std::abs(rect.left - store->caret.right) < 32 &&
               std::abs(rect.top - store->caret.top) < 32;
    };
    auto commit = [&](HRESULT layout) {
        std::wstring prefix = L"中华人民共和国的首都";
        TS_TEXTCHANGE change{0, LONG(store->text.size()), LONG(prefix.size())};
        store->text = prefix;
        store->range.acpStart = store->range.acpEnd = change.acpNewEnd;
        success(store->sink->OnTextChange(0, &change), "Change layout fixture");
        success(store->sink->OnSelectionChange(), "Select layout fixture");
        auto select = shiKey(home);
        for (auto c : std::string("SHI")) check(key(c), "Layout test pinyin");
        store->layout = layout;
        store->layoutQueries = 0;
        check(key(select) && store->text == prefix + L"是", "Layout test commit");
    };
    commit(S_OK);
    check(wait(nearCaret, 20000), "No suggestion at the control caret");
    check(key(VK_TAB) && store->text.find(L"是北京") != std::wstring::npos, "Visible Tab completion");
    commit(TS_E_NOLAYOUT);
    // In a registered context other TSF clients also query GetTextExt in
    // the same message turn. Count retry rounds, not calls by all clients.
    unsigned rounds = 0, previous = 0;
    auto observeLayout = [&] {
        if (std::exchange(previous, store->layoutQueries) != store->layoutQueries) ++rounds;
        return visible();
    };
    if (wait([&] { return observeLayout() || rounds >= 2; }, 3000) && visible()) {
        auto rect = popupBounds(window, true);
        std::cerr << "Window (" << store->viewport.left << "," << store->viewport.top << "), expected ("
                  << store->caret.left << "," << store->caret.top << "), ghost (" << rect.left << "," << rect.top
                  << "), queries " << store->layoutQueries << '\n';
        check(false, "Visible ghost without a caret");
    }
    check(rounds >= 2 && !wait(observeLayout, 400), "No retry or ghost without a caret");
    check(rounds <= 6, "Unbounded layout polling");
    store->layout = S_OK;
    notify();
    check(wait(nearCaret, 500), "Suggestion did not recover after layout");
    auto rect = popupBounds(window, true);
    std::cout << "No layout: hidden through " << rounds << " rounds. Caret (" << store->caret.left
              << "," << store->caret.top << "), recovered ghost (" << rect.left << "," << rect.top << ")\n";
    OffsetRect(&store->caret, -100, -32);
    notify();
    check(wait(nearCaret, 500), "Suggestion did not follow caret");
    auto original = store->caret;
    for (RECT bad : {RECT{}, RECT{0, 0, 1, 20}, RECT{original.left, original.top,
                     original.right, original.top + 513}}) {
        store->caret = bad;
        notify();
        check(wait(hidden, 500), "Empty or invalid geometry left stale ghost");
        store->caret = original;
        notify();
        check(wait(nearCaret, 500), "Valid caret did not restore ghost");
    }
    // Some editors finish layout a few frames later without notifying TSF.
    store->layout = TS_E_NOLAYOUT;
    store->layoutQueries = 0;
    notify();
    check(wait([&] { return hidden() && store->layoutQueries >= 2; }, 500), "Layout was not retried");
    store->layout = S_OK;
    check(wait(nearCaret, 500), "Layout did not recover without notification");
    // A native caret owned by the same control is a valid fallback. A
    // clipped TSF range must stay hidden even when that caret still exists.
    check(CreateCaret(focus, nullptr, 1, 20) && SetCaretPos(260, 12), "Create fallback caret");
    POINT native{260, 12};
    check(ClientToScreen(focus, &native), "Map fallback caret");
    store->caret = {native.x, native.y, native.x + 1, native.y + 20};
    store->layout = TS_E_NOLAYOUT;
    notify();
    check(wait(nearCaret, 500), "Native caret fallback missing");
    store->layout = S_OK;
    store->clipped = true;
    notify();
    check(wait(hidden, 500), "Clipped caret fell through to native position");
    check(DestroyCaret(), "Remove fallback caret");
    store->clipped = false;
    store->caret = original;
    // The write lock may still see the old line. No layout event accompanies
    // this move, so the incoming completion itself must refresh the anchor.
    commit(S_OK);
    OffsetRect(&store->caret, 100, 32);
    check(wait(visible, 3000) && nearCaret(), "New suggestion used pre-commit coordinates");
    store->clipped = true;
    notify();
    check(wait(hidden, 500), "Clipped suggestion still displayed");
    check(!key(VK_TAB) && store->text == L"中华人民共和国的首都是", "Tab accepted hidden ghost");
    store->clipped = false;
    std::cout << "Delayed and stale layout, movement, retry, clipping and hidden Tab passed\n";
}

void registeredKeys(ITfThreadMgrEx* manager, ITfDocumentMgr* document, Store* store,
                    const fs::path& expected, bool ai) {
    // No injected input. The manager dispatches key events only to our own
    // synthetic document. Never ask TSF to change a default or system profile.
    auto window = store->hwnd;
    Channel keepAlive(expected.parent_path());
    Reply hello;
    if (ai) check(keepAlive.send({}, hello) && hello.ai != AiStatus::off, "Isolated AI session required");
    BOOL focused = FALSE;
    const auto deadline = GetTickCount64() + 60000;
    ULONGLONG since = 0;
    while (GetTickCount64() < deadline) {
        pump(window);
        success(manager->IsThreadFocus(&focused), "Foreground focus");
        if (focused && GetForegroundWindow() == window && GetFocus() == window) {
            if (!since) since = GetTickCount64();
            if (GetTickCount64() - since >= 1000) break;
        } else since = 0;
    }
    std::cout << "Foreground: " << (GetForegroundWindow() == window)
              << ", edit focus: " << (GetFocus() == window) << ", TSF thread focus: " << focused << std::endl;
    check(since && focused && GetForegroundWindow() == window && GetFocus() == window, "Window inactive");
    ComPtr<ITfInputProcessorProfiles> profiles;
    success(CoCreateInstance(CLSID_TF_InputProcessorProfiles, nullptr, CLSCTX_INPROC_SERVER,
                             IID_PPV_ARGS(profiles.GetAddressOf())), "Input profiles");
    BOOL enabled = FALSE;
    success(profiles->IsEnabledLanguageProfile(kProcessor, kLanguage, kProfile, &enabled), "Profile status");
    check(enabled, "Profile disabled");
    auto keys = query<ITfKeystrokeMgr>(manager);
    auto profileMgr = query<ITfInputProcessorProfileMgr>(profiles.Get());
    check(keys && profileMgr, "TSF keyboard interfaces");
    TF_INPUTPROCESSORPROFILE installed{};
    success(profileMgr->GetProfile(TF_PROFILETYPE_INPUTPROCESSOR, kLanguage, kProcessor, kProfile,
                                    nullptr, &installed), "Installed profile");
    // TF_IPP_CAPS_COMLESSSUPPORT and TF_IPP_CAPS_IMMERSIVESUPPORT (Windows SDK).
    constexpr DWORD requiredCaps = 0x00000008 | 0x00010000;
    check((installed.dwCaps & requiredCaps) == requiredCaps, "Missing terminal capabilities");
    HKL layouts[256]{};
    int total = GetKeyboardLayoutList(256, layouts);
    HKL chinese = nullptr;
    for (int i = 0; i < total; ++i)
        if (LOWORD(ULONG_PTR(layouts[i])) == kLanguage) chinese = layouts[i];
    check(chinese, "No Simplified Chinese keyboard installed");
    struct Restore {
        HKL layout;
        ~Restore() { if (layout) ActivateKeyboardLayout(layout, 0); }
    } restore{ActivateKeyboardLayout(chinese, 0)};
    check(restore.layout, "Switch test thread locale");
    success(manager->SetFocus(document), "Focus before activation");
    // A language change can still have a previous keyboard activation queued.
    // Drain it, then require the foreground sink AND the profile to agree.
    for (int i = 0; i < 15; ++i) pump(window);
    bool active = false;
    for (int attempt = 0; attempt < 3 && !active; ++attempt) {
        check(GetForegroundWindow() == window && GetFocus() == window, "Lost focus before activation");
        auto hr = profileMgr->ActivateProfile(TF_PROFILETYPE_INPUTPROCESSOR, kLanguage, kProcessor,
                                              kProfile, nullptr, 0);
        success(hr, "Activate installed TIP");
        for (int i = 0; i < 15; ++i) pump(window);
        CLSID foreground{};
        success(keys->GetForeground(&foreground), "Foreground TIP");
        TF_INPUTPROCESSORPROFILE profile{};
        success(profileMgr->GetActiveProfile(GUID_TFCAT_TIP_KEYBOARD, &profile), "Active profile");
        active = foreground == kProcessor && profile.clsid == kProcessor && profile.guidProfile == kProfile;
        std::cout << "TSF activation result " << std::hex << hr << ", foreground " << foreground.Data1
                  << ", profile " << profile.guidProfile.Data1 << ", locale "
                  << LOWORD(ULONG_PTR(GetKeyboardLayout(0))) << std::dec << std::endl;
    }
    check(active, "Unexpected system profile");
    auto module = GetModuleHandleW(expected.filename().c_str());
    check(module && fs::equivalent(moduleFolder(module), expected.parent_path()), "Wrong DLL location");
    ComPtr<ITfDocumentMgr> previous;
    success(manager->AssociateFocus(window, document, &previous), "Associate synthetic document");
    success(manager->SetFocus(document), "Focus after activation");
    auto key = [&](UINT code) {
        check(GetFocus() == window && GetForegroundWindow() == window, "Lost test window focus");
        ComPtr<ITfDocumentMgr> focusedDocument;
        success(manager->GetFocus(&focusedDocument), "Read focused TSF document");
        check(focusedDocument.Get() == document, "TSF focus left the synthetic document");
        BOOL eaten = FALSE;
        LPARAM flags = 1 | (MapVirtualKeyW(code, MAPVK_VK_TO_VSC) << 16);
        success(keys->TestKeyDown(code, flags, &eaten), "Test key through TSF");
        if (eaten) success(keys->KeyDown(code, flags, &eaten), "Dispatch key through TSF");
        BOOL released = FALSE;
        flags |= 0xc0000000u;
        success(keys->TestKeyUp(code, flags, &released), "Test key release through TSF");
        if (released) success(keys->KeyUp(code, flags, &released), "Dispatch key release through TSF");
        if (code == VK_SHIFT) check(released, "Shift release was not dispatched");
        return eaten != FALSE;
    };
    check(!key(VK_TAB), "Plain Tab swallowed");
    for (auto c : std::string("NIHAO")) check(key(c), "Pinyin rejected");
    if (store->text != L"开头ni hao结尾") {
        std::cerr << "Synthetic preedit length " << store->text.size() << ", selection "
                  << store->range.acpStart << "-" << store->range.acpEnd << ", reads " << store->reads << '\n';
        throw std::runtime_error("Registered inline preedit");
    }
    check(key(VK_ESCAPE) && store->text == L"开头旧词结尾", "Registered cancellation");
    for (auto c : std::string("NIHAO")) check(key(c), "Pinyin rejected after cancellation");
    check(key(VK_SPACE) && store->text == L"开头你好结尾", "Registered commit");
    check(key('S') && key('H') && key('I') && key(VK_OEM_PLUS) && key(VK_OEM_MINUS) &&
          key(VK_ESCAPE) && store->text == L"开头你好结尾", "Registered paging");
    check(key('N') && key(VK_SHIFT) && !key('N') && store->text == L"开头你好结尾", "Shift to English");
    check(key(VK_SHIFT) && key('N') && key(VK_ESCAPE), "Shift to Chinese");
    auto reads = store->reads;
    store->scope = IS_PASSWORD;
    check(!key('A') && store->reads == reads, "Registered TIP accessed password");
    store->scope = IS_DEFAULT;
    if (ai) {
        auto replace = [&](const std::wstring& value) {
            TS_TEXTCHANGE change{0, LONG(store->text.size()), LONG(value.size())};
            store->text = value;
            store->range.acpStart = store->range.acpEnd = change.acpNewEnd;
            success(store->sink->OnTextChange(0, &change), "Notify synthetic text change");
            success(store->sink->OnSelectionChange(), "Notify synthetic selection");
            pump(window, false);
        };
        using Clock = std::chrono::steady_clock;
        for (std::wstring prefix : {L"中华人民共和国的首都", L"中国的首都"}) {
            replace(prefix);
            auto select = shiKey(expected.parent_path());
            for (auto c : std::string("SHI")) check(key(c), "Cannot compose shi");
            auto start = Clock::now();
            check(key(select) && store->text == prefix + L"是", "Synthetic commit mismatch");
            while (!popupVisible(window, true) && Clock::now() - start < std::chrono::seconds(20)) {
                MsgWaitForMultipleObjectsEx(0, nullptr, 50, QS_ALLINPUT, MWMO_INPUTAVAILABLE);
                pump(window, false);
            }
            auto ms = std::chrono::duration<double, std::milli>(Clock::now() - start).count();
            check(popupVisible(window, true), "No visible ghost window after commit");
            check(key(VK_TAB) && store->text.find(prefix + L"是北京") == 0, "Tab did not accept Beijing");
            std::cout << "Registered TSF commit to visible ghost and accepted Beijing: " << ms << " ms\n";
        }
        replace(L"中华人民共和");
        for (auto c : std::string("GUO")) check(key(c), "Cannot compose guo");
        auto start = Clock::now();
        while (Clock::now() - start < std::chrono::milliseconds(200)) pump(window);
        check(key(VK_SPACE) && store->text == L"中华人民共和国", "Registered TSF missed rank");
        std::cout << "Registered TSF accepted reranked Guo\n";
        ghostLayout(store, key, expected.parent_path());
    }
    ComPtr<ITfDocumentMgr> removed;
    success(manager->AssociateFocus(window, previous.Get(), &removed), "Restore focus association");
    std::cout << sizeof(void*) * 8 << "-bit registered TIP: inline spelling, cancel, commit, paging, "
                 "Shift and password checks passed\n";
}

// An IMM host such as WezTerm may not translate a VK_PROCESSKEY release.
// Only call the preflight methods, never OnKeyDown/OnKeyUp for Shift.
void comlessShift(ITfKeyEventSink* keys, ITfContext* ctx, Store* store) {
    auto testDown = [&](UINT vk) {
        BOOL eaten = FALSE;
        success(keys->OnTestKeyDown(ctx, vk, 1, &eaten), "COM-less test down");
        return eaten != FALSE;
    };
    auto release = [&](UINT vk) {
        BOOL eaten = TRUE;
        success(keys->OnTestKeyUp(ctx, vk, 0xc0000001u, &eaten), "COM-less test up");
        check(!eaten, "COM-less Shift release swallowed");
    };
    auto tap = [&](UINT vk) {
        check(!testDown(vk), "COM-less Shift press swallowed");
        release(vk);
        release(vk); // Repeated preflight must not queue a second toggle.
    };
    auto expectChinese = [&](bool chinese) {
        pump(store->hwnd);
        check(GetForegroundWindow() == store->hwnd && GetFocus() == store->hwnd, "Shift test lost focus");
        check(testDown('N') == chinese, "Unexpected mode after COM-less Shift");
    };
    expectChinese(true);
    // Exercise the first attachment too, before the service owns a context.
    tap(VK_LSHIFT);
    tap(VK_RSHIFT);
    pump(store->hwnd);
    check(testDown('N'), "Lost queued Shift tap");
    tap(VK_LSHIFT);
    expectChinese(false);
    tap(VK_RSHIFT);
    expectChinese(true);
    // Two taps restore Chinese, but the first must still cancel active pinyin.
    const auto before = store->text;
    BOOL eaten = FALSE;
    success(keys->OnKeyDown(ctx, 'N', 1, &eaten), "Compose before COM-less Shift");
    check(eaten && store->text != before, "Missing COM-less composition");
    tap(VK_LSHIFT);
    tap(VK_RSHIFT);
    check(store->text != before, "Shift edited text during preflight");
    expectChinese(true);
    check(store->text == before, "Queued Shift did not cancel the composition");
    // The first toggle can also run while the next Shift is still held.
    tap(VK_LSHIFT);
    check(!testDown(VK_RSHIFT), "Second Shift press swallowed");
    pump(store->hwnd);
    release(VK_RSHIFT);
    pump(store->hwnd);
    check(testDown('N'), "Lost queued Shift press");
    // A batched letter must be routed using the mode after the tap.
    tap(VK_SHIFT);
    check(!testDown('N'), "Queued Shift swallowed the first English letter");
    expectChinese(false);
    tap(VK_SHIFT);
    check(testDown('N'), "Queued Shift lost the first pinyin letter");
    check(store->text == before, "Preflight wrote the first pinyin letter");
    success(keys->OnKeyDown(ctx, 'N', 1, &eaten), "Dispatch first pinyin letter");
    pump(store->hwnd);
    check(eaten && store->text != before, "Late Shift cancelled the first pinyin letter");
    check(testDown(VK_ESCAPE), "Missing COM-less Escape");
    success(keys->OnKeyDown(ctx, VK_ESCAPE, 1, &eaten), "Cancel first pinyin letter");
    check(eaten && store->text == before, "COM-less Escape did not restore text");
    for (UINT vk : {UINT('A'), UINT(VK_OEM_2)}) {
        BYTE state[256]{};
        check(GetKeyboardState(state), "Read keyboard state");
        auto prior = std::exchange(state[VK_SHIFT], BYTE(0x80));
        check(SetKeyboardState(state), "Set Shift chord");
        const bool consumed = testDown(VK_SHIFT);
        const bool handled = testDown(vk);
        state[VK_SHIFT] = prior;
        check(SetKeyboardState(state), "Restore keyboard state");
        check(!consumed && handled, "COM-less Shift chord routed incorrectly");
        release(VK_SHIFT);
        expectChinese(true);
    }
    tap(VK_SHIFT);
    keys->OnSetFocus(FALSE);
    keys->OnSetFocus(TRUE);
    expectChinese(true);
    tap(VK_SHIFT);
    keys->OnSetFocus(FALSE);
    keys->OnSetFocus(TRUE);
    tap(VK_SHIFT);
    expectChinese(false);
    tap(VK_SHIFT);
    expectChinese(true);
    store->scope = IS_PASSWORD;
    tap(VK_SHIFT);
    pump(store->hwnd);
    store->scope = IS_DEFAULT;
    expectChinese(true);
    std::cout << "COM-less Shift: queued taps, composition, chords, focus loss and password passed\n";
}

void exercise(HMODULE library, const fs::path& expected, bool ai, bool checkContext, bool testShift) {
    const bool installed = !library;
    ComPtr<ITfThreadMgrEx> manager;
    success(CoCreateInstance(CLSID_TF_ThreadMgr, nullptr, CLSCTX_INPROC_SERVER,
                             IID_PPV_ARGS(manager.GetAddressOf())), "Thread manager");
    TfClientId client = 0;
    success(manager->ActivateEx(&client, installed ? 0 : TF_TMAE_NOACTIVATETIP), "Activate TSF");
    auto clients = query<ITfClientId>(manager.Get());
    TfClientId processorId = 0;
    check(bool(clients), "TSF client manager");
    success(clients->GetClientId(kProcessor, &processorId), "TIP client ID");
    ComPtr<ITfDocumentMgr> document;
    success(manager->CreateDocumentMgr(&document), "Document");
    ComPtr<Store> store;
    store.Attach(new Store);
    store->transitory = checkContext;
    store->hwnd = (installed || ai) ? CreateWindowExW(0, L"EDIT", L"    有下文 · 正在验证中文输入，窗口将自动关闭",
        WS_VISIBLE | WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | ES_MULTILINE,
        (GetSystemMetrics(SM_CXSCREEN)-470)/2, (GetSystemMetrics(SM_CYSCREEN)-95)/2,
        470, 95, nullptr, nullptr, nullptr, nullptr)
        : CreateWindowExW(0, L"EDIT", L"", WS_POPUP, 0, 0, 1, 1, nullptr, nullptr, nullptr, nullptr);
    check(store->hwnd, "Edit window");
    if (installed || ai) {
        ShowWindow(store->hwnd, SW_SHOWNORMAL);
        UpdateWindow(store->hwnd);
        SetActiveWindow(store->hwnd);
        SetForegroundWindow(store->hwnd);
        check(GetWindowRect(store->hwnd, &store->viewport), "Layout test window");
        auto x = store->viewport.left + 190, y = store->viewport.top + 54;
        store->caret = {x, y, x, y + 20}; // TSF permits zero-width insertion points.
    }
    SetFocus(store->hwnd);
    check(GetFocus() == store->hwnd, "Edit focus");
    if (!installed && !ai) {
        Panel panel;
        Reply reply;
        put(reply.preedit, L"ni");
        put(reply.ghost, L"你好");
        panel.update(store->hwnd, store->caret, reply, store->caret, true);
        check(panel.ghostVisible(), "Test ghost not visible");
        panel.update(store->hwnd, store->caret, reply, {}, true);
        check(!panel.ghostVisible() && popupVisible(store->hwnd, false),
              "Unknown composition end must hide only the ghost");
    }
    TfEditCookie cookie{};
    ComPtr<ITfContext> ctx;
    success(document->CreateContext(client, 0, static_cast<ITextStoreACP*>(store.Get()), &ctx, &cookie), "Context");
    success(document->Push(ctx.Get()), "Push document");
    success(manager->SetFocus(document.Get()), "Document focus");
    if (installed) {
        registeredKeys(manager.Get(), document.Get(), store.Get(), expected, ai);
    } else {
        auto get = reinterpret_cast<HRESULT(WINAPI*)(REFCLSID, REFIID, void**)>(
            GetProcAddress(library, "DllGetClassObject"));
        auto unload = reinterpret_cast<HRESULT(WINAPI*)()>(GetProcAddress(library, "DllCanUnloadNow"));
        check(get && unload, "Missing COM exports");
        check(unload() == S_OK, "TIP already in use before direct activation. Use a portable copy");
        ComPtr<IClassFactory> factory;
        success(get(kProcessor, IID_PPV_ARGS(factory.GetAddressOf())), "Class factory");
        ComPtr<ITfTextInputProcessorEx> tip;
        success(factory->CreateInstance(nullptr, kProcessorEx, reinterpret_cast<void**>(tip.GetAddressOf())), "TIP");
        check(unload() == S_FALSE, "Live service must keep DLL loaded");
        TestHost host(manager.Get());
        success(tip->ActivateEx(&host, processorId, 0), "Activate TIP");
        auto keys = host.keys;
        check(bool(keys), "Key sink");
        auto key = [&](UINT code) {
            BOOL eaten = FALSE;
            success(keys->OnTestKeyDown(ctx.Get(), code, 0, &eaten), "Test key");
            if (eaten) success(keys->OnKeyDown(ctx.Get(), code, 0, &eaten), "Process key");
            return eaten != FALSE;
        };
        auto shifted = [&](UINT code) {
            BYTE state[256]{};
            check(GetKeyboardState(state), "Get test keyboard state");
            const auto prior = std::exchange(state[VK_SHIFT], BYTE(0x80));
            check(SetKeyboardState(state) && key(VK_SHIFT), "Press Shift");
            const bool handled = key(code);
            state[VK_SHIFT] = prior;
            check(SetKeyboardState(state), "Restore test keyboard state");
            BOOL toggle = TRUE;
            success(keys->OnTestKeyUp(ctx.Get(), VK_SHIFT, 0, &toggle), "Release Shift chord");
            check(!toggle, "Shift chord toggled English");
            return handled;
        };
        check(!key(VK_TAB), "Plain Tab swallowed");
        check(shifted('H') && key('E') && key('L') && key('L') && key('O') &&
              store->text == L"开头Hello结尾", "Capitalized word was not composed inline");
        check(key(VK_LEFT) && key(VK_BACK) && store->text == L"开头Helo结尾" &&
              store->range.acpStart == 5 && store->range.acpEnd == 5, "Inline edit lost suffix or caret");
        check(key(VK_ESCAPE) && store->text == L"开头旧词结尾" &&
              store->range.acpStart == 2 && store->range.acpEnd == 4, "Escape left a capital initial behind");
        for (auto c : std::string("NIHAO")) check(key(c), "Spelling rejected");
        check(store->text == L"开头ni hao结尾", "Inline pinyin missing");
        check(store->range.acpStart == 8 && store->range.acpEnd == 8, "Preedit caret not at end");
        check(key(VK_LEFT) && store->range.acpEnd < 8, "Preedit cursor did not move");
        check(key(VK_ESCAPE) && store->text == L"开头旧词结尾" &&
              store->range.acpStart == 2 && store->range.acpEnd == 4, "Esc did not restore original selection");
        for (auto c : std::string("NIHAO")) check(key(c), "Spelling after Esc failed");
        check(key(VK_SPACE) && store->text == L"开头你好结尾", "TSF insertion failed");
        check(key('S') && store->text == L"开头你好s结尾" && key(VK_ESCAPE) &&
              store->text == L"开头你好结尾", "Escape changed document");
        check(key('S') && key(VK_BACK) && store->text == L"开头你好结尾" &&
              !key(VK_BACK), "Last Backspace leaked or left a composition");
        check(key(VK_SHIFT) && !key(VK_F1), "Shift chord swallowed");
        BOOL toggled = TRUE;
        success(keys->OnTestKeyUp(ctx.Get(), VK_SHIFT, 0, &toggled), "Shift chord release");
        check(!toggled, "Shift chord toggled English");
        auto shift = [&](UINT code) {
            check(key(code), "Shift down failed");
            BOOL eaten = FALSE;
            success(keys->OnTestKeyUp(ctx.Get(), code, 0, &eaten), "Test Shift release");
            check(eaten, "Shift release missing");
            success(keys->OnKeyUp(ctx.Get(), code, 0, &eaten), "Toggle English");
            check(eaten, "Shift toggle failed");
        };
        check(key('N'), "Compose before Shift");
        shift(VK_LSHIFT);
        check(!key('N') && store->text == L"开头你好结尾", "English mode or Shift cancellation failed");
        shift(VK_RSHIFT);
        check(key('N') && key(VK_ESCAPE), "Returning to Chinese failed");
        store->scope = IS_PASSWORD;
        auto reads = store->reads;
        check(!key('N') && reads == store->reads, "Password context accessed");
        store->scope = IS_NUMERIC_PIN;
        check(!key('I'), "PIN context accessed");
        store->scope = IS_PRIVATE;
        check(!key('I') && reads == store->reads, "Private scope accessed");
        store->scope = IS_DEFAULT;
        store->readonly = true;
        store->sink->OnStatusChange(TS_SD_READONLY);
        check(!key('A'), "Read-only control intercepted typing");
        store->readonly = false;
        store->sink->OnStatusChange(TS_SD_READONLY);
        SendMessageW(store->hwnd, EM_SETPASSWORDCHAR, L'*', 0);
        check(!key('H'), "Masked Edit accessed");
        SendMessageW(store->hwnd, EM_SETPASSWORDCHAR, 0, 0);
        check(key('A'), "Recovery after password");
        store->scope = IS_PASSWORD;
        check(!key(VK_SPACE) && store->text == L"开头你好结尾", "Composition entered password field");
        store->scope = IS_DEFAULT;
        check(key('A'), "Recovery after password field transition");
        keys->OnSetFocus(FALSE);
        check(!key(VK_SPACE), "Composition survived focus loss");
        check(store->text == L"开头你好结尾", "Focus loss left stale pinyin");
        check(shifted(VK_OEM_2) && store->text == L"开头你好？结尾" &&
              store->range.acpStart == 5 && store->range.acpEnd == 5, "Editor punctuation or caret");
        store->clipped = true;
        check(key('N') && !popupVisible(store->hwnd, false), "Menu at a clipped caret");
        store->clipped = false;
        check(key(VK_ESCAPE) && key('N') && popupVisible(store->hwnd, false) && key(VK_ESCAPE),
              "Restoring a valid caret did not restore candidates");
        if (checkContext) {
            // Compare identical edits in the same text store. TSF reads some
            // text for the composition itself even with prediction disabled.
            auto compositionReads = [&] {
                auto original = store->text;
                check(key('S'), "Context fixture start");
                auto before = store->reads;
                check(key('H') && key('I'), "Context fixture pinyin");
                auto count = store->reads - before;
                check(key(VK_ESCAPE) && store->text == original, "Context fixture cancellation");
                return count;
            };
            auto transientReads = compositionReads();
            // Match a regular Electron editor's focused window and TS_STATUS.
            WNDCLASSW cls{};
            cls.hInstance = GetModuleHandleW(nullptr);
            cls.lpszClassName = L"Chrome_WidgetWin_1";
            cls.lpfnWndProc = DefWindowProcW;
            check(RegisterClassW(&cls), "Register Chromium test class");
            auto editor = CreateWindowW(cls.lpszClassName, L"", WS_CHILD | WS_VISIBLE,
                0, 0, 440, 60, store->hwnd, nullptr, cls.hInstance, nullptr);
            check(editor, "Chromium editor");
            SetFocus(editor);
            check(GetFocus() == editor, "Chromium editor focus");
            auto editorReads = compositionReads();
            check(editorReads > transientReads, "Chromium context missing or unknown transient store accessed");
            store->scope = IS_PRIVATE;
            reads = store->reads;
            check(!key('S') && reads == store->reads, "Private Chromium scope accessed");
            store->scope = IS_DEFAULT;
            std::cout << "Chromium context reads: " << editorReads << ", unknown transient: "
                      << transientReads << ", private: 0\n";
            if (ai) ghostLayout(store.Get(), key, expected.parent_path());
            SetFocus(store->hwnd);
            DestroyWindow(editor);
            UnregisterClassW(cls.lpszClassName, cls.hInstance);
        }
        success(tip->Deactivate(), "Deactivate");
        check(!host.keys, "Key sink not disconnected");
        constexpr DWORD terminal = TF_TMF_IMMERSIVEMODE | TF_TMF_CONSOLE |
                                   TF_TMAE_NOACTIVATETIP | TF_TMAE_NOACTIVATEKEYBOARDLAYOUT;
        for (DWORD flags : {DWORD(TF_TMF_SECUREMODE), DWORD(TF_TMF_IMMERSIVEMODE),
                            terminal | TF_TMF_SECUREMODE, terminal | TF_TMF_UIELEMENTENABLEDONLY,
                            DWORD(TF_TMF_COMLESS | TF_TMF_SECUREMODE)}) {
            success(tip->ActivateEx(&host, processorId, flags), "Restricted activation");
            check(!host.keys && !key('A'), "Restricted mode intercepted keys");
            success(tip->Deactivate(), "Restricted deactivation");
        }
        for (DWORD flags : {DWORD(TF_TMF_COMLESS), DWORD(TF_TMF_CONSOLE)}) {
            success(tip->ActivateEx(&host, processorId, flags), "Desktop TIP activation");
            check(bool(host.keys), "Desktop key sink missing");
            if (testShift && flags == TF_TMF_COMLESS) {
                SetWindowTextW(store->hwnd, L"Youxiawen Shift test");
                SetWindowPos(store->hwnd, HWND_TOP, 160, 160, 300, 75, SWP_SHOWWINDOW);
                SetForegroundWindow(store->hwnd);
                SetFocus(store->hwnd);
                const auto deadline = GetTickCount64() + 10000;
                do {
                    pump(store->hwnd);
                    if (GetForegroundWindow() == store->hwnd && GetFocus() == store->hwnd) break;
                } while (GetTickCount64() < deadline);
                check(GetForegroundWindow() == store->hwnd && GetFocus() == store->hwnd, "Shift window inactive");
                success(manager->SetFocus(document.Get()), "Focus Shift test document");
                comlessShift(host.keys.Get(), ctx.Get(), store.Get());
            }
            success(tip->Deactivate(), "Desktop TIP deactivation");
        }
        success(tip->ActivateEx(&host, processorId, terminal), "Windows Terminal activation");
        check(bool(host.keys), "Windows Terminal did not get a key sink");
        keys = host.keys;
        store->scope = IS_PASSWORD;
        reads = store->reads;
        check(!key('N') && reads == store->reads, "Console accessed password input");
        store->scope = IS_DEFAULT;
        auto original = store->text;
        check(key('N') && key('I') && key(VK_ESCAPE) && store->text == original,
              "Console text-store cancellation");
        ComPtr<TerminalContext> console;
        console.Attach(new TerminalContext(store->hwnd));
        ctx.Reset();
        success(document->CreateContext(client, 0, static_cast<ITfContextOwnerCompositionSink*>(console.Get()),
                                        &ctx, &cookie), "Create terminal context");
        auto source = query<ITfSource>(ctx.Get());
        DWORD ownerCookie, editCookie;
        check(bool(source), "Terminal context source");
        success(source->AdviseSink(TerminalContext::ownerId, static_cast<ITfContextOwner*>(console.Get()),
                                   &ownerCookie), "Terminal context owner");
        success(source->AdviseSink(__uuidof(ITfTextEditSink), static_cast<ITfTextEditSink*>(console.Get()),
                                   &editCookie), "Terminal text sink");
        success(document->Push(ctx.Get()), "Push terminal context");
        check(shifted(VK_OEM_2) && console->text == L"？", "Question mark missing in TSF store");
        check(console->completions == 1 && !console->composing && !popupVisible(store->hwnd, false),
              "Question mark not flushed to terminal");
        check(!key(VK_TAB), "Console swallowed idle Tab");
        // Change only this test thread's keyboard state. Never inject a keystroke.
        BYTE state[256]{};
        check(GetKeyboardState(state), "Get test keyboard state");
        auto control = std::exchange(state[VK_CONTROL], BYTE(0x80));
        check(SetKeyboardState(state), "Set test modifier");
        bool shortcut = key('C');
        state[VK_CONTROL] = control;
        check(SetKeyboardState(state) && !shortcut, "Console swallowed Ctrl+C");
        check(key('N') && key(VK_ESCAPE) && !console->composing && console->text == L"？", "Console Escape");
        shift(VK_LSHIFT);
        check(!shifted(VK_OEM_2) && !shifted('H') && !key('N'), "Console swallowed English");
        shift(VK_RSHIFT);
        for (auto c : std::string("NIHAO")) check(key(c), "Console spelling rejected");
        check(console->composing && console->text == L"？ni hao", "Console inline spelling");
        check(popupVisible(store->hwnd, false), "Console candidate window missing");
        check(key(VK_SPACE) && !console->composing && console->text == L"？你好", "Console commit");
        const auto before = console->completions;
        check(shifted(VK_OEM_2) && console->completions == before + 1 &&
              shifted('1') && console->completions == before + 2 &&
              key(VK_OEM_COMMA) && console->completions == before + 3 &&
              key(VK_OEM_PERIOD) && console->completions == before + 4 &&
              !console->composing && console->text == L"？你好？！，。", "Delayed or duplicate punctuation");
        check(!popupVisible(store->hwnd, false) && !key(VK_TAB), "Console menu or Tab after commit");
        const auto completed = console->completions;
        check(shifted('Q') && key('T') && console->composing && console->completions == completed &&
              console->text == L"？你好？！，。Qt", "Console committed an uppercase initial early");
        check(key(VK_SPACE) && !console->composing && console->completions == completed + 1 &&
              console->text == L"？你好？！，。Qt", "Console split a capitalized word");
        success(tip->Deactivate(), "Console deactivation");
        success(source->UnadviseSink(editCookie), "Disconnect terminal edits");
        success(source->UnadviseSink(ownerCookie), "Disconnect terminal owner");
        std::cout << "Windows Terminal: immediate punctuation, candidate window, commit, Escape, Shift and Tab passed\n";
        keys.Reset();
        tip.Reset();
        factory.Reset();
        check(unload() == S_OK, "COM references leaked");
    }
    manager->SetFocus(nullptr);
    document->Pop(TF_POPF_ALL);
    manager->Deactivate();
    DestroyWindow(store->hwnd);
}

void placement() {
    RECT work{-1920, -100, 0, 980};
    for (int x : {-1920, -900, -1}) for (int y : {-100, 500, 975}) {
        auto result = placePanels({x, y, x + 1, y + 26}, work, {450, 170}, {315, 36}, 6);
        for (auto rect : {result.menu, result.ghost})
            check(rect.left >= work.left && rect.right <= work.right &&
                  rect.top >= work.top && rect.bottom <= work.bottom, "Popup outside monitor");
        RECT overlap{};
        check(!IntersectRect(&overlap, &result.menu, &result.ghost), "Popup overlap");
    }
    RECT line{-1300, 515, -635, 540};
    auto result = placePanels({-1300, 515, -1299, 540}, work, {500, 94}, {220, 26}, 4,
                              {-999, 515, -998, 540}, true);
    RECT overlap{};
    check(!IsRectEmpty(&result.ghost) && !IntersectRect(&overlap, &line, &result.ghost) &&
          !IntersectRect(&overlap, &result.menu, &result.ghost), "Suggestion covers suffix");
    line = {-1920, 515, 0, 580};
    result = placePanels({-500, 515, -499, 540}, work, {720, 94}, {220, 26}, 4,
                         {-1400, 555, -1399, 580}, true);
    check(!IsRectEmpty(&result.ghost) && !IntersectRect(&overlap, &line, &result.ghost) &&
          !IntersectRect(&overlap, &line, &result.menu), "Popup covers wrapped preedit");
}

void menuLayout() {
    auto dc = CreateCompatibleDC(nullptr);
    check(dc, "Layout device context");
    auto center = [](RECT r) { return POINT{(r.left + r.right) / 2, (r.top + r.bottom) / 2}; };
    for (UINT dpi : {96u, 120u, 144u, 192u}) {
        Scale px{dpi};
        Reply state;
        state.count = 9;
        put(state.preedit, L"shi");
        for (auto& word : state.candidates) put(word, L"试");
        put(state.candidates[1], L"实际使用");
        std::swap(state.order[0], state.order[1]);
        auto single = layoutMenu(state, px, dc, px(1040));
        auto same = single;
        check(single.matches(same), "Redundant menu repaint");
        same.cells[3].word = L"其他";
        check(!single.matches(same), "Menu word change ignored");
        check(single.count == 9 && !single.fallback && IsRectEmpty(&single.band) &&
              single.cells[0].selected && single.cells[0].word == L"实际使用", "Single row order");
        check(IsRectEmpty(&single.up) && single.hit(center(single.down)).vk == VK_NEXT, "Page controls");
        for (unsigned i = 0; i < 9; ++i) {
            auto& cell = single.cells[i];
            check(cell.active && cell.box.top == single.cells[0].box.top &&
                  single.hit(center(cell.box)).candidate == int(i), "Single row hit target");
        }
        state.page = 1;
        state.highlighted = 3;
        for (unsigned i = 0; i < 2; ++i) {
            state.neighbors[i].page = i * 2;
            state.neighbors[i].count = 9;
            for (auto& word : state.neighbors[i].candidates) put(word, i ? L"下一页" : L"上");
        }
        check(state.valid(), "Invalid fixture");
        auto multi = layoutMenu(state, px, dc, px(440));
        check(multi.count == 27 && multi.size.cx <= px(440) && multi.size.cy > single.size.cy &&
              multi.hit(center(multi.up)).vk == VK_PRIOR, "Expanded menu geometry");
        for (unsigned i = 0; i < 27; ++i) {
            auto& cell = multi.cells[i];
            auto pt = center(cell.box);
            check(cell.active == (i / 9 == 1) && cell.selected == (i == 12) &&
                  cell.box.left == multi.cells[i % 9].box.left &&
                  cell.box.right <= multi.down.left && multi.hit(pt).candidate == int(i) &&
                  bool(PtInRect(&multi.band, pt)) == cell.active, "Wrong row or absolute index");
        }
        auto fallback = layoutMenu(state, px, dc, px(750), true, true);
        check(fallback.count == 9 && fallback.fallback && fallback.cells[0].box.top >= px(30) &&
              fallback.hit({px(14),px(13)}).candidate == -1, "Fallback header overlaps row");
        state.neighbors[1].page = 0;
        check(!state.valid(), "Duplicate page accepted");
        state.neighbors[1].page = 2;
        state.neighbors[1].count = 10;
        check(!state.valid(), "Oversized page accepted");
    }
    DeleteDC(dc);
}
}  // namespace

int wmain(int argc, wchar_t** argv) try {
    auto mode = argc == 3 ? std::wstring_view(argv[2]) : std::wstring_view{};
    bool ai = mode == L"--registered-ai" || mode == L"--layout-ai";
    bool installed = mode == L"--registered-ai" || mode == L"--registered";
    bool checkContext = mode == L"--context-ai" || mode == L"--layout-ai";
    bool testShift = mode == L"--comless-shift";
    if (argc != 2 && !installed && !checkContext && !testShift) return 2;
    placement();
    menuLayout();
    success(CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED), "COM");
    auto library = installed ? nullptr : LoadLibraryExW(argv[1], nullptr,
        LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32);
    check(installed || library, "Load TIP");
    exercise(library, argv[1], ai, checkContext, testShift);
    if (library) FreeLibrary(library);
    CoUninitialize();
    if (!installed) std::cout << "TSF edit lock, insertion, password, focus, COM and popup checks passed\n";
    return 0;
} catch (const std::exception& error) {
    std::cerr << error.what() << " (Win32 " << GetLastError() << ")\n";
    return 1;
}
