#include "input.h"
#include "panel.h"
#include "settings.h"

#include <commctrl.h>
#include <commdlg.h>
#include <imm.h>
#include <string>
#include <vector>

namespace yxw {
namespace {
constexpr int kWidth = 686, kHeight = 608;
constexpr DWORD kStyle = WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX | WS_CLIPCHILDREN;
constexpr COLORREF paper = RGB(255, 255, 255), page = RGB(244, 247, 252), ink = RGB(20, 35, 60),
                   soft = RGB(88, 106, 134), blue = RGB(25, 89, 217), line = RGB(218, 226, 238);
enum Control { editId = 100, modelId, presetId, rerankId, importId, saveId };
enum Timer { predictTimer = 1, installTimer = 2 };

// Versioned 8-byte mapping shared only with the current settings subprocess.
// The UI sets the cancellation byte. No input text or filenames go here.
struct ModelProgress {
    Handle mapping;
    volatile BYTE* data = nullptr;
    std::wstring name;
    ~ModelProgress() { reset(); }
    void reset() {
        if (data) {
            data[4] = 1;
            UnmapViewOfFile(const_cast<BYTE*>(data));
            data = nullptr;
        }
        mapping.reset();
    }
    bool open() {
        reset();
        name = L"Local\\Youxiawen-Model-" + std::to_wstring(GetCurrentProcessId()) +
               L"-" + std::to_wstring(GetTickCount64());
        mapping.reset(CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE, 0, 8, name.c_str()));
        if (!mapping || GetLastError() == ERROR_ALREADY_EXISTS) return false;
        data = static_cast<BYTE*>(MapViewOfFile(mapping.get(), FILE_MAP_ALL_ACCESS, 0, 0, 8));
        if (!data) return false;
        memcpy(const_cast<BYTE*>(data), "YXW1\0\0\0", 8);
        return true;
    }
    void cancel() { if (data) data[4] = 1; }
    bool cancelling() const { return data && data[4]; }
    int stage() const { return data ? data[5] : 0; }
    int percent() const { return data ? std::min(100, int(data[6])) : 0; }
};

struct Preview {
    fs::path root = moduleFolder();
    Settings active = loadSettings(userFolder() / L"settings.json");
    Input input{root};
    Panel panel;
    Scale px;
    HWND window{}, editor{}, model{}, preset{}, rerank{}, importFile{}, save{};
    HFONT normalFont{}, editFont{};
    HICON logo{};
    Handle task;
    ModelProgress progress;
    std::wstring message;
    bool shift = false, error = false;
    bool composing = false, midLine = false;
    DWORD markStart = 0, markEnd = 0;
    std::wstring replaced;

    ~Preview() {
        DeleteObject(normalFont);
        DeleteObject(editFont);
        if (logo) DestroyIcon(logo);
    }

    HWND control(LPCWSTR type, LPCWSTR name, DWORD style, Control id) {
        HWND child = CreateWindowExW(0, type, name, WS_CHILD | WS_VISIBLE | WS_TABSTOP | style,
                                     0, 0, 1, 1, window, reinterpret_cast<HMENU>(INT_PTR(id)),
                                     GetModuleHandleW(nullptr), nullptr);
        if (!child) throw std::runtime_error("Control unavailable");
        return child;
    }

