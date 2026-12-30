#include "input.h"

#include <iostream>
#include <stdexcept>
#include <vector>

using namespace yxw;

static void require(bool ok, const char* message) {
    if (!ok) throw std::runtime_error(message);
}

static void type(Input& input, std::string_view text) {
    auto start = std::chrono::steady_clock::now();
    for (auto c : text) {
        if (!input.press({UINT(c)})) {
            auto error = GetLastError();
            std::cerr << "Keystroke " << c << " in " << text << ", connection error " << input.failed()
                      << ", elapsed ms " << std::chrono::duration<double, std::milli>(
                          std::chrono::steady_clock::now() - start).count() << ", Win32 " << error << '\n';
            throw std::runtime_error("Rime did not handle a letter");
        }
    }
}

static void capitalizedWords(Input& input) {
    require(input.wants({'H', true}) && input.press({'H', true}) && input.commit().empty() &&
            std::wstring_view(input.state().preedit) == L"H", "Shift+letter bypassed composition");
    type(input, "ELLO");
    require(input.press({VK_BACK}) && std::wstring_view(input.state().preedit) == L"Hell" &&
            input.press({'O'}) && input.press({VK_RETURN}) && input.commit() == L"Hello", "Edit capitalized word");
    require(input.press({'X', true}), "Capitalized word start");
    type(input, "IAO");
    require(input.press({'M', true}), "Uppercase inside word");
    type(input, "ING");
    require(input.press({VK_LEFT}) && input.press({VK_SPACE}) && input.commit() == L"XiaoMing" && !input.visible(),
            "Space did not commit the whole mixed-case word");
    for (auto select : {Key{'2'}, Key::pick(1), Key{VK_DOWN}}) {
        require(input.press({'N', true}), "Start alternate spelling");
        type(input, "VIDIA");
        require(input.state().count >= 2 && std::wstring_view(input.state().candidates[0]) == L"Nvidia" &&
                std::wstring_view(input.state().candidates[1]) == L"NVIDIA", "Lost alternate spelling");
        require(input.press(select) && (select.vk != VK_DOWN || input.press({VK_SPACE})) &&
                input.commit() == L"NVIDIA", "Cannot select alternate spelling");
    }
}

// Force the create/connect race without relying on thread scheduling.
static void disconnectBeforeAccept() {
    const auto name = L"\\\\.\\pipe\\Youxiawen-accept-test-" + std::to_wstring(GetCurrentProcessId());
    Handle event(CreateEventW(nullptr, TRUE, FALSE, nullptr));
    Handle server(CreateNamedPipeW(name.c_str(), PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED |
                                   FILE_FLAG_FIRST_PIPE_INSTANCE, PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE |
                                   PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS, 1, sizeof(Reply), sizeof(Request), 0, nullptr));
    require(server && event, "Cannot create test listener");
    auto connect = [&] {
        return Handle(CreateFileW(name.c_str(), GENERIC_READ | GENERIC_WRITE, 0, nullptr,
                                  OPEN_EXISTING, SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, nullptr));
    };
    auto first = connect();
    require(bool(first), "Cannot connect before accept");
    first.reset();
    OVERLAPPED io{};
    require(beginPipeAccept(server.get(), event.get(), io), "Closed client left listener connected");
    auto next = connect();
    const bool ready = next && WaitForSingleObject(event.get(), 1000) == WAIT_OBJECT_0;
    if (!ready) CancelIoEx(server.get(), &io);
    DWORD ignored;
    const bool connected = GetOverlappedResult(server.get(), &io, &ignored, TRUE);
    require(ready && connected, "Listener did not recover after early close");
}

