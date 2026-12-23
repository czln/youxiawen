#pragma once
#include <windows.h>
#include <msctf.h>
#include <wrl/client.h>
#include <atomic>
#include <new>

#ifndef __ITfTextInputProcessorEx_INTERFACE_DEFINED__
// MinGW-w64 12 has ITfThreadMgrEx but omits the extended TIP interface.
struct ITfTextInputProcessorEx : ITfTextInputProcessor {
    virtual HRESULT STDMETHODCALLTYPE ActivateEx(ITfThreadMgr*, TfClientId, DWORD) = 0;
};
#endif

#ifndef __ITfTextLayoutSink_INTERFACE_DEFINED__
// Also missing from the bundled MinGW-w64 msctf.h.
enum TfLayoutCode { TF_LC_CREATE = 0, TF_LC_CHANGE = 1, TF_LC_DESTROY = 2 };
struct ITfTextLayoutSink : IUnknown {
    virtual HRESULT STDMETHODCALLTYPE OnLayoutChange(ITfContext*, TfLayoutCode, ITfContextView*) = 0;
};
#endif

namespace yxw {
using Microsoft::WRL::ComPtr;
inline constexpr GUID kProcessor{0x922a395d, 0x9953, 0x4d37, {0x9e, 0x0c, 0x4f, 0x13, 0x28, 0xab, 0xc6, 0x0c}};
inline constexpr GUID kProfile{0x7e82a744, 0x4f1f, 0x467e, {0xbf, 0xdb, 0x4e, 0xef, 0xea, 0x73, 0x63, 0xb0}};
inline constexpr GUID kProcessorEx{0x6e4e2102, 0xf9cd, 0x433d, {0xb4, 0x96, 0x30, 0x3c, 0xe0, 0x3a, 0x65, 0x07}};
inline constexpr GUID kTextLayoutSink{0x2af2d06a, 0xdd5b, 0x4927, {0xa0, 0xb4, 0x54, 0xf1, 0x9c, 0x91, 0xfa, 0xde}};
inline constexpr LANGID kLanguage = 0x0804;
inline constexpr wchar_t kName[] = L"有下文";
extern HINSTANCE module;
extern std::atomic<long> locks;

template<class T>
ComPtr<T> query(IUnknown* object) {
    ComPtr<T> result;
    if (object) object->QueryInterface(IID_PPV_ARGS(result.GetAddressOf()));
    return result;
}

class ModuleLock {
public:
    ModuleLock() { ++locks; }
    ~ModuleLock() { --locks; }
    ModuleLock(const ModuleLock&) = delete;
};
HRESULT createProcessor(REFIID iid, void** result);
}  // namespace yxw