    void create() {
        panel.choose = [this](Key key) {
            if (GetFocus() == editor && input.state().composing()) apply(key);
        };
        editor = control(L"EDIT", L"", ES_MULTILINE | ES_AUTOVSCROLL | ES_WANTRETURN, editId);
        SendMessageW(editor, EM_SETLIMITTEXT, 32768, 0);
        // The preview owns just this control's keystrokes, even if a different
        // system IME is currently selected. It never hooks other applications.
        ImmAssociateContextEx(editor, nullptr, 0);
        SetPropW(editor, L"Youxiawen.PreviewEditor", reinterpret_cast<HANDLE>(1));
        SetWindowSubclass(editor, editProc, 1, reinterpret_cast<DWORD_PTR>(this));
        model = control(L"COMBOBOX", L"", CBS_DROPDOWNLIST | WS_VSCROLL, modelId);
        preset = control(L"COMBOBOX", L"", CBS_DROPDOWNLIST | WS_VSCROLL, presetId);
        rerank = control(L"BUTTON", L"同音词重排", BS_AUTOCHECKBOX, rerankId);
        importFile = control(L"BUTTON", L"导入本地 GGUF…", BS_OWNERDRAW, importId);
        save = control(L"BUTTON", L"应用设置", BS_OWNERDRAW, saveId);
        for (auto name : {L"纯拼音", L"轻量  ·  0.6B", L"标准  ·  1.7B"})
            SendMessageW(model, CB_ADDSTRING, 0, LPARAM(name));
        for (auto name : {L"高确信", L"均衡", L"积极"})
            SendMessageW(preset, CB_ADDSTRING, 0, LPARAM(name));
        SendMessageW(model, CB_SETCURSEL, active.mode, 0);
        SendMessageW(preset, CB_SETCURSEL, active.preset, 0);
        SendMessageW(rerank, BM_SETCHECK, active.rerank ? BST_CHECKED : BST_UNCHECKED, 0);
        layout(GetDpiForWindow(window), nullptr);
        updateOptions();
        SetFocus(editor);
    }

    void layout(UINT dpi, const RECT* target) {
        MONITORINFO monitor{};
        monitor.cbSize = sizeof(monitor);
        GetMonitorInfoW(MonitorFromWindow(window, MONITOR_DEFAULTTONEAREST), &monitor);
        auto area = monitor.rcWork;
        int fit = std::min(MulDiv(area.right - area.left - 32, 96, kWidth),
                           MulDiv(area.bottom - area.top - 80, 96, kHeight));
        px.dpi = std::min(dpi, UINT(std::max(fit, 72)));
        RECT bounds = px.box(0, 0, kWidth, kHeight);
        AdjustWindowRectExForDpi(&bounds, kStyle, FALSE, 0, dpi);
        int w = bounds.right - bounds.left, h = bounds.bottom - bounds.top;
        int x = target ? target->left : (area.left + area.right - w) / 2;
        int y = target ? target->top : (area.top + area.bottom - h) / 2;
        SetWindowPos(window, nullptr, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE);
        auto font = px.font(15);
        auto text = px.font(19);
        for (auto child : {model, preset, rerank, importFile, save})
            SendMessageW(child, WM_SETFONT, WPARAM(font), TRUE);
        SendMessageW(editor, WM_SETFONT, WPARAM(text), TRUE);
        DeleteObject(normalFont);
        DeleteObject(editFont);
        normalFont = font;
        editFont = text;
        if (logo) DestroyIcon(logo);
        logo = static_cast<HICON>(LoadImageW(GetModuleHandleW(nullptr), MAKEINTRESOURCEW(101),
                                              IMAGE_ICON, px(52), px(52), 0));
        auto move = [&](HWND child, int x, int y, int w, int h) {
            MoveWindow(child, px(x), px(y), px(w), px(h), TRUE);
        };
        move(editor, 62, 162, 562, 106);
        move(model, 48, 436, 178, 145);
        move(preset, 244, 436, 144, 145);
        for (auto list : {model, preset}) {
            SendMessageW(list, CB_SETITEMHEIGHT, -1, px(26));
            SendMessageW(list, CB_SETITEMHEIGHT, 0, px(26));
        }
        move(rerank, 415, 435, 165, 35);
        move(importFile, 344, 488, 154, 39);
        move(save, 510, 488, 128, 39);
        InvalidateRect(window, nullptr, FALSE);
    }

    int choice() const { return int(SendMessageW(model, CB_GETCURSEL, 0, 0)); }

