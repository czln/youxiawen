# ai-inference-daemon Specification

## Purpose

在本机回环地址上提供常驻的 AI 续写推理与实时个人记忆守护服务，通过 LaunchAgent 管理生命周期，并在持久化用户新输入前严格拦截敏感信息以保障隐私安全。

## Requirements

### Requirement: 仅回环地址绑定与受控推理托管
本地 AI 守护进程及其托管的 `llama-server` 推理子进程 MUST 仅绑定回环地址 `127.0.0.1`（默认守护端口 `18181`、推理端口 `18180`），MUST NOT 监听 `0.0.0.0`、`*` 或对外网卡。守护进程 SHALL 串行化 GPU 推理调用并丢弃已被更新 `req_id` 取代的过期请求。

#### Scenario: 健康检查与仅本机监听
- **WHEN** 守护进程通过控制脚本启动并完成模型加载
- **THEN** `GET http://127.0.0.1:18181/health` 返回 `status: "ok"` 与 `ready: true`，且 `18180`、`18181` 端口仅绑定在 `127.0.0.1`

#### Scenario: 过期预测请求被跳过
- **WHEN** 队列中存在 `req_id` 小于最新到达请求 `req_id` 的挂起预测任务
- **THEN** 守护进程直接跳过该过期请求，优先计算最新 `req_id` 以保证交互响应延迟

### Requirement: 预测接口集成个人记忆与词边界首词切分
`POST /predict` SHALL 结合 `PersonalMemory` 与 `CompletionDecoder`（启用 Token Healing、多候选解码与个人 n-gram 重排）生成候选续写，使用请求参数 `threshold`（缺失时取默认值）对组合置信度得分做门控，并使用中文词库分词计算 `first_word`，返回 `show`、`text`、`first_word`、`score`、`latency_ms` 与 `req_id`。守护进程 SHALL 根据 macOS 应用 bundle ID 映射友好的应用名称用于提示构造与来源匹配，并 SHALL 向后兼容支持：
- 可选 `history` 字段（最多 `4` 条当前应用最近已发送消息），注入个人记忆检索与提示上下文；
- 最多 `600` 个字符的 `in_msg` 前文输入。

#### Scenario: 按阈值门控并返回首词
- **WHEN** 客户端提交包含 `app`、`session`、`in_msg`、`prefix`、`threshold` 与 `req_id` 的预测请求
- **THEN** 守护进程返回结构化 JSON；当且仅当校准组合得分达到或超过 `threshold` 且预测非空时 `show` 为 `true`，并附带用于 `Shift+Tab` 的 `first_word`

#### Scenario: 多轮 history 注入个人记忆与提示
- **WHEN** 请求携带非空 `history` 列表且 `prefix` 很短或为空
- **THEN** 守护进程将 `history` 传入 `PersonalMemory` 与提示构造函数，利用跨轮次对话主题提升续写相关性

### Requirement: 零泄漏的实时输入记录与即时 L1 记忆更新
`POST /record` 在将文本写入磁盘或加入内存索引前，MUST 使用敏感信息检测规则检查密钥（如 `sk-`）、密码、身份证号、银行卡号、手机号、IP 地址、邮箱等模式。一旦命中任何敏感模式，系统 MUST 在内存中直接丢弃该记录并返回 `recorded: false` 且原因标识为 `sensitive_dropped`，绝不得写入磁盘或日志。未命中的正常句子 SHALL 以 `0600` 权限追加保存至 `~/Library/Application Support/BlueRowsIME/ai_history.jsonl`，并即时增量更新内存 `PersonalMemory`，使新术语在下一句即可被检索。

#### Scenario: 敏感信息在内存中被拦截且不落盘
- **WHEN** 向 `POST /record` 提交包含 `sk-` 密钥、11 位手机号或明文密码的文本
- **THEN** 接口返回 `recorded: false`（`reason: "sensitive_dropped"`），且 `ai_history.jsonl` 中不包含任何相关痕迹

#### Scenario: 正常句子即时进入 L1 个人记忆
- **WHEN** 向 `POST /record` 提交不含敏感信息的正常句子
- **THEN** 记录以 `0600` 权限落盘并立即加入内存 `PersonalMemory`，随后针对相关主题的 `/predict` 即可检索到该句

