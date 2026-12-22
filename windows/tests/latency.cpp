// Measure the same typed input path and polling schedule used by the TSF client.
// Only send synthetic examples to an engine running with temporary credentials.
#include "input.h"
#include <chrono>
#include <iomanip>
#include <iostream>
#include <stdexcept>
#include <vector>

using namespace yxw;
using Clock = std::chrono::steady_clock;
struct Sample { const wchar_t* prefix; const char* keys; const wchar_t* suffix = L""; };
static const Sample samples[] = {
    {L"中华人民共和", "GUO"}, {L"中国人民银", "HANG"}, {L"我们正在开发新的输入", "FA"},
    {L"这件事需要认真考", "LV"}, {L"你们公司的地", "ZHI"}, {L"今天的天气很", "HAO"},
    {L"我把邮件发给", "NI"}, {L"我现在正在开", "HUI"}, {L"这个方案非常合", "SHI"},
    {L"祝你生日快", "LE"}, {L"下个星期", "YI"}, {L"我们下班后一起吃", "FAN"},
    {L"这一点我完全同", "YI"}, {L"这次活动非常成", "GONG"}, {L"欢迎来到北", "JING"},
    {L"请仔细阅读使用说", "MING"}, {L"打开电脑上的文件", "JIA"}, {L"苹果手", "JI"},
    {L"请稍等，我现在正在", "CHULI"}, {L"请确认你的", "SHENFEN"},
    {L"他用手把门轻轻", "DE", L"关上了"}, {L"这个问题需要", "SHI", L"间解决"},
    {L"我们在", "SHANGHAI", L"出差"}, {L"我们可以一起", "TAOLUN", L"一下这个方案。"}
};

// The post-commit path has no composing text or candidates. Use fresh prompts
// so none of these latencies can come from the warm-up or composing cache.
static const Sample completions[] = {
    {L"中国的首都是", ""}, {L"如果您有任何问题，请随时", ""},
    {L"非常感谢您的耐心和", ""}, {L"收到邮件后请尽快", ""},
    {L"大家好，今天我们来介绍一下", ""}, {L"这个问题的解决方法是", ""},
    {L"为了保证数据的安全性，我们需要", ""}, {L"我现在在路上，大概还有", ""},
    {L"请将附件中的文件下载到", ""}, {L"祝大家新年快乐，万事", ""},
    {L"抱歉给您带来的不便，敬请", ""}, {L"再过十分钟就要开始了，请大家提前", ""},
    {L"输入法的候选词会根据上下文", ""}, {L"明天下午三点在会议室", ""},
    {L"我们接下来需要进一步", ""}, {L"会议结束之后，我会把会议纪要", ""},
    {L"这个功能目前还在测试阶段，暂时", ""}, {L"期待您的回复，谢谢", ""},
    {L"安装完成后，请重新启动", ""}, {L"如有疑问，欢迎随时与我们", ""},
    {L"中华人民共和国的首都", "", L"。"}, {L"今天的工作已经全部", "", L"了。"},
    {L"请把这份文档", "", L"给我。"}, {L"因为今天下雨，", "", L"没有出门。"}
};
static_assert(std::size(completions) == std::size(samples));

// Change the start of each document, rather than repeatedly benefiting from
// a shared KV prefix. Fill most of the TSF client's 600 UTF-16 unit budget.
std::wstring document(int index) {
    static const wchar_t* notes[] = {
        L"早晨的雨刚停，图书馆门前的路面还留着水迹。工作人员把归还的书按类别分好，准备在开馆前把它们放回书架。"
        L"靠窗的桌子上放着几本新到的旅行杂志，还有一叠下个月的活动安排。",
        L"周末我们打算沿着河边的步道走到城东。地图上有两条路线，一条经过旧车站和菜市场，另一条会从公园的小桥穿过。"
        L"如果天气合适，我们就在桥头的长椅上休息一会儿，再到附近吃午饭。",
        L"这份记录整理了本周讨论的主要内容，先写明目前的情况，再列出还需要确认的事项。"
        L"大家可以在各自负责的部分添加说明，等意见收齐之后，我们再约一个时间把修改结果过一遍。",
        L"新展览会在下个月开始，场地已经安排好了。入口处需要摆一张导览图，旁边留出足够的空间方便参观者停下来阅读。"
        L"布置结束以后还要检查灯光的方向，避免玻璃反光影响观看。",
        L"下午的培训分为两个部分，前半段讲解常用操作，后半段留给大家动手练习。"
        L"老师准备了几份不含个人信息的示例文档，遇到问题时可以对照说明逐步检查，并把不清楚的地方记下来。",
        L"为了让不同部门的同事都能看懂这份报告，我们把专业名词换成了比较常见的说法。"
        L"表格只保留主要的统计结果，具体的计算方法和每次测量的原始记录放在最后，便于后续复查。"
    };
    std::wstring text = L"第" + std::to_wstring(index + 1) + L"份记录。\n";
    for (size_t i = 0; i < std::size(notes); ++i) {
        text += notes[(i + index) % std::size(notes)];
        text += L'\n';
    }
    return text;
}