    void updateOptions() {
        int which = choice();
        bool enabled = which > 0 && !task;
        EnableWindow(model, !task);
        EnableWindow(preset, enabled);
        EnableWindow(rerank, enabled);
        EnableWindow(importFile, enabled);
        EnableWindow(save, !task || (which && !progress.cancelling()));
        SetWindowTextW(save, task ? progress.cancelling() ? L"正在取消…" : which ? L"取消" : L"处理中…" :
                       which && which != active.mode ? L"下载并启用" : L"应用设置");
        InvalidateRect(save, nullptr, TRUE);
        InvalidateRect(window, nullptr, FALSE);
    }

    void configure(bool local) {
        if (task) {
            if (!local && choice()) {
                progress.cancel();
                message = L"正在取消。若网络连接尚未返回，请稍候。";
                updateOptions();
            }
            return;
        }
        std::wstring source;
        if (local) {
            wchar_t path[32768]{};
            OPENFILENAMEW select{};
            select.lStructSize = sizeof(select);
            select.hwndOwner = window;
            select.lpstrTitle = L"选择与当前模型匹配的 GGUF 文件";
            select.lpstrFile = path;
            select.nMaxFile = DWORD(std::size(path));
            select.lpstrFilter = L"GGUF 模型 (*.gguf)\0*.gguf\0\0";
            select.Flags = OFN_FILEMUSTEXIST | OFN_NOCHANGEDIR | OFN_PATHMUSTEXIST;
            if (!GetOpenFileNameW(&select)) return;
            source = L" --import-file \"" + std::wstring(path) + L"\"";
        }
        auto ai = root / L"Resources/AI";
        auto exe = ai / L"python/python.exe";
        auto mode = choice() == 1 ? L"light" : choice() == 2 ? L"standard" : L"off";
        auto command = L"\"" + exe.wstring() + L"\" -I -B -S \"" +
                       (ai / L"tools/model_store.py").wstring() + L"\" " + mode +
                       L" --preset " + std::to_wstring(SendMessageW(preset, CB_GETCURSEL, 0, 0));
        if (!SendMessageW(rerank, BM_GETCHECK, 0, 0)) command += L" --no-rerank";
        if (!progress.open()) {
            error = true;
            message = L"无法创建进度通道，请重试。";
            InvalidateRect(window, nullptr, FALSE);
            return;
        }
        command += source + L" --progress " + progress.name;
        STARTUPINFOW si{};
        si.cb = sizeof(si);
        PROCESS_INFORMATION pi{};
        error = !CreateProcessW(exe.c_str(), command.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW,
                                nullptr, ai.c_str(), &si, &pi);
        if (error) {
            progress.reset();
            message = L"未能启动设置程序，请重新解压完整的安装包。";
        } else {
            task.reset(pi.hProcess);
            CloseHandle(pi.hThread);
            SetTimer(window, installTimer, 250, nullptr);
            message = choice() ? L"正在准备并校验模型，可继续试打。" : L"正在关闭本地 AI…";
        }
        updateOptions();
    }

    void checkTask() {
        if (!task) return;
        DWORD code = STILL_ACTIVE;
        if (GetExitCodeProcess(task.get(), &code) && code == STILL_ACTIVE) {
            int step = progress.stage();
            if (step && !progress.cancelling()) {
                message = step == 1 ? L"下载模型  " : step == 2 ? L"导入模型  " : L"校验模型  ";
                message += std::to_wstring(progress.percent()) + L"%    可继续试打。";
                InvalidateRect(window, nullptr, FALSE);
            }
            return;
        }
        KillTimer(window, installTimer);
        task.reset();
        progress.reset();
        error = code != 0 && code != 4;
        if (code) {
            message = code == 4 ? L"已取消。设置不变，重新下载时将尝试续传。" :
                      code == 5 ? L"另一个窗口正在设置模型，完成后请重试。" :
                      code == 6 ? L"镜像地址无效，请检查 YOUXIAWEN_HF_ENDPOINT 或改用本地导入。" :
                      code == 2 ? L"模型大小或校验值不匹配，已保留原有设置。" :
                                  L"设置未完成，请检查网络或磁盘空间，也可导入本地模型。";
        } else {
            cancel();
            active = loadSettings(userFolder() / L"settings.json");
            message = active.mode ? L"设置已保存。首次输入时加载模型，请稍候。" :
                                    L"已切换到纯拼音。已下载的模型保留在本机。";
        }
        updateOptions();
    }

