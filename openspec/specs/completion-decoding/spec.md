# completion-decoding Specification

## Purpose

面向本地低延迟中文续写推理，通过回退并约束多字词元边界（Token Healing）、探索多条候选短语并融合个人记忆重排、截断低置信度尾巴以及输出校准后的置信度得分，提升输入法灰字建议的命中率与一键采纳准确度。

## Requirements

### Requirement: Token Healing 修复多字词元中间切点
当起头末尾的 1 至若干个字符可能构成模型词表中更长词元的前缀时，系统 SHALL 支持将该尾部字符从提示末尾回退至对齐的词元边界（回退范围 MUST NOT 越过当前起头边界进入提示头部或前文），并在生成首步约束输出必须以被回退的尾部字符开头，最终返回的续写文本 MUST 剥离已输入的被回退前缀。

#### Scenario: 修复被切断的多字中文词或英文前缀
- **WHEN** 起头止于多字词元的中间字符（如「为什」或被拆成单字词元的「大模」，而词表中存在「为什么」「大模型」或「模型」）
- **THEN** 解码器回退起头末尾片段并约束生成补全该词元，返回的续写仅包含起头之后的剩余文本（如「么...」或「型...」）并记录回退字符数

#### Scenario: 回退不越过起头边界
- **WHEN** 当前起头很短且其前紧邻提示模板前缀或同消息上文
- **THEN** 回退长度绝不超过当前起头自身的字符长度，提示头部与上文保持完整不被吞入续写

### Requirement: 多候选短语解码、重排与尾部置信度截断
系统 SHALL 支持在复用提示 KV 缓存的前提下，利用首步高概率分支低开销展开多条候选续写（首步最高概率低于早退阈值时可提前终止长展开），融合历史前缀记忆候选与个人 n-gram 衔接加分做综合重排，并在已生成至少 2 个字符后支持按尾部 token 概率门槛或次级分句低置信度边界提前截断不可靠的尾巴。所有候选续写均 SHALL 在首个句末标点或换行处截断。

#### Scenario: 多候选重排优选符合个人习惯的分支
- **WHEN** 语言模型给出概率相近的多条候选分支或历史前缀记忆提供了高频后续短语，且其中一条在个人因果 n-gram 衔接上显著更优
- **THEN** 综合重排选出融合语言模型对数似然与个人记忆加分最优的候选作为最终续写

#### Scenario: 截断高置信度前缀后的低概率尾巴
- **WHEN** 启用尾部截断门槛且候选前几个字符概率较高、后续某个 token 概率跌破截断门槛
- **THEN** 系统保留前段高置信度前缀并在该低概率 token 之前截断，避免整条建议因错误尾巴而无法被一键采纳

### Requirement: 校准的组合置信度得分
系统 SHALL 为每条预测输出 `[0.0, 1.0]` 区间内的首 token 概率、前两 token 几何平均概率、全段几何平均概率及组合置信度得分（`combined`）。当生成过程使用了语法或前缀约束时，首步概率 MUST 基于未受语法掩码虚高重归一化影响的真实概率质量计算，不得将掩码后接近 1.0 的重归一化值直接当作原始置信度。

#### Scenario: 约束解码下保持概率校准
- **WHEN** Token Healing 使用前缀约束使受限集合内的条件概率被重归一化到接近 1.0，但该前缀在无约束首步分布中的真实概率质量很低
- **THEN** 输出的概率得分反映真实的概率质量而非虚高的 1.0，所有得分严格位于 `[0.0, 1.0]` 区间内

### Requirement: 受限采样、分词缓存与单跨度无掩码快速 Token Healing
解码器 SHALL 在首步概率探测中使用 `top_k` 受限采样（如 `top_k=128/256`）避免全词表 CPU softmax 开销；在执行 Token Healing 前 SHALL 先通过长度 `1..4` 的前缀索引零开销判断是否可能存在更长词元，并对提示末行 `/tokenize` 做 LRU 缓存。对于单跨度切点，解码器 SHALL 优先执行无掩码快速首步探测并在概率质量达标时直接归一化，仅在低概率质量时回退至语法约束探测。

#### Scenario: 无需回退的切点零额外 tokenize 开销
- **WHEN** 起头末尾 `1..4` 字符均不存在于词表更长词元前缀索引中
- **THEN** 解码器立即跳过 `/tokenize` 与语法约束直接进入正常生成

#### Scenario: 单跨度常见词中切点跳过 GBNF 状态机
- **WHEN** 单跨度 Token Healing 的无掩码 top-256 探测已覆盖足够前缀概率质量
- **THEN** 解码器直接基于无掩码分布归一化并完成词中补全，不编译或执行 GBNF 语法掩码

### Requirement: 原生 FIM 句中解码与确定性右边界去重
当同行 `line_suffix` 含非空白字符时，解码器 SHALL 使用经验证的单特殊 token 形式构造 `<|fim_prefix|>...<|fim_suffix|>...<|fim_middle|>` 原生 FIM 提示（上限 `n_predict <= 8` 并配备 FIM 停止符），并保留左侧 Token Healing。所有 `/predict` 输出在 `line_suffix` 非空时 MUST 经过确定性右边界重叠与过冲去重（`trim_suffix_overlap`）并重算 `first_word`；若去重后为空则返回 `show: false`。

#### Scenario: 句中补全不重复右侧已有文本
- **WHEN** `prefix="这次演练结束后，把"` 且 `line_suffix="归档后再检查校验值"`
- **THEN** 系统通过原生 FIM 与 `trim_suffix_overlap` 输出简洁插入词（如 `"日志"`），绝不重复右侧已有的 `"归档后再检..."`

### Requirement: 句中 FIM 真实执行、错误可见与左边界 Token Healing
`CompletionDecoder._predict_fim` MUST 正确使用 `self.seed` 与 `_Step1Cand` 契约在推理服务上执行原生 FIM 补全（不得通过 `except Exception: pass` 静默吞没异常），在 `trim_suffix_overlap` 前执行 `ext_bar` 截断并按累积片元字符长度对齐 `lps`。当 `prefix` 末尾 `1–2` 个字符属于词表更长词元前缀时，系统 SHALL 支持左边界 FIM Token Healing。

#### Scenario: 无记忆命中时仍由纯 LLM FIM 返回句中插入词
- **WHEN** `extra_candidates` 为空且语料中不存在相应句型，但存在明确句中前缀与右侧后文（如 `"我们需要把服务器的配置文|保存到本地磁盘"`）
- **THEN** `_predict_fim` 真实调用 `llama-server` FIM 且无异常抛出，返回语义正确的插入文本（如 `"件"`）

### Requirement: 句中 FIM 缺口闭合信号与显式槽位保留
`CompletionDecoder._predict_fim` SHALL 在零额外 GPU 请求下从首步停止/后缀重叠概率与束裁剪结果计算 `fim_close_prob`（`[0.0, 1.0]`）与 `bridged_suffix`（`bool`）并随 `scores` 返回；当全部裁剪候选为空时仍保持 `pred=""` 与 `combined=0.0`。`_inject_slot` MUST 尊重调用方显式传入的 `id_slot`，不得覆写 `/rerank` 的独立槽位。

#### Scenario: 显式 `id_slot=1` 不被默认槽位覆写
- **WHEN** 请求体已显式携带 `id_slot: 1`
- **THEN** `_inject_slot` 保持 `id_slot == 1` 原值不变，避免 `/rerank` 与 `/predict` 共用槽位互相驱逐