### Requirement: LaunchAgent 生命周期管理
项目 SHALL 提供控制脚本 `tools/ime_ctl.sh`，支持 `start`、`stop`、`restart`、`status` 与 `logs` 子命令，通过用户级 LaunchAgent（`~/Library/LaunchAgents/local.inputmethod.BlueRows.ai.plist`，注入 `/opt/homebrew/bin` 到 `PATH`）托管守护进程生命周期，并将运行日志输出至 `~/Library/Application Support/BlueRowsIME/ai_daemon.log`。

#### Scenario: 一键启停与状态查询
- **WHEN** 用户执行 `tools/ime_ctl.sh start` 后执行 `tools/ime_ctl.sh status`
- **THEN** LaunchAgent 在本机 GUI 会话中启动并报告运行状态及 `/health` 就绪信息

### Requirement: 拼音组合阶段预测与投机预取缓存
当 `POST /predict` 携带可选 `composing` 字段（包含 `pinyin`、`preview` 与 `candidates`，且 `pinyin` 长度 ≥ 2）时，守护进程 SHALL 基于 `rime_ice` 拼音词库（含内置常用字兜底表）支持全拼、不完全尾音节与声母简拼前缀匹配，结合模型在 `prefix` 处的首步概率分布与 Rime 候选词选出最贴合语境的中文词头并继续展开后续续写。响应 SHALL 额外返回 `replace_composing: true` 与 `matched_head`；`first_word` MUST 至少覆盖 `matched_head`。守护进程 SHALL 将词头之后的续写结果预热写入 30s LRU 缓存，以便用户上屏该词头后的下一次 `/predict` 毫秒级命中。

#### Scenario: 支持全拼、半拼与声母简拼匹配
- **WHEN** 请求包含 `composing` 且 `pinyin` 为全拼（如 `"women"`）、不完全尾音节（如 `"bal"`）或声母简拼（如 `"brz"`）
- **THEN** 拼音匹配器正确识别候选汉字前缀是否与当前拼音一致，并支持在 `prefix` 为空（句首）时直接预测中文词头与后续内容

#### Scenario: 仅在带来有效增量时展示组合灰字
- **WHEN** 模型对当前 `composing` 的预测结果达到阈值且相较于 Rime 当前高亮词具有有效续写增量（或解析出多字简拼短语）
- **THEN** 响应返回 `show: true`、`replace_composing: true`、`matched_head` 及从组合起点开始的完整中文 `text`

#### Scenario: 投机预取预热后续上屏缓存
- **WHEN** 组合阶段预测完成并解析出 `matched_head` 与后续续写
- **THEN** 后续续写被写入守护进程 30s LRU 缓存，紧接着提交 `prefix + matched_head` 的 `/predict` 请求可直接命中缓存并在数毫秒内返回

### Requirement: 实时上下文同音候选词重排接口
守护进程 SHALL 提供仅绑定本机回环地址的 `POST /rerank` 接口，接收 `app`、`session`、`history`、`in_msg`、`prefix`、`pinyin`、`candidates` 与 `req_id`，并返回 `changed`、`order`、`candidates`、`top_score`、`latency_ms` 与 `req_id`。`order` MUST 始终为原始候选下标的有效排列，且过期请求追踪 MUST 与 `/predict` 独立（互不取消）。

#### Scenario: 等长纯汉字竞争组内根据语境提升正确同音词
- **WHEN** 请求携带上下文（如技术报错、跨边界拆字或个人历史记忆）与多个同音候选词
- **THEN** 接口仅在同长度纯汉字竞争组内融合单 token、BPE 多 token、跨边界 1–2 字 Token Healing 与 L1/L2 个人记忆打分，显著占优时提升目标候选至首位，并保持非竞争槽位原位不变

#### Scenario: 共享首步概率缓存加速连续击键
- **WHEN** 同一 `prefix` 下连续发送多键拼音的 `/rerank` 或 `/predict` 请求
- **THEN** 系统在获取 GPU 锁前命中 30s TTL 的 `_step1_cache`（并在 `/record` 写入新历史时清空），将同前缀后续查询延迟降至 `< 2ms` 量级