    std::wstring editorText() const {
        std::wstring value(size_t(GetWindowTextLengthW(editor)) + 1, 0);
        value.resize(GetWindowTextW(editor, value.data(), int(value.size())));
        return value;
    }
    void restore() {
        if (!composing) return;
        composing = false;
        if (IsWindow(editor)) {
            SendMessageW(editor, EM_SETSEL, markStart, markEnd);
            SendMessageW(editor, EM_REPLACESEL, FALSE, LPARAM(replaced.c_str()));
            SendMessageW(editor, EM_SETSEL, markStart, markStart + replaced.size());
        }
        replaced.clear();
    }
    void showSpelling(const Reply& state) {
        if (!composing) {
            SendMessageW(editor, EM_GETSEL, WPARAM(&markStart), LPARAM(&markEnd));
            if (markEnd > markStart) replaced = editorText().substr(markStart, markEnd - markStart);
            composing = true;
        }
        SendMessageW(editor, EM_SETSEL, markStart, markEnd);
        SendMessageW(editor, EM_REPLACESEL, FALSE, LPARAM(state.preedit));
        DWORD a = 0;
        SendMessageW(editor, EM_GETSEL, WPARAM(&a), LPARAM(&markEnd));
        auto cursor = std::min(markEnd, markStart + state.cursor);
        SendMessageW(editor, EM_SETSEL, cursor, cursor);
        SendMessageW(editor, EM_SCROLLCARET, 0, 0);
    }
    void cancel() {
        shift = false;
        restore();
        KillTimer(window, predictTimer);
        panel.hide();
        input.cancel();
        if (editor && !GetWindowTextLengthW(editor)) InvalidateRect(editor, nullptr, TRUE);
    }

    void display() {
        auto& state = input.state();
        if (state.ai == AiStatus::failed && !task) {
            error = true;
            message = L"模型未能加载，拼音仍可用。请检查模型文件和 VC++ 运行库。";
        } else if (state.ai == AiStatus::ready && !task && active.mode && !error) {
            message = state.cuda ? L"CUDA 加速已启用。Tab 接受续写，Shift + Tab 接受首词。"
                                 : L"模型使用 CPU。Tab 接受续写，Shift + Tab 接受首词。";
        }
        POINT pos{};
        if (GetFocus() == editor && GetCaretPos(&pos)) {
            ClientToScreen(editor, &pos);
            auto position = [&](DWORD index) {
                POINT point = pos;
                auto xy = SendMessageW(editor, EM_POSFROMCHAR, index, 0);
                if (xy != -1) {
                    point = {SHORT(LOWORD(xy)), SHORT(HIWORD(xy))};
                    ClientToScreen(editor, &point);
                }
                return RECT{point.x, point.y, point.x + 1, point.y + px(25)};
            };
            RECT caret{pos.x, pos.y, pos.x + 1, pos.y + px(25)};
            panel.update(editor, composing ? position(markStart) : caret, state,
                         composing ? position(markEnd) : caret, false, midLine);
        } else panel.hide();
        if (input.pending()) SetTimer(window, predictTimer, input.pollDelay(), nullptr);
        else KillTimer(window, predictTimer);
        if (!GetWindowTextLengthW(editor)) InvalidateRect(editor, nullptr, TRUE);
        InvalidateRect(window, nullptr, FALSE);
    }

    bool key(const MSG& msg) {
        if (msg.hwnd != editor) return false;
        if (msg.message == WM_KEYUP && Key{UINT(msg.wParam)}.shiftKey() && shift) {
            cancel();
            input.toggleEnglish();
            display();
            return true;
        }
        if (msg.message != WM_KEYDOWN && msg.message != WM_SYSKEYDOWN) return false;
        auto key = Key::current(msg.wParam);
        if (key.shiftKey()) {
            if (!(msg.lParam & (1L << 30))) shift = !key.shortcut;
            return false;
        }
        shift = false;
        return apply(key);
    }

