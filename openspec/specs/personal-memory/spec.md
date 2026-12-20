# personal-memory Specification

## Purpose

在严格遵守时间因果与隐私隔离的前提下，从用户历史输入语料中检索跨会话相似原话、统计个人常用短语与字符 n-gram 规律，为续写提示构造和候选重排提供零未来泄漏的个性化记忆信号。

## Requirements

### Requirement: 严格因果的个人记忆过滤
系统在为任意评测用例或实时输入提供历史检索、个人 n-gram 打分或前缀记忆候选时，MUST 仅可见时间戳严格早于当前用例（历史消息时间戳 `<` 当前用例时间戳）且消息标识不等于当前用例所属消息的历史记录，并 MUST 跳过含脱敏占位符的句子。任何同时间戳消息、未来消息或当前消息自身 MUST NOT 参与检索或统计。

#### Scenario: 排除未来与同时间戳历史
- **WHEN** 语料中存在与当前起头完全匹配但时间戳晚于或等于当前用例的消息
- **THEN** 检索结果、n-gram 加分与前缀记忆候选均不包含或计入该消息的内容

#### Scenario: 排除自身消息与脱敏占位符
- **WHEN** 语料中包含当前用例所属的消息本身，或某条早期历史句子含有 `<KEY>`、`<SECRET>` 等脱敏占位符
- **THEN** 当前消息自身与含占位符的句子均被过滤，不进入检索片段或记忆候选

### Requirement: 跨会话相似原话检索与提示构造
系统 SHALL 根据当前起头、同消息前文与最近会话上文，从因果可见的历史句子中按字符 n-gram、ASCII 标识符相似度、起头匹配度与来源一致性检索最相关的若干不重复历史原话（受条数与总字符预算上限约束，且不重复当前会话 `history` 中已有的消息），并将检索到的历史原话置于当前会话上文之前以利于提示 KV 缓存复用；无匹配结果时 SHALL 回退到标准会话上下文提示格式。

#### Scenario: 检索跨会话相关原话并前置拼接
- **WHEN** 早期其他会话中存在包含相同项目术语或起头短语的历史原话
- **THEN** 系统返回去重且总长不超过字符预算的历史片段，并在提示中按「相关历史原话 → 当前对话消息 → 当前起头」顺序构造输入

#### Scenario: 无可用历史原话时平滑回退
- **WHEN** 当前用例是最早消息或无满足因果条件的相关历史片段
- **THEN** 系统构造与基线一致的会话上文续写提示，不插入空的历史原话段落

### Requirement: 个人 n-gram 衔接加分与历史前缀记忆候选
系统 SHALL 基于因果可见的历史句子，为任意候选续写计算 `[0.0, 1.0]` 区间内的个人 n-gram 衔接匹配得分（重点衡量起头尾部与续写首部的跨界衔接及短语重合度），并 SHALL 支持从历史中曾出现过相同起头（或起头末尾片段）的原句里提取高频、近期的后续短语作为附加候选及其置信度。

#### Scenario: 常用衔接获得正加分而空续写为零
- **WHEN** 候选续写与当前起头拼合后命中用户早期多次输入过的词组衔接，或候选续写为空字符串
- **THEN** 命中常用衔接的候选得到 `(0.0, 1.0]` 内的正分且高于无关续写，空续写恒返回 `0.0`

#### Scenario: 提取历史相同起头的后续短语候选
- **WHEN** 用户在严格更早的历史消息中曾多次在相同起头后输入同一后续短语
- **THEN** 系统返回截断到句末且满足长度范围的后续短语及其 `[0.0, 1.0]` 置信度，供解码阶段参与候选竞争

### Requirement: 列表编号剥离与最低主题相关性下限
个人记忆模块在建立索引以及执行 `retrieve()`、`prefix_memory_candidates()` 与 `ngram_bonus()` 时，MUST 剥离行首 Markdown 列表编号（如 `1. `、`4) `、`- `）。当剥离后的 `prefix` 不足 `1` 个汉字且不足 `2` 个字母数字时，系统 MUST 禁止前缀记忆返回候选并禁止授予前缀命中加分。`retrieve()` MUST 施加最低主题相关性下限，不得仅凭单字或列表编号重合召回无关历史项。

#### Scenario: 不因列表序号相同召回无关历史项
- **WHEN** 历史语料含 `1. ` 开头的其他话题消息，而当前输入为多行列表且起头为 `"4. "` 或 `"1. "`
- **THEN** `prefix_memory_candidates()` 返回空列表，且 `retrieve()` 不召回该无关历史条目

