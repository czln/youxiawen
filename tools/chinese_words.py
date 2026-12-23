#!/usr/bin/env python3
"""Chinese word dictionary loader and forward maximum matching (FMM) segmenter.

Loads 2..8-character Chinese words from Rime's rime_ice.dict.yaml (including its
imported cn_dicts tables when available) unioned with a built-in fallback vocabulary
of common 2..4-character Chinese words so segmentation works with stdlib only even
when no external dictionary is installed.
"""
from __future__ import annotations

import array
import gc
import hashlib
import os
import re
from pathlib import Path
from typing import Collection, Iterator

if __package__:
    from .ai_resources import BUNDLED, DEFAULT_DICT_PATH, LEXICON, RIME_USER_DIR, SUPPORT
else:
    from ai_resources import BUNDLED, DEFAULT_DICT_PATH, LEXICON, RIME_USER_DIR, SUPPORT

MIN_WORD_LEN = 2
MAX_WORD_LEN = 8
_YAML_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*\s*:")

# Built-in fallback set of common 2..4-char Chinese words (general + dev/IME domain).
FALLBACK_VOCAB: frozenset[str] = frozenset({
    # Pronouns, demonstratives, function words, conjunctions
    "我们", "你们", "他们", "她们", "它们", "自己", "大家", "本人",
    "这个", "那个", "这些", "那些", "这里", "那里", "这边", "那边", "这样", "那样", "这么", "那么",
    "什么", "为什么", "怎么", "怎么样", "怎样", "哪里", "哪个", "哪些", "多少", "几个",
    "因为", "所以", "如果", "假如", "要是", "虽然", "但是", "不过", "而且", "并且", "或者", "还是",
    "然后", "接着", "之后", "之前", "以后", "以前", "同时", "另外", "此外", "否则", "不然", "以及",
    "已经", "正在", "刚刚", "刚才", "马上", "立刻", "一直", "总是", "经常", "有时", "偶尔", "重新",
    "可能", "应该", "必须", "需要", "可以", "能够", "不能", "不要", "不用", "不必", "没法", "无法",
    "非常", "特别", "比较", "稍微", "有点", "一些", "一个", "一下", "一起", "一样", "一般", "一定",
    "所有", "全部", "每个", "每次", "各种", "其他", "别的", "其余", "其中", "包括", "除了", "关于",
    "按照", "根据", "通过", "对于", "由于", "为了", "针对", "直到", "随着",
    # Everyday verbs & adjectives
    "看看", "看一下", "看到", "看见", "觉得", "认为", "知道", "明白", "理解", "发现", "感觉", "希望",
    "开始", "结束", "继续", "停止", "完成", "准备", "打算", "决定", "尝试", "试试", "试一下",
    "打开", "复现", "整理", "整理好",
    "今天", "明天", "昨天", "现在", "目前", "最近", "后来", "最后", "首先", "其次", "最终",
    "时候", "地方", "东西", "事情", "情况", "问题", "原因", "结果", "方法", "方式", "过程", "部分",
    "没有", "不是", "不会", "不好", "不对", "不错", "没问题", "可以的", "好的", "行啊", "谢谢",
    "大概", "大约", "左右", "差不多", "基本上", "其实", "确实", "真的", "直接", "先别", "顺便",
    "帮忙", "帮我", "给我", "让我", "告诉", "解释", "说明", "确认", "确定", "注意", "记得",
    "清楚", "详细", "简单", "复杂", "容易", "困难", "重要", "主要", "关键", "具体", "完整", "一致",
    "正确", "错误", "正常", "异常", "成功", "失败", "合理", "合适", "方便", "安全", "稳定", "干净",
    # Software engineering, AI assistant & IME domain words (2..4 chars)
    "代码", "源码", "源代码", "脚本", "程序", "模块", "函数", "方法名", "变量", "参数", "配置",
    "配置文件", "文件", "目录", "路径", "仓库", "分支", "提交", "合并", "冲突", "版本", "依赖",
    "环境", "系统", "服务", "服务端", "客户端", "进程", "线程", "端口", "接口", "请求", "响应",
    "数据", "数据库", "索引", "字段", "格式", "结构", "类型", "对象", "列表", "字典", "字符串",
    "日志", "报错", "错误码", "堆栈", "异常", "崩溃", "超时", "泄漏", "内存", "缓存", "性能",
    "延迟", "耗时", "速度", "吞吐", "瓶颈", "资源", "占用", "启动", "关闭", "退出", "重启",
    "测试", "单测", "单元测试", "集成", "验证", "检查", "校验", "审计", "排查", "调试", "修复",
    "修改", "改动", "重构", "优化", "实现", "支持", "新增", "添加", "删除", "移除", "替换", "保留",
    "跳过", "过滤", "清洗", "脱敏", "截断", "切分", "分词", "合并", "排序", "聚合", "统计", "汇总",
    "运行", "执行", "调用", "构建", "编译", "打包", "部署", "发布", "安装", "下载", "加载", "解析",
    "读取", "写入", "保存", "导出", "生成", "输出", "输入", "返回", "打印", "显示", "隐藏",
    "逻辑", "业务", "业务逻辑", "功能", "需求", "设计", "方案", "文档", "报告", "结论", "摘要",
    "模型", "大模型", "小模型", "基座", "权重", "量化", "推理", "解码", "贪心", "束搜索", "采样",
    "提示", "提示词", "上下文", "上文", "后文", "前缀", "起头", "续写", "补全", "预测", "候选",
    "概率", "置信度", "得分", "打分", "门槛", "阈值", "重排", "检索", "记忆", "历史", "会话",
    "消息", "语料", "用例", "样本", "基线", "消融", "评测", "评估", "指标", "准确率", "精确率",
    "召回率", "命中", "命中率", "显示率", "错误率", "边界", "词边界", "对齐", "未对齐",
    "输入法", "拼音", "双拼", "词库", "词表", "词典", "候选词", "上屏", "灰字", "回退", "删字",
})