    bool apply(Key key) {
        if (!input.press(key, panel.ghostVisible())) {
            if (input.failed()) {
                error = true;
                message = L"输入引擎暂不可用，请确认已解压完整的安装包。";
                InvalidateRect(window, nullptr, FALSE);
            }
            cancel();
            return false;
        }
        if (!input.commit().empty()) {
            restore();
            SendMessageW(editor, EM_REPLACESEL, TRUE, LPARAM(input.commit().c_str()));
            SendMessageW(editor, EM_SCROLLCARET, 0, 0);
        }
        if (*input.state().preedit) showSpelling(input.state());
        else restore();
        if (input.wantsContext()) {
            DWORD a = markStart, b = markEnd;
            if (!composing) SendMessageW(editor, EM_GETSEL, WPARAM(&a), LPARAM(&b));
            auto text = editorText();
            if (a <= b && b <= text.size()) {
                midLine = b < text.size() && text[b] != L'\n' && text[b] != L'\r';
                input.suggest(std::wstring_view(text).substr(0, a), std::wstring_view(text).substr(b), window);
            }
        }
        if (!input.state().composing()) restore();
        display();
        return true;
    }

    void paint(HDC target) {
        RECT bounds{};
        GetClientRect(window, &bounds);
        Buffer buffer(target, bounds);
        auto dc = buffer.dc;
        auto box = [&](int x, int y, int w, int h) { return px.box(x, y, w, h); };
        fill(dc, bounds, page);
        DrawIconEx(dc, px(30), px(26), logo, px(52), px(52), 0, nullptr, DI_NORMAL);
        label(dc, L"有下文", box(98, 19, 250, 38), px, 26, ink, FW_BOLD);
        label(dc, L"你写个开头，就有下文。", box(99, 56, 320, 25), px, 14, soft);
        auto badge = box(501, 36, 157, 32);
        rounded(dc, badge, px(15), RGB(228, 237, 255), RGB(228, 237, 255));
        auto status = active.mode == 0 ? L"纯拼音  ·  离线" :
                     active.mode == 1 ? L"本地 AI  ·  轻量" : L"本地 AI  ·  标准";
        label(dc, status, badge, px, 14, blue, FW_SEMIBOLD, DT_CENTER);
        rounded(dc, box(26, 99, 634, 237), px(15), paper, line);
        label(dc, L"试打", box(48, 111, 75, 30), px, 18, ink, FW_BOLD);
        label(dc, L"仅在下方输入框内生效", box(103, 113, 265, 28), px, 13, soft);
        label(dc, input.english() ? L"英文   ·   Shift 切换" : L"中文   ·   Shift 切换",
              box(412, 111, 226, 30), px, 14, blue, FW_MEDIUM, DT_RIGHT);
        rounded(dc, box(48, 150, 590, 132), px(9), paper, GetFocus() == editor ? blue : line);
        int x = 48;
        auto shortcut = [&](const wchar_t* key, int w, const wchar_t* hint, int space) {
            auto rect = box(x, 296, w, 24);
            rounded(dc, rect, px(5), page, line);
            label(dc, key, rect, px, 12, ink, FW_MEDIUM, DT_CENTER);
            label(dc, hint, box(x + w + 7, 295, space - 7, 26), px, 13, soft);
            x += w + space;
        };
        shortcut(L"空格", 44, L"首选", 64);
        shortcut(L"1 – 9", 46, L"选词", 64);
        shortcut(L"−  /  =", 52, L"翻页", 65);
        shortcut(L"Tab", 44, L"续写", 65);
        shortcut(L"Shift + Tab", 87, L"首词", 54);
        rounded(dc, box(26, 352, 634, 196), px(15), paper, line);
        label(dc, L"本地 AI", box(48, 363, 154, 32), px, 18, ink, FW_BOLD);
        label(dc, L"启用后在本机处理光标附近的文字，不保存 AI 输入历史。",
              box(146, 364, 492, 31), px, 13, soft);
        label(dc, L"输入模式", box(49, 405, 178, 24), px, 13, soft);
        label(dc, L"续写灵敏度", box(245, 405, 160, 24), px, 13, soft);
        std::wstring help = L"纯拼音无需模型或网络。";
        if (choice()) {
            help = choice() == 1 ? L"轻量模型约 397 MB" : L"标准模型约 1.11 GB";
            help += GetEnvironmentVariableW(L"YOUXIAWEN_HF_ENDPOINT", nullptr, 0)
                ? L"，使用自定义镜像。" : L"，来自 Hugging Face。";
        }
        label(dc, help, box(49, 490, 286, 35), px, 13, soft);
        if (task && progress.stage()) {
            fill(dc, box(49, 530, 276, 4), line);
            fill(dc, box(49, 530, MulDiv(progress.percent(), 276, 100), 4), blue);
        }
        std::wstring hint = message.empty() ? L"输入 shi，按 = 展开三行，按 1–9 选择当前行，也可直接点选。" : message;
        label(dc, hint, box(31, 557, 628, 35), px, 14, error ? RGB(168, 47, 41) : soft);
    }