### Requirement: 4 层因果代码标识符索引与敏感信息过滤
系统 SHALL 维护纯标准库、严格遵守因果边界的 `IdentifierIndex`，提取 CamelCase/PascalCase、`snake_case`/`SCREAMING_SNAKE`、`kebab-case`/CLI 参数、带点文件名/成员名（同时索引去扩展名主干）、API 路由与高辨识度技术词，按「本条消息的上下文（排除正在输入的残缺尾片段）→ 当前会话 `history` → 同源因果历史 → 跨源因果历史」加权排序。索引 MUST 严格过滤触发敏感检测规则的密钥/token、10 位及以上纯十六进制哈希、`<PLACEHOLDER>` 标签、带查询参数 URL、邮箱与常见英文停用词，并保证单次无锁查询耗时 `< 2ms`。

#### Scenario: 排除当前正在输入的残缺片段与敏感密钥
- **WHEN** 文本中包含 `sk-` 密钥、长十六进制哈希、常见停用词，或 `prefix` 末尾正输入未完成的 `"Squ"`
- **THEN** 敏感值与哈希绝不进入索引，且 `"Squ"` 自身不被当作补全候选返回

### Requirement: 下方后文标识符提取、中缀去重与右边界个人记忆
`IdentifierIndex` SHALL 将 `full_suffix` 中的有效标识符作为 Tier 1.5（权重 `8.5`）纳入候选，同时跳过与光标右侧直接相连的残缺头片段，并对命中候选自动裁去与 `line_suffix` 重叠的尾部（若剩余等于右侧已有尾部则抑制显示）。`PersonalMemory` SHALL 在检索与候选提取中纳入 `full_suffix`，支持从因果历史句提取 `prefix[-2:] + <gap 1..12> + line_suffix[:2]` 的间隔短语候选，并提供 `right_ngram_bonus(cand, line_suffix)` 右边界衔接得分。

#### Scenario: 补全下方粘贴文本中的标识符与中缀去重
- **WHEN** 光标下方 `suffix` 含 `SquirrelInputController.swift` 且用户在上方组合输入 `"squ"`，或 `prefix="打开 AICompletion"` 且 `line_suffix=".swift"`
- **THEN** 上方组合态可命中 `SquirrelInputController`，中缀场景返回 `"Client"` 避免生成 `".swift.swift"`

### Requirement: 增量记录索引与线性前缀归并
`PersonalMemory` SHALL 提供增量 `append_record(rec)` 接口避免每次 `/record` 重建全量索引阻塞查询，并将 `prefix_memory_candidates` 中的后缀前缀归并从 `O(N^2)` 两两比较优化为按前缀长度 `<= 20` 的哈希表累积，保证排序、得分与因果隔离等价。

#### Scenario: 12000 条记录规模下增量更新与前缀检索保持低延迟
- **WHEN** 对包含上万条句子/后缀的 `PersonalMemory` 调用 `append_record` 或 `prefix_memory_candidates`
- **THEN** 增量更新与前缀检索在数十毫秒内完成，不触发请求超时

### Requirement: 标识符索引排除脱敏占位符
`IdentifierIndex` 在提取与检索代码标识符时 MUST 排除 `<SECRET>`、`<PHONE>`、`<EMAIL>`、`<ID>`、`<CARD>`、`<IP>`、`<HEX>`、`<KEY>` 等脱敏占位符，防止占位符标签被当作补全候选。

#### Scenario: 脱敏占位符不进入补全候选
- **WHEN** 已净化上下文中包含 `<SECRET>` 或 `<PHONE>` 占位符
- **THEN** `IdentifierIndex` 不会提取或返回任何占位符标签

### Requirement: `parse_ts_key` 支持 ISO-8601 逗号小数秒
`tools/retriever.py` 的 `SUBSEC_RE` 与 `parse_ts_key` MUST 支持 ISO-8601 逗号小数秒（如 `...00,200Z`）与点号小数秒等价解析，保证因果排序不会将逗号小数秒误当作整秒。

#### Scenario: 逗号小数秒时间戳晚于更小的点号小数秒
- **WHEN** 比较 `2026-12-20T00:00:00.100Z` 与 `2026-12-20T00:00:00,200Z`
- **THEN** `parse_ts_key` 解析结果为 `...00,200Z` 严格晚于 `...00.100Z`
