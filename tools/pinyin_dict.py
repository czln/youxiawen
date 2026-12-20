#!/usr/bin/env python3
"""Pure-stdlib Chinese character & word pinyin loader and prefix matcher.

Parses Rime's rime_ice.dict.yaml (following import_tables into cn_dicts/8105,
base, etc.) when available, unioned with a built-in fallback table of ~500 common
Chinese characters so unit tests work cleanly without external dictionary files.
"""
from __future__ import annotations

import re
from pathlib import Path

if __package__:
    from .ai_resources import BUNDLED, DEFAULT_DICT_PATH, RIME_USER_DIR
else:
    from ai_resources import BUNDLED, DEFAULT_DICT_PATH, RIME_USER_DIR

APP_SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "BlueRowsIME"

_TONE_STRIP_RE = re.compile(r"[0-9]")
_YAML_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*\s*:")
_NON_ALPHA_RE = re.compile(r"[^a-z]+")

# Built-in fallback character -> tuple of toneless lowercase pinyin syllables (~520 common chars).
FALLBACK_CHAR_PINYIN: dict[str, tuple[str, ...]] = {
    "的": ("de", "di"), "一": ("yi",), "是": ("shi",), "了": ("le", "liao"), "我": ("wo",),
    "不": ("bu",), "人": ("ren",), "在": ("zai",), "他": ("ta",), "有": ("you",),
    "这": ("zhe",), "个": ("ge",), "上": ("shang",), "们": ("men",), "来": ("lai",),
    "到": ("dao",), "时": ("shi",), "大": ("da",), "地": ("di", "de"), "为": ("wei",),
    "子": ("zi",), "中": ("zhong",), "你": ("ni",), "说": ("shuo",), "生": ("sheng",),
    "国": ("guo",), "年": ("nian",), "着": ("zhe", "zhuo"), "就": ("jiu",), "那": ("na",),
    "和": ("he", "huo"), "要": ("yao",), "她": ("ta",), "出": ("chu",), "也": ("ye",),
    "得": ("de", "dei"), "里": ("li",), "后": ("hou",), "自": ("zi",), "以": ("yi",),
    "会": ("hui", "kuai"), "家": ("jia",), "可": ("ke",), "下": ("xia",), "而": ("er",),
    "过": ("guo",), "天": ("tian",), "去": ("qu",), "能": ("neng",), "对": ("dui",),
    "小": ("xiao",), "多": ("duo",), "然": ("ran",), "于": ("yu",), "心": ("xin",),
    "学": ("xue",), "么": ("me",), "之": ("zhi",), "都": ("dou", "du"), "好": ("hao",),
    "看": ("kan",), "起": ("qi",), "发": ("fa",), "当": ("dang",), "没": ("mei", "mo"),
    "成": ("cheng",), "只": ("zhi",), "如": ("ru",), "事": ("shi",), "把": ("ba",),
    "还": ("hai", "huan"), "用": ("yong",), "第": ("di",), "样": ("yang",), "道": ("dao",),
    "想": ("xiang",), "作": ("zuo",), "种": ("zhong",), "开": ("kai",), "美": ("mei",),
    "总": ("zong",), "从": ("cong",), "无": ("wu",), "情": ("qing",), "己": ("ji",),
    "面": ("mian",), "最": ("zui",), "女": ("nv",), "但": ("dan",), "现": ("xian",),
    "前": ("qian",), "些": ("xie",), "所": ("suo",), "同": ("tong",), "日": ("ri",),
    "手": ("shou",), "又": ("you",), "行": ("xing", "hang"), "意": ("yi",), "动": ("dong",),
    "方": ("fang",), "期": ("qi",), "它": ("ta",), "头": ("tou",), "经": ("jing",),
    "长": ("chang", "zhang"), "儿": ("er",), "回": ("hui",), "位": ("wei",), "分": ("fen",),
    "爱": ("ai",), "老": ("lao",), "因": ("yin",), "很": ("hen",), "给": ("gei", "ji"),
    "名": ("ming",), "法": ("fa",), "间": ("jian",), "斯": ("si",), "知": ("zhi",),
    "世": ("shi",), "什": ("shen", "shi"), "两": ("liang",), "次": ("ci",), "使": ("shi",),
    "身": ("shen",), "者": ("zhe",), "被": ("bei",), "高": ("gao",), "已": ("yi",),
    "亲": ("qin",), "其": ("qi",), "进": ("jin",), "此": ("ci",), "话": ("hua",),
    "常": ("chang",), "与": ("yu",), "活": ("huo",), "正": ("zheng",), "感": ("gan",),
    "见": ("jian",), "明": ("ming",), "问": ("wen",), "力": ("li",), "理": ("li",),
    "尔": ("er",), "点": ("dian",), "文": ("wen",), "几": ("ji",), "定": ("ding",),
    "本": ("ben",), "公": ("gong",), "特": ("te",), "做": ("zuo",), "外": ("wai",),
    "孩": ("hai",), "相": ("xiang",), "西": ("xi",), "果": ("guo",), "走": ("zou",),
    "将": ("jiang",), "月": ("yue",), "十": ("shi",), "实": ("shi",), "向": ("xiang",),
    "声": ("sheng",), "车": ("che",), "全": ("quan",), "信": ("xin",), "重": ("zhong", "chong"),
    "三": ("san",), "机": ("ji",), "工": ("gong",), "物": ("wu",), "气": ("qi",),
    "每": ("mei",), "并": ("bing",), "别": ("bie",), "真": ("zhen",), "打": ("da",),
    "太": ("tai",), "新": ("xin",), "比": ("bi",), "才": ("cai",), "便": ("bian", "pian"),
    "夫": ("fu",), "再": ("zai",), "书": ("shu",), "部": ("bu",), "水": ("shui",),
    "像": ("xiang",), "眼": ("yan",), "等": ("deng",), "体": ("ti",), "却": ("que",),
    "加": ("jia",), "电": ("dian",), "主": ("zhu",), "界": ("jie",), "门": ("men",),
    "利": ("li",), "海": ("hai",), "受": ("shou",), "听": ("ting",), "表": ("biao",),
    "德": ("de",), "少": ("shao",), "克": ("ke",), "代": ("dai",), "员": ("yuan",),
    "许": ("xu",), "棱": ("leng",), "先": ("xian",), "口": ("kou",), "由": ("you",),
    "死": ("si",), "安": ("an",), "写": ("xie",), "性": ("xing",), "马": ("ma",),
    "光": ("guang",), "白": ("bai",), "或": ("huo",), "住": ("zhu",), "难": ("nan",),
    "望": ("wang",), "教": ("jiao",), "命": ("ming",), "花": ("hua",), "结": ("jie",),
    "乐": ("le", "yue"), "色": ("se",), "更": ("geng",), "拉": ("la",), "东": ("dong",),
    "神": ("shen",), "记": ("ji",), "处": ("chu",), "让": ("rang",), "母": ("mu",),
    "父": ("fu",), "应": ("ying",), "直": ("zhi",), "字": ("zi",), "场": ("chang",),
    "平": ("ping",), "报": ("bao",), "友": ("you",), "关": ("guan",), "放": ("fang",),
    "至": ("zhi",), "张": ("zhang",), "认": ("ren",), "接": ("jie",), "告": ("gao",),
    "入": ("ru",), "笑": ("xiao",), "内": ("nei",), "英": ("ying",), "军": ("jun",),
    "候": ("hou",), "民": ("min",), "岁": ("sui",), "往": ("wang",), "何": ("he",),
    "度": ("du", "duo"), "山": ("shan",), "觉": ("jue", "jiao"), "路": ("lu",), "带": ("dai",),
    "万": ("wan",), "男": ("nan",), "边": ("bian",), "风": ("feng",), "解": ("jie",),
    "叫": ("jiao",), "任": ("ren",), "金": ("jin",), "快": ("kuai",), "原": ("yuan",),
    "吃": ("chi",), "妈": ("ma",), "变": ("bian",), "通": ("tong",), "师": ("shi",),
    "立": ("li",), "象": ("xiang",), "数": ("shu",), "四": ("si",), "失": ("shi",),
    "满": ("man",), "战": ("zhan",), "远": ("yuan",), "格": ("ge",), "士": ("shi",),
    "音": ("yin",), "轻": ("qing",), "目": ("mu",), "条": ("tiao",), "呢": ("ne",),
    # Common software/IME/chat chars
    "志": ("zhi",), "码": ("ma",), "测": ("ce",), "试": ("shi",), "修": ("xiu",),
    "复": ("fu",), "改": ("gai",), "删": ("shan",), "除": ("chu",), "查": ("cha",),
    "找": ("zhao",), "检": ("jian",), "跑": ("pao",), "启": ("qi",), "停": ("ting",),
    "止": ("zhi",), "帮": ("bang",), "忙": ("mang",), "请": ("qing",), "谢": ("xie",),
    "吧": ("ba",), "啊": ("a",), "哦": ("o",), "嘛": ("ma",), "吗": ("ma",),
    "错": ("cuo",), "误": ("wu",), "异": ("yi",), "态": ("tai",), "配": ("pei",),
    "置": ("zhi",), "参": ("can",), "端": ("duan",), "服": ("fu",), "务": ("wu",),
    "器": ("qi",), "库": ("ku",), "表": ("biao",), "据": ("ju",), "存": ("cun",),
    "缓": ("huan",), "冲": ("chong",), "延": ("yan",), "迟": ("chi",), "速": ("su",),
    "模": ("mo",), "型": ("xing",), "句": ("ju",), "词": ("ci",), "拼": ("pin",),
    "输": ("shu",), "录": ("lu",), "件": ("jian",), "目": ("mu",), "径": ("jing",),
    "络": ("luo",), "连": ("lian",), "断": ("duan",), "功": ("gong",), "败": ("bai",),
    "需": ("xu",), "求": ("qiu",), "案": ("an",), "计": ("ji",), "划": ("hua",),
    "步": ("bu",), "骤": ("zhou",), "议": ("yi",), "账": ("zhang",), "号": ("hao",),
    "密": ("mi",), "卡": ("ka",), "网": ("wang",), "页": ("ye",), "屏": ("ping",),
    "框": ("kuang",), "键": ("jian",), "按": ("an",), "鼠": ("shu",), "标": ("biao",),
    "选": ("xuan",), "择": ("ze",), "项": ("xiang",), "单": ("dan",), "列": ("lie",),
    "完": ("wan",), "整": ("zheng",), "保": ("bao",), "留": ("liu",), "清": ("qing",),
    "空": ("kong",), "刷": ("shua",), "载": ("zai",), "换": ("huan",), "切": ("qie",),
    "跳": ("tiao",), "转": ("zhuan",), "显": ("xian",), "示": ("shi",), "隐": ("yin",),
    "藏": ("cang",), "亮": ("liang",), "暗": ("an",), "灰": ("hui",), "黑": ("hei",),
    "蓝": ("lan",), "红": ("hong",), "绿": ("lv",), "黄": ("huang",), "右": ("you",),
    "左": ("zuo",), "顶": ("ding",), "底": ("di",), "宽": ("kuan",), "窄": ("zhai",),
    "短": ("duan",), "早": ("zao",), "晚": ("wan",), "昨": ("zuo",), "今": ("jin",),
    "明": ("ming",), "周": ("zhou",), "礼": ("li",), "拜": ("bai",), "忙": ("mang",),
    "累": ("lei",), "饿": ("e",), "冷": ("leng",), "热": ("re",), "晴": ("qing",),
    "雨": ("yu",), "饭": ("fan",), "菜": ("cai",), "茶": ("cha",), "买": ("mai",),
    "卖": ("mai",), "钱": ("qian",), "贵": ("gui",), "宜": ("yi",), "送": ("song",),
    "拿": ("na",), "放": ("fang",), "找": ("zhao",), "等": ("deng",), "急": ("ji",),
    "顺": ("shun",), "紧": ("jin",), "稳": ("wen",), "准": ("zhun",), "确": ("que",),
    "简": ("jian",), "复": ("fu",), "杂": ("za",), "详": ("xiang",), "细": ("xi",),
    "略": ("lve",), "析": ("xi",), "判": ("pan",), "预": ("yu",), "估": ("gu",),
    "优": ("you",), "化": ("hua",), "构": ("gou",), "扩": ("kuo",), "展": ("zhan",),
    "兼": ("jian",), "容": ("rong",), "升": ("sheng",), "级": ("ji",), "降": ("jiang",),
    "迁": ("qian",), "移": ("yi",), "挂": ("gua",), "卸": ("xie",), "锁": ("suo",),
    "权": ("quan",), "限": ("xian",), "凭": ("ping",), "证": ("zheng",), "签": ("qian",),
    "核": ("he",), "验": ("yan",), "排": ("pai",), "序": ("xu",), "聚": ("ju",),
    "合": ("he",), "拼": ("pin",), "拆": ("chai",), "截": ("jie",), "滤": ("lv",),
    "洗": ("xi",), "脱": ("tuo",), "敏": ("min",), "编": ("bian",), "译": ("yi",),
    "调": ("diao", "tiao"), "执": ("zhi",), "启": ("qi",), "退": ("tui",), "崩": ("beng",),
    "溃": ("kui",), "超": ("chao",), "泄": ("xie",), "漏": ("lou",), "占": ("zhan",),
    "瓶": ("ping",), "颈": ("jing",), "吞": ("tun",), "吐": ("tu",), "负": ("fu",),
    "拟": ("ni",), "真": ("zhen",), "假": ("jia",), "空": ("kong",), "非": ("fei",),
    "另": ("ling",), "除": ("chu",), "若": ("ruo",), "则": ("ze",), "否": ("fou",),
    "仍": ("reng",), "依": ("yi",), "旧": ("jiu",), "暂": ("zan",), "刚": ("gang",),
    "俩": ("lia",), "咱": ("zan",), "啥": ("sha",), "咋": ("za",), "咱": ("zan",),
    "哪": ("na",), "谁": ("shei", "shui"), "俩": ("lia",), "搞": ("gao",), "弄": ("nong",),
    "整": ("zheng",), "抓": ("zhua",), "贴": ("tie",), "粘": ("zhan",), "滚": ("gun",),
    "滑": ("hua",), "拖": ("tuo",), "拽": ("zhuai",), "搜": ("sou",), "索": ("suo",),
    "引": ("yin",), "荐": ("jian",), "推": ("tui",), "赞": ("zan",), "踩": ("cai",),
    "评": ("ping",), "论": ("lun",), "转": ("zhuan",), "私": ("si",), "聊": ("liao",),
    "群": ("qun",), "发": ("fa",), "收": ("shou",), "读": ("du",), "写": ("xie",),
    "辑": ("ji",), "稿": ("gao",), "图": ("tu",), "片": ("pian",), "视": ("shi",),
    "频": ("pin",), "截": ("jie",), "绘": ("hui",), "画": ("hua",), "框": ("kuang",),
    "线": ("xian",), "圆": ("yuan",), "角": ("jiao",), "距": ("ju",), "离": ("li",),
    "层": ("ceng",), "透": ("tou",), "阴": ("yin",), "影": ("ying",), "字": ("zi",),
    "号": ("hao",), "粗": ("cu",), "斜": ("xie",), "齐": ("qi",), "缩": ("suo",),
    "折": ("zhe",), "叠": ("die",), "展": ("zhan",), "开": ("kai",), "关": ("guan",),
    "闭": ("bi",), "窗": ("chuang",), "栏": ("lan",), "页": ("ye",), "卡": ("ka",),
    "档": ("dang",), "夹": ("jia",), "盘": ("pan",), "区": ("qu",), "域": ("yu",),
    "境": ("jing",), "变": ("bian",), "量": ("liang",), "常": ("chang",), "函": ("han",),
    "类": ("lei",), "接": ("jie",), "继": ("ji",), "承": ("cheng",), "抽": ("chou",),
    "象": ("xiang",), "封": ("feng",), "装": ("zhuang",), "注": ("zhu",), "册": ("ce",),
    "销": ("xiao",), "登": ("deng",), "陆": ("lu",), "绑": ("bang",), "解": ("jie",),
    "刷": ("shua",), "缓": ("huan",), "队": ("dui",), "栈": ("zhan",), "堆": ("dui",),
    "树": ("shu",), "节": ("jie",), "边": ("bian",), "环": ("huan",), "递": ("di",),
    "归": ("gui",), "循": ("xun",), "迭": ("die",), "异": ("yi",), "步": ("bu",),
    "并": ("bing",), "阻": ("zu",), "塞": ("sai",), "唤": ("huan",), "醒": ("xing",),
    "休": ("xiu",), "眠": ("mian",), "超": ("chao",), "重": ("chong", "zhong"), "试": ("shi",),
    "回": ("hui",), "滚": ("gun",), "补": ("bu",), "丁": ("ding",), "分": ("fen",),
    "支": ("zhi",), "仓": ("cang",), "交": ("jiao",), "冲": ("chong",), "突": ("tu",),
    "拉": ("la",), "取": ("qu",), "推": ("tui",), "送": ("song",), "审": ("shen",),
    "批": ("pi",), "准": ("zhun",), "驳": ("bo",), "版": ("ban",), "布": ("bu",),
    "署": ("shu",), "监": ("jian",), "控": ("kong",), "告": ("gao",), "警": ("jing",),
    "统": ("tong",), "汇": ("hui",), "诊": ("zhen",), "根": ("gen",), "源": ("yuan",),
    "联": ("lian",), "系": ("xi",), "顾": ("gu",), "客": ("ke",), "户": ("hu",),
    "商": ("shang",), "品": ("pin",), "订": ("ding",), "支": ("zhi",), "付": ("fu",),
    "账": ("zhang",), "款": ("kuan",), "票": ("piao",), "税": ("shui",), "运": ("yun",),
    "营": ("ying",), "销": ("xiao",), "售": ("shou",), "市": ("shi",), "值": ("zhi",),
    "增": ("zeng",), "减": ("jian",), "乘": ("cheng",), "除": ("chu",), "百": ("bai",),
    "千": ("qian",), "亿": ("yi",), "零": ("ling",), "二": ("er",), "五": ("wu",),
    "六": ("liu",), "七": ("qi",), "八": ("ba",), "九": ("jiu",), "午": ("wu",),
    "晨": ("chen",), "夜": ("ye",), "秒": ("miao",), "刻": ("ke",), "钟": ("zhong",),
}


