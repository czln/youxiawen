# personal-corpus Specification

## Purpose

从本机 AI 工具对话记录中抽取用户本人手打的文本，经过清洗与脱敏，形成可复现的私有语料与续写评测用例集，供模型选型和回归评测使用。

## Requirements

### Requirement: 多来源抽取用户本人输入
系统 SHALL 从 Codex 会话日志与 `history.jsonl`、OpenCode 数据库、Antigravity 主对话 transcript 中只抽取用户本人发出的消息文本，并为每条记录保留来源工具、会话标识与时间戳。系统 MUST NOT 抽取助手回复、工具输出、推理内容或子代理收到的提示。

#### Scenario: 只保留用户消息
- **WHEN** 对包含用户消息、助手回复和工具调用的会话运行抽取
- **THEN** 输出语料只包含用户消息，每条记录带有 source、session、timestamp 字段

#### Scenario: 排除子代理与自动注入
- **WHEN** Antigravity transcript 来自子代理会话，或 Codex 消息是自动生成的审批转录
- **THEN** 该消息不进入语料

#### Scenario: 来源缺失
- **WHEN** 某个来源的路径不存在或无法解析
- **THEN** 抽取继续处理其他来源，并在摘要中报告该来源记录数为 0 及原因

### Requirement: 过滤非手打内容
系统 SHALL 剔除或截断明显不是用户手打的内容，包括系统或元数据标签块、粘贴的大段日志/代码/堆栈、超长粘贴文本，并对完全重复的消息去重。

#### Scenario: 剔除标签与元数据
- **WHEN** 消息中包含 `<ADDITIONAL_METADATA>`、`<USER_SETTINGS_CHANGE>` 等标签块
- **THEN** 标签块被移除，只保留用户正文

#### Scenario: 剔除粘贴的代码块
- **WHEN** 消息中包含 Markdown 代码围栏或多行日志
- **THEN** 这些片段不参与用例生成

#### Scenario: 去重
- **WHEN** 同一文本在多个来源或会话中出现多次
- **THEN** 语料中只保留一条

### Requirement: 写盘前脱敏
系统 MUST 在任何语料写入磁盘前，对 API 密钥（如 `sk-` 前缀与常见 token 格式）、中国居民身份证号、银行卡号、手机号和邮箱地址做替换或丢弃。原始敏感值 MUST NOT 出现在任何输出文件中。

#### Scenario: 替换敏感信息
- **WHEN** 消息中包含 `sk-` 开头的密钥或 11 位手机号
- **THEN** 输出中对应片段被替换为类型占位符（如 `<KEY>`、`<PHONE>`），原值不出现在任何文件中

#### Scenario: 脱敏统计
- **WHEN** 抽取完成
- **THEN** 摘要报告各类敏感信息的命中次数，但不包含原值

### Requirement: 私有产物隔离
系统 SHALL 把语料、用例与逐例结果只写入被 git 忽略的本地目录，且 MUST NOT 发起任何网络请求上传这些数据。

#### Scenario: 不进入版本库
- **WHEN** 生成语料与用例后执行 `git status`
- **THEN** 这些文件不出现在待提交列表中

### Requirement: 生成续写评测用例
系统 SHALL 从清洗后的语料生成续写用例，每个用例包含：来源与场景标签、同一会话中此前的上文（可为空）、句首起头（2 字及以上）、真实后文（截止到句末标点或长度上限）。起头切点 SHALL 覆盖多种长度。

#### Scenario: 用例结构
- **WHEN** 对一条包含多句话的消息生成用例
- **THEN** 每个用例的 起头+后文 等于原文中一段连续文本，并带有上文与标签字段

#### Scenario: 过短句子跳过
- **WHEN** 句子去掉起头后剩余不足 2 个字符
- **THEN** 该切点不生成用例

### Requirement: 可复现的数据划分
系统 SHALL 按消息时间把用例划分为 dev 与 test 两部分，同一会话的用例 MUST 落在同一部分；在相同输入与随机种子下，重复生成 SHALL 得到相同的用例集。

#### Scenario: 会话不跨集合
- **WHEN** 检查 dev 与 test 中的会话标识
- **THEN** 两者没有交集

#### Scenario: 重复生成一致
- **WHEN** 用相同参数生成两次用例
- **THEN** 两次输出的用例文件内容相同