// Drop a client after sending a valid key, without waiting for its reply.
// Keep the original connection open so restarting the engine cannot mask a hang.
static void disconnectDuringReply(const fs::path& home, Channel& survivor) {
    Endpoint endpoint(home);
    for (int i = 0; i < 8; ++i) {
        // The survivor may receive its reply before the next listener is ready.
        require(WaitNamedPipeW(endpoint.name.c_str(), 1000), "No listener after client disconnect");
        Handle pipe(CreateFileW(endpoint.name.c_str(), GENERIC_READ | GENERIC_WRITE, 0, nullptr,
                                OPEN_EXISTING, SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, nullptr));
        require(pipe && endpoint.matches(pipe.get()), "Cannot open temporary input connection");
        Request request;
        request.action = Action::key;
        request.key = 'n';
        DWORD size = 0;
        require(WriteFile(pipe.get(), &request, sizeof(request), &size, nullptr) && size == sizeof(request),
                "Cannot send temporary key");
        pipe.reset();
        Reply reply;
        require(survivor.send(Request{}, reply), "Engine stopped responding after client disconnect");
    }
}

static void stress(Input& a, Input& b) {
    std::vector<double> first, resumed, continued;
    for (int i = 0; i < 100; ++i) {
        auto& input = i % 2 == 0 ? a : b;
        bool newField = i % 4 < 2;
        if (newField) input.cancel();
        auto press = [&](UINT code, bool opening = false) {
            const auto start = std::chrono::steady_clock::now();
            bool ok = input.press({code});
            auto error = GetLastError();
            auto took = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();
            (opening ? (newField ? first : resumed) : continued).push_back(took);
            if (!ok) {
                std::cerr << "Iteration " << i << ", key " << code << ", elapsed ms " << took
                          << ", Win32 " << error << '\n';
                throw std::runtime_error("Sustained input lost a key");
            }
        };
        press('N', true);
        for (auto c : std::string("IHAO")) press(c);
        require(std::wstring_view(input.state().preedit) == L"ni hao", "Stale composition");
        press(VK_SPACE);
        require(input.commit() == L"你好", "Wrong stress commit");
        for (auto c : std::string("SHI")) press(c);
        press(VK_NEXT);
        require(input.state().rowCount() == 3, "Page expansion lost");
        press(VK_PRIOR);
        press(VK_ESCAPE);
        require(!input.visible(), "Escape left a visible composition");
    }
    for (auto* times : {&first, &resumed, &continued}) {
        std::sort(times->begin(), times->end());
        auto kind = times == &first ? "opening" : times == &resumed ? "after-escape" : "continued";
        std::cout << sizeof(void*) * 8 << "-bit " << kind
                  << " n=" << times->size() << " p50=" << (*times)[times->size()/2]
                  << " p95=" << (*times)[times->size()*95/100-1] << " max=" << times->back() << " ms\n";
    }
}

static void waitForAI(Input& input) {
    while (input.pending()) {
        Sleep(30);
        input.poll();
    }
}

static void waitForNotification(Input& input, HWND mailbox) {
    auto until = GetTickCount64() + 5000;
    const auto message = predictionMessage();
    require(message != 0, "Missing prediction message");
    MSG received{};
    while (GetTickCount64() < until) {
        if (PeekMessageW(&received, mailbox, message, message, PM_REMOVE)) {
            require(input.notification(message, received.wParam) && !received.lParam,
                    "Unexpected notification");
            require(!input.notification(message, received.wParam + 1) &&
                    !input.notification(WM_TIMER, received.wParam), "Accepted unrelated notification");
            input.poll();
            return;
        }
        Sleep(1);
    }
    throw std::runtime_error("No prediction notification");
}

