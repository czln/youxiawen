#pragma once
#include "tsf.h"
#include <string>

// The bundled MinGW headers lack ITfContextOwner (msctf.h).
#ifndef __ITfContextOwner_INTERFACE_DEFINED__
struct ITfContextOwner : IUnknown {
    virtual HRESULT STDMETHODCALLTYPE GetACPFromPoint(const POINT*, DWORD, LONG*) = 0;
    virtual HRESULT STDMETHODCALLTYPE GetTextExt(LONG, LONG, RECT*, BOOL*) = 0;
    virtual HRESULT STDMETHODCALLTYPE GetScreenExt(RECT*) = 0;
    virtual HRESULT STDMETHODCALLTYPE GetStatus(TF_STATUS*) = 0;
    virtual HRESULT STDMETHODCALLTYPE GetWnd(HWND*) = 0;
    virtual HRESULT STDMETHODCALLTYPE GetAttribute(REFGUID, VARIANT*) = 0;
};
#endif

// Like Windows Terminal (src/tsf/Implementation.cpp), leave the text store
// to TSF. The host sees a temporary composition, then a finalized string.
class TerminalContext final : public ITfContextOwner, public ITfContextOwnerCompositionSink,
                              public ITfTextEditSink {
public:
    static constexpr GUID ownerId{0xaa80e80c, 0x2021, 0x11d2, {0x93,0xe0,0x00,0x60,0xb0,0x67,0xb8,0x6e}};
    explicit TerminalContext(HWND hwnd) : hwnd_(hwnd) {}
    bool composing = false;
    // Terminal schedules output from OnEndComposition. A raw change to the
    // TSF store outside a composition won't reach the shell on its own.
    unsigned completions = 0;
    std::wstring text;
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID iid, void** out) override {
        *out = nullptr;
        if (iid == IID_IUnknown || iid == ownerId) *out = static_cast<ITfContextOwner*>(this);
        else if (iid == __uuidof(ITfContextOwnerCompositionSink))
            *out = static_cast<ITfContextOwnerCompositionSink*>(this);
        else if (iid == __uuidof(ITfTextEditSink)) *out = static_cast<ITfTextEditSink*>(this);
        else return E_NOINTERFACE;
        AddRef();
        return S_OK;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs_; }
    ULONG STDMETHODCALLTYPE Release() override {
        auto n = --refs_;
        if (!n) delete this;
        return n;
    }
    HRESULT STDMETHODCALLTYPE GetACPFromPoint(const POINT*, DWORD, LONG*) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE GetTextExt(LONG, LONG, RECT* rect, BOOL* clipped) override {
        *rect = {80, 90, 81, 110};
        *clipped = FALSE;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetScreenExt(RECT* rect) override { *rect = {0, 0, 800, 400}; return S_OK; }
    HRESULT STDMETHODCALLTYPE GetStatus(TF_STATUS* status) override {
        *status = {0, TF_SS_TRANSITORY | TS_SS_NOHIDDENTEXT};
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetWnd(HWND* hwnd) override { *hwnd = hwnd_; return S_OK; }
    HRESULT STDMETHODCALLTYPE GetAttribute(REFGUID, VARIANT* value) override {
        value->vt = VT_EMPTY;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE OnStartComposition(ITfCompositionView*, BOOL* ok) override {
        *ok = TRUE;
        composing = true;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE OnUpdateComposition(ITfCompositionView*, ITfRange*) override { return S_OK; }
    HRESULT STDMETHODCALLTYPE OnEndComposition(ITfCompositionView*) override {
        composing = false;
        ++completions;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE OnEndEdit(ITfContext* ctx, TfEditCookie cookie, ITfEditRecord*) override {
        Microsoft::WRL::ComPtr<ITfRange> range;
        LONG shifted = 0;
        wchar_t buffer[64]{};
        ULONG n = 0;
        if (FAILED(ctx->GetStart(cookie, &range)) || FAILED(range->ShiftEnd(cookie, 64, &shifted, nullptr)) ||
            FAILED(range->GetText(cookie, 0, buffer, 64, &n))) return E_FAIL;
        text.assign(buffer, n);
        return S_OK;
    }
private:
    HWND hwnd_;
    ULONG refs_ = 1;
};
