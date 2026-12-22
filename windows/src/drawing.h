#pragma once
#include <windows.h>
#include <algorithm>
#include <string>

namespace yxw {
struct Scale {
    UINT dpi = 96;
    int operator()(int value) const { return MulDiv(value, dpi, 96); }
    RECT box(int x, int y, int width, int height) const {
        return {(*this)(x), (*this)(y), (*this)(x + width), (*this)(y + height)};
    }
    HFONT font(int pixels, int weight = FW_NORMAL) const {
        return CreateFontW(-(*this)(pixels), 0, 0, 0, weight, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
                           OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY, DEFAULT_PITCH,
                           L"Microsoft YaHei UI");
    }
};

inline void fill(HDC dc, RECT rect, COLORREF color) {
    HBRUSH brush = CreateSolidBrush(color);
    FillRect(dc, &rect, brush);
    DeleteObject(brush);
}

inline void rounded(HDC dc, RECT rect, int radius, COLORREF background, COLORREF border) {
    HBRUSH brush = CreateSolidBrush(background);
    HPEN pen = CreatePen(PS_SOLID, 1, border);
    auto oldBrush = SelectObject(dc, brush);
    auto oldPen = SelectObject(dc, pen);
    RoundRect(dc, rect.left, rect.top, rect.right, rect.bottom, radius * 2, radius * 2);
    SelectObject(dc, oldBrush);
    SelectObject(dc, oldPen);
    DeleteObject(brush);
    DeleteObject(pen);
}

inline void label(HDC dc, const std::wstring& text, RECT rect, Scale scale, int size,
                  COLORREF color, int weight = FW_NORMAL, UINT alignment = DT_LEFT) {
    HFONT font = scale.font(size, weight);
    auto old = SelectObject(dc, font);
    SetBkMode(dc, TRANSPARENT);
    SetTextColor(dc, color);
    DrawTextW(dc, text.c_str(), int(text.size()), &rect,
              DT_SINGLELINE | DT_VCENTER | DT_END_ELLIPSIS | DT_NOPREFIX | alignment);
    SelectObject(dc, old);
    DeleteObject(font);
}

class Buffer {
public:
    Buffer(HDC target, RECT area) : output_(target), width_(area.right), height_(area.bottom) {
        dc = CreateCompatibleDC(target);
        bitmap_ = CreateCompatibleBitmap(target, width_, height_);
        old_ = SelectObject(dc, bitmap_);
    }
    ~Buffer() {
        BitBlt(output_, 0, 0, width_, height_, dc, 0, 0, SRCCOPY);
        SelectObject(dc, old_);
        DeleteObject(bitmap_);
        DeleteDC(dc);
    }
    HDC dc;
private:
    HDC output_;
    int width_, height_;
    HBITMAP bitmap_;
    HGDIOBJ old_;
};
}  // namespace yxw