_DEFAULT_VOCAB_CACHE: "CompactWordSet | None" = None
_CACHE_DIR = SUPPORT


class CompactWordSet:
    """Lossless, ultra-compact word set for 2..8-char Chinese dictionaries (~18 MB for 1.85M words).

    Packs pure-BMP-Han words of length L into sorted fixed-stride `utf-16-le` byte blobs
    (stride = 2 * L bytes), indexed by first-character `ord(w[0]) -> (lo_idx, hi_idx)`.
    When loading the default Rime dictionary, persists a binary cache file (`compact_vocab.bin`)
    so daemon startup avoids temporary 110 MB Python/malloc peak and stays well below 95 MB!
    """

    __slots__ = ("_blobs", "_ranges", "_overflow", "_count", "_mmap")

    def __init__(
        self,
        blobs: dict[int, bytes],
        ranges: dict[int, dict[int, tuple[int, int]]],
        overflow: frozenset[str],
        count: int,
    ):
        self._blobs = blobs
        self._ranges = ranges
        self._overflow = overflow
        self._count = count
        self._mmap = None

    def save_binary(self, path: Path) -> None:
        import struct
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("wb") as f:
            f.write(struct.pack("<4sII", b"CWS1", self._count, len(self._blobs)))
            for length in sorted(self._blobs.keys()):
                blob = self._blobs[length]
                rmap = self._ranges[length]
                f.write(struct.pack("<III", length, len(blob), len(rmap)))
                f.write(blob)
                for c0 in sorted(rmap.keys()):
                    lo, hi = rmap[c0]
                    f.write(struct.pack("<III", c0, lo, hi))
            ov_bytes = [w.encode("utf-8") for w in sorted(self._overflow)]
            f.write(struct.pack("<I", len(ov_bytes)))
            for b in ov_bytes:
                f.write(struct.pack("<I", len(b)))
                f.write(b)
        tmp.replace(path)

    @classmethod
    def load_binary(cls, path: Path) -> "CompactWordSet | None":
        import mmap
        import struct
        mm = None
        try:
            with path.open("rb") as f:
                mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            if len(mm) < 12:
                mm.close()
                return None
            magic, count, n_lens = struct.unpack_from("<4sII", mm, 0)
            if magic != b"CWS1":
                mm.close()
                return None
            pos = 12
            blobs: dict[int, memoryview] = {}
            ranges: dict[int, dict[int, tuple[int, int]]] = {}
            mm_view = memoryview(mm)
            for _ in range(n_lens):
                length, blob_len, n_rng = struct.unpack_from("<III", mm, pos)
                pos += 12
                blobs[length] = mm_view[pos : pos + blob_len]
                pos += blob_len
                rmap: dict[int, tuple[int, int]] = {}
                for c0, lo, hi in struct.iter_unpack("<III", mm_view[pos : pos + n_rng * 12]):
                    rmap[c0] = (lo, hi)
                pos += n_rng * 12
                ranges[length] = rmap
            (n_ov,) = struct.unpack_from("<I", mm, pos)
            pos += 4
            ov_list: list[str] = []
            for _ in range(n_ov):
                (blen,) = struct.unpack_from("<I", mm, pos)
                pos += 4
                ov_list.append(bytes(mm[pos : pos + blen]).decode("utf-8"))
                pos += blen
            mm_view.release()
            obj = cls(blobs, ranges, frozenset(ov_list), count)
            obj._mmap = mm
            return obj
        except Exception:
            if mm is not None:
                try:
                    mm.close()
                except Exception:
                    pass
            return None

    def _to_utf16_bytes(word: str) -> bytes:
        return word.encode("utf-16-le")

    @classmethod
    def from_raw_buckets(
        cls,
        raw_buckets: dict[int, dict[int, list[bytes]]],
        overflow: set[str],
    ) -> "CompactWordSet":
        blobs: dict[int, bytes] = {}
        ranges: dict[int, dict[int, tuple[int, int]]] = {}
        total = len(overflow)

        for length in sorted(raw_buckets.keys()):
            by_first = raw_buckets.pop(length)
            if not by_first:
                continue
            stride = 2 * length
            chunks: list[bytes] = []
            len_ranges: dict[int, tuple[int, int]] = {}
            idx = 0
            for c0 in sorted(by_first.keys()):
                ba = by_first.pop(c0)
                if not ba:
                    continue
                n_raw = len(ba) // stride
                if n_raw == 1:
                    chunks.append(bytes(ba))
                    len_ranges[c0] = (idx, idx + 1)
                    idx += 1
                else:
                    # Deduplicate & sort fixed-width records with zero per-word list/bytes heap churn
                    mv = memoryview(ba)
                    recs = sorted({mv[i * stride : (i + 1) * stride].tobytes() for i in range(n_raw)})
                    mv.release()
                    n = len(recs)
                    len_ranges[c0] = (idx, idx + n)
                    chunks.extend(recs)
                    idx += n
                    del recs
                del ba
            if idx > 0:
                blobs[length] = b"".join(chunks)
                ranges[length] = len_ranges
                total += idx
            del chunks, by_first

        ov = frozenset(overflow)
        overflow.clear()
        return cls(blobs, ranges, ov, total)

    def __len__(self) -> int:
        return self._count

    def __bool__(self) -> bool:
        return self._count > 0

    def __contains__(self, word: object) -> bool:
        return isinstance(word, str) and (self._matches(word, len(word)) or word in self._overflow)

    def has_longer_prefix(self, prefix: str) -> bool:
        """Whether a longer segmentable word starts with this BMP Han fragment."""
        return bool(prefix) and any(
            self._matches(prefix, length) for length in range(len(prefix) + 1, MAX_WORD_LEN + 1)
        )

    def _matches(self, text: str, length: int) -> bool:
        # Each first-character bucket is sorted by the raw UTF-16LE bytes.
        # Comparing just the prefix keeps that order and avoids a second index.
        blob = self._blobs.get(length)
        if blob is None or not text:
            return False
        rng = self._ranges[length].get(ord(text[0]))
        if rng is None:
            return False
        key = text.encode("utf-16-le")
        width = len(key)
        if width != 2 * len(text):
            return False
        lo, hi = rng
        stride = 2 * length
        while lo < hi:
            mid = (lo + hi) >> 1
            off = mid * stride
            raw = blob[off : off + width]
            rec = raw if isinstance(raw, bytes) else raw.tobytes()
            if rec < key:
                lo = mid + 1
            elif rec > key:
                hi = mid
            else:
                return True
        return False

    def __iter__(self) -> Iterator[str]:
        for length in sorted(self._blobs.keys()):
            blob = self._blobs[length]
            stride = 2 * length
            is_bytes = isinstance(blob, bytes)
            for off in range(0, len(blob), stride):
                raw = blob[off : off + stride]
                yield (raw if is_bytes else raw.tobytes()).decode("utf-16-le")
        yield from self._overflow

    def close(self) -> None:
        if self._mmap is not None:
            for k, b in list(self._blobs.items()):
                if isinstance(b, memoryview):
                    b.release()
            self._blobs.clear()
            try:
                self._mmap.close()
            except BufferError:
                pass
            self._mmap = None


