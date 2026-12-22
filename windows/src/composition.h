#pragma once

#include "tsf.h"
#include <string>
#include <utility>

namespace yxw {
bool canInspectComposition(ITfContext*, TfEditCookie, ITfRange*);

// Tracks just the range marked by this TIP. An edit session cookie is never
// stored or reused across callbacks.
class Composition {
public:
    bool active() const { return bool(handle_); }
    bool owns(ITfComposition* object) const { return object && handle_.Get() == object; }
    ComPtr<ITfRange> range() const;
    bool start(ITfContext*, TfEditCookie, ITfRange*, ITfCompositionSink*);
    bool update(ITfContext*, TfEditCookie, const std::wstring&, size_t cursor);
    bool commit(ITfContext*, TfEditCookie, const std::wstring&);
    void cancel(ITfContext*, TfEditCookie, bool preserveCaret = false,
                bool terminated = false, bool checkText = false);
    void discard(ITfContext*, TfClientId, bool external = false);
private:
    ComPtr<ITfComposition> handle_;
    std::wstring original_, spelling_;
};
}  // namespace yxw