def normalize_pinyin(raw: str) -> str:
    """Strip spaces, apostrophes, tone numbers, and lowercase."""
    if not raw:
        return ""
    return _NON_ALPHA_RE.sub("", _TONE_STRIP_RE.sub("", raw.lower()))


def _is_han(ch: str) -> bool:
    # The 8105 table includes unified ideographs in extensions A through H.
    return ("\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"
            or "\U00020000" <= ch <= "\U0002ebef" or "\U00030000" <= ch <= "\U000323af")


def _parse_import_table_line(stripped: str) -> str | None:
    if not stripped.startswith("-"):
        return None
    item = stripped[1:].split("#", 1)[0].strip().strip("\"'")
    return item or None


def _resolve_import_path(table: str, search_dirs: list[Path]) -> Path | None:
    rel = table if table.endswith(".yaml") else f"{table}.dict.yaml"
    for base in search_dirs:
        cand = base / rel
        if cand.is_file():
            return cand
    return None


def _clean_syllable(raw_syl: str) -> str:
    s = _TONE_STRIP_RE.sub("", raw_syl.strip().lower()).replace("ü", "v")
    return _NON_ALPHA_RE.sub("", s)


def _add_pronunciation(mapping: dict[str, set[str]], word: str, syls: list[str]) -> None:
    if not word or not syls:
        return
    if len(word) == 1 and _is_han(word):
        mapping.setdefault(word, set()).add(syls[0])
    elif len(word) == len(syls) and all(_is_han(c) for c in word):
        for ch, syl in zip(word, syls):
            mapping.setdefault(ch, set()).add(syl)


