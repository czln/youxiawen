# 短语连写评测

在项目根目录运行下列工具。它们只输出汇总 JSON，不监听键盘。选用哪一项取决于想回答的问题。

| 问题 | 方法 | 限制 |
|---|---|---|
| 建议能否连续采纳？ | 用本地词边界切点回放两段 | 净补字数按一次 Tab 扣一个字符，不等于实际少按的键 |
| 在固定的前文和输入节奏下能省几键？ | 用公开 Rime 和虚构任务模拟 | 假设愿意等到建议出现且只接受正确答案 |
| 实际打完同一段文字省了几键？ | 配对汇总两组匿名计数 | 需要同文试打，包含误采纳和修正 |

## 回放两段建议

先按[本地评测说明](README.md)准备 UTF-8 语料、GGUF 模型和 PATH 中的 `llama-server`。可用虚构数据。评测程序不会提取聊天记录、下载模型或调用正在运行的输入法。

```sh
python3 -B tools/make_cases.py --mode word
python3 -B tools/eval_phrase_chaining.py --out results/phrase-dev.json
```

默认读取 `data/cases/dev_word.jsonl`、`data/corpus.jsonl` 和 `models/Qwen3-1.7B-Base.Q4_K_M.gguf`。可用 `--cases`、`--corpus`、`--model` 指定其他本地文件。`--limit 100` 只取前 100 个切点，默认回放全部。默认均衡档阈值为 0.20。比较两个版本时请固定输入、模型、词表和阈值，仅在开发集调整参数。

程序在本机临时端口启动专用推理进程，结束时关闭。每个切点重新检索历史并解码。只有首段整条等于参考后文的开头，且后文仍有剩余，才模拟按一次 Tab，将建议加入左侧上下文，重新检索并预测第二段。两次使用相同时间戳、原消息 ID 和展示门槛。

| 输出字段 | 含义 |
|---|---|
| `counts.n`、`shown`、`exact` | 全部切点、首段展示、首段整条匹配的次数 |
| `counts.len1`、`len2_6`、`len7_plus` | 已展示首段按字符数分组 |
| `metrics.hit2_rate`、`exact_prefix_rate`、`wrong_tail_mean` | 首段展示中，前两字匹配率、整条匹配率及从首个分歧处到建议末尾的平均字符数 |
| `counts.next_possible`、`next_shown`、`next_exact` | 符合二次预测条件、实际展示第二段、两段都整条匹配的次数 |
| `metrics.next_exact_given_possible`、`next_exact_given_shown`、`two_exact_per_case` | 两段都匹配的次数分别除以二次预测机会数、第二段展示数、全部切点数 |
| `counts.both_2_6_han_exact` | 两段都匹配，且每段各为 2–6 个汉字的次数 |
| `counts.net_chars_after_tab_cost` | 两段中整条匹配的字符总数减去模拟采纳次数，每次 Tab 折算一个字符成本 |
| `latency_ms.first`、`latency_ms.next` | 首段和第二段每次请求的检索与解码总耗时，含未展示请求，给出次数和 p50、p95 |

分母为零时比率为 `null`。仅凭单一参考后文无法计算真实采纳率、实际省键数或屏幕展示延迟。观察 `han_inside_word_proxy` 时，分母 `han_before_han` 仅含纯汉字建议、没有强记忆覆盖（置信度至少 0.45 且覆盖整条）、原生成下一字仍为汉字的情况。按词典最大匹配推断的词内截断还需人工抽样核实。

## 用公开词库模拟按键

在 macOS 上准备 Python 3.11+、Xcode 命令行工具、PATH 中的 `llama-server` 和本机 GGUF 模型。先按[构建说明](../README.md)执行 `python3 -B packaging/build.py` 生成独立安装器。只需构建产物，无需安装或切换输入法。回放本身不会下载依赖。

