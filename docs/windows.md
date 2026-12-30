# 有下文 AI 输入法 · Windows 开发预览

0.10.2 面向 Windows 10/11 x64 桌面应用，包含 64 位输入引擎以及 64 位和 32 位两种 TSF 客户端。Release 仅提供一个 Windows 安装包，安装器内选择 CPU 或 NVIDIA CUDA；组件尚未签名。可以先在试打窗口体验，再决定是否安装为系统输入法。

## 免注册试打

完整解压 Release 中 Windows ZIP，双击 `Setup.cmd`，选择 CPU 或 GPU 后点击「免安装试打」。源码构建的单后端 ZIP 可直接打开 `Youxiawen\Youxiawen.exe`。窗口内的输入框独立使用有下文，关闭窗口即可结束试打。无需安装 Rime、Python 或模型。默认离线使用雾凇拼音。

1. 输入 `nihao`，输入框里应显示分好音节的拼音。按空格上屏「你好」。选中旧文字再打拼音，可以按 Esc 恢复原文及选区。
2. 输入 `shi`，默认横排显示 9 个候选。按 `=` 翻页后显示三行，每行最多 9 个。蓝色底纹标出当前页，数字键只选这一行，鼠标能点击任一行。新一组拼音从一行开始。候选不足时按实际数量显示，屏幕上下空间不足时只显示当前行。
3. 中文模式下，按 Shift + H，再输入 `ello`，`Hello` 会一起留在组字区。大写字母开头的英文单词（如 `XiaoMing`）默认按原样排在第一位，按空格整词上屏。需要其他候选时，可以按数字键或用鼠标选择。
4. 单独按下再松开左 Shift 或右 Shift 切换中英文。切换会取消尚未上屏的组字。Shift 配合字母或 Tab 使用时不会触发切换。英文模式下按键交给当前应用。

| 按键 | 作用 |
| --- | --- |
| 单按左或右 Shift | 在中文和英文直输之间切换 |
| Shift + 字母 | 中文模式下以大写字母开始或继续组字 |
| 空格、1–9 | 上屏高亮项或对应候选 |
| 回车 | 大写字母开头的英文单词按原文上屏 |
| ↑、↓ | 在本页移动高亮 |
| Page Up / Page Down、- / = | 向前或向后翻页 |
| ←、→、退格 | 在组字区移动光标、修改输入 |
| Esc | 取消组字和灰字 |
| Tab | 接受整条灰字。仅有拼音时保留组字，空闲时交给当前应用 |
| Shift + Tab | 接受灰字首词，保留余下建议 |

## 本地 AI

在「试打与设置」中选择模型和灵敏度。点击「下载并启用」会从 Hugging Face 获取所选权重，已有校验通过的模型可复用。也可点击「导入本地 GGUF…」。两种方式均校验大小和 SHA-256，成功后再替换配置。安装同名的其他量化版本会被拒绝。底部显示进度，可以取消，重试时会尝试续传。直连较慢时，可在启动设置程序前设置环境变量 `YOUXIAWEN_HF_ENDPOINT` 指向可信的 HTTPS 镜像。镜像只用于模型下载。

| 选项 | 文件 | 大小 |
| --- | --- | ---: |
| 纯拼音 | 无 | 0 |
| 轻量 | `Qwen3-0.6B-Base.Q4_K_M.gguf` | 396,704,960 字节 |
| 标准 | `Qwen3-1.7B-Base.Q4_K_M.gguf` | 1,107,409,024 字节 |