int wmain(int argc, wchar_t** argv) try {
    if (argc != 3) return 2;
    const bool cuda = std::wstring_view(argv[2]) == L"--cuda";
    bool ai = cuda || std::wstring_view(argv[2]) == L"--ai";
    Input a(argv[1]), b(argv[1]);
    Channel probe(argv[1]);
    Reply greeting;
    if (!probe.send(Request{}, greeting)) {
        auto error = GetLastError();
        Endpoint endpoint(argv[1]);
        Handle test(CreateFileW(endpoint.name.c_str(), GENERIC_READ | GENERIC_WRITE, 0, nullptr,
                                OPEN_EXISTING, SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, nullptr));
        std::cerr << "Greeting error " << error << ", opening pipe " << bool(test)
                  << " (" << GetLastError() << "), matching identity "
                  << (test && endpoint.matches(test.get())) << '\n';
        return 1;
    }
    if (std::wstring_view(argv[2]) == L"--stress") {
        require(greeting.ai == AiStatus::off, "Use an isolated offline profile for stress tests");
        disconnectBeforeAccept();
        disconnectDuringReply(argv[1], probe);
        probe.close();
        stress(a, b);
        return 0;
    }
    probe.close();
    if (std::wstring_view(argv[2]) == L"--disable") {
        require(a.press({VK_OEM_COMMA}) && a.wantsContext(), "Model not enabled");
        a.suggest(L"中华人民共和国的首都是", L"");
        require(a.pending(), "Prediction not pending");
        std::cout << "pending" << std::endl;
        std::string signal;
        require(bool(std::getline(std::cin, signal)) && signal == "disabled", "Missing disable confirmation");
        waitForAI(a);
        require(!*a.state().ghost && a.state().ai == AiStatus::off, "Suggestion survived disable");
        type(a, "NIHAO");
        require(!a.wantsContext() && a.press({VK_SPACE}) && a.commit() == L"你好" && !a.wantsContext(),
                "Offline pinyin unavailable after disabling model");
        std::cout << "Live model disable passed\n";
        return 0;
    }
    require(!a.wants({VK_TAB}) && !a.wants({VK_RETURN}) && !a.wants({'2'}), "Leaked shortcuts");
    require(!a.wants({'C', false, true}) && !a.wants({'A', false, false, true}), "Modifier handling");
    require(!a.wants({'C', true, true}) && !a.wants({'A', true, false, true}), "Shift shortcut or Caps Lock");
    capitalizedWords(a);
    type(a, "NIHAO");
    type(b, "SHI");
    require(b.state().count == 9 && a.state().count, "Missing candidates");
    require(b.press({VK_PRIOR}) && b.state().rowCount() == 1, "Previous on first page expanded the menu");
    require(a.press({VK_TAB}) && a.state().composing() && a.commit().empty(), "Tab leaked");
    require(a.press({VK_SPACE}) && a.commit() == L"你好", "Wrong first candidate");
    require(b.press({VK_NEXT}) && b.state().page == 1, "Page down failed");
    require(b.press({VK_PRIOR}) && !b.state().page, "Page up failed");
    require(b.press({VK_OEM_PLUS}) && b.state().page == 1, "Equals key failed");
    require(b.press({VK_OEM_MINUS}) && !b.state().page, "Minus key failed");
    std::wstring second = b.state().candidates[1];
    require(b.press({'2'}) && b.commit() == second, "Page selection failed");
    type(b, "SHI");
    require(b.state().rowCount() == 1 && !b.wants(Key::pick(18)), "Collapsed page still selectable");
    require(b.press({VK_NEXT}) && b.state().rowCount() == 3, "No expanded pages");
    std::wstring neighbor = b.state().neighbors[1].candidates[5];
    require(!b.wants(Key::pick(27)) && b.press(Key::pick(23)) && b.commit() == neighbor,
            "Clicking the third row selected the wrong word");
    type(b, "NIHAO");
    second = b.state().candidates[1];
    require(b.press({VK_DOWN}) && b.press({VK_SPACE}) && b.commit() == second, "Arrow selection failed");
    type(b, "NI");
    require(b.press({VK_ESCAPE}) && !b.visible(), "Cancel failed");
    b.toggleEnglish();
    require(!b.wants({'X'}) && !b.wants({'X', true}) && !b.wants({VK_OEM_COMMA}) && !b.wants({VK_SPACE}) &&
            !b.wants({VK_TAB, true}), "English bypass failed");
    b.toggleEnglish();
    type(b, "N");
    if (b.wantsContext()) {
        require(ai && b.state().ai == AiStatus::ready, "Unexpected single-letter prefetch");
        b.suggest(L"我们", L"");
        require(!b.waitingForRank(), "Single letter delayed the menu");
        waitForAI(b);
        require(!*b.state().ghost && b.state().order[0] == 0, "Single-letter order changed");
    }
    b.cancel();
    type(b, "NIHAOX");
    require(b.press({VK_BACK}) && b.press({VK_SPACE}) && b.commit() == L"你好", "Backspace failed");
    require(a.press({VK_OEM_COMMA}) && a.commit() == L"，", "Punctuation failed");
    if (ai) {
        require(a.wantsContext(), "AI settings unavailable");
        a.suggest(L"中华人民共和国的首都是", L"");
        waitForAI(a);
        require(a.state().ai == AiStatus::ready, "Model did not load");
        require(bool(a.state().cuda) == cuda, "Wrong inference backend");
        std::cout << "suggestion: " << utf8(a.state().ghost) << '\n';
        require(*a.state().ghost && a.wants({VK_TAB}), "No suggestion");
        require(!a.wants({VK_TAB}, false) && !a.wants({VK_TAB, true}, false) &&
                !a.wants({VK_ESCAPE}, false), "Hidden suggestion intercepted keys");
        std::wstring expected = a.state().ghost;
        require(a.press({VK_TAB}) && a.commit() == expected, "Tab acceptance failed");
        HWND mailbox = CreateWindowExW(0, L"STATIC", nullptr, 0, 0, 0, 0, 0, HWND_MESSAGE,
                                       nullptr, nullptr, nullptr);
        require(mailbox, "Missing notification window");
        a.suggest(L"如果您有任何问题，请随时", L"", mailbox);
        waitForNotification(a, mailbox);
        require(!a.pending(), "Incomplete notification");
        if (*a.state().ghost) {
            std::wstring first = a.state().first;
            require(a.press({VK_TAB, true}) && a.commit() == first, "Shift+Tab failed");
        }
        // Exercise the streaming worker, including a real early-order result,
        // not just the sequential Python batch API.
        b.cancel();
        type(b, "G");
        require(b.wantsContext(), "No first-letter prefetch");
        b.suggest(L"中华人民共和", L"");
        require(!b.waitingForRank(), "First-letter menu was hidden");
        waitForAI(b);
        require(!*b.state().ghost, "First-letter prediction leaked");
        type(b, "UO");
        b.suggest(L"中华人民共和", L"", mailbox);
        require(b.waitingForRank(), "Rank stage not scheduled");
        waitForNotification(b, mailbox);
        require(!b.waitingForRank(), "Missing order after rank notification");
        auto displayed = b.state();
        require(std::wstring_view(displayed.candidates[displayed.order[0]]) == L"国", "Ranked first word");
        if (b.pending()) waitForNotification(b, mailbox);
        require(!b.pending(), "Completion failed to wake client");
        DestroyWindow(mailbox);
        require(std::equal(displayed.order, displayed.order + displayed.count, b.state().order),
                "Late ghost reordered visible candidates");
        require(b.press(Key::pick(0)) && b.commit() == L"国", "Ranked mouse click mismatch");
        type(b, "SHI");
        b.suggest(L"这个问题需要", L"间解决");
        require(b.press({VK_DOWN}) && !b.pending() && !b.wantsContext(), "Manual selection did not stop AI");
        std::wstring chosen = b.state().candidates[b.state().order[b.state().highlighted]];
        require(b.press({VK_SPACE}) && b.commit() == chosen, "Space ignored manual highlight");
        type(b, "CESHI");
        b.suggest(L"我们准备", L"开发版本");
        type(b, "A");
        require(!b.pending() && !b.poll() && !*b.state().ghost, "Stale result");
        b.cancel();
        require(b.press({'Q', true}) && b.press({'T'}) && b.wantsContext(), "No mixed-case AI context");
        b.suggest(L"我们用", L"开发");
        waitForAI(b);
        require(b.state().order[0] == 0 && b.press({VK_SPACE}) && b.commit() == L"Qt",
                "AI changed the literal first candidate");
    } else {
        require(!a.wantsContext() && a.state().ai == AiStatus::off, "Default must be offline pinyin");
    }
    std::cout << "IPC, user input and shortcut checks passed\n";
    return 0;
} catch (const std::exception& error) {
    std::cerr << error.what() << " (Win32 " << GetLastError() << ")\n";
    return 1;
}