def _load_rime_pinyin_file(
    path: Path,
    char_py: dict[str, set[str]],
    word_py: dict[str, set[tuple[str, ...]]] | None,
    search_dirs: list[Path],
    visited: set[Path],
    skip_tables: tuple[str, ...] = ("tencent", "web-slang"),
) -> None:
    try:
        resolved = path.resolve()
    except OSError:
        return
    if resolved in visited or not path.is_file():
        return
    visited.add(resolved)

    imports: list[str] = []
    in_header: bool | None = None
    in_import_list = False

    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            for raw_line in f:
                line = raw_line.rstrip("\r\n")
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if in_header is None:
                    if stripped == "---":
                        in_header = True
                        continue
                    if "\t" in line:
                        in_header = False
                    else:
                        continue
                if in_header:
                    if stripped == "...":
                        in_header = False
                        in_import_list = False
                        continue
                    if stripped.startswith("import_tables:"):
                        in_import_list = True
                        continue
                    if in_import_list:
                        tbl = _parse_import_table_line(stripped)
                        if tbl is not None:
                            imports.append(tbl)
                            continue
                        if _YAML_KEY_RE.match(stripped):
                            in_import_list = False
                    continue

                # Body entry: word[\tpinyin[\tweight]]
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                word = parts[0].strip()
                if not word or not all(_is_han(c) for c in word):
                    continue
                py_field = parts[1].strip()
                if not py_field:
                    continue
                syls = [_clean_syllable(s) for s in py_field.split()]
                syls = [s for s in syls if s]
                if len(syls) != len(word):
                    continue
                if len(word) == 1:
                    char_py.setdefault(word, set()).add(syls[0])
                elif len(word) <= 6:
                    if word_py is not None:
                        word_py.setdefault(word, set()).add(tuple(syls))
                    _add_pronunciation(char_py, word, syls)
    except OSError:
        return

    for tbl in imports:
        low = tbl.lower()
        if any(sk in low for sk in skip_tables):
            continue
        child = _resolve_import_path(tbl, search_dirs)
        if child is not None:
            _load_rime_pinyin_file(child, char_py, word_py, search_dirs, visited, skip_tables=skip_tables)


