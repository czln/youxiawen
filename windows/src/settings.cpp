#include "settings.h"
#include <fstream>
#include <json.hpp>

namespace yxw {
Settings loadSettings(const fs::path& path) {
    try {
        std::ifstream file(path, std::ios::binary);
        if (!file || fs::file_size(path) > 4096) return {};
        auto data = nlohmann::json::parse(file);
        const auto& mode = data.at("model");
        int preset = data.at("preset").get<int>();
        if (preset < 0 || preset > 2) return {};
        return {mode == "light" ? 1 : mode == "standard" ? 2 : 0,
                preset, data.at("rerank").get<bool>()};
    } catch (...) {
        return {};
    }
}
}  // namespace yxw
