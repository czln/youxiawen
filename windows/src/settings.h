#pragma once
#include "win_util.h"

namespace yxw {
struct Settings {
    int mode = 0;
    int preset = 1;
    bool rerank = true;
};
Settings loadSettings(const fs::path& path);
}  // namespace yxw