def load_pinyin_table(
    dict_path: Path | None = None,
    include_words: bool = False,
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[tuple[str, ...], ...]]]:
    """Load character (& optional word) pinyin maps from Rime dict + built-in fallback."""
    char_sets: dict[str, set[str]] = {k: set(v) for k, v in FALLBACK_CHAR_PINYIN.items()}
    word_sets: dict[str, set[tuple[str, ...]]] | None = {} if include_words else None

    target = dict_path if dict_path is not None else DEFAULT_DICT_PATH
    if target is not None and target.is_file():
        search_dirs = [target.parent] if BUNDLED else [target.parent, APP_SUPPORT_DIR, RIME_USER_DIR]
        # Deduplicate while preserving order
        uniq_dirs: list[Path] = []
        seen_d: set[Path] = set()
        for d in search_dirs:
            try:
                rd = d.resolve()
            except OSError:
                continue
            if rd not in seen_d and d.is_dir():
                seen_d.add(rd)
                uniq_dirs.append(d)
        visited: set[Path] = set()
        # Fast path: when only char_pinyin is needed, 8105.dict.yaml alone gives ~8,100 chars in ~20ms.
        loaded_8105 = False
        if not include_words:
            for base in uniq_dirs:
                c8105 = base / "cn_dicts" / "8105.dict.yaml"
                if c8105.is_file():
                    _load_rime_pinyin_file(c8105, char_sets, None, uniq_dirs, visited)
                    loaded_8105 = True
                    break
        if not loaded_8105:
            _load_rime_pinyin_file(target, char_sets, word_sets, uniq_dirs, visited)
            for base in uniq_dirs:
                c8105 = base / "cn_dicts" / "8105.dict.yaml"
                if c8105.is_file():
                    _load_rime_pinyin_file(c8105, char_sets, word_sets, uniq_dirs, visited)
                    break

    char_map = {ch: tuple(sorted(syls)) for ch, syls in char_sets.items() if syls}
    if BUNDLED and dict_path is None and len(char_map) < 8_000:
        raise RuntimeError("Bundled pinyin table is unavailable")
    word_map = {w: tuple(sorted(tups)) for w, tups in (word_sets or {}).items() if tups}
    return char_map, word_map