```sh
python3 -B tools/eval_key_savings.py --suite office --out results/office.json
python3 -B tools/eval_key_savings.py --suite daily --out results/daily.json
python3 -B tools/eval_key_savings.py --suite daily --start-typing --out results/daily-typing.json
```

默认使用 `models/Qwen3-1.7B-Base.Q4_K_M.gguf`，可用 `--model` 切换。探针核对安装器载荷与 librime 头文件，按白名单解包公开词典、引擎及输入方案。每条拼音序列在新的临时目录中运行，候选不会跨任务学习。AI 只读取公开词表和任务指定的虚构历史，不加载个人语料或历史文件。两侧均使用 Rime 原始候选顺序，关闭 AI 同音词重排的影响。

### 给定前文后比较相同的目标后文

[固定任务](key-savings-tasks.json)分为办公开发 18 条和日常生活 22 条。每条的目标为 `head + tail`，不计前文 `prefix` 的按键或字数。每种历史都重新创建推理状态。A 是前文接目标后文，B 是同一前文接另一种后文。

| 分组 | 预置消息 |
|---|---|
| `cold` | 空 |
| `stable` | A |
| `fork` | A、B、A、B |
| `reverse_fork` | B、A、B、A |

纯拼音尝试首段、后段分别用全拼或首字母简拼，再分别整段或分段上屏，共八种组合。先实际按空格。需要选词时，按当前页中与目标相同的候选数字键 1–9。只承认上屏文字完全相符且没有剩余编码的路径。按字母数加每段一次空格或选词，取其中最少按键。找不到可行路径时整次评测失败。没有穷举混拼、逐字输入、翻页或用户词典等方式。

默认在前文刚上屏时等一次建议。`--start-typing` 跳过这次等待。之后在相同拼音路径上输入首段开头最多三个音节，简拼每音节一个字母，达到两个字母才查询。送入真实的 Rime 预览和至多五个候选。每次只按一次 Tab 采纳完整目标或能以原成本以内回退的正确首段。采纳首段后用更新的上下文请求后段。若按普通拼音分段上屏，已对齐且仍有效的组合建议可以直接交接剩余文字。普通上屏不计为 Tab。

### 如何判断收益

看 `groups` 下各组的 `counts` 和 `metrics`。总表等权重复这四种情境，四次有三次的历史里出现过目标，不代表日常出现的频率。`requests` 是模型服务请求数，`shown` 是服务端允许显示的次数，`wrong` 是整条建议与剩余目标开头不符的次数。`second_tab_accepts` 仅统计连续两次 Tab 的第二次。按键成本和下文同文试打的计算公式相同。

回放没有模拟防抖、绘制延迟、失焦、撤销、改写或误按。错误建议被忽略，回退保证模拟净省键数不会为负。比较版本时请固定任务组、输入节奏、模型、词库和门槛。需要判断日常使用成本时，请使用同文试打的匿名计数。

## 汇总真实任务的匿名计数

分别为两个版本完成相同的输入任务。手工或由测试工具汇总，每个任务一行，基础格式包含下列四项非负整数。此模式不启动模型，也不收集按键内容。

```json
{"final_chars":100,"keystrokes":160,"tab_accepts":8,"corrected_within_2s":1}
```

`final_chars` 为最终文本字符数。`keystrokes` 包含拼音、选词、接受、删除和改写等实际按键。`tab_accepts` 为 Tab 整段采纳次数。一段被采纳后两秒内若退格或撤销影响到该段，`corrected_within_2s` 加一，每段最多计一次。首词采纳可单独分组。

```sh
python3 -B tools/eval_phrase_chaining.py --behavior data/typing-counts.jsonl
```

各任务求和后再计算每百字按键数 `keystrokes_per_100_chars` 与两秒内修正率 `correction_rate_2s`。上例分别为 160 和 0.125。

### 同文对照与净省键率