std::string csvText(std::wstring_view value) {
    std::string result = "\"";
    for (auto c : utf8(value)) {
        if (c == '"') result += '"';
        result += c;
    }
    return result + '"';
}

double elapsed(Clock::time_point start) {
    return std::chrono::duration<double, std::milli>(Clock::now() - start).count();
}
void require(bool cond, const char* reason) {
    if (!cond) throw std::runtime_error(reason);
}
void waitMs(int ms) {
    static Handle timer(CreateWaitableTimerExW(nullptr, nullptr, 2 /* high resolution */, TIMER_ALL_ACCESS));
    LARGE_INTEGER due{};
    due.QuadPart = -10000LL * ms;
    if (!timer || !SetWaitableTimer(timer.get(), &due, 0, nullptr, nullptr, FALSE)) Sleep(ms);
    else WaitForSingleObject(timer.get(), ms + 100);
}
bool waitPoll(const Input& input, int ms, HWND mailbox) {
    if (!mailbox) { waitMs(ms); return false; }
    // Measure delivery through the Windows message queue, including timer
    // coalescing. No global timer-resolution setting and no visible windows.
    auto id = SetTimer(mailbox, 1, ms, nullptr);
    require(id != 0, "Cannot set Win32 timer");
    MSG msg{};
    bool notified = false;
    for (;;) {
        require(GetMessageW(&msg, mailbox, 0, 0) > 0, "No prediction wakeup");
        if (msg.message == WM_TIMER && msg.wParam == id) break;
        if (input.notification(msg.message, msg.wParam)) { notified = true; break; }
    }
    KillTimer(mailbox, id);
    return notified;
}
int pollDelay(const Input& keyboard) {
#ifdef YXW_BASELINE
    (void)keyboard;
    return 40;
#else
    return keyboard.pollDelay();
#endif
}
bool drawn(const Input& keyboard) {
#ifdef YXW_BASELINE
    return keyboard.state().count > 0;
#else
    return keyboard.state().count && !keyboard.waitingForRank();
#endif
}
bool rankDone(const Input& keyboard) {
#ifdef YXW_BASELINE
    return !keyboard.pending();
#else
    return !keyboard.rankInFlight();
#endif
}
std::wstring top(const Input& keyboard) {
    auto& state = keyboard.state();
    return state.count ? state.candidates[state.order[0]] : L"";
}

