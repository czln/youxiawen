#include "rime_engine.h"
#include <stdexcept>

namespace yxw {
RimeEngine::RimeEngine(const std::filesystem::path& dll, const std::filesystem::path& shared,
                       const std::filesystem::path& user)
    : shared_(utf8(shared.wstring())), user_(utf8(user.wstring())) {
    std::filesystem::create_directories(user);
    // These two Rime readers only look below user_data_dir. Seed missing
    // public data once, preserving locally updated files across upgrades.
    for (auto relative : {"lua/lunar.db", "en_dicts/cn_en.txt"}) {
        if (!std::filesystem::is_regular_file(shared / relative)) continue;
        std::filesystem::create_directories((user / relative).parent_path());
        if (!CopyFileW((shared / relative).c_str(), (user / relative).c_str(), TRUE) &&
            GetLastError() != ERROR_FILE_EXISTS)
            throw std::runtime_error("Cannot prepare public dictionary data");
    }
    library_ = LoadLibraryExW(dll.c_str(), nullptr,
                              LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32);
    auto getApi = reinterpret_cast<decltype(&rime_get_api)>(
        library_ ? GetProcAddress(library_, "rime_get_api") : nullptr);
    if (!getApi || !(api_ = getApi()) || !RIME_PROVIDED(api_, change_page)) {
        if (library_) FreeLibrary(library_);
        throw std::runtime_error("Cannot load the bundled librime API");
    }
    RimeTraits traits{};
    RIME_STRUCT_INIT(RimeTraits, traits);
    traits.shared_data_dir = shared_.c_str();
    traits.user_data_dir = user_.c_str();
    traits.app_name = "rime.youxiawen";
    traits.distribution_name = "有下文";
    traits.distribution_code_name = "youxiawen";
    traits.log_dir = "";
    traits.min_log_level = 2;
    api_->setup(&traits);
    api_->initialize(nullptr);
}

RimeEngine::~RimeEngine() {
    if (cacheSession_) close(cacheSession_);
    api_->finalize();
    FreeLibrary(library_);
}

void RimeEngine::keepSchemaLoaded() {
    // Keep the shared dictionaries alive across focus changes. This session
    // never receives keys or text. Each editor still has its own session.
    if (!cacheSession_) cacheSession_ = open();
}

bool RimeEngine::deploy() {
    api_->deployer_initialize(nullptr);
    return api_->deploy();
}

RimeSessionId RimeEngine::open() {
    auto id = api_->create_session();
    if (!id) return 0;
    char schema[128]{};
    if ((!api_->get_current_schema(id, schema, sizeof(schema)) ||
         std::string(schema) != "rime_ice") && !api_->select_schema(id, "rime_ice")) {
        close(id);
        return 0;
    }
    api_->set_option(id, "ascii_mode", False);
    api_->set_option(id, "_linear", True);
    api_->set_option(id, "soft_cursor", False);
    return id;
}

std::string RimeEngine::input(RimeSessionId id) const {
    const char* raw = api_->get_input(id);
    return raw ? raw : "";
}

Reply RimeEngine::process(RimeSessionId id, const Request& request) {
    Reply out;
    bool turned = false;
    switch (request.action) {
    case Action::clear:
        api_->clear_composition(id);
        out.handled = 1;
        break;
    case Action::select:
        if (request.key < kPageSize)
            out.handled = api_->select_candidate_on_current_page(id, request.key);
        break;
    case Action::selectAbsolute:
        out.handled = api_->select_candidate(id, request.key);
        break;
    case Action::key:
        if (request.key == 0xff55 || request.key == 0xff56) {
            turned = api_->change_page(id, request.key == 0xff55);
            out.handled = 1;
        } else if (request.key == 0xff1b) {
            api_->clear_composition(id);
            out.handled = 1;
        } else {
            out.handled = api_->process_key(id, int(request.key), 0);
        }
        break;
    default:
        break;
    }
    RimeCommit commit{};
    RIME_STRUCT_INIT(RimeCommit, commit);
    if (api_->get_commit(id, &commit)) {
        if (commit.text) put(out.commit, wide(commit.text));
        api_->free_commit(&commit);
        if (*out.commit) out.handled = 1;
    }
    RimeContext context{};
    RIME_STRUCT_INIT(RimeContext, context);
    if (api_->get_context(id, &context)) {
        if (context.composition.preedit) {
            // librime counts UTF-8 bytes. TSF and Win32 Edit count UTF-16 units.
            std::string_view text(context.composition.preedit);
            put(out.preedit, wide(text));
            auto cursor = std::min(text.size(), size_t(std::max(0, context.composition.cursor_pos)));
            out.cursor = uint32_t(std::min(wide(text.substr(0, cursor)).size(), std::wstring_view(out.preedit).size()));
        }
        const auto& menu = context.menu;
        out.count = std::clamp(menu.num_candidates, 0, kPageSize);
        out.highlighted = std::clamp(menu.highlighted_candidate_index, 0, std::max(0, int(out.count) - 1));
        out.page = std::max(0, menu.page_no);
        out.last = menu.is_last_page;
        for (uint32_t i = 0; i < out.count; ++i)
            if (menu.candidates[i].text) put(out.candidates[i], wide(menu.candidates[i].text));
        api_->free_context(&context);
    }
    // Each horizontal row is a complete Rime page. Inspect its neighbors
    // without moving the session cursor or altering the active selection.
    if (out.count && (out.page || turned)) {
        const uint32_t start = out.last && out.page >= 2 ? out.page - 2 : out.page ? out.page - 1 : 0;
        unsigned slot = 0;
        for (uint32_t p = start; p < start + 3; ++p) {
            if (p == out.page) continue;
            if (p > out.page && out.last) break;
            RimeCandidateListIterator it{};
            if (!api_->candidate_list_from_index(id, &it, int(p * kPageSize))) break;
            auto& row = out.neighbors[slot];
            row.page = p;
            while (row.count < kPageSize && api_->candidate_list_next(&it)) {
                if (!it.candidate.text) break;
                put(row.candidates[row.count++], wide(it.candidate.text));
            }
            api_->candidate_list_end(&it);
            if (!row.count) break;
            ++slot;
        }
    }
    return out;
}
}  // namespace yxw
