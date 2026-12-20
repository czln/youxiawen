# 有下文 AI 输入法

<img src="ime/Brand/Youxiawen.png" width="96" alt="有下文应用图标">

**你写个开头，就有下文。**

有下文是一款 macOS 中文拼音输入法。启用本地 AI 后，光标旁会显示灰色续写建议。按 Tab 接受，继续打字即可忽略。输入法还能根据上下文调整同音候选的顺序。

| 平台 | 进度 |
| --- | --- |
| macOS | 支持 Apple Silicon，构建目标为 macOS 14 及以上。源码标签为 `macos-v0.9.2` |
| Windows | 在 `feature/windows` 分支开发，尚无可安装版本 |

## 从源码构建

请先准备 macOS SDK、Swift 工具链、CMake 和 Python 3.11 或更高版本。首次构建需要联网下载锁定的依赖并核对校验值。

```sh
git clone https://github.com/czln/youxiawen.git
cd youxiawen
python3 -B packaging/build.py
```

解压 `build/standalone/有下文-安装器.zip`，打开「有下文安装器」。选择「纯拼音」即可离线使用。需要续写时，在输入法菜单的「本地 AI 设置…」里选择轻量或标准模型。安装器内置运行环境，无需另外安装 Python 或 llama.cpp。

当前安装包使用临时签名，尚未完成 Developer ID 签名和 Apple 公证。离线打包、升级、卸载与故障排查见[独立版指南](docs/standalone.md)。

## 数据与隐私

- 续写与重排在本机执行。启用 AI 后，服务会处理光标附近的文字。输入历史可能以明文保存在 `~/Library/Application Support/BlueRowsIME/ai_history.jsonl`，升级时会沿用。
- 切换到「纯拼音」可停用 AI 后台。下载模型和更新公共词库会分别访问 Hugging Face 与 GitHub。
- 独立版不读取开发用的对话语料。运行测试不需要个人数据。开发者如需做本地评测，请先阅读[数据使用说明](eval/README.md)。

## 开发与验证

```sh
python3 -B -m unittest discover -s tools/tests
zsh ime/tests/run_tests.zsh
# 先完成精简包构建
zsh packaging/tests/run.zsh
```

源码包括 [macOS 输入法](ime/)、[本地 AI 服务](tools/ai_daemon.py)、[安装器](packaging/) 和[功能规格](openspec/specs/)。功能分支使用 `feature/`，修复分支使用 `bugfix/`。

开发脚本 `tools/ime_ctl.sh` 会改写与独立版共用的后台启动配置。已安装独立版的用户请在菜单里管理 AI 服务。

## 项目来源

输入法由「三行拼音」演进而来，基于 Squirrel 和 librime，保留[原有 GPL 第 3 版许可文本](ime/LICENSE.txt)及源码中的版权声明。公共词典使用雾凇拼音，推理由 llama.cpp 提供。[依赖清单](packaging/fetch_deps.py)和[模型配置](eval/config.json)列出了来源与校验值。
