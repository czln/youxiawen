#pragma once
#include "drawing.h"
#include "input.h"
#include <array>
#include <functional>

namespace yxw {
struct Placement { RECT menu{}, ghost{}; };
Placement placePanels(RECT anchor, RECT work, SIZE menu, SIZE ghost, int gap, RECT end = {},
                      bool midLine = false);

struct MenuCell {
    RECT box{};
    int preferred = 0, index = -1;
    bool active = false, selected = false;
    std::wstring word;
};
struct MenuLayout {
    SIZE size{};
    RECT band{}, up{}, down{};
    std::array<MenuCell, kPageSize * 3> cells{};
    unsigned count = 0;
    bool fallback = false;
    Key hit(POINT point) const;
    bool matches(const MenuLayout& other) const;
};
MenuLayout layoutMenu(const Reply& state, Scale px, HDC dc, int maxWidth,
                      bool fallback = false, bool compact = false);

class Panel {
public:
    std::function<void(Key)> choose;
    ~Panel();
    void update(HWND owner, RECT anchor, const Reply& state, RECT end,
                bool fallback = false, bool midLine = false);
    bool ghostVisible() const { return !ghostText_.empty() && ghost_ && IsWindowVisible(ghost_); }
    void mode(HWND owner, RECT caret, bool english);
    void hide();
private:
    static LRESULT CALLBACK dispatch(HWND, UINT, WPARAM, LPARAM, UINT_PTR, DWORD_PTR);
    void show(HWND& window, HWND owner, RECT rect);
    void paint(HWND window, HDC dc);
    Key hitTest(POINT pt) const;
    HWND menu_ = nullptr, ghost_ = nullptr;
    MenuLayout layout_;
    std::wstring preedit_, ghostText_, indicator_;
    Key pressed_{};
    int hover_ = -1;
    Scale px_;
    bool dark_ = false, deferred_ = false;
};
}  // namespace yxw