#### Scenario: 空上下文与保守提权门槛保护肌肉记忆
- **WHEN** `prefix`、`in_msg` 与 `history` 均为空（剥离列表标记后），或候选分差未达到显著提权门槛
- **THEN** 接口返回 `changed: false` 且保持 Rime 原始候选顺序不变

#### Scenario: 离线同音词基准验证收益与零回归
- **WHEN** 对实时守护进程运行零 PII 的离线同音词评测集
- **THEN** 输出包含重排前后 Top-1 准确率、肌肉记忆负对照回退率及首探/缓存 p50/p95 延迟的公开报告

### Requirement: 无锁双模式代码标识符补全与汉语拼音零劫持仲裁
`POST /predict` SHALL 在不获取 `_gpu_lock` 的前提下执行 `IdentifierIndex` 补全：
- 在直打 ASCII / 非组合态下，对长度 `>= 2` 的尾部 ASCII 片段执行精确大小写前缀匹配，施加完整标识符守卫，并返回剩余后缀与按 `.`/`/` 分段的 `first_word`；
- 在中文组合态下，保留原始 `pinyin` 与 `converted_prefix`，仅在满足代码特征、汉语声韵不可能或模糊小写且命中活跃上下文且 Rime 预览非合法词典汉字词时触发，严禁劫持正常汉语拼音；命中或普通中文预测均 MUST 保留并回传 `converted_prefix`。

#### Scenario: 中文组合态免切 Shift 补全标识符并保留已转汉字
- **WHEN** 组合态 `converted_prefix="修改了"`、`pinyin="squ"` 且上下文存在 `SquirrelInputController`
- **THEN** 守护进程无锁在 `< 3ms` 内返回 `show: true`、`replace_composing: true`、`text: "修改了SquirrelInputController"`

#### Scenario: 直打 ASCII 返回分段 first_word
- **WHEN** 上下文存在 `ime/AICompletionClient.swift` 且 `prefix` 末尾为 `"ime/AICompletion"`
- **THEN** 接口返回 `show: true`、`text: "Client.swift"` 与 `first_word: "Client"`

#### Scenario: 正常汉语拼音零劫持与密钥零泄漏
- **WHEN** 用户输入合法汉语拼音且 Rime 预览为常用汉字词（如 `"的"`、`"是"`、`"我们"`、`"测试"`、`"代码"`），或上下文包含 `sk-` 密钥片段
- **THEN** 系统绝不返回英文代码标识符覆盖拼音，也绝不补全任何密钥字符串

### Requirement: 内存压缩、双槽位 KV 固定、长连接与空闲自动卸载
本地 AI 守护进程 SHALL 使用无损紧凑词库（`CompactWordSet`）与紧凑词表索引（`VocabIndex`）降低常驻内存；SHALL 以双槽位 `-np 2 -c 2048 -t 2` 启动 `llama-server`，将 `/predict` 与 `/rerank` 分别固定到 `id_slot=0` 与 `id_slot=1` 以避免 KV 缓存互相驱逐，并启用受限 `top_k` 采样与 `n_predict=10`。守护进程与推理服务双向 HTTP 通信 SHALL 支持 HTTP/1.1 Keep-Alive 长连接复用。守护进程 SHALL 支持 `--model auto` 硬件内存分级及 `--idle-unload-sec`（默认 `900s`）空闲自动卸载模型与异步按需唤醒（卸载期间仍可响应无锁标识符补全）。

#### Scenario: 双槽位隔离避免重排与预测互相驱逐 KV
- **WHEN** 用户在拼音输入期间交替触发 `/rerank` 与 `/predict`
- **THEN** 两者分别命中独立 KV 槽位（`id_slot=1` 与 `id_slot=0`），不触发跨任务全量 prefill 抖动

#### Scenario: 空闲超时后释放模型内存，恢复输入时异步唤醒
- **WHEN** 超过 `--idle-unload-sec` 无 `/predict` 或 `/rerank` 请求到达
- **THEN** 守护进程优雅停止 `llama-server` 释放统一内存；新请求到达时立即异步唤醒模型并优雅返回，无锁标识符补全照常可用