### Requirement: 按词边界生成续写评测用例
系统 SHALL 支持使用中文词库（优先加载本机词典并与内置常用词表合并，在外部词典缺失时仍可独立运行）通过正向最大匹配对句子分词，并在句首与分句首按词边界生成续写评测用例。词边界模式生成的起头 MUST 至少包含 2 个字符和 1 个汉字，且 MUST NOT 在连续的 ASCII 字母或数字序列中间切分。词边界用例集的 dev 与 test 划分 MUST 复用与字符切点用例集完全一致的会话归属，且默认字符切点模式生成的既有文件字节内容与哈希 MUST 保持不变。

#### Scenario: 词边界切点对齐词尾
- **WHEN** 在词边界模式下对中文或中英混排句子生成用例
- **THEN** 句首与逗号等分句后的起头均停在分词边界（首词为单字时合并前两词以满足至少 2 字要求），起头加真实后文等于原句中的连续片段，且连续英文标识符或数字不会被截断

#### Scenario: 外部词典缺失时回退内置词表
- **WHEN** 本机未安装外部输入法词典文件或指定路径不存在
- **THEN** 分词器自动使用内置常用中文词表完成正向最大匹配分词，用例生成照常成功

#### Scenario: 与字符切点用例保持一致的会话划分且不改动基线产物
- **WHEN** 对同一语料分别运行默认字符切点模式与词边界模式
- **THEN** 默认字符切点输出的 `dev.jsonl` 与 `test.jsonl` 哈希保持不变，词边界输出的 `dev_word.jsonl` 与 `test_word.jsonl` 会话集合互不重叠且与字符切点集的 dev/test 会话划分一致

### Requirement: 统一凭据字段与分组手机号脱敏规则
离线 `redact()` 与在线 `find_sensitive_leaks()` MUST 共用统一编译规则，覆盖引号/无引号凭据字段（如 `{"password":"..."}`）、中文凭据表达式以及采用一致分隔符（`-`、空格、无分隔及 `+86`）的大陆 11 位手机号，且不得误伤普通日期、版本号、IP 或非手机编号。运行日志目录与日志文件 MUST 以仅本人可读写权限（`0600`）创建。

#### Scenario: 引号密码与分组手机号被在线与离线规则同步拦截
- **WHEN** 输入包含 `{"password":"..."}`、`138-0000-0000` 或 `138 0000 0000`
- **THEN** `/record` 返回 `recorded: false` 且 `redact()` 将其掩码，零明文落盘；`2026-12-20`、`PR-1234-5678` 等负对照不被误拦

### Requirement: 统一凭据正则注册表（含 `token`、引号空格值与 `Bearer`）
离线 `redact()` 与在线 `find_sensitive_leaks()` MUST 共用 `corpus_extract.py` 中同一套编译正则，覆盖 `password`/`passwd`/`pwd`/`secret`/`token`/各类 `*_key`、`*_token` 及 CamelCase/PascalCase 复合键（词边界），以及中文 `密码`/`口令`/`密钥`/`秘钥`/`令牌`（支持 `是`/`为`/`[:：=]` 两侧可选空格与引号/无引号值）。无引号敏感值 MUST 支持含 `!`、`?` 的字符而不提前截断；`Bearer`、JWT、PEM、Luhn 银行卡、身份证、手机号、邮箱与 IP 均须命中，同时 MUST 保留 `max_token`、`maxTokens`、`num_tokens` 与 `"密码是什么"` 等负对照不误报。

#### Scenario: 带空格引号密码与 Bearer 令牌被完整掩码
- **WHEN** 文本包含 `{"password":"Hello123 Piano9_Dummy"}`、`token：DemoPass42`、`密码是123` 或 `Bearer Piano9_Dummy`
- **THEN** 在线检测命中且离线 `redact()` 完整掩码敏感值，不遗留任何明文尾部；`"密码是什么"` 不触发误报

#### Scenario: 中文连接词引号值、驼峰字段与含标点值被同步拦截
- **WHEN** 文本包含 `密码是"Piano9_Dummy"`、`{"accessToken":"Piano9_Dummy"}`、`clientSecret`、`refreshToken` 或 `password=ab!HiddenPart42!`
- **THEN** 在线检测与离线 `redact()` 均命中并完整掩码，清理与重启后跨应用不复现；`max_token`、`maxTokens` 与 `num_tokens` 不触发误报
