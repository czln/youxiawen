#include "panel.h"
#include <commctrl.h>
#include <windowsx.h>
#include <numeric>

namespace yxw {
namespace {
int textWidth(HDC dc, const std::wstring& value) {
    SIZE size{};
    GetTextExtentPoint32W(dc, value.data(), int(value.size()), &size);
    return int(size.cx);
}

void chevron(HDC dc, RECT rect, bool up, Scale px, COLORREF color) {
    const int x = (rect.left + rect.right) / 2;
    const int y = (rect.top + rect.bottom) / 2;
    const int radius = px(4), delta = up ? px(2) : -px(2);
    POINT points[] = {{x - radius, y + delta}, {x, y - delta}, {x + radius, y + delta}};
    auto pen = CreatePen(PS_SOLID, px(2), color);
    auto old = SelectObject(dc, pen);
    Polyline(dc, points, 3);
    SelectObject(dc, old);
    DeleteObject(pen);
}
}  // namespace

Placement placePanels(RECT anchor, RECT work, SIZE menu, SIZE ghost, int gap, RECT end, bool midLine) {
    if (end.bottom <= end.top) end = anchor;
    // Keep wrapped preedit lines clear, including the line after the anchor.
    anchor.top = std::min(anchor.top, end.top);
    anchor.bottom = std::max(anchor.bottom, end.bottom);
    auto box = [&](LONG x, LONG y, SIZE size) -> RECT {
        if (size.cx <= 0 || size.cy <= 0) return {};
        size.cx = std::min(size.cx, work.right - work.left);
        size.cy = std::min(size.cy, work.bottom - work.top);
        x = std::clamp(x, work.left, work.right - size.cx);
        y = std::clamp(y, work.top, work.bottom - size.cy);
        return {x, y, x + size.cx, y + size.cy};
    };
    Placement result;
    LONG y = anchor.bottom + gap;
    if (y + menu.cy > work.bottom && anchor.top - gap - menu.cy >= work.top)
        y = anchor.top - gap - menu.cy;
    result.menu = box(anchor.left, y, menu);
    if (!ghost.cx || !ghost.cy) return result;
    RECT protectedText{work.left, anchor.top, work.right, anchor.bottom};
    const auto available = work.right - end.right - gap;
    if (!midLine && available >= std::min(ghost.cx, LONG(gap * 22))) {
        ghost.cx = std::min(available, ghost.cx);
        auto inlineBox = box(end.right + gap, end.top + (end.bottom - end.top - ghost.cy) / 2, ghost);
        RECT overlap{};
        if (!IntersectRect(&overlap, &inlineBox, &result.menu)) {
            result.ghost = inlineBox;
            return result;
        }
    }
    // Avoid covering the suffix or clipping a suggestion back over the text.
    for (LONG top : {anchor.top - gap - ghost.cy, anchor.bottom + gap, result.menu.bottom + gap,
                     result.menu.top - gap - ghost.cy}) {
        RECT candidate = box(end.right, top, ghost);
        RECT overlap{};
        if (!IntersectRect(&overlap, &candidate, &result.menu) &&
            !IntersectRect(&overlap, &candidate, &protectedText)) {
            result.ghost = candidate;
            break;
        }
    }
    return result;
}

MenuLayout layoutMenu(const Reply& state, Scale px, HDC dc, int maxWidth, bool fallback, bool compact) {
    MenuLayout result;
    result.fallback = fallback && *state.preedit;
    if (!state.count && !result.fallback) return result;
    const int rail = px(25), inset = px(7), height = px(30);
    const int header = result.fallback ? height : 0;
    auto font = px.font(16, FW_SEMIBOLD);
    auto old = SelectObject(dc, font);
    std::array<int, kPageSize> widths{};
    std::array<uint32_t, 3> pages{state.page};
    int rowCount = state.count ? 1 : 0, columns = 0, active = 0;
    if (!compact) for (auto& row : state.neighbors)
        if (row.count) pages[rowCount++] = row.page;
    std::sort(pages.begin(), pages.begin() + rowCount);
    for (int r = 0; r < rowCount; ++r) {
        const Neighbor* adjacent = nullptr;
        for (auto& row : state.neighbors)
            if (row.count && row.page == pages[r]) adjacent = &row;
        if (!adjacent) active = r;
        const auto n = adjacent ? adjacent->count : state.count;
        columns = std::max(columns, int(n));
        for (unsigned c = 0; c < n; ++c) {
            auto& cell = result.cells[result.count++];
            cell.index = int(pages[r] * kPageSize + c);
            cell.active = !adjacent;
            cell.selected = cell.active && state.highlighted == c;
            cell.word = adjacent ? adjacent->candidates[c] : state.candidates[state.order[c]];
            cell.preferred = std::min(px(230), textWidth(dc, cell.word) + px(30));
            widths[c] = std::max(widths[c], cell.preferred);
            cell.box.top = px(2) + header + r * height;
            cell.box.bottom = cell.box.top + height;
        }
    }
    // Fit short columns first and give the remaining space to long phrases.
    const int available = std::max(columns, maxWidth - rail - 2 * inset);
    std::array<int, kPageSize> indexes{};
    std::iota(indexes.begin(), indexes.end(), 0);
    std::sort(indexes.begin(), indexes.begin() + columns, [&](int a, int b) { return widths[a] < widths[b]; });
    int remaining = available;
    for (int i = 0; i < columns; ++i) {
        int& width = widths[indexes[i]];
        width = std::min(width, remaining / (columns - i));
        remaining -= width;
    }
    std::array<int, kPageSize+1> edges{inset};
    for (int i = 0; i < columns; ++i) edges[i+1] = edges[i] + widths[i];
    for (unsigned i = 0; i < result.count; ++i) {
        auto& cell = result.cells[i];
        auto col = cell.index % kPageSize;
        cell.box.left = edges[col];
        cell.box.right = edges[col+1];
    }
    int width = edges[columns] + inset + rail;
    if (result.fallback) width = std::max(width, textWidth(dc, state.preedit) + px(25));
    SelectObject(dc, old);
    DeleteObject(font);
    width = std::min(width, maxWidth);
    int h = rowCount * height + header + px(4);
    result.size = {width, h};
    if (rowCount > 1) {
        int y = px(2) + header + active * height;
        result.band = {px(3), y, width - rail - inset, y + height};
    }
    if (state.count) {
        int x = width - rail - px(2);
        if (state.page) result.up = {x, header + 1, width - 1, (h + header)/2};
        if (!state.last) result.down = {x, (h + header)/2, width - 1, h - 1};
    }
    return result;
}

Key MenuLayout::hit(POINT pt) const {
    if (PtInRect(&up, pt)) return {VK_PRIOR};
    if (PtInRect(&down, pt)) return {VK_NEXT};
    for (unsigned i = 0; i < count; ++i)
        if (PtInRect(&cells[i].box, pt)) return Key::pick(cells[i].index);
    return {};
}

bool MenuLayout::matches(const MenuLayout& other) const {
    if (count != other.count || fallback != other.fallback ||
        !EqualRect(&band, &other.band) || !EqualRect(&up, &other.up) || !EqualRect(&down, &other.down))
        return false;
    for (unsigned i = 0; i < count; ++i) {
        const auto& a = cells[i];
        const auto& b = other.cells[i];
        if (a.index != b.index || a.word != b.word || a.preferred != b.preferred ||
            a.selected != b.selected || a.active != b.active || !EqualRect(&a.box, &b.box)) return false;
    }
    return true;
}

Panel::~Panel() {
    if (menu_ && IsWindow(menu_)) DestroyWindow(menu_);
    if (ghost_ && IsWindow(ghost_)) DestroyWindow(ghost_);
}

void Panel::hide() {
    if (menu_) ShowWindow(menu_, SW_HIDE);
    if (ghost_) { KillTimer(ghost_, 1); ShowWindow(ghost_, SW_HIDE); }
    hover_ = -1;
    pressed_ = {};
    layout_ = {};
    preedit_.clear();
    ghostText_.clear();
    indicator_.clear();
    deferred_ = false;
}

void Panel::mode(HWND owner, RECT caret, bool english) {
    hide();
    if (!owner || caret.bottom <= caret.top) return;
    MONITORINFO monitor{sizeof(MONITORINFO), {}, {}, 0};
    if (!GetMonitorInfoW(MonitorFromRect(&caret, MONITOR_DEFAULTTONEAREST), &monitor)) return;
    px_.dpi = std::max(1u, GetDpiForWindow(owner));
    indicator_ = english ? L"英文" : L"中文";
    auto p = placePanels(caret, monitor.rcWork, {px_(58), px_(30)}, {}, px_(4));
    show(ghost_, owner, p.menu);
    if (ghost_) SetTimer(ghost_, 1, 650, nullptr);
}

void Panel::update(HWND owner, RECT anchor, const Reply& state, RECT end, bool fallback, bool midLine) {
    if ((!state.composing() && !*state.ghost) || !owner || anchor.bottom <= anchor.top) {
        hide();
        return;
    }
    if (ghost_) KillTimer(ghost_, 1);
    indicator_.clear();
    deferred_ = state.ranking && state.pending;
    if (deferred_) {
        // Keep the previous frame until the new order is ready. It is never
        // clickable during this transition and cannot be used in another app.
        pressed_ = {};
        if (ghost_) ShowWindow(ghost_, SW_HIDE);
        if (menu_ && GetWindow(menu_, GW_OWNER) != GetAncestor(owner, GA_ROOT)) ShowWindow(menu_, SW_HIDE);
        return;
    }
    auto previousDpi = px_.dpi;
    px_.dpi = GetDpiForWindow(owner);
    if (!px_.dpi) px_.dpi = 96;
    MONITORINFO monitor{sizeof(MONITORINFO), {}, {}, 0};
    if (!GetMonitorInfoW(MonitorFromRect(&anchor, MONITOR_DEFAULTTONEAREST), &monitor)) { hide(); return; }
    auto work = monitor.rcWork;
    const bool haveEnd = end.bottom > end.top;
    if (!haveEnd) end = anchor;
    auto space = std::max(work.bottom - std::max(anchor.bottom, end.bottom), anchor.top - work.top);
    auto height = px_(state.rowCount() * 30 + (fallback ? 30 : 0) + 8);
    HDC dc = GetDC(owner);
    if (!dc) { hide(); return; }
    auto next = layoutMenu(state, px_, dc, work.right-work.left-px_(8), fallback, space < height);
    std::wstring preedit = next.fallback ? state.preedit : L"";
    ghostText_ = haveEnd ? state.ghost : L"";
    SIZE ghost{};
    if (!ghostText_.empty()) {
        DWORD light = 1, bytes = sizeof(light);
        RegGetValueW(HKEY_CURRENT_USER, L"Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize",
                     L"AppsUseLightTheme", RRF_RT_REG_DWORD, nullptr, &light, &bytes);
        dark_ = !light;
        auto font = px_.font(15);
        auto old = SelectObject(dc, font);
        ghost = {std::min(px_(380), textWidth(dc, ghostText_)) + px_(42), px_(26)};
        SelectObject(dc, old);
        DeleteObject(font);
    }
    ReleaseDC(owner, dc);
    auto placement = placePanels(anchor, work, next.size, ghost, px_(4), end, midLine);
    // A later completion must not flash the candidate window or interrupt a click.
    RECT frame{};
    if (!menu_ || !IsWindowVisible(menu_) || GetWindow(menu_, GW_OWNER) != GetAncestor(owner, GA_ROOT) ||
        previousDpi != px_.dpi || !GetWindowRect(menu_, &frame) || !EqualRect(&placement.menu, &frame) ||
        preedit_ != preedit || !layout_.matches(next)) {
        hover_ = -1;
        pressed_ = {};
        layout_ = std::move(next);
        preedit_ = std::move(preedit);
        show(menu_, owner, placement.menu);
    }
    show(ghost_, owner, placement.ghost);
}

void Panel::show(HWND& window, HWND owner, RECT rect) {
    if (IsRectEmpty(&rect)) {
        if (window) ShowWindow(window, SW_HIDE);
        return;
    }
    auto root = GetAncestor(owner, GA_ROOT);
    if (window && GetWindow(window, GW_OWNER) != root) DestroyWindow(window);
    if (!window) {
        DWORD flags = WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST;
        if (&window == &ghost_) flags |= WS_EX_TRANSPARENT;
        window = CreateWindowExW(flags,
                                 L"STATIC", L"", WS_POPUP, 0, 0, 0, 0, root, nullptr, nullptr, nullptr);
        if (!window) return;
        if (!SetWindowSubclass(window, dispatch, 1, reinterpret_cast<DWORD_PTR>(this))) {
            DestroyWindow(window);
            window = nullptr;
            return;
        }
    }
    int w = rect.right - rect.left, h = rect.bottom - rect.top;
    HRGN rgn = CreateRoundRectRgn(0, 0, w + 1, h + 1, px_(14), px_(14));
    if (!SetWindowRgn(window, rgn, FALSE)) DeleteObject(rgn);
    SetWindowPos(window, HWND_TOPMOST, rect.left, rect.top, w, h,
                 SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_NOOWNERZORDER);
    InvalidateRect(window, nullptr, FALSE);
    UpdateWindow(window);
}

Key Panel::hitTest(POINT point) const {
    return deferred_ ? Key{} : layout_.hit(point);
}

LRESULT CALLBACK Panel::dispatch(HWND hwnd, UINT message, WPARAM w, LPARAM l, UINT_PTR id, DWORD_PTR data) {
    auto self = reinterpret_cast<Panel*>(data);
    switch (message) {
    case WM_TIMER:
        if (hwnd == self->ghost_ && w == 1) {
            KillTimer(hwnd, 1);
            if (!self->indicator_.empty()) self->hide();
        }
        return 0;
    case WM_MOUSEACTIVATE: return MA_NOACTIVATE;
    case WM_NCHITTEST: return hwnd == self->ghost_ || !self->choose ? HTTRANSPARENT : HTCLIENT;
    case WM_SETCURSOR: {
        POINT pt{};
        GetCursorPos(&pt);
        ScreenToClient(hwnd, &pt);
        auto key = self->hitTest(pt);
        SetCursor(LoadCursorW(nullptr, key.vk || key.candidate >= 0 ? IDC_HAND : IDC_ARROW));
        return TRUE;
    }
    case WM_MOUSEMOVE: {
        auto key = self->hitTest({GET_X_LPARAM(l), GET_Y_LPARAM(l)});
        if (self->hover_ != key.candidate) {
            self->hover_ = key.candidate;
            TRACKMOUSEEVENT track{sizeof(track), TME_LEAVE, hwnd, 0};
            TrackMouseEvent(&track);
            InvalidateRect(hwnd, nullptr, FALSE);
        }
        return 0;
    }
    case WM_MOUSELEAVE:
        self->hover_ = -1;
        self->pressed_ = {};
        InvalidateRect(hwnd, nullptr, FALSE);
        return 0;
    case WM_LBUTTONDOWN:
        self->pressed_ = self->hitTest({GET_X_LPARAM(l), GET_Y_LPARAM(l)});
        return 0;
    case WM_LBUTTONUP: {
        auto key = self->hitTest({GET_X_LPARAM(l), GET_Y_LPARAM(l)});
        auto pressed = std::exchange(self->pressed_, Key{});
        if ((key.vk || key.candidate >= 0) && key.vk == pressed.vk &&
            key.candidate == pressed.candidate && self->choose) {
            try { self->choose(key); } catch (...) { self->hide(); }
        }
        return 0;
    }
    case WM_ERASEBKGND: return 1;
    case WM_PAINT: {
        PAINTSTRUCT ps{};
        HDC dc = BeginPaint(hwnd, &ps);
        try { self->paint(hwnd, dc); } catch (...) {}
        EndPaint(hwnd, &ps);
        return 0;
    }
    case WM_NCDESTROY:
        RemoveWindowSubclass(hwnd, dispatch, id);
        if (self->menu_ == hwnd) self->menu_ = nullptr;
        if (self->ghost_ == hwnd) self->ghost_ = nullptr;
        break;
    }
    return DefSubclassProc(hwnd, message, w, l);
}

void Panel::paint(HWND hwnd, HDC target) {
    RECT area{};
    GetClientRect(hwnd, &area);
    Buffer buffer(target, area);
    auto dc = buffer.dc;
    auto px = px_;
    constexpr auto white = RGB(255,255,255), edge = RGB(219,219,219);
    constexpr auto blue = RGB(25,103,210), neighbor = RGB(72,105,158), chip = RGB(18,79,172);
    if (hwnd == ghost_) {
        if (!indicator_.empty()) {
            fill(dc, area, chip);
            label(dc, indicator_, area, px, 14, white, FW_SEMIBOLD, DT_CENTER);
            return;
        }
        auto bg = dark_ ? RGB(36,36,36) : RGB(237,237,237);
        auto text = dark_ ? RGB(199,199,199) : RGB(89,89,89);
        auto badge = dark_ ? RGB(63,63,63) : RGB(221,221,221);
        fill(dc, area, bg);
        rounded(dc, area, px(5), bg, dark_ ? RGB(73,73,73) : RGB(195,195,195));
        label(dc, ghostText_, {px(7), 0, area.right - px(32), area.bottom}, px, 15, text);
        RECT key{area.right - px(26), px(5), area.right - px(7), area.bottom - px(5)};
        rounded(dc, key, px(3), badge, badge);
        // Draw the Tab glyph explicitly so it also works on Chinese-only fonts.
        const LONG x = key.left + px(4), y = (key.top + key.bottom)/2;
        auto pen = CreatePen(PS_SOLID, std::max(1,px(1)), text);
        auto old = SelectObject(dc, pen);
        MoveToEx(dc, x, y, nullptr); LineTo(dc, x+px(8), y);
        MoveToEx(dc, x+px(5), y-px(3), nullptr); LineTo(dc, x+px(8), y); LineTo(dc, x+px(5), y+px(3));
        MoveToEx(dc, x+px(10), y-px(4), nullptr); LineTo(dc, x+px(10), y+px(5));
        SelectObject(dc, old); DeleteObject(pen);
        return;
    }
    fill(dc, area, white);
    rounded(dc, area, px(7), white, edge);
    if (layout_.fallback) label(dc, preedit_, {px(10),px(2),area.right-px(8),px(31)}, px, 15, blue);
    if (!IsRectEmpty(&layout_.band)) {
        constexpr auto band = RGB(239,244,252);
        rounded(dc, layout_.band, px(4), band, band);
    }
    HFONT marker = px.font(14, FW_MEDIUM), normal = px.font(16), selected = px.font(16, FW_SEMIBOLD);
    auto old = SelectObject(dc, normal);
    SetBkMode(dc, TRANSPARENT);
    for (unsigned i=0; i<layout_.count; ++i) {
        auto& cell = layout_.cells[i];
        RECT rect = cell.box;
        const auto width = rect.right - rect.left;
        RECT pill{rect.left+px(2),rect.top+px(3),std::min(rect.right,rect.left+cell.preferred)-px(2),
                  rect.bottom-px(3)};
        if (cell.selected || hover_ == cell.index) {
            auto color = cell.selected ? chip : RGB(225,234,248);
            rounded(dc, pill, px(5), color, color);
        }
        SetTextColor(dc, cell.selected ? white : cell.active ? blue : neighbor);
        bool compact = width < px(60);
        auto x = pill.left + (compact ? px(2) : px(6));
        if (cell.active) {
            wchar_t label = wchar_t('1' + cell.index % kPageSize);
            RECT digit{x, rect.top, x + px(10), rect.bottom};
            SelectObject(dc, marker);
            DrawTextW(dc, &label, 1, &digit, DT_SINGLELINE | DT_VCENTER | DT_CENTER | DT_NOPREFIX);
        }
        rect.left = x + (compact ? px(12) : px(14));
        rect.right -= px(3);
        SelectObject(dc, cell.selected ? selected : normal);
        DrawTextW(dc, cell.word.c_str(), int(cell.word.size()), &rect,
                  DT_SINGLELINE | DT_VCENTER | DT_END_ELLIPSIS | DT_NOPREFIX);
    }
    SelectObject(dc, old);
    DeleteObject(normal); DeleteObject(selected); DeleteObject(marker);
    if (layout_.count) {
        int top = layout_.fallback ? px(30) : 0, mid = (top + area.bottom)/2;
        RECT rail{area.right-px(27),top,area.right-1,mid};
        chevron(dc,rail,true,px,IsRectEmpty(&layout_.up) ? RGB(196,196,196) : blue);
        rail.top = mid; rail.bottom = area.bottom;
        chevron(dc,rail,false,px,IsRectEmpty(&layout_.down) ? RGB(196,196,196) : blue);
    }
}
}  // namespace yxw