### Requirement: 句中后文 `suffix` 支持、瞬态脱敏与双向同音词重排
`POST /predict` 与 `POST /rerank` SHALL 向后兼容接受可选 `suffix` 字段（上限 `300` 字符，拆分为同行 `line_suffix` 与多行 `full_suffix`），送入模型前 MUST 在内存中脱敏瞬态密钥与 10 位以上十六进制哈希，并纳入缓存键。在 `POST /rerank` 中，仅当 `prefix`、`in_msg`、`history` 与剥离列表标记后的 `line_suffix` 均为空时才按零上下文跳过；当 `line_suffix` 非空时，系统 SHALL 在独立槽位执行单步 FIM 双向探测并叠加右边界 L2 n-gram 衔接加分。

#### Scenario: 句中与行首空前缀利用后文完成同音词重排
- **WHEN** 请求携带 `suffix`（如 `"请认真|检查每一行代码"` 配 `[的,地,得]`，或空前缀 `"|堆栈报错"` 配 `[查看,茶看]`）
- **THEN** 守护进程不按空上下文跳过，而是基于左右双向上下文单步 FIM 与右边界 n-gram 评分正确提升目标候选至首位

#### Scenario: 省略 `suffix` 或传空串保持完全向后兼容
- **WHEN** `/predict` 或 `/rerank` 未携带 `suffix` 或传入空字符串
- **THEN** 提示构造、缓存键与返回结果与引入 `suffix` 前完全一致

### Requirement: 组合态贯通后文 `suffix` 与两字有效补全放行
`_predict_composing` MUST 将 `suffix` 同时传递至 `case`、`rollout_case` 与 `step1_key`；当同行 `line_suffix` 非空且模型具备 FIM 特殊 token ID 时，组合态 `step1` 探测 SHALL 使用原生 FIM token 序列同时观察左右上下文。当候选解析出的 `full_text` 长度 `>= 2` 且不同于 `eff_preview` 时，系统 SHALL 允许返回该组合灰字建议。

#### Scenario: 句中组合态输入 `ri` 或 `riz` 均能命中上下文词
- **WHEN** `prefix="这次演练结束后，把"`、`suffix="归档后再检查校验值"` 且组合态输入 `pinyin="ri"`（预览 `"日"`）或 `pinyin="riz"`（预览 `"日z"`）
- **THEN** 守护进程通过 FIM `step1` 与间隔记忆正确返回 `show: true` 及 `text: "日志"`

### Requirement: 句中单词闭环确认展示与 `/rerank` 独立槽位固定
在组合态且同行 `line_suffix` 非空时，`_predict_composing` SHALL 将句中缺口闭合信号（`bridged_mid_sentence`）纳入有效展示判断，使完整输入单个缺口词拼音（如 `rizh`/`rizhi` 对应 `"日志"`）时仍可展示确认灰字；行尾模式（`line_suffix` 为空）与无关句中词 MUST 保持既有抑制规则不变。`/rerank` MUST 固定使用 `id_slot=1` 以隔离 `/predict`（`id_slot=0`）。

#### Scenario: 句中 `ri`/`riz`/`rizh`/`rizhi` 全阶段展示确认灰字
- **WHEN** `prefix="这次演练结束后，把"`、`suffix="归档后再检查校验值"` 且组合输入 `ri`/`riz`/`rizh`/`rizhi`
- **THEN** 守护进程均返回 `show: true` 与 `text: "日志"`，而无关词（如 `xigua`/`西瓜`）仍返回 `show: false`

### Requirement: 句中单词 FIM 与 L1 桥接闭环置信度校准
在组合态、同行 `line_suffix` 非空且无额外后文展开（`not cont_text`）时，仅当命中因果 L1 精确桥接（`mem_bridged`，`score = max(score, 0.68)`），或**真正执行了双向 FIM 输入（`used_bidirectional_fim == true`）**且满足整词 `full_word_fim_prob >= 0.20`（严格排除仅匹配 1 字前缀的部分 token，`score = max(score, min(1.0, 0.50 + 0.60 * full_word_fim_prob))`）/`dec_bridged`/`fim_close_prob >= 0.25` 时，`_predict_composing` SHALL 应用单字/单词闭环置信度提权；未启用双向 FIM 或仅含单字前缀概率时 MUST NOT 提权。无关句中词与行尾模式 MUST 保持既有抑制规则不变。