- 首次输入时在后台加载模型。试着输入「中华人民共和国的首都是」，等待灰字后按 Tab。模型置信度不足时不会出现建议。灵敏度从「高确信」到「积极」依次降低展示门槛。勾选「同音词重排」后，AI 可根据上下文调整第一页候选。
- AI 使用随包 CPython 和 llama.cpp。CUDA 包另含 CUDA 13.5 推理组件，无需安装开发工具包，不会更新显卡驱动。启用模型后，试打窗口会显示当前使用 CUDA 还是 CPU。GPU 后端缺失、设备不可用或加载失败时会尝试 CPU。要在 CUDA 包中测试 CPU，可在启动新引擎前为当前进程设置环境变量 `YOUXIAWEN_FORCE_CPU=1`。
- 若加载失败，请确认模型完整，并检查机器是否已具备 [Microsoft Visual C++ x64 运行库](https://learn.microsoft.com/zh-cn/cpp/windows/latest-supported-vc-redist)。切换回「纯拼音」并应用，可停用推理，保留已下载模型。
- 仅在启用 AI 时读取光标前最多 600 个、后最多 300 个 UTF-16 代码单元。模型只在本机运行，输入引擎用匿名管道与 Python 通信，llama-server 只监听带临时密钥的随机 IPv4 回环端口。此版本不调用历史记录接口，不导入开发语料。
- 识别为密码、PIN、私密、只读或安全模式的输入控件会放行按键。宿主需要正确声明输入属性。请勿在未明确标注的普通文本框里试填密码等敏感信息。
- Rime 会在 `%LOCALAPPDATA%\Youxiawen\Rime` 维护个人词频。设置在同一级的 `settings.json`，权重在 `Models`。试打和安装后的输入法共用这些数据。程序升级或卸载会保留它们。

### 候选排序与响应时间

首字母直接显示雾凇拼音候选，后台为重排准备上下文。后续拼音立即写入组字区。模型就绪后，重排和灰字分开返回，结果一到便用 Windows 消息唤醒客户端。消息不含用户文本，客户端通过原管道取回结果，并保留定时器兜底。给重排留出的时间约为 72 毫秒，实际由消息队列调度。来不及完成双向推理时，优先用已算好的前文结果，否则沿用原顺序。模型加载期间可直接使用拼音。

CUDA 版将普通续写、前文重排、句中重排的上下文分别保留。上屏后立即开始续写，组字中重排完成后也立即开始续写。CPU 模式会在上屏后同时预热重排，组字中保留 70 毫秒等待以合并连续按键。相同的概率查询和确定性生成结果可在本机进程中短暂复用，最多 48 项、5 秒，不写入磁盘。

在多行文档中间插字时，先对完整上下文执行敏感内容检查。若光标在同一行内前后都有文字，候选重排聚焦当前行，并计入跨光标的完整词，例如在「间」前输入 `shi` 时利用「时间」的概率。灰字续写和行尾重排仍保留前文。

同一拼音的顺序一旦显示就固定。迟到的灰字可以出现，数字对应的词不会跟着移动。继续输入、切换语言、翻页或手动移动高亮会作废旧请求。在等待期间继续敲字无需等模型返回。

组字期间，只有整条建议符合展示条件，且去掉待上屏文字后的剩余部分也达到置信度门槛，才会缓存这段续写。否则上屏后会按已输入的文字查找结果或重新推理。

灰字显示前会重新读取光标位置。编辑器换行、滚动或重新排版并通知输入法后，灰字会跟随光标移动。如果光标位置暂时不可用或被裁剪，灰字会先隐藏，位置恢复后再显示。只有看得到的灰字才能用 Tab 或 Shift + Tab 接受。

## 系统输入法注册

打开同一安装器，选择 CPU 或 GPU 后点击「安装或更新」；只注册选择的版本。卸载使用「卸载」。切换后端可重新运行同一安装器，模型和词库保持在同一目录。仅供开发机测试。Windows 对第三方输入法有[签名及兼容性要求](https://learn.microsoft.com/windows/apps/design/input/input-method-editors)，未签名组件可能被系统拒绝。请勿降低系统安全策略。建议使用隔离测试机，准备另一个可切换的输入源。普通试打无需执行以下命令。

如需手工验收，在安装包内 `variants/CPU/Youxiawen` 或 `variants/CUDA/Youxiawen`（单后端开发包为 `Youxiawen`）目录中，用 64 位 PowerShell 执行只读校验。包内摘要用于发现损坏，无法证明发布者身份。

```powershell
.\Setup.ps1 -VerifyOnly
```

注册或注销需要管理员权限。使用可信来源的构建，在同一账户的管理员 PowerShell 中运行所需命令。

```powershell
# 注册或升级
.\Setup.ps1
# 注销和卸载
.\Setup.ps1 -Uninstall
```

脚本校验后将程序复制到 `%ProgramFiles%\Youxiawen\build-<清单摘要>`，分别注册 32 位和 64 位 COM 组件，通过 TSF 注册简体中文输入源，尝试加入当前账户的键盘列表。不会设为默认键盘。按 Win + 空格切换到「有下文」。找不到时，检查设置中的「时间和语言 → 语言和区域 → 中文（简体）→ 语言选项 → 添加键盘」，必要时注销再登录。可从安装目录再次打开 `Youxiawen.exe`。

升级使用独立目录，避免覆盖正在加载的 DLL。若某个应用仍使用旧版，保存工作后退出并重新打开该应用。卸载前切换至其他输入法，关闭使用过有下文的应用。文件仍被占用或已修改时，脚本会保留相应目录。关闭应用或重新登录后，可从解压目录重新执行卸载。若收到签名或安全策略拦截提示，请停止注册并使用受信任的已签名构建。

### Windows Terminal

从 0.10.2 或更早版本升级时，请重新运行「安装或更新」，让 Windows 注册新增的 COM-less 和沉浸式输入能力。保存工作并退出所有 Windows Terminal 窗口，再以普通权限启动。只新建标签页可能沿用已加载的旧组件。

1. 在普通命令提示符下用 Win + 空格切到「有下文」。先按 Shift + /，确认「？」立即显示。再输入 `nihao`，确认有候选窗，按空格上屏「你好」。测试时无需按回车。
2. 单按 Shift 切到英文，确认可以直输字母。再次单按 Shift 切回中文。按 Esc 可取消组字，空闲时 Tab 和 Ctrl 组合键交给终端。
3. 控制台和无法识别的 TSF 临时文本上下文只使用本地拼音，不提取前后文做 AI 重排或续写。Chromium 和 Electron 的普通编辑框也会标记为临时文本，输入法会根据焦点窗口类和文本标记识别这些编辑框，保留重排和续写。密码、PIN 和隐私输入框仍受保护。终端程序可能不会向输入法标注密码提示，输入敏感信息前请切到英文直输。

## 从源码构建

需要 x64 Windows、64 位 Python 3.12 或更高版本、CMake 3.20 或更高版本、Ninja、Windows PowerShell、系统 tar.exe 和 curl.exe。确保构建命令在 PATH 中可用。首次构建从官方归档下载锁定的 LLVM-MinGW、librime、雾凇拼音、OpenCC、嵌入式 CPython 和 llama.cpp 等依赖，保存至 `build/deps`。不安装编译器或修改全局 PATH。

```powershell
git clone https://github.com/czln/youxiawen.git
cd youxiawen
python -X utf8 -B windows/build.py
# 另行生成含 NVIDIA 加速和 CPU 回退的版本
python -X utf8 -B windows/build.py --cuda
# 组合单个 Windows 安装器
python -X utf8 -B windows/package_installer.py
# 下载缓存完整后可离线重建
python -X utf8 -B windows/build.py --offline
# 仅重新编译客户端、输入引擎和测试。修改词库方案或 Lua 脚本后需要完整构建
python -X utf8 -B windows/build.py --offline --native-only
```

构建在临时目录部署公开词库，验证空白账户下的上屏、翻页和会话隔离，再打包明确列出的公共资源。CPU 包在 `build/windows/Youxiawen-Windows-x64.zip`，CUDA 包在 `build/windows/cuda/Youxiawen-Windows-x64.zip`。旁边有 `SHA256SUMS` 与可直接试打的 `Youxiawen` 目录。成品不含模型或开发者数据。两种构建均支持 `--offline`。组合安装器为 `build/windows/Youxiawen-Windows-Installer-x64.zip`，两个后端在同一包内；只有选中的程序复制至 Program Files。

## 验证与已知边界

```powershell
python -X utf8 -B -m unittest discover -s tools/tests
python -X utf8 -B -m unittest discover -s windows/tests
python -X utf8 -B windows/tests/verify.py
# 在专用前台窗口模拟 WezTerm 的 Shift 预检，测试期间请保持窗口焦点
python -X utf8 -B windows/tests/verify.py --comless-shift
# 可选，先将上表模型文件放入 build/models
python -X utf8 -B windows/tests/verify.py --stress --inference light standard
python -X utf8 -B windows/tests/verify.py --cuda --stress --inference light standard
# 在专用前台窗口验证灰字定位，运行期间请让测试窗口保持焦点
python -X utf8 -B windows/tests/verify.py --layout --inference light
# 使用标准模型，测量合成输入在 Windows 消息队列下的响应
python -X utf8 -B windows/tests/benchmark.py --window-timer --edit --commit
python -X utf8 -B windows/tests/benchmark.py --archive build/windows/cuda/Youxiawen-Windows-x64.zip --window-timer --edit --commit --out build/windows/latency-cuda.csv
```

验证脚本使用临时目录和合成样例，不注册输入法。TSF 测试由专用宿主接收键盘事件，使用 Windows 的真实文档管理器、属性、范围和编辑锁，验证拼音、选区恢复、上屏、Shift 和密码控件保护。另用 Windows Terminal 的激活标志和临时文本上下文验证候选窗、组字、上屏和快捷键。默认测试不切换系统输入源。

使用 `--inference` 时，脚本还会在同一个 TSF 文档中模拟 Chromium 编辑框和未识别的临时控件，比较相同拼音操作触发的文本读取，并验证隐私输入框不会读取文字。这项检查无需前台焦点。加上 `--layout` 后还会在前台验证灰字定位、延迟排版恢复和 Tab 接受。

性能脚本默认写入 `build/windows/latency.csv`。每组 24 个合成样例，分别模拟无间隔连打、上屏后以 65 毫秒间隔打字、在已有文本中打字（`--edit`）、上屏后直接续写（`--commit`）。可加 `--long-context` 增加约 500 字前文，配合 `--single-line` 把换行换成空格。可用 `--cpu` 强制本轮使用 CPU，或 `--timer-only` 关闭消息唤醒。请检查每行的 backend，确认实际推理设备。

时间从最后一次按键算起，单位为毫秒。key_ms 包含同步处理和提交请求，list_ms 表示候选顺序首次可显示，rank_ms 表示完整重排返回。ghost_ms 只记录出现可用 Tab 接受的灰字的时间，未展示时留空。done_ms 包含未达到展示门槛的推理。swaps 统计首次可显示后的顺序变化。fallback 标出完整重排尚未返回便采用前文或原始顺序的情况。数据不含宿主绘制和显示器刷新。

支持 TSF 组字的编辑器会在输入框显示拼音。宿主拒绝组字或原选区包含嵌入对象、超过 4096 个 UTF-16 代码单元时，拼音改在候选窗顶部显示。应用容器、非控制台的沉浸式模式、仅 UIElement 模式、安全桌面和以管理员身份运行的应用不在当前支持范围内。发布前仍需完成代码签名和干净机器上的安装、升级、注销重登、跨应用切换、混合缩放、多显示器、读屏及卸载验收。