    void button(DRAWITEMSTRUCT& item) {
        bool primary = item.CtlID == saveId;
        bool disabled = (item.itemState & ODS_DISABLED) != 0;
        auto color = disabled ? page : !primary ? paper : (item.itemState & ODS_SELECTED) ? RGB(16, 64, 177) : blue;
        fill(item.hDC, item.rcItem, paper);
        rounded(item.hDC, item.rcItem, px(7), color, primary && !disabled ? color : line);
        wchar_t text[80]{};
        GetWindowTextW(item.hwndItem, text, 80);
        label(item.hDC, text, item.rcItem, px, 14, disabled ? RGB(135, 148, 168) : primary ? paper : blue,
              FW_SEMIBOLD, DT_CENTER);
        if (item.itemState & ODS_FOCUS) {
            auto rect = item.rcItem;
            InflateRect(&rect, -px(4), -px(4));
            DrawFocusRect(item.hDC, &rect);
        }
    }

    static LRESULT CALLBACK editProc(HWND hwnd, UINT msg, WPARAM w, LPARAM l, UINT_PTR id, DWORD_PTR data) {
        auto self = reinterpret_cast<Preview*>(data);
        if (msg == WM_LBUTTONDOWN || msg == WM_KILLFOCUS || msg == WM_MOUSEWHEEL ||
            msg == WM_PASTE || msg == WM_CUT || msg == WM_UNDO) self->cancel();
        if (msg == WM_SETFOCUS || msg == WM_KILLFOCUS) InvalidateRect(self->window, nullptr, FALSE);
        if (msg == WM_NCDESTROY) {
            RemovePropW(hwnd, L"Youxiawen.PreviewEditor");
            RemoveWindowSubclass(hwnd, editProc, id);
        }
        auto result = DefSubclassProc(hwnd, msg, w, l);
        if (msg == WM_PAINT && !self->input.visible() && !GetWindowTextLengthW(hwnd)) {
            auto dc = GetDC(hwnd);
            label(dc, L"在这里输入拼音…", self->px.box(2, 0, 490, 27), self->px, 18, RGB(140, 154, 175));
            ReleaseDC(hwnd, dc);
        }
        return result;
    }