def _is_all_han(word: str) -> bool:
    for ch in word:
        if not ("\u4e00" <= ch <= "\u9fff"):
            return False
    return True


def _is_ascii_alnum(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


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


def _add_word_to_buckets(
    word: str,
    buckets: dict[int, dict[int, bytearray]],
    overflow: set[str],
) -> None:
    length = len(word)
    if MIN_WORD_LEN <= length <= MAX_WORD_LEN:
        raw = word.encode("utf-16-le")
        if len(raw) == 2 * length:
            c0 = ord(word[0])
            by_first = buckets.get(length)
            if by_first is None:
                by_first = {}
                buckets[length] = by_first
            ba = by_first.get(c0)
            if ba is None:
                by_first[c0] = bytearray(raw)
            else:
                ba.extend(raw)
            return
    overflow.add(word)


def _load_rime_file(
    path: Path,
    buckets: dict[int, dict[int, bytearray]],
    overflow: set[str],
    search_dirs: list[Path],
    visited: set[Path],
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
                    # Detect whether the file starts with a Rime YAML header.
                    if stripped == "---" or _YAML_KEY_RE.match(stripped):
                        in_header = True
                    elif stripped == "...":
                        in_header = False
                        continue
                    else:
                        in_header = False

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
                        if tbl:
                            imports.append(tbl)
                        elif not line[0].isspace():
                            in_import_list = False
                    continue

                # Body line: tab-separated `word\tpinyin\tweight` (or `word\tweight`).
                word = line.split("\t", 1)[0].strip()
                if MIN_WORD_LEN <= len(word) <= MAX_WORD_LEN and _is_all_han(word):
                    _add_word_to_buckets(word, buckets, overflow)
    except OSError:
        return

    for tbl in imports:
        sub_path = _resolve_import_path(tbl, search_dirs)
        if sub_path is not None:
            sub_dirs = [sub_path.parent, *[d for d in search_dirs if d != sub_path.parent]]
            _load_rime_file(sub_path, buckets, overflow, sub_dirs, visited)


def load_vocab(dict_path: Path | None = None) -> CompactWordSet:
    """Load Chinese words (len 2..8 Han chars) from rime_ice.dict.yaml + fallback set."""
    global _DEFAULT_VOCAB_CACHE
    if dict_path is None and _DEFAULT_VOCAB_CACHE is not None:
        return _DEFAULT_VOCAB_CACHE
    if dict_path is None and BUNDLED:
        vocab = CompactWordSet.load_binary(LEXICON / "compact_vocab.bin")
        if vocab is None or len(vocab) < 100_000:
            raise RuntimeError("Bundled segmentation vocabulary is unavailable")
        _DEFAULT_VOCAB_CACHE = vocab
        return vocab

    use_default = dict_path is None
    target = DEFAULT_DICT_PATH if use_default else Path(dict_path)

    if use_default and not target.is_file():
        alt = RIME_USER_DIR / "rime_ice.dict.yaml"
        if alt.is_file():
            target = alt

    cache_path = _CACHE_DIR / "compact_vocab.bin"
    if use_default and target.is_file() and cache_path.is_file():
        try:
            if cache_path.stat().st_mtime >= target.stat().st_mtime:
                cached = CompactWordSet.load_binary(cache_path)
                if cached is not None:
                    _DEFAULT_VOCAB_CACHE = cached
                    return cached
        except OSError:
            pass

    buckets: dict[int, dict[int, bytearray]] = {}
    overflow: set[str] = set()
    for w in FALLBACK_VOCAB:
        _add_word_to_buckets(w, buckets, overflow)

    if target.is_file():
        search_dirs = [target.parent]
        try:
            is_default_target = use_default or target.resolve() == DEFAULT_DICT_PATH.resolve()
        except OSError:
            is_default_target = use_default
        if is_default_target and RIME_USER_DIR.is_dir() and RIME_USER_DIR not in search_dirs:
            search_dirs.append(RIME_USER_DIR)
        _load_rime_file(target, buckets, overflow, search_dirs, visited=set())

    vocab = CompactWordSet.from_raw_buckets(buckets, overflow)
    del buckets, overflow
    if use_default:
        try:
            if target.is_file():
                vocab.save_binary(cache_path)
        except OSError:
            pass
        _DEFAULT_VOCAB_CACHE = vocab
        gc.collect()
    return vocab


def _get_default_vocab() -> CompactWordSet:
    global _DEFAULT_VOCAB_CACHE
    if _DEFAULT_VOCAB_CACHE is None:
        load_vocab(None)
    assert _DEFAULT_VOCAB_CACHE is not None
    return _DEFAULT_VOCAB_CACHE


def segment_words(text: str, vocab: Collection[str] | None = None) -> list[str]:
    """Forward maximum matching (max len 8), keeping contiguous ASCII alnum together."""
    if not text:
        return []
    use_vocab = _get_default_vocab() if vocab is None else vocab
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if _is_ascii_alnum(text[i]):
            j = i + 1
            while j < n and _is_ascii_alnum(text[j]):
                j += 1
            out.append(text[i:j])
            i = j
            continue

        matched: str | None = None
        max_l = min(MAX_WORD_LEN, n - i)
        for l in range(max_l, MIN_WORD_LEN - 1, -1):
            if i + l < n and _is_ascii_alnum(text[i + l - 1]) and _is_ascii_alnum(text[i + l]):
                continue
            cand = text[i : i + l]
            if cand in use_vocab:
                matched = cand
                break
        if matched is not None:
            out.append(matched)
            i += len(matched)
        else:
            out.append(text[i])
            i += 1
    return out