#### Scenario: 闭环确认词在 strict 预设下仍可展示而无关词保持抑制
- **WHEN** `prefix="这次演练结束后，把"`、`suffix="归档后再检查校验值"` 且组合输入 `riz`/`rizh`/`rizhi` 与无关词 `xigua`
- **THEN** `riz`/`rizh`/`rizhi` 得分 `>= 0.62`（整词 `0.30` 时 `>= 0.68`）稳定展示 `"日志"`，而 `xigua` 得分 `< 0.20` 保持 `show: false`

#### Scenario: 仅整词双向 FIM 或 L1 桥接可获提权而单字前缀不得误提权
- **WHEN** 启用双向 FIM 且整词 `full_word_fim_prob == 0.30` 时，`riz`/`rizh`/`rizhi` 得分 `>= 0.68`（`0.20` 时 `>= 0.62`）；当仅 1 字前缀 `"日"` 概率高或未执行双向 FIM 时不触发提权
- **THEN** 闭环确认词在 `strict=0.45` 下稳定展示，单字前缀误匹配与无关词（如 `xigua`）保持抑制

### Requirement: `/record` 确认协议、请求历史净化与共享启动状态
`POST /record` SHALL 接收可选 `full_paragraph` 与 `record_seq`，在截断前同时检查 `text` 与 `full_paragraph` 的敏感信息；命中时丢弃并返回 `recorded: false, reason: "sensitive_dropped", allow_history: false`，否则返回 `allow_history: true`（均回传 `record_seq`）。`/predict` 与 `/rerank` MUST 过滤 `history` 中的敏感条目并净化 `in_msg`/`prefix` 后再进入标识符索引、提示构造与缓存键。`/record` 磁盘写入与内存索引锁 MUST 解耦并支持增量更新。冷启动与空闲唤醒 MUST 共享单一启动状态，避免并发请求杀掉正在启动的 `llama-server`。

#### Scenario: 被拒收敏感文本绝不通过 `history` 回流
- **WHEN** `POST /record` 返回 `allow_history: false`，或某条请求携带含密码/手机号的 `history`
- **THEN** 敏感条目被丢弃，不进入标识符索引、提示或后续预测结果

#### Scenario: 并发冷启动请求不重复重启推理进程
- **WHEN** `llama-server` 正在启动中并收到并发 `/predict` 或 `/rerank`
- **THEN** 守护进程不杀死或重启现有进程，无锁标识符补全照常可用

#### Scenario: 无记忆高置信度句中单字闭环达到 strict 门槛
- **WHEN** 无 L1 历史、同行 `line_suffix` 非空、`not cont_text`，且满足 `used_bidirectional_fim == true` 与整词 `full_word_fim_prob >= 0.20`（严格排除仅匹配 1 字前缀的部分 token）
- **THEN** `_predict_composing` 应用统一闭环下限使置信度 `>= 0.62`（`0.30` 时 `>= 0.68`），同时保持单字前缀误匹配、弱候选与无关词按预期抑制

### Requirement: 段落原子 `/record`、启动敏感复检与并发缓存版本隔离
`POST /record` SHALL 支持可选 `sentences` 列表并在落盘前对 `full_paragraph`、`text` 与 `sentences` 全部条目做敏感检查（任一命中即整批丢弃并返回 `allow_history: false`）。守护进程启动加载种子语料与历史文件时 MUST 复检跳过敏感行并延续最大 `live-XXXXXX` 序号，并提供 `--scrub-history <jsonl>` 原子 `0600` 清理模式。所有入口（`history`、`session_history`、`in_msg`、`prefix`、`suffix`）MUST fail-closed 净化（脱敏后仍命中则丢弃）。乱序 `PersonalMemory` 重建发布前 MUST 合并并发新写入，`_cache_key` MUST 包含 `_mem_version`。`CompletionDecoder` SHALL 在 `_ready_lock` 外构造，且冷启动/唤醒期间无锁标识符补全 MUST 不被阻塞。

