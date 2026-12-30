#include "rime_engine.h"

#include <iostream>
#include <stdexcept>

using namespace yxw;

static void check(bool passed, const char* message) {
    if (!passed) throw std::runtime_error(message);
}

int wmain(int argc, wchar_t** argv) try {
    if (argc != 5) return 2;
    RimeEngine engine(argv[2], argv[3], argv[4]);
    if (std::wstring_view(argv[1]) == L"deploy") return engine.deploy() ? 0 : 1;
    if (std::wstring_view(argv[1]) != L"test") return 2;
    auto id = engine.open();
    auto other = engine.open();
    check(id && other, "Cannot open Rime sessions");
    auto key = [&](uint32_t code) {
        Request r;
        r.action = Action::key;
        r.key = code;
        auto out = engine.process(id, r);
        check(out.valid(), "Invalid response");
        return out;
    };
    auto type = [&](const std::string& text) {
        Reply out;
        for (auto c : text) out = key(c);
        return out;
    };
    auto hello = type("nihao");
    check(hello.rowCount() == 1 && hello.cursor == std::wstring_view(hello.preedit).size(),
          "Expected one row and inline caret at end");
    std::cout << "nihao: " << utf8(hello.preedit) << " -> " << utf8(hello.candidates[0]) << "\n";
    check(engine.input(other).empty(), "Session state leaked");
    check(std::wstring_view(hello.candidates[0]) == L"你好", "Unexpected first candidate");
    check(std::wstring_view(key(' ').commit) == L"你好", "Space commit failed");
    auto page = type("shi");
    check(page.count == 9 && page.page == 0 && !page.last, "Expected nine candidates");
    auto next = key(0xff56);
    check(next.page == 1 && next.count == 9 && next.rowCount() == 3, "Page down failed");
    check(next.neighbors[0].page == 0 && next.neighbors[1].page == 2 &&
          next.neighbors[0].count == 9 && next.neighbors[1].count == 9, "Missing neighbor pages");
    for (int i=0; i<9; ++i)
        check(std::wstring_view(next.neighbors[0].candidates[i]) == page.candidates[i], "Previous page mismatch");
    auto third = key(0xff56);
    for (int i=0; i<9; ++i)
        check(std::wstring_view(next.neighbors[1].candidates[i]) == third.candidates[i], "Following page mismatch");
    check(key(0xff55).page == 1, "Return to second page");
    Request pick;
    pick.action = Action::selectAbsolute;
    pick.key = 18;
    check(std::wstring_view(engine.process(id, pick).commit) == third.candidates[0], "Cross-page click failed");
    page = type("shi");
    check(page.rowCount() == 1 && key(0xff56).rowCount() == 3, "Row expansion reset failed");
    check(key(0xff55).page == 0, "Page up failed");
    check(std::wstring_view(key('2').commit) == page.candidates[1], "Numeric selection failed");
    type("zhongguox");
    auto china = key(0xff08);
    check(std::wstring_view(china.candidates[0]) == L"中国", "Backspace failed");
    Request select;
    select.action = Action::select;
    check(std::wstring_view(engine.process(id, select).commit) == L"中国", "Candidate API failed");
    type("test");
    auto cancel = key(0xff1b);
    check(!cancel.composing() && !*cancel.commit, "Escape failed");
    check(std::wstring_view(key(',').commit) == L"，", "Chinese punctuation failed");
    // The dictionary may only recognize a prefix, or prefer a different spelling.
    auto word = type("XiaoMing");
    check(std::wstring_view(word.preedit) == L"XiaoMing" && std::wstring_view(word.candidates[0]) == L"XiaoMing",
          "Missing literal word before partial matches");
    check(std::wstring_view(key(' ').commit) == L"XiaoMing", "Space split a capitalized word");
    type("XiaoMng");
    check(key(0xff51).cursor == 6 && key(0xff51).cursor == 5, "Cannot move within word");
    word = key('i');
    check(word.cursor == 6 && std::wstring_view(word.preedit) == L"XiaoMing" &&
          std::wstring_view(word.candidates[0]) == L"XiaoMing", "Edit lost text after the caret");
    check(std::wstring_view(engine.process(id, select).commit) == L"XiaoMing", "Selection split edited word");
    type("Apple");
    check(key(0xff50).cursor == 0 && key(0xff56).page == 1, "Cannot page while editing word");
    pick.key = 0;
    check(std::wstring_view(engine.process(id, pick).commit) == L"Apple", "Cross-page literal selection");
    type("ABxC");
    check(key(0xff51).cursor == 3 && key(0xff08).cursor == 2 &&
          std::wstring_view(key(0xff0d).commit) == L"ABC", "Return dropped suffix after backspace");
    word = type("Hello");
    check(std::wstring_view(word.candidates[0]) == L"Hello", "Missing known word");
    for (uint32_t i = 1; i < word.count; ++i)
        check(std::wstring_view(word.candidates[i]) != L"Hello", "Duplicate literal candidate");
    check(std::wstring_view(key(',').commit) == L"Hello，", "Punctuation split a capitalized word");
    engine.close(other);
    engine.close(id);
    std::cout << "Rime smoke passed\n";
    return 0;
} catch (const std::exception& error) {
    std::cerr << error.what() << '\n';
    return 1;
}
