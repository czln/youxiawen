#include "tsf.h"
#include "win_util.h"

namespace yxw {
HINSTANCE module = nullptr;
std::atomic<long> locks{0};

namespace {
// The bundled MinGW headers omit these two SDK category constants. TSF
// filters TIPs by capability before it loads the DLL and calls ActivateEx.
const GUID kCategories[] = {
    GUID_TFCAT_TIP_KEYBOARD,
    {0x364215d9, 0x75bc, 0x11d7, {0xa6,0xef,0x00,0x06,0x5b,0x84,0x43,0x5c}}, // GUID_TFCAT_TIPCAP_COMLESS
    {0x13a016df, 0x560b, 0x46cd, {0x94,0x7a,0x4c,0x3a,0xf1,0xe0,0xe3,0x5d}}, // GUID_TFCAT_TIPCAP_IMMERSIVESUPPORT
};

HRESULT unregisterCategories(ITfCategoryMgr* manager) {
    HRESULT result = S_OK;
    for (const auto& category : kCategories) {
        auto hr = manager->UnregisterCategory(kProcessor, category, kProcessor);
        if (FAILED(hr) && SUCCEEDED(result)) result = hr;
    }
    return result;
}

class Factory final : public IClassFactory, private ModuleLock {
public:
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID id, void** result) override {
        if (!result) return E_POINTER;
        *result = nullptr;
        if (id != IID_IUnknown && id != IID_IClassFactory) return E_NOINTERFACE;
        *result = static_cast<IClassFactory*>(this);
        AddRef();
        return S_OK;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs_; }
    ULONG STDMETHODCALLTYPE Release() override {
        auto n = --refs_;
        if (!n) delete this;
        return n;
    }
    HRESULT STDMETHODCALLTYPE CreateInstance(IUnknown* outer, REFIID id, void** result) override {
        if (!result) return E_POINTER;
        *result = nullptr;
        if (outer) return CLASS_E_NOAGGREGATION;
        return createProcessor(id, result);
    }
    HRESULT STDMETHODCALLTYPE LockServer(BOOL lock) override {
        if (lock) ++locks;
        else --locks;
        return S_OK;
    }
private:
    std::atomic<ULONG> refs_{1};
};

HRESULT classEntry(const std::wstring& file, bool enable) {
    wchar_t clsid[40];
    StringFromGUID2(kProcessor, clsid, 40);
    auto name = std::wstring(L"SOFTWARE\\Classes\\CLSID\\") + clsid;
    if (!enable) {
        auto code = RegDeleteTreeW(HKEY_LOCAL_MACHINE, name.c_str());
        return code == ERROR_FILE_NOT_FOUND ? S_OK : HRESULT_FROM_WIN32(code);
    }
    HKEY key = nullptr;
    auto code = RegCreateKeyExW(HKEY_LOCAL_MACHINE, name.c_str(), 0, nullptr, 0,
                                KEY_WRITE, nullptr, &key, nullptr);
    if (code) return HRESULT_FROM_WIN32(code);
    code = RegSetKeyValueW(key, nullptr, nullptr, REG_SZ, kName, sizeof(kName));
    if (!code) code = RegSetKeyValueW(key, L"InprocServer32", nullptr, REG_SZ,
                                      file.c_str(), DWORD((file.size() + 1) * sizeof(wchar_t)));
    constexpr wchar_t apartment[] = L"Apartment";
    if (!code) code = RegSetKeyValueW(key, L"InprocServer32", L"ThreadingModel",
                                      REG_SZ, apartment, sizeof(apartment));
    RegCloseKey(key);
    return HRESULT_FROM_WIN32(code);
}

void userLayout(bool enable) {
    HMODULE input = LoadLibraryExW(L"input.dll", nullptr, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!input) return;
    auto install = reinterpret_cast<BOOL(WINAPI*)(LPCWSTR, DWORD)>(
        GetProcAddress(input, "InstallLayoutOrTip"));
    if (install) {
        wchar_t id[40], profile[40], layout[96];
        StringFromGUID2(kProcessor, id, 40);
        StringFromGUID2(kProfile, profile, 40);
        swprintf_s(layout, std::size(layout), L"0x%04x:%ls%ls", kLanguage, id, profile);
        // Do not change the user's default keyboard or any other profiles.
        install(layout, enable ? 0 : 1 /* ILOT_UNINSTALL */);
    }
    FreeLibrary(input);
}

HRESULT configure(bool enable) {
    wchar_t path[32768];
    auto size = GetModuleFileNameW(module, path, DWORD(std::size(path)));
    if (!size || size >= std::size(path)) return E_FAIL;
    // WOW64 needs its own InprocServer32 entry. The native installer owns
    // the shared language profile and categories; register those only once.
    if (sizeof(void*) == 4) return classEntry(path, enable);
    ComPtr<ITfInputProcessorProfileMgr> profiles;
    ComPtr<ITfCategoryMgr> categories;
    HRESULT hr = CoCreateInstance(CLSID_TF_InputProcessorProfiles, nullptr, CLSCTX_INPROC_SERVER,
                                  IID_PPV_ARGS(profiles.GetAddressOf()));
    if (FAILED(hr)) return hr;
    hr = CoCreateInstance(CLSID_TF_CategoryMgr, nullptr, CLSCTX_INPROC_SERVER,
                          IID_PPV_ARGS(categories.GetAddressOf()));
    if (FAILED(hr)) return hr;
    if (!enable) {
        userLayout(false);
        auto profile = profiles->UnregisterProfile(kProcessor, kLanguage, kProfile, 0);
        auto category = unregisterCategories(categories.Get());
        auto result = classEntry(path, false);
        if (FAILED(result)) return result;
        return FAILED(profile) ? profile : category;
    }
    hr = classEntry(path, true);
    if (FAILED(hr)) return hr;
    for (const auto& category : kCategories) {
        hr = categories->RegisterCategory(kProcessor, category, kProcessor);
        if (FAILED(hr)) break;
    }
    if (SUCCEEDED(hr))
        hr = profiles->RegisterProfile(kProcessor, kLanguage, kProfile, kName,
                                       ULONG(std::size(kName) - 1), path, size, 0, nullptr, 0, TRUE, 0);
    if (FAILED(hr)) {
        unregisterCategories(categories.Get());
        classEntry(path, false);
    } else {
        userLayout(true);
    }
    return hr;
}

HRESULT registration(bool enable) {
    auto init = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
    if (FAILED(init) && init != RPC_E_CHANGED_MODE) return init;
    HRESULT hr = E_FAIL;
    try { hr = configure(enable); } catch (...) {}
    if (SUCCEEDED(init)) CoUninitialize();
    return hr;
}
}  // namespace
}  // namespace yxw

extern "C" BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) yxw::module = instance;
    return TRUE;
}

extern "C" HRESULT WINAPI DllCanUnloadNow() { return yxw::locks ? S_FALSE : S_OK; }
extern "C" HRESULT WINAPI DllGetClassObject(REFCLSID id, REFIID iid, void** result) {
    if (!result) return E_POINTER;
    *result = nullptr;
    if (id != yxw::kProcessor) return CLASS_E_CLASSNOTAVAILABLE;
    auto factory = new (std::nothrow) yxw::Factory;
    if (!factory) return E_OUTOFMEMORY;
    auto hr = factory->QueryInterface(iid, result);
    factory->Release();
    return hr;
}
extern "C" HRESULT WINAPI DllRegisterServer() { return yxw::registration(true); }
extern "C" HRESULT WINAPI DllUnregisterServer() { return yxw::registration(false); }