int wmain(int argc, wchar_t** argv) try {
    bool windowTimer = false, edit = false, commit = false, timerOnly = false, longContext = false;
    bool singleLine = false;
    if (argc < 2) return 2;
    for (int i = 2; i < argc; ++i) {
        if (std::wstring_view(argv[i]) == L"--window-timer") windowTimer = true;
        else if (std::wstring_view(argv[i]) == L"--edit") edit = true;
        else if (std::wstring_view(argv[i]) == L"--commit") commit = true;
        else if (std::wstring_view(argv[i]) == L"--timer-only") timerOnly = true;
        else if (std::wstring_view(argv[i]) == L"--long-context") longContext = true;
        else if (std::wstring_view(argv[i]) == L"--single-line") singleLine = true;
        else return 2;
    }
    Input input(argv[1]);
    HWND mailbox = nullptr;
    if (windowTimer) {
        mailbox = CreateWindowExW(0, L"STATIC", nullptr, 0, 0, 0, 0, 0, HWND_MESSAGE, nullptr, nullptr, nullptr);
        require(mailbox != nullptr, "Cannot open message window");
    }
    const HWND notify = timerOnly ? nullptr : mailbox;
    Channel keepAlive(argv[1]);
    Reply hello;
    require(keepAlive.send({}, hello), "Cannot reach isolated broker");
    auto start = Clock::now();
    require(input.press({VK_OEM_COMMA}) && input.wantsContext(), "No AI configuration");
    input.suggest(L"中华人民共和国的首都是", L"", notify);
    while (input.pending()) { waitPoll(input, pollDelay(input), mailbox); input.poll(); }
    require(input.state().ai == AiStatus::ready, "Worker startup failed");
    std::cerr << "Startup and first completion: " << int(elapsed(start)) << " ms ("
              << (input.state().cuda ? "CUDA" : "CPU") << ")\n";
    std::cout << std::fixed << std::setprecision(2)
              << "mode,index,keys,original,first,final,key_ms,list_ms,rank_ms,done_ms,swaps,order,fallback,"
                 "ghost_ms,ghost,first_word,wakeups,backend,prefix_units\n";
    const char* modes[] = {"burst", "typing", "edit", "commit"};
    const wchar_t* lead[] = {L"", L"举例，", L"比如，", L""};
    for (int pass = 0; pass < 4; ++pass) for (int i = 0; i < int(std::size(samples)); ++i) {
        if ((pass == 2 && !edit) || (pass == 3 && !commit)) continue;
        auto sample = pass == 3 ? completions[i] : samples[i];
        std::wstring context = std::wstring(lead[pass]) + sample.prefix;
        if (longContext) context = document(pass * int(std::size(samples)) + i) + context;
        if (singleLine) std::replace(context.begin(), context.end(), L'\n', L' ');
        input.cancel();
        if (pass == 1) {
            // Simulate a preceding word commit at the same caret.
            require(input.press({VK_OEM_COMMA}), "Punctuation missing");
            input.suggest(context, sample.suffix, notify);
            auto previous = Clock::now();
            while (input.pending() && elapsed(previous) < 300) {
                waitPoll(input, pollDelay(input), mailbox);
                input.poll();
            }
        } else if (pass == 3) {
            // Open a regular Rime session before timing the triggering key.
            require(input.press({VK_OEM_COMMA}), "Cannot open session");
        }
        auto last = Clock::now();
        if (pass == 3) {
            require(input.press({VK_OEM_COMMA}) && input.wantsContext(), "Commit did not trigger AI");
            input.suggest(context, sample.suffix, notify);
            require(input.pending(), "Missing post-commit request");
        }
        for (auto c = sample.keys; *c; ++c) {
            last = Clock::now();
            if (!input.press({UINT(*c)})) {
                auto error = GetLastError();
                std::cerr << modes[pass] << ' ' << i << " key " << *c << " failed " << input.failed()
                          << " after " << elapsed(last) << " ms, Win32 " << error << '\n';
                throw std::runtime_error("Input lost");
            }
            if (input.wantsContext()) input.suggest(context, sample.suffix, notify);
            if (!pass || !c[1]) continue;
            while (elapsed(last) < 65) {
                waitMs(std::max(1, std::min(pollDelay(input), int(65 - elapsed(last)))));
                if (input.pending()) input.poll();
            }
        }
        double blocked = elapsed(last), listed = -1, rank = -1, ghost = -1;
        std::wstring original = input.state().candidates[0], first;
        std::vector<uint32_t> order;
        int swaps = 0, wakeups = 0;
        bool fallback = false;
        require(pass == 3 || !original.empty(), "No candidates");
        for (;;) {
            if (drawn(input)) {
                std::vector<uint32_t> next(input.state().order, input.state().order + input.state().count);
                if (listed < 0) {
                    listed = elapsed(last);
                    first = top(input);
#ifndef YXW_BASELINE
                    fallback = !rankDone(input);
#endif
                }
                else if (next != order) ++swaps;
                order = next;
            }
            if (pass != 3 && rank < 0 && rankDone(input)) rank = elapsed(last);
            if (ghost < 0 && *input.state().ghost && input.wants({VK_TAB})) ghost = elapsed(last);
            if (!input.pending()) break;
            if (waitPoll(input, pollDelay(input), mailbox)) ++wakeups;
            input.poll();
        }
        double done = elapsed(last);
        require(input.state().ai == AiStatus::ready && (pass == 3 || listed >= 0), "Prediction failed");
        std::cout << modes[pass] << ',' << i << ',' << sample.keys << ','
                  << utf8(original) << ',' << utf8(first) << ',' << utf8(top(input)) << ',' << blocked
                  << ',';
        if (listed >= 0) std::cout << listed;
        std::cout << ',';
        if (rank >= 0) std::cout << rank;
        std::cout << ',' << done << ',' << swaps << ',';
        for (auto idx : order) std::cout << idx;
        std::cout << ',' << fallback << ',';
        if (ghost >= 0) std::cout << ghost;
        std::cout << ',' << csvText(input.state().ghost) << ',' << csvText(input.state().first)
                  << ',' << wakeups << ',' << (input.state().cuda ? "cuda" : "cpu")
                  << ',' << std::min<size_t>(context.size(), 600) << std::endl;
    }
    if (mailbox) DestroyWindow(mailbox);
    return 0;
} catch (const std::exception& ex) {
    std::cerr << ex.what() << '\n';
    return 1;
}