#### Scenario: 段落中任一句含敏感信息则整批拒收
- **WHEN** `POST /record` 传入的 `sentences` 或 `full_paragraph` 中任一项包含敏感值
- **THEN** 整批记录被丢弃并返回 `recorded: false, allow_history: false`，磁盘与内存均零写入

#### Scenario: 并发 `/record` 与重建不丢数据且旧缓存不串味
- **WHEN** 在 `PersonalMemory` 重建期间并发写入新记录
- **THEN** 新记录在发布时被完整保留且 `_mem_version` 递增使旧预测缓存失效

### Requirement: 整段先脱敏后切片与 fail-closed 上下文净化
守护进程对 `in_msg`、`prefix`、`suffix` 及 `history` 执行 fail-closed 净化时，MUST 先对完整原始多行文本调用 `ce.redact()` 与十六进制掩码，再按需分行或截断（如 `suffix[:300]`、`in_msg[-600:]`）。切片后 MUST NOT 遗留半截占位符（如 `<SEC`），无法安全判定敏感值边界时 MUST 放弃对应上下文。

#### Scenario: 跨行 JSON 键值与含感叹号凭据在上下文字段中均不泄露
- **WHEN** 文本为跨行 `{"password":\n  "Piano9_Dummy"}` 或 `password=Demo!HiddenPart42!` 并作为 `in_msg`、`suffix` 或离线语料输入
- **THEN** 整段先完整脱敏后切片，记录、前文、后文、标识符索引与模型输入均不回显 `Piano9_Dummy` 或 `HiddenPart42`

### Requirement: 统一 `/record` 字节预算与 `413` 错误响应
守护进程 SHALL 统一 `/record` 上限为 `MAX_RECORD_UTF16 = 4096` 与 `MAX_RECORD_BODY_BYTES = 65536`（64 KiB）。请求体超过字节上限时，接口 MUST 返回 HTTP `413` 及明确错误类型 `payload_too_large`，不得返回模糊的 `400 invalid_json`，也不得截掉段首内容。

#### Scenario: 超长中文请求体返回明确 `413` 而不是 `400 invalid_json`
- **WHEN** `POST /record` 请求体大于 `65536` 字节
- **THEN** 服务端返回 HTTP `413` 与 `error: "payload_too_large"`，且不截断写入

### Requirement: 历史清理独立锁文件、残余排空与落盘后去重
`scrub_history_file` 与并发 `/record` 写入 MUST 共用独立于被替换文件的同级锁文件 `.{path.name}.lock`（权限 `0600`，结合 `fcntl.flock` 与进程内每路径 `RLock`），并在 `os.replace(tmp, path)` 前后排空残留 inode 写入，防止清理替换丢失并发记录。`/record` MUST 仅在完整写入磁盘（校验无短写）成功后才提交去重状态，失败重试不得被误判为重复。

#### Scenario: 清理替换与并发写入不丢失正常记录
- **WHEN** 离线清理读取历史文件后、`os.replace` 前，服务并发追加第二条正常记录
- **THEN** 同级锁与残留排空确保重启后两条正常记录均完整保留

#### Scenario: 写盘失败后重试不被误判为重复
- **WHEN** 首次 `/record` 写盘因空间不足或短写失败，恢复后再次提交同一句子
- **THEN** 重试请求通过去重检查并成功写入记录

### Requirement: `/rerank` 未就绪显式标记
当 `POST /rerank` 处于模型未初始化或未就绪状态时，响应 MUST 显式携带未就绪状态标记（同时允许客户端保留原始候选顺序降级），避免调用方将未执行重排的响应误判为成功评估。

#### Scenario: 未初始化的 `rerank` 显式标记未就绪
- **WHEN** 模型尚未就绪时调用 `POST /rerank`
- **THEN** 响应显式标记未就绪状态（同时保留有效原始候选排列供客户端降级使用）

### Requirement: 首步缓存区分输入模式与句中闭环分数单调下限
`_predict_composing` MUST 在构造 `step1_key` 前确定 `used_bidirectional_fim`，并将输入模式（`"fim1"`/`"fim0"`）纳入缓存键，防止双向模式复用单向概率。句中闭环提权下限 MUST 独立计算再取最大值（满足 `dec_bridged` 或 `fim_close_prob >= 0.25` 时至少为 `0.62`），保证最终分数随整词概率单调不降。