    LRESULT handle(UINT msg, WPARAM w, LPARAM l) {
        if (input.notification(msg, w)) {
            msg = WM_TIMER;
            w = predictTimer;
        }
        switch (msg) {
        case WM_CREATE: create(); return 0;
        case WM_DPICHANGED: cancel(); layout(HIWORD(w), reinterpret_cast<const RECT*>(l)); return 0;
        case WM_MOVE: case WM_ENTERSIZEMOVE: cancel(); return 0;
        case WM_SETFOCUS: if (editor) SetFocus(editor); return 0;
        case WM_ERASEBKGND: return 1;
        case WM_PAINT: {
            PAINTSTRUCT ps{};
            HDC dc = BeginPaint(window, &ps);
            paint(dc);
            EndPaint(window, &ps);
            return 0;
        }
        case WM_DRAWITEM: button(*reinterpret_cast<DRAWITEMSTRUCT*>(l)); return TRUE;
        case WM_CTLCOLORSTATIC: case WM_CTLCOLORBTN: case WM_CTLCOLOREDIT:
            SetTextColor(HDC(w), ink);
            SetBkColor(HDC(w), paper);
            return LRESULT(GetStockObject(WHITE_BRUSH));
        case WM_TIMER:
            if (w == predictTimer && input.poll()) {
                if (!input.state().composing()) restore();
                display();
            }
            if (w == predictTimer && !input.pending()) KillTimer(window, predictTimer);
            if (w == installTimer) checkTask();
            return 0;
        case WM_COMMAND:
            if (LOWORD(w) == modelId && HIWORD(w) == CBN_SELCHANGE) updateOptions();
            if (LOWORD(w) == importId && HIWORD(w) == BN_CLICKED) configure(true);
            if (LOWORD(w) == saveId && HIWORD(w) == BN_CLICKED) configure(false);
            return 0;
        case WM_DESTROY: cancel(); PostQuitMessage(0); return 0;
        }
        return DefWindowProcW(window, msg, w, l);
    }

    static LRESULT CALLBACK dispatch(HWND hwnd, UINT msg, WPARAM w, LPARAM l) {
        auto self = reinterpret_cast<Preview*>(GetWindowLongPtrW(hwnd, GWLP_USERDATA));
        if (msg == WM_NCCREATE) {
            self = static_cast<Preview*>(reinterpret_cast<CREATESTRUCTW*>(l)->lpCreateParams);
            self->window = hwnd;
            SetWindowLongPtrW(hwnd, GWLP_USERDATA, LONG_PTR(self));
        }
        if (!self) return DefWindowProcW(hwnd, msg, w, l);
        try { return self->handle(msg, w, l); }
        catch (...) { return msg == WM_CREATE ? -1 : 0; }
    }
};
}  // namespace
}  // namespace yxw

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE, PWSTR, int show) try {
    using namespace yxw;
    if (!standardProcess()) {
        MessageBoxW(nullptr, L"请使用普通权限运行试打与设置。仅系统注册需要管理员权限。",
                    L"有下文", MB_ICONINFORMATION);
        return 1;
    }
    INITCOMMONCONTROLSEX controls{sizeof(controls), ICC_STANDARD_CLASSES};
    InitCommonControlsEx(&controls);
    WNDCLASSW cls{};
    cls.lpfnWndProc = Preview::dispatch;
    cls.hInstance = instance;
    cls.hIcon = LoadIconW(instance, MAKEINTRESOURCEW(101));
    cls.hCursor = LoadCursorW(nullptr, IDC_ARROW);
    cls.lpszClassName = L"YouxiawenPreview";
    if (!RegisterClassW(&cls)) return 1;
    Preview app;
    HWND window = CreateWindowExW(0, cls.lpszClassName, L"有下文  ·  试打与设置", kStyle,
                                  CW_USEDEFAULT, CW_USEDEFAULT, kWidth, kHeight, nullptr, nullptr, instance, &app);
    if (!window) return 1;
    ShowWindow(window, show);
    SetFocus(app.editor);
    MSG msg{};
    while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
        if (app.key(msg)) continue;
        if (msg.message == WM_KEYDOWN && msg.wParam == VK_TAB && !Key::current(VK_TAB).shortcut) {
            if (auto next = GetNextDlgTabItem(window, GetFocus(), GetKeyState(VK_SHIFT) < 0))
                SetFocus(next);
            continue;
        }
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }
    return 0;
} catch (...) {
    MessageBoxW(nullptr, L"无法启动试打窗口，请检查安装文件和当前账户权限。", L"有下文", MB_ICONERROR);
    return 1;
}