同一位测试者在相同键盘和词表设置下分别用纯拼音和 AI 完成同一组任务。纯拼音关闭 AI 续写和重排。两种模式交替先后顺序，最终文本须逐字相同。可以由测试者手工核对文本、记录按键和实际采纳次数。计数文件只存数字，不要写入输入内容、按键序列、应用名或用户标识。程序只能检查任务数和对应字数，不能核实两篇等长文本是否相同。

每项任务从空输入框开始，计到最终文本正确为止。每次物理按下一个键计一次，组合键逐个计入，松开和系统自动重复不另计。两边都计入拼音字母、翻页、选词、空格、标点、Tab、退格、撤销、修正和重打。取消建议和未采纳的操作也计入总键数。避免粘贴、语音输入或用鼠标替代按键。最终字数按 Unicode 码点计，含标点、字母和空格。

将上例用作 AI 记录。对应的纯拼音任务可在 `data/pinyin-counts.jsonl` 中记为

```json
{"final_chars":100,"keystrokes":200,"tab_accepts":0,"corrected_within_2s":0}
```

```sh
python3 -B tools/eval_phrase_chaining.py --behavior data/typing-counts.jsonl \
  --baseline-behavior data/pinyin-counts.jsonl --out results/typing-comparison.json
```

两个文件按相同任务顺序排列，每行一项任务，行数相同且非空，不留空行。每对 `final_chars` 必须相等且大于零。纯拼音的采纳和采纳后修正均填零，普通错字的修正按键仍计入 `keystrokes`。两边可分别使用四项或八项格式，单个文件内须一致。

先分别累加纯拼音总按键 B、AI 总按键 A 和单边最终总字数 N。下面是 `metrics` 的计算方式，净值可为负，表示 AI 增加了按键负担。

| 字段 | 含义 | 公式 | 示例 |
|---|---|---|---:|
| `baseline_keystrokes_per_100_chars` | 纯拼音每百字按键 | 100 × B / N | 200 |
| `keystrokes_per_100_chars` | AI 每百字按键 | 100 × A / N | 160 |
| `net_saved_keystrokes_per_100_chars` | 每百字净省键数 | 100 × (B − A) / N | 40 |
| `net_keystroke_saving_rate` | 净省键率 | (B − A) / B | 0.20，即 20% |

基线总按键为零时，净省键率返回 `null`。每项任务的权重来自实际字数和按键数，避免对不等长任务的百分比做简单平均。

### 可选的连续采纳测量

要比较连续采纳情况，请在每行补齐下面四个字段，仍使用同一个 `--behavior` 命令。一个文件内须统一使用四项或八项格式。缺项、额外字段、矛盾计数、文本、负值或小数均会导致评测失败。

```json
{"final_chars":100,"keystrokes":160,"tab_accepts":8,"corrected_within_2s":1,"first_tab_accepts":5,"second_shown":4,"second_tab_accepts":2,"second_visible_ms_total":720}
```

把连续用 Tab 采纳的建议视为一组。用户手动输入、编辑、取消或换到其他输入框后，下一次整段采纳开启新的一组。首段之后没有继续采纳时，也要计入首段次数。

| 字段 | 统计方法 |
|---|---|
| `first_tab_accepts` | 各组首段被采纳的次数 |
| `second_shown` | 首段采纳后，同一组内有第二段建议实际可见的次数。每组最多计一次 |
| `second_tab_accepts` | 在这些建议中，用户采纳第二段的次数 |
| `second_visible_ms_total` | 从首段按下 Tab 到第二段首次可见的耗时总和，单位为毫秒。包括展示后未采纳的第二段，无展示时填 0 |

同一组从第三段起的采纳只计入总采纳次数和相关修正次数。示例的 8 次采纳包含 5 个首段、2 个第二段和 1 个后续段。汇总结果中，`second_show_rate` 为 4/5，`second_accept_given_shown` 为 2/4，`second_accept_given_first` 为 2/5，`second_visible_ms_mean` 为 720/4，即 180 毫秒。分母为零的指标返回 `null`。
