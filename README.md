# 有下文 AI 输入法

<img src="ime/Brand/Youxiawen.png" width="96" alt="有下文应用图标">

**你写个开头，就有下文。**

有下文是一款中文拼音输入法。启用本地 AI 后，光标旁会显示灰色续写建议。按 Tab 接受，继续打字即可忽略。输入法还能根据上下文调整同音候选的顺序。

| 平台 | 进度 |
| --- | --- |
| macOS | 0.10.2，支持 Apple Silicon，构建目标为 macOS 14 及以上。源码标签为 `v0.10.2` |
| Windows | [0.10.2 x64 桌面开发预览](docs/windows.md)，可免注册试打，含 64 位和 32 位 TSF 客户端。尚未签名 |

0.10.2 优先提示有把握的短语。几种可能的续写在后半段分歧较大时，输入法会先给出共同的词组。按 Tab 接受后，它会根据新的上下文判断是否继续提示。macOS 版还修复了从输入源菜单切换「积极提示」等档位无法保存的问题。

## Windows 试打与构建

在 x64 Windows 上准备 Python 3.12 或更高版本、CMake 和 Ninja。在项目根目录运行以下命令。

```powershell
python -X utf8 -B windows/build.py
.\build\windows\Youxiawen\Youxiawen.exe
```

输入 `nihao` 时，拼音直接显示在输入框内，按空格上屏。输入 `shi` 会看到一行 9 个候选，按 `=` 翻页展开为三行，按 `-` 返回。单按左或右 Shift 切换中英文。试打无需管理员权限，默认使用离线拼音，可在同一窗口导入或下载本地模型。

发布版提供一个 Windows 安装器，打开后选择 CPU 或 NVIDIA CUDA（支持 CPU 回退），模型无需重复下载。源码构建可分别运行 CPU、`--cuda`，再执行 `python -X utf8 -B windows/package_installer.py` 组合安装器。安装升级、同音词重排、性能测试和已知限制见 [Windows 指南](docs/windows.md)。

## macOS 从源码构建

请先准备 macOS SDK、Swift 工具链、CMake 和 Python 3.11 或更高版本。首次构建需要联网下载锁定的依赖并核对校验值。

```sh
git clone https://github.com/czln/youxiawen.git
cd youxiawen
python3 -B packaging/build.py
```

解压 `build/standalone/有下文-安装器.zip`，打开「有下文安装器」。选择「纯拼音」即可离线使用。需要续写时，在安装器或输入法菜单的「本地 AI 设置…」里选择轻量或标准模型，以及 CPU 或 Apple Metal GPU。安装器内置运行环境，无需另外安装 Python 或 llama.cpp。

当前安装包使用临时签名，尚未完成 Developer ID 签名和 Apple 公证。离线打包、升级、卸载与故障排查见[独立版指南](docs/standalone.md)。

## 数据与隐私

- 续写与重排在本机执行。启用 AI 后，服务会处理光标附近的文字。macOS 版输入历史可能以明文保存在 `~/Library/Application Support/BlueRowsIME/ai_history.jsonl`，升级时会沿用。
- Windows 预览版不读写 AI 历史或个人语料。Rime 用户词频、设置和已选模型位于 `%LOCALAPPDATA%\Youxiawen`。
- 切换到「纯拼音」可停用 AI 后台。下载模型和更新公共词库会分别访问 Hugging Face 与 GitHub。
- 独立版不读取开发用的对话语料。运行测试不需要个人数据。开发者如需做本地评测，请先阅读[数据使用说明](eval/README.md)。

## 开发与验证

```sh
python3 -B -m unittest discover -s tools/tests
zsh ime/tests/run_tests.zsh
# 先完成精简包构建
zsh packaging/tests/run.zsh
```

源码包括 [macOS 输入法](ime/)、[Windows 输入法](windows/)、[本地 AI 服务](tools/ai_daemon.py)、[macOS 安装器](packaging/) 和[功能规格](openspec/specs/)。功能分支使用 `feature/`，修复分支使用 `bugfix/`。

开发脚本 `tools/ime_ctl.sh` 会改写与独立版共用的后台启动配置。已安装独立版的用户请在菜单里管理 AI 服务。

## 项目来源

输入法由「三行拼音」演进而来，基于 Squirrel 和 librime，保留[原有 GPL 第 3 版许可文本](ime/LICENSE.txt)及源码中的版权声明。公共词典使用雾凇拼音，推理由 llama.cpp 提供。[依赖清单](packaging/fetch_deps.py)和[模型配置](eval/config.json)列出了来源与校验值。
