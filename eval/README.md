# 本地评测

构建安装器、运行单元测试和使用独立版均不需要个人对话。测试在缺少本地评测数据时会生成虚构样例。

要比较下一段建议、用公开词库模拟拼音按键，或用同文试打记录计算每百字净省键数和两秒内修正率，请参阅[短语连写评测](phrase-chaining.md)。

## 准备数据

评测工具从 `data/corpus.jsonl` 读取 UTF-8 数据，每行一个对象。可自行准备虚构数据，使用不同会话和时间戳来检验检索行为。

```json
{"id":"demo1","source":"codex","session":"demo","ts":"2024-05-01T12:00:00Z","text":"月光洒在木桥上，水面映出一排灯笼。"}
```

`tools/corpus_extract.py` 是可选的本地开发工具。手动运行时，它会从当前账户的 Codex、OpenCode 和 Antigravity 日志中提取用户发言并尝试脱敏，写入 `data/`。过滤后仍可能保留可识别的文本。请仅处理有权使用的数据，并避免在共享终端或 CI 中运行该工具。

## 在本机执行

以下命令需要备好语料、匹配的 GGUF 文件及可在 PATH 中找到的 `llama-server`。模型名称与校验值见 [config.json](config.json) 和 [models.lock.json](models.lock.json)。

```sh
python3 -B tools/make_cases.py --mode both
python3 -B tools/eval_run.py --models Qwen3-1.7B-Base
python3 -B tools/eval_report.py
```

开发模式的服务可能加载项目下的 `data/corpus.jsonl` 作为检索材料。独立安装包不包含提取脚本、私人评测结果和种子语料。

原始数据、逐例预测和汇总报告分别保存在 `data/`、`results/` 和 `docs/eval/`。这些目录及 `models/`、`.reviews/` 都应留在本地。分享问题复现步骤时请使用虚构数据。