class PinyinMatcher:
    """Matches Chinese text prefixes against full, partial, or abbreviated raw pinyin."""

    def __init__(
        self,
        char_pinyin: dict[str, tuple[str, ...]] | None = None,
        word_pinyin: dict[str, tuple[tuple[str, ...], ...]] | None = None,
        dict_path: Path | None = None,
    ):
        if char_pinyin is None:
            loaded_c, loaded_w = load_pinyin_table(dict_path, include_words=False)
            self.char_pinyin = loaded_c
            self.word_pinyin = loaded_w if word_pinyin is None else word_pinyin
        else:
            self.char_pinyin = {k: tuple(v) for k, v in char_pinyin.items()}
            self.word_pinyin = dict(word_pinyin or {})
        self._first_initial_cache: dict[str, frozenset[str]] = {}
        self._vocab_by_initial: dict[str, list[tuple[int, str]]] = {}

    def char_syllables(self, ch: str) -> tuple[str, ...]:
        return self.char_pinyin.get(ch, ())

    def first_initials(self, text: str) -> frozenset[str]:
        if not text:
            return frozenset()
        c0 = text[0]
        cached = self._first_initial_cache.get(c0)
        if cached is not None:
            return cached
        if c0.isascii() and c0.isalpha():
            res = frozenset((c0.lower(),))
        else:
            res = frozenset(s[0] for s in self.char_pinyin.get(c0, ()) if s)
        self._first_initial_cache[c0] = res
        return res

    def index_vocab_tokens(self, id_to_str: dict[int, str]) -> None:
        """Pre-index GGUF vocab token IDs by their first character's pinyin initial (a-z)."""
        buckets: dict[str, list[tuple[int, str]]] = {}
        for tid, tok_s in id_to_str.items():
            if not tok_s or "\n" in tok_s or "\r" in tok_s:
                continue
            c0 = tok_s[0]
            if not _is_han(c0):
                continue
            inits = self.first_initials(tok_s)
            for ch in inits:
                buckets.setdefault(ch, []).append((tid, tok_s))
        self._vocab_by_initial = buckets

    def vocab_candidates_for_pinyin(self, raw_pinyin: str, max_items: int = 256) -> list[tuple[int, str, int]]:
        """Return (tid, tok_str, matched_han_len) for vocab tokens matching raw_pinyin."""
        py = normalize_pinyin(raw_pinyin)
        if not py or not self._vocab_by_initial:
            return []
        bucket = self._vocab_by_initial.get(py[0], ())
        out: list[tuple[int, str, int]] = []
        for tid, tok_s in bucket:
            ok, hlen = self.match_prefix(tok_s, py)
            if ok and hlen >= 1:
                out.append((tid, tok_s, hlen))
                if len(out) >= max_items:
                    break
        return out

    def match_prefix(self, han_text: str, raw_pinyin: str) -> tuple[bool, int]:
        """Check whether leading Han chars of `han_text` match `raw_pinyin`.

        Supports:
          - Full syllables: "barizhi" -> "把日志" (True, 3), "women" -> "我们" (True, 2)
          - Partial trailing syllable: "bari" -> "把日志" (True, 2), "balu" -> "把路" (True, 2)
          - Initials / abbreviations: "brz" -> "把日志" (True, 3), "nmxd" -> "你们先点" (True, 4)

        Returns (matched, matched_han_len).
        """
        py = normalize_pinyin(raw_pinyin)
        if not py or not han_text:
            return False, 0

        # Extract contiguous leading Han characters.
        han_chars: list[str] = []
        for ch in han_text:
            if _is_han(ch):
                han_chars.append(ch)
            else:
                break
        if not han_chars:
            return False, 0

        n_han = len(han_chars)
        py_len = len(py)

        # Quick reject on first character initial.
        if py[0] not in self.first_initials(han_chars[0]):
            return False, 0

        # Memoized DFS over (char_idx, py_idx) -> matched_han_len.
        # Prefer consuming the FULL pinyin string using minimal Han chars when ambiguous
        # (so "xianzai" -> "现在" gives 2, and "xian" -> "现在" gives 1, not 4).
        memo: dict[tuple[int, int], int] = {}

        def dfs(ci: int, pi: int) -> int:
            if pi == py_len:
                return ci
            if ci == n_han:
                return -1
            key = (ci, pi)
            cached = memo.get(key)
            if cached is not None:
                return cached
            syls = self.char_pinyin.get(han_chars[ci])
            if not syls:
                memo[key] = -1
                return -1
            rem = py_len - pi
            best = -1
            # 1. Exact full syllable consumption (greedy longest syllable match first)
            seen_step: set[int] = set()
            for syl in syls:
                slen = len(syl)
                if slen <= rem and py.startswith(syl, pi) and slen not in seen_step:
                    seen_step.add(slen)
                    got = dfs(ci + 1, pi + slen)
                    if got > 0 and (best < 0 or got < best):
                        best = got
            # 2. Trailing partial syllable (consumes all remaining pinyin on this char)
            for syl in syls:
                if rem < len(syl) and syl.startswith(py[pi:]):
                    got = ci + 1
                    if best < 0 or got < best:
                        best = got
                    break
            # 3. Initial abbreviation (1 char)
            if 1 not in seen_step and any(py[pi] == syl[0] for syl in syls):
                got = dfs(ci + 1, pi + 1)
                if got > 0 and (best < 0 or got < best):
                    best = got
            memo[key] = best
            return best

        res = dfs(0, 0)
        if res > 0:
            return True, res
        return False, 0

    def is_partial_pinyin_prefix(self, han_text: str, raw_pinyin: str) -> tuple[bool, int]:
        """Like match_prefix, but also accepts when `han_text` ends mid-pinyin (e.g. '把' for 'bal')."""
        ok, hlen = self.match_prefix(han_text, raw_pinyin)
        if ok:
            return True, hlen
        py = normalize_pinyin(raw_pinyin)
        if not py or not han_text:
            return False, 0
        han_chars: list[str] = []
        for ch in han_text:
            if _is_han(ch):
                han_chars.append(ch)
            else:
                break
        if not han_chars:
            return False, 0
        n_han = len(han_chars)
        py_len = len(py)
        # Check if all Han chars match a proper prefix of raw_pinyin
        memo: dict[tuple[int, int], bool] = {}

        def dfs(ci: int, pi: int) -> bool:
            if ci == n_han:
                return pi > 0 and pi < py_len
            if pi >= py_len:
                return False
            key = (ci, pi)
            if key in memo:
                return memo[key]
            syls = self.char_pinyin.get(han_chars[ci], ())
            for syl in syls:
                if py.startswith(syl, pi) and dfs(ci + 1, pi + len(syl)):
                    memo[key] = True
                    return True
                if py[pi] == syl[0] and dfs(ci + 1, pi + 1):
                    memo[key] = True
                    return True
            memo[key] = False
            return False

        if dfs(0, 0):
            return True, n_han
        return False, 0

    def is_full_pinyin_match(self, han_text: str, raw_pinyin: str) -> bool:
        """True iff `han_text` consumes `raw_pinyin` using complete syllables (no initial-only shortcuts)."""
        py = normalize_pinyin(raw_pinyin)
        if not py or not han_text:
            return False
        han_chars = [ch for ch in han_text if _is_han(ch)]
        if not han_chars or len(han_chars) != len(han_text):
            return False
        py_len = len(py)
        n_han = len(han_chars)
        memo: dict[tuple[int, int], bool] = {}

        def dfs(ci: int, pi: int) -> bool:
            if ci == n_han and pi == py_len:
                return True
            if ci == n_han or pi >= py_len:
                return False
            key = (ci, pi)
            if key in memo:
                return memo[key]
            syls = self.char_pinyin.get(han_chars[ci], ())
            for syl in syls:
                if py.startswith(syl, pi) and dfs(ci + 1, pi + len(syl)):
                    memo[key] = True
                    return True
            memo[key] = False
            return False

        return dfs(0, 0)