#### Scenario: 单向与双向 FIM 探测不共用 `step1_key`
- **WHEN** 同一 `prefix` 与 `pinyin` 先在单向模式下缓存 `step1` 概率，随后双向 FIM 恢复可用
- **THEN** 缓存键因 `fim_mode` 不同而重新查询双向概率，不复用旧单向分数

#### Scenario: 明确闭合证据下分数随整词概率单调不降
- **WHEN** 固定双向 FIM 且 `fim_close_prob == 0.25`，整词概率依次为 `0.09`、`0.10`、`0.15`、`0.20`
- **THEN** 最终分数在全部档位均不低于 `0.62` 且单调不降

### Requirement: 拼音组合态续写拼接守门与投机缓存一致
在 `DaemonState._predict_composing` 中，系统 MUST 防止低置信度后续续写（`cont_text`）搭高置信度词头（`best_head`）的便车。当 `best_head` 自身已构成有效补全（如纠偏/简拼展开或句中闭合）且 `cont_text` 无 L1 记忆支撑、未达续写置信门槛时，系统 SHALL 丢弃 `cont_text` 并仅返回洁净 `best_head`。当 `best_head` 仅重复 Rime 首选预览时，系统 SHALL 要求 `cont_text` 自身达到续写置信门槛（或获 L1 支撑）方可展示。投机预取缓存写入 MUST 与最终保留的 `cont_text` 保持一致。

#### Scenario: 词头有效但后续尾巴置信度不足时仅保留词头
- **WHEN** `best_head` 自身已构成有效纠偏、简拼展开或句中闭合，而后续 `cont_text` 置信度不足且无 L1 记忆支撑
- **THEN** `_predict_composing` 丢弃 `cont_text`，仅返回洁净的 `best_head` 作为组合灰字建议

#### Scenario: 词头重复预览且后续尾巴置信度不足时抑制展示
- **WHEN** `best_head` 与 Rime 当前高亮预览完全一致，且 `cont_text` 未达续写置信门槛亦无 L1 记忆支撑
- **THEN** `_predict_composing` 返回不展示（`show: false`），不向用户展示弱猜测尾巴

#### Scenario: 单字词头和单字补全共同达到两字门槛
- **WHEN** 预览「打」，模型高置信续出「开」，下一步「文件」的概率跌破门槛
- **THEN** 组合态和普通续写都保留「打开」。只提交「打」时，预热结果只补「开」

### Requirement: 采纳后的预测与最终展示内容一致
服务 SHALL 仅用最终保留的建议预热其严格前缀对应的余文。过期请求 MUST 在写入预测缓存前丢弃。整段采纳后 SHALL 按更新的上下文评估下一段。

#### Scenario: 完整采纳共同短语
- **WHEN** 组合态只保留「复现一下」，用户接受整段，历史对后续动作仍有分歧
- **THEN** 缓存不带回被舍弃的后文，下一次预测允许不展示

### Requirement: 行尾简拼跨词元匹配与同会话消歧
对至少三个字母的行尾简拼，若 Rime 读法缺少完整词头证据，服务 SHALL 允许以模型已经给出的开头继续解码。展示和预热前 MUST 核对合并后的结果能消费全部拼音。不得额外调用模型来穷举拼音分支。全拼、短拼音和有同一行右文的插入保持各自的判断逻辑。

#### Scenario: 词头跨越模型词元
- **WHEN** 输入 `cxq`，模型先给出「重新」，后续给出「启动输入法」
- **THEN** 整段为「重新启动输入法」，`matched_head` 为「重新启」。词表识别出「启动」时，Shift+Tab 可采纳到「重新启动」。若后续为「安装输入法」则不符合第三个字母，不展示也不写入预热缓存

#### Scenario: 同一会话近期已有多条一致证据
- **WHEN** 当前会话在请求开始前已经记录两条相同前文和相同拼音读法的消息，近期历史因提示去重未进入检索示例
- **THEN** 仅采纳与用户已输入拼音对应的词头证据，后续继续独立检索和解码。若有另一个同拼音词头，或只有客户端提供的历史，则不启用该补充证据
