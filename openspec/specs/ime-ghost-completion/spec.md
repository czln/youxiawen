# ime-ghost-completion Specification

## Purpose

在有下文 AI 输入法（`有下文.app`）中以非激活悬浮灰字形式展示本地 AI 续写建议，提供不干扰现有拼音与编辑器快捷键的 Tab/Shift+Tab/Esc 交互、安全输入保护和灵敏度菜单配置。

## Requirements

### Requirement: 非激活光标跟随灰字面板
系统 SHALL 使用不抢占焦点、不拦截鼠标事件的非激活悬浮面板，在当前输入光标（或组合态预编辑文本末尾）右侧展示半透明灰字续写建议与简洁的 `⇥` 提示徽标，随系统深浅色外观自适应，并将显示位置限制在屏幕可见区域内。当灰字面板与 Rime 候选栏面板区域相交时，系统 MUST 自动错位避让，确保两者互不重叠。当宿主应用返回无效光标矩形时，系统 SHALL 回退至最近一次有效位置并按已提交文本宽度估算偏移。

#### Scenario: 在光标旁显示灰字而不抢焦点
- **WHEN** 后台推理返回可显示的续写建议且界面允许展示
- **THEN** 灰字面板在光标或预编辑末尾右侧无闪烁显现，宿主应用保持键盘焦点且可继续正常输入

#### Scenario: 组合态下与 Rime 候选栏自动避让不重叠
- **WHEN** 拼音组合期间 Rime 候选栏与灰字面板目标矩形相交
- **THEN** 灰字面板自动调整位置避开候选栏，二者在屏幕上互不遮挡

#### Scenario: 面板贴边时自动钳制在可见屏幕内
- **WHEN** 光标接近屏幕右边缘或底边缘
- **THEN** 灰字面板位置被钳制在屏幕可见区域内，不被裁切到屏幕之外

### Requirement: 不干扰原有的 Tab / Shift+Tab / Esc 与直打交互
仅当输入法不处于拼音组合态（`isComposing == false`）且当前有可见灰字建议时，系统 SHALL 按如下规则处理按键：无修饰键 `Tab` 整段插入建议文本并立即发起下一段连写预测；`Shift+Tab` 仅插入首词并保留剩余灰字（或无剩余时隐藏并触发后续预测）；`Esc` 仅隐藏灰字；`Return` 隐藏灰字、压入跨轮次 `history` 并异步触发句尾记录后放行原按键；与灰字首字符匹配的直打输入前移削减灰字，其余按键立即隐藏灰字并取消在途请求；未被消费的直接 ASCII 与 `Backspace` 按键 SHALL 同步更新缓冲区。处于无灰字可见状态时，系统 MUST 原样放行 `Tab`、`Shift+Tab` 与 `Esc`。

#### Scenario: Tab 整段采纳并支持连续续写
- **WHEN** 非组合态下灰字可见且用户按下无修饰键 `Tab`
- **THEN** 在光标处插入完整建议，隐藏灰字，将采纳的文本计入滚动上文并立即请求下一段连写建议

#### Scenario: Shift+Tab 仅采纳首词
- **WHEN** 非组合态下灰字可见且用户按下 `Shift+Tab`
- **THEN** 仅首词被插入输入框，灰字更新为去除首词后的剩余文本（若为空则隐藏并触发后续预测）

#### Scenario: 组合态或无灰字时不拦截 Tab 与 Esc
- **WHEN** 用户正在拼写拼音（`isComposing == true`）且无组合阶段灰字，或当前没有显示灰字
- **THEN** 按下 `Tab` 或 `Esc` 的行为与接入 AI 前完全一致

#### Scenario: 结束组合时绝不自动提交灰字
- **WHEN** 系统触发 `commitComposition`、`hidePalettes` 或 `deactivateServer`
- **THEN** 灰字面板立即隐藏且在途预测被取消，灰字文本 MUST NOT 被自动写入输入框

### Requirement: 异步防抖请求与安全输入保护
输入法客户端在文本提交后 MUST 通过异步 HTTP 请求调用本地推理服务，且在任意新按键到来时立即取消上一条在途请求，绝不得阻塞主输入线程。对于中文、非 ASCII 或多字符提交，客户端 SHALL 在下一轮主线程 runloop（`0ms` 人工延迟）立即发起预测并刷新上下文与光标位置；仅对于单字符 ASCII 输入，客户端 SHALL 使用轻量防抖（`45ms`）以避免快打期间频繁发请求。本地推理守护进程在多候选模式下 MAY 启用首分支占优短路（首步最高概率候选显著领先次高候选时仅展开主分支）以降低交互响应延迟。一旦检测到 macOS 安全输入模式（`IsSecureEventInputEnabled()`），系统 MUST 立即隐藏灰字且 MUST NOT 发送 `/predict` 或 `/record` 请求。

#### Scenario: 中文或多字符上屏后立即触发预测
- **WHEN** 用户在非组合态下提交中文词组、非 ASCII 字符或多字符文本且未开启安全输入
- **THEN** 客户端在下一轮主线程 runloop（0ms 人工定时器延迟）合并同一事件内的提交、刷新光标与上下文并立即发出异步 `/predict` 请求

#### Scenario: 单 ASCII 字符输入保留轻量防抖
- **WHEN** 用户连续输入单个 ASCII 英文字符
- **THEN** 客户端应用 `45ms` 轻量防抖，新字符到来时重置窗口并取消上一条在途请求

#### Scenario: 首分支占优时跳过冗余分支展开
- **WHEN** 守护进程启用占优短路且首步第 1 候选显著占优（如 `p1 >= 0.42` 或 `p1 >= 2.5 * p2`）
- **THEN** 解码器仅展开第 1 条分支并返回结果，降低热预测延迟且不影响候选质量

#### Scenario: 安全输入框下完全静音
- **WHEN** 用户在密码框或终端密码提示等开启安全输入的控件中打字
- **THEN** 不显示灰字，不向本地守护进程发送任何预测或记录请求

#### Scenario: 连续快打时不阻塞主线程
- **WHEN** 用户在防抖窗口或模型推理期间继续输入
- **THEN** 前一条在途网络请求被立即取消，输入上屏保持即时响应

### Requirement: 菜单栏开关与灵敏度预设
系统 SHALL 在输入法菜单栏保留原有词库更新菜单项，并新增 `AI Tab 续写` 总开关、三档持久化灵敏度预设——`高确信（少而准）`（阈值 `0.45`）、`均衡体验（默认）`（阈值 `0.20`）、`积极提示（高频体验）`（阈值 `0.12`）——以及本地推理服务状态展示与启动/重启入口。

#### Scenario: 切换灵敏度预设即时生效并持久化
- **WHEN** 在输入源菜单中选择 `高确信（少而准）` 或 `积极提示（高频体验）`
- **THEN** 设置写入 `UserDefaults`，后续预测请求携带对应阈值且重启输入法后仍保持该选择

### Requirement: 拼音组合阶段灰字预测与 0ms 选词交接
在拼音组合态（`isComposing == true`）且存在可替换组合态的灰字（`replace_composing == true`）时，无修饰键 `Tab` SHALL 清除 Rime 组合态并一步插入完整建议文本后触发后续预测；`Shift+Tab` SHALL 清除组合态并仅插入首词（有剩余后缀则立即作为非组合灰字展示）；`Esc` SHALL 隐藏灰字并继续放行给 Rime 以单次按键同时清除拼音组合。当用户按 `Space` 或 `1-9` 选词上屏且命中上一条组合灰字前缀时，系统 SHALL 在 0.0ms 内直接展示剩余灰字。

#### Scenario: 组合态 Tab 一步清除拼音并上屏完整预测
- **WHEN** 用户正在输入拼音且组合阶段灰字可见，按下无修饰键 `Tab`
- **THEN** 系统清除 Rime 拼音组合态、插入完整中文建议文本、记录采纳并立即触发后续预测

#### Scenario: 组合态 Shift+Tab 仅上屏首词并保留后续灰字
- **WHEN** 用户正在输入拼音且组合阶段灰字可见，按下 `Shift+Tab`
- **THEN** 系统清除 Rime 拼音组合态、仅插入首词，并将剩余文本立即显示为非组合灰字（若无剩余则触发后续预测）

#### Scenario: 组合态单次 Esc 同时清除灰字与拼音
- **WHEN** 用户正在输入拼音且组合阶段灰字可见，按下 `Esc`
- **THEN** 灰字立即隐藏且按键继续交由 Rime 清除当前拼音组合，单次按键完成双清理

#### Scenario: 选词上屏后 0.0ms 交接剩余灰字
- **WHEN** 用户在组合灰字可见时按 `Space` 或数字键上屏候选词，且该候选词是组合灰字的前缀
- **THEN** 系统零网络等待（0.0ms）立即在更新后的光标位置显示扣除已上屏前缀后的剩余灰字

### Requirement: 完整前文读取、组合前快照与跨轮次历史缓冲
输入法客户端 SHALL 支持从输入框安全读取光标前最多 `600` 个字符作为前文上下文，并在进入拼音组合态时提前缓存 `markedRange.location` 之前的已稳定文本快照，以避免 Electron/Chrome 等应用提交瞬间的 IPC 延迟丢失上文。客户端 SHALL 按应用维护最近 `4` 条跨 `Return` 的多轮对话 `history`（空闲 `30` 分钟过期），并在每次 `/predict` 请求中一并发送；非组合态下的直接 ASCII 输入与 `Backspace` 删除 SHALL 同步更新本地缓冲区。

#### Scenario: Electron 等延迟刷新应用不丢失已提交前文
- **WHEN** 宿主应用在提交词组后未能立即在 `selectedRange()` 前反映最新文字，但组合前已捕获 `preCompositionFieldText`
- **THEN** 客户端以组合前快照拼接刚提交文本构造完整上下文，避免前文丢失

#### Scenario: 跨 Return 保留最近多轮对话 history
- **WHEN** 用户在同一应用内按下 `Return` 发送消息后开始输入下一条消息
- **THEN** 上一条非空消息保留在该应用的 `history` 环形缓冲（最多 4 条、30 分钟内有效）中，并随后续 `/predict` 请求发送

### Requirement: 宿主失焦安全与光标属性越界防护
输入法控制器 MUST 维护 `isServerActive` 生命周期状态，在 `deactivateServer` 与 `commitComposition` 入口首行即置为 `false`，且所有异步回调在访问 `client` 或显示面板前 MUST 校验 `isServerActive == true`。`commitComposition` 与 `commit(string:)` MUST 在文本为空时直接跳过，绝不得调用 `insertText("")` 或查询光标属性。系统 MUST NOT 在 `markedRange` 为 `NSNotFound` 或为空时调用 `client.attributes(forCharacterIndex:lineHeightRectangle:)`；仅在活跃组合态且 `marked.length > 0` 时允许使用严格小于 `marked.location + marked.length` 的下标查询。

#### Scenario: Edge 地址栏失焦不触发 SIGTRAP
- **WHEN** 用户在 Chromium/Edge 地址栏聚焦并失焦，触发 `deactivateServer` 与空串 `commitComposition`
- **THEN** 输入法立即标记 `isServerActive = false` 并跳过空提交与光标属性 IPC 查询，宿主浏览器稳定运行不崩溃

#### Scenario: 异步回调在失焦后安全丢弃
- **WHEN** 防抖或网络回调到达时控制器已失焦（`isServerActive == false`）
- **THEN** 回调直接丢弃，不访问已失效的 `client` 也不弹出灰字面板

### Requirement: 组合态 Tab 原子替换与防泄漏保护
`show(preedit:selRange:caretPos:)` MUST 对 `selRange.location == NSNotFound`、负值及越界长度做严格钳制（`preedit` 为空时直接传递空属性串），绝不得抛出 `NSRangeException`。在拼音组合态下执行 `Tab` 或 `Shift+Tab` 采纳灰字时，系统 MUST 清除 Rime 组合态后直接以单次 `insertText` 原子替换当前 `markedRange`，不得先调用 `setMarkedText("")`。当按键前处于活跃拼音组合态时，即使没有可见灰字或 Rime 返回未处理，无修饰键 `Tab` MUST 被吞并（`handled = true`），防止原始 `Tab` 泄漏给宿主应用破坏或清空当前行内容。

#### Scenario: 组合态 Tab 原子替换而不丢失整行文本
- **WHEN** 光标之前已经有文字，用户输入拼音并按下 `Tab` 或 `Shift+Tab` 采纳组合灰字
- **THEN** 仅当前拼音组合段被替换为目标文本，此前已输入的整行前文完整保留且无异常中断

#### Scenario: 组合态无灰字时 Tab 不泄漏至宿主应用
- **WHEN** 用户处于活跃拼音组合态且当前没有可见组合灰字，按下 `Tab` 而 Rime 未消费该按键
- **THEN** 输入法仍返回 `handled = true` 吞并该按键，不向宿主应用泄漏原始 `Tab`

### Requirement: 退格删字后防抖重触发灰字续写
非组合态下按 `Backspace`/`Option+Backspace`（含选区删除）时，系统 SHALL 立即隐藏灰字、取消在途请求、左移缓存光标锚点（MUST NOT 在 `markedRange` 外调用 `attributes(forCharacterIndex:)`），并在 `60ms` 后对齐删前/删后前文重发 `/predict`；输入框删空或剩余起头不足 `1` 个汉字且不足 `2` 个字母数字时 MUST 静默。退格退出拼音组合态时 SHALL 在 `45ms` 后重触发已提交前文预测。所有回调访问 `client` 前 MUST 校验 `controller.isServerActive`。

#### Scenario: 删除已上屏文字后针对剩余前文重新给出续写
- **WHEN** 用户在非组合态下按 `Backspace`（或 `Option+Backspace`、选区删除）删掉部分已上屏文字并短暂停顿
- **THEN** 客户端在 `60ms` 后基于对齐后的剩余前文重新请求 `/predict`，并在左移后的锚点位置显示新的灰字建议

#### Scenario: Electron 等延迟刷新应用下准确扣除被删字符
- **WHEN** `60ms` 防抖到期时宿主应用仍返回与删前相同的 `preFieldText`
- **THEN** 客户端从文本末尾扣除本次连按/选区应删字符数后再发起预测，不会用未更新的旧文本错误触发

#### Scenario: 输入框删空或起头过短时自动静默
- **WHEN** 用户将输入框删至 `selectedRange().location == 0`，或剩余起头不含汉字且不足 2 个字母数字
- **THEN** 系统清空对应缓冲（删空时）、隐藏灰字且不发送 `/predict` 请求

#### Scenario: 退格删掉最后一个未上屏拼音字母后恢复续写
- **WHEN** 用户在拼音组合态按 `Backspace` 删除最后一个拼音字母并回到非组合态
- **THEN** 客户端不删除已提交文字，并在 `45ms` 后基于已有已提交前文重新触发 `/predict`

### Requirement: 多行列表换行保文与防误触 Tab 保护
系统 SHALL 将 `Shift+Enter` 与 `Option+Enter` 识别为输入框内换行（向当前原子段落追加 `"\n"` 而不清空上文），仅普通 `Return` 触发单次整段原子 `/record` 并重置段落；单次 `didCommit` 若包含内嵌 `\r`/`\n`，MUST 留在当前原子段落内而不得拆分为多次 `/record`。`GhostPanel` SHALL 绑定 `ownerApp` 与输入框标识管理灰字交互与 `Option+Tab`；采纳后 `250ms` 内吞并非组合态无修饰键重复 `Tab`。

#### Scenario: Shift+Enter 换行保留多行列表上文
- **WHEN** 用户在多行编号列表内按下 `Shift+Enter` 或 `Option+Enter`
- **THEN** 灰字隐藏、`"\n"` 追加至当前原子段落与 `committed`，前文行不被清空且不提前拆分为单独 `/record` 请求

#### Scenario: 采纳后 250ms 内双击 Tab 不泄漏给宿主应用
- **WHEN** 用户刚通过 `Tab`/`Shift+Tab` 采纳灰字且 `250ms` 内再次按下无修饰键 `Tab`（灰字尚未重新返回）
- **THEN** 输入法吞并该重复 `Tab` 而不泄漏至宿主应用缩进列表

#### Scenario: 裸列表编号前缀不触发预测
- **WHEN** 非组合态起头剥离行首 Markdown 列表编号（如 `"4. "`、`"1. "`、`"- "`）后不足 `1` 个汉字且不足 `2` 个字母数字
- **THEN** 客户端与守护进程均抑制 `/predict` 并返回不展示

### Requirement: 非阻塞第 0 页同音候选词重排与索引映射
`有下文.app` SHALL 在菜单栏提供默认开启的 `AI 同音词重排` 开关（持久化于 `UserDefaults`），并以独立于 `/predict` 的 `8ms` 异步防抖机制请求第 0 页候选重排。更新候选栏时 MUST 复用现有面板位置而不新增任何 `attributes(forCharacterIndex:)` 宿主 IPC 调用。方向键移动高亮时 SHALL 0ms 复用有效重排顺序，且 `Space`、`1-9` 与鼠标点击选词 MUST 严格通过 `rerankOrder` 映射回原生 Rime 候选下标。

#### Scenario: 重排后按空格或数字键上屏用户看到的候选词
- **WHEN** 第 0 页候选栏已应用非恒等 `rerankOrder` 且用户按下 `Space`、数字键或鼠标点击第 `i` 项
- **THEN** 系统校验实时页码、拼音与候选未变后，将可见下标 `i` 映射至 `rerankOrder[i]` 并调用原生 Rime 选词接口上屏正确汉字

#### Scenario: 关闭开关或切页后立即恢复原生顺序
- **WHEN** 用户在菜单栏关闭 `AI 同音词重排`，或翻至第 1 页及之后、退出组合态
- **THEN** 系统取消在途重排请求、清空重排状态并立即恢复 Rime 原生候选顺序

### Requirement: 直打 ASCII 锚点推进、标识符防抖与非字母直通
`有下文.app` 在非组合态直打可打印 ASCII 字符时 SHALL 先以纯几何宽度右移 `lastCaretRect`（不新增 `attributes(forCharacterIndex:)` 调用），并使用 `25ms` 防抖触发 `/predict`；组合态包含大写或 `_.-/` 等代码特征时 SHALL 使用 `15ms` 快速防抖并独立传递 `converted_prefix`。灰字直通前移（`typeThrough`）SHALL 透传 `ownerApp` 并在中文模式下允许匹配的非字母 ASCII 连接符直通削减灰字。

#### Scenario: 中文后切英文直打标识符时灰字锚点正确跟随
- **WHEN** 用户上屏中文后切入英文模式输入标识符前缀（如 `"Squ"`）
- **THEN** `lastCaretRect` 随已输入 ASCII 字符宽度右移，灰字建议紧密显示在当前输入字符右侧而不滞留在原中文位置

#### Scenario: 退格后仍保留有效标识符前缀重触发
- **WHEN** 用户退格后剩余起头为至少 `2` 个字母数字或含下划线标识符片段（如 `"req_"`）
- **THEN** `shouldPredictAfterBackspace` 允许重新触发 `/predict` 恢复标识符补全

### Requirement: 基于延迟 EMA 的慢机自适应连打合并
输入法客户端 SHALL 维护非缓存 `/predict` 服务端解码延迟的指数移动平均（EMA）。当 `EMA <= 125ms`（快机）时，非单 ASCII 字符提交 MUST 保持 `0ms` 下一轮 runloop 即时触发；当 `EMA > 125ms` 且处于连打突发（两次提交间隔 `< 140ms`）时，客户端 SHALL 应用 `25–55ms` 的自适应合并防抖避免堵塞单 GPU 锁。当 `EMA > 140ms` 且非显式代码组合输入时，组合态防抖 MAY 温和放宽至不超过 `75ms`。

#### Scenario: 快机保持 0ms 即时触发体验
- **WHEN** 非缓存 `/predict` 延迟 `EMA <= 125ms`
- **THEN** 中文/多字符提交继续以 `0ms` 下一轮 runloop 立即触发预测

#### Scenario: 慢机或降频连打时自动合并请求
- **WHEN** 非缓存 `/predict` 延迟 `EMA > 125ms` 且用户在 `140ms` 内连续提交多个词组
- **THEN** 客户端自动应用 `25–55ms` 合并延迟，优先预测最新提交状态

### Requirement: 安全有界后文读取与光标上方不遮挡灰字布局
`有下文.app` SHALL 安全读取光标或 `markedRange` 后最多 `300` 个字符作为 `suffix` 并传入 `/predict` 与 `/rerank`：当 `docLen <= afterLoc` 时 MUST 立即返回空串而不调用 `attributedSubstring`（零额外 IPC），否则严格钳制 `afterLoc + readLen <= docLen` 并兼容 Electron 提交滞后快照。当同行 `suffix` 含非空白字符时，`GhostPanel` SHALL 显示在光标行上方（`anchor.maxY + 3`，顶部空间不足时回退至下方）并继续避让 `BluePanel`，绝不遮挡右侧已有正文。

#### Scenario: 文档末尾打字零额外后文 IPC
- **WHEN** 用户在文档末尾正常打字（`docLen <= afterLoc`）
- **THEN** 客户端立即返回空 `suffix`，不触发 `attributedSubstring` IPC，灰字保持光标右侧行内展示

#### Scenario: 句中插入时灰字显示在光标行上方不遮挡右侧原文
- **WHEN** 光标同行右侧存在非空白文本且返回可显示续写建议
- **THEN** `GhostPanel` 定位在光标行上方（顶部不足时下方）并避让 `BluePanel`，右侧原文保持完全可见

### Requirement: 方向键句中定位防抖重触发
在非组合态下，当用户按下无修饰键 `LeftArrow` 或 `RightArrow` 移动光标后停顿 `90ms` 且当前同行右侧存在非空白后文（`hasSameLineSuffix == true`）及有效前文时，`有下文.app` SHALL 按移动前后的文本宽度差纯几何平移 `lastCaretRect`（MUST NOT 新增 `attributes(forCharacterIndex:)` 调用），同步滚动缓冲区并重新发起非组合 `/predict`。

#### Scenario: 按左方向键移入句中后自动触发 FIM 补全
- **WHEN** 用户在已有整句中按 `LeftArrow` 将光标移回 `"把|归档后再检查校验值"` 并停顿 `90ms`
- **THEN** 客户端隐藏旧灰字、在 `90ms` 后纯几何更新锚点并携带 `prefix` 与 `suffix` 发起 `/predict` 展示句中补全

### Requirement: 无 `TSMDocumentAccess` 宿主的后文安全读取与浅色对比度增强
`safeFollowingText` 与 `safeFollowingTextAfterMarkedRange` 在 `client.length()` 返回有效正数时 SHALL 继续于 `afterLoc >= docLen` 处零 IPC 退出；当宿主返回 `NSNotFound` 或 `<= 0` 时，系统 MUST 以 `maxSuffixReadChars`（`300`）安全调用 `attributedSubstring` 交由系统钳制至 EOF。浅色模式（`aqua`）下 `GhostPillView` SHALL 提高填充、边框与文字对比度以保证纯白输入框上的清晰可读性（保持深色模式不变）。

#### Scenario: Electron/Chromium 返回 `NSNotFound` 长度时仍可获取后文
- **WHEN** 宿主应用未实现 `-length` 而返回 `NSNotFound` 或 `0`
- **THEN** 客户端仍安全读取光标后最多 `300` 字符传递给 `/predict` 与 `/rerank`，且不新增任何 `attributes(forCharacterIndex:)` 调用

### Requirement: 句中光标坐标双通道查询与候选栏兜底锚点
在活跃组合态（`isServerActive && marked.location != NSNotFound && marked.length > 0`）下，`showPanel` 与 `capturePreeditEndRect` SHALL 优先使用文档相对 `NSRange` 调用 `client.firstRect(forCharacterRange:actualRange:)`；若结果未通过 `isValidOnScreenAnchor`，则回退至 inline-session 相对下标调用 `client.attributes(forCharacterIndex: 0 / max(0, marked.length - 1), lineHeightRectangle:)`。`BluePanel` SHALL 维护 `effectiveAnchor`（含鼠标兜底位置上方锚点），使宿主首帧尚未提供字符坐标时活跃的组合态灰字建议仍能可靠展示而不被丢弃。

#### Scenario: 句中 `marked.location > 0` 时不回退为无效 `.zero`
- **WHEN** 用户在句中位置输入拼音（`marked.location > 0`）触发 `showPanel` 或 `capturePreeditEndRect`
- **THEN** 系统优先通过 `firstRect` 获取准确屏幕坐标（必要时回退 inline-session 相对 `0` / `marked.length - 1`），且严守 `ATTR_COUNT == 2` 与 Edge 失焦防护

#### Scenario: 宿主首帧返回 `.zero` 时组合态灰字不丢失
- **WHEN** 宿主尚未上报有效字符矩形使 `BluePanel` 暂按鼠标位置展示，且后台返回活跃的组合态灰字建议
- **THEN** `showGhostSuggestion` 回退使用 `BluePanel.effectiveAnchor` 展示灰字而非静默丢弃

### Requirement: 服务端 ACK 门控历史、双缓冲隔离与 `compositionVersion` 绑定
客户端 MUST 仅在收到 `/record` 显式返回 `allow_history: true` 且 `record_seq` 匹配且 `reason != "sensitive_dropped"`（且 `recordEpoch` 匹配）时才按 `record_seq` 顺序写入 `recentHistory`（拒收/超时/离线/旧版缺失字段一律丢弃）。客户端 MUST 将仅用于推理的 `ephemeralContext` 与仅来源于已启用且非安全输入提交事件的 `recordableParagraph`/`recordableSentence` 严格分离，绝不在退格或方向键时从文档回填；关闭 AI 开关 MUST 递增 `recordEpoch` 并清空缓冲。选区删除 MUST 按 UTF-16 偏移处理且不得二次扣除。组合态请求与 `GhostPanel` MUST 绑定单调 `compositionVersion`，并在显示与 `Tab`/`Shift+Tab` 采纳前双重校验。服务控制 MUST 避免硬编码本机仓库路径。

#### Scenario: 禁用期间输入在重新开启后不被记录
- **WHEN** 用户关闭 AI 开关后输入文本并重新开启开关
- **THEN** 禁用期间的文本绝不进入 `recordable*` 或被发送至 `/record`

#### Scenario: 拼音变化后过期组合灰字不可被 Tab 采纳
- **WHEN** 用户快速将 `ni` 改为 `n` 或 `nihao` 后旧预测返回或用户按下 `Tab`
- **THEN** `compositionVersion` 不匹配导致旧灰字被拒绝显示与采纳

### Requirement: 整段原子上报与显式 ACK 门控
客户端 SHALL 仅在按下 `Return` 时以单次 `/record` 原子上报整段（消除冗余 3 份正文副本），统一上限为 `4096` UTF-16 与 `65536` 字节（超限放弃整段记录而非截断段首），并正确处理服务端 `413 payload_too_large`。客户端 MUST 仅在响应显式携带 `allow_history == true` 且 `record_seq` 匹配且 `reason != "sensitive_dropped"` 时写入 `recentHistory`（旧版守护进程缺省字段一律暂停写入）。

#### Scenario: 旧版守护进程缺失 `allow_history` 时不积累 `recentHistory`
- **WHEN** `/record` 响应缺少显式 `allow_history: true` 或 `record_seq`
- **THEN** 客户端丢弃该条 `recentHistory` 写入，避免敏感内容回流

#### Scenario: 超长段落放弃记录而不前截断
- **WHEN** 当前段落超过 `4096` UTF-16 单元或 `65536` 字节上限后用户按下 `Return`
- **THEN** 客户端放弃整段上报而不截掉开头凭据前缀；若服务端返回 `413 payload_too_large` 则丢弃且不写入 `recentHistory`

### Requirement: 内联光标追踪、词删除修剪、高亮敏感版本与可移植构建
客户端 MUST 区分内联组合替换与 ASCII 直通光标位置以维持连续输入归属，`Option+Delete` 词删除 MUST 按精确 UTF-16 差值修剪 `recordable*`（不可核验则清空），`utf16Suffix` 遇代理对 MUST 向前对齐至不超上限。`compositionVersion` 键 MUST 涵盖 `highlighted`、`effectivePreview` 与 `orderedCandidates`，变更即刻隐藏旧组合灰字。`ime/build.zsh` MUST 在 `cd` 前解析 `repo_root` 并断言控制脚本可执行。

#### Scenario: 高亮候选变化后旧组合灰字不可被 Tab 误采纳
- **WHEN** 用户在同一候选页通过方向键切换高亮候选导致 `highlighted`/`effectivePreview` 变更
- **THEN** `compositionVersion` 递增并立即隐藏旧组合灰字，按下 `Tab` 不会插入前一候选的预测

#### Scenario: 内联组合后紧接 ASCII 凭据保持完整归属
- **WHEN** 用户提交组合词 `"密码"` 后紧接输入 `"=DemoPass42"` 并按 `Return`
- **THEN** `recordableParagraph` 完整保留 `"密码=DemoPass42"` 并交由整段 `/record` 安全拦截

### Requirement: 候选栏与灰字联合双窗布局及右缘保护
系统 SHALL 使用同一帧的屏幕可见范围、组合区首尾矩形（含非空障碍保护矩形 `protectedLineRect`）及两窗尺寸联合计算 `BluePanel` 与 `GhostPanel` 布局。`BluePanel` 优先级高于 `GhostPanel`，对齐组合起点下方 `4 pt`（`3–5 pt`），底部空间不足时翻转至行上方 `4 pt`。行尾（`!hasInlineSuffix`）灰字置于组合末端右侧 `5 pt`（`4–6 pt`）；右缘空间不足时 MUST NOT 将灰字向左平移覆盖 `protectedLineRect`，可用宽度 `>= 88 pt` 时原地缩宽截断，`< 88 pt` 时移至行上方或候选栏下方等无重叠位置。句中（`hasInlineSuffix`）灰字优先置于输入行上方 `3 pt`（`3–4 pt`），且在候选栏翻至行上方时避让候选栏而不遮挡右侧原文。若可见区域内无严格不重叠槽位，系统 SHALL 隐藏并清空当前灰字。

#### Scenario: 行尾贴近右缘时原地截断或移位而不遮住拼音
- **WHEN** 行尾灰字右侧可用宽度不足完整展示（`>= 88 pt` 或 `< 88 pt`）
- **THEN** 可用宽度 `>= 88 pt` 时原地缩宽尾截断，`< 88 pt` 时移至不与 `BluePanel` 或 `protectedLineRect` 相交的槽位；若无槽位则隐藏灰字

#### Scenario: 句中编辑时灰字保持在输入行上方且不遮挡候选栏
- **WHEN** 光标位于已有同行文本中间且 `BluePanel` 正常在行下或因贴底翻至行上
- **THEN** `GhostPanel` 始终不与 `BluePanel` 及 `protectedLineRect` 相交，右侧原文保持完全可见

### Requirement: 首字母帧无坐标时的有界异步重查与候选栏吸附
活跃组合态下 `showPanel` 首帧未取得 `.liveHost` 坐标时，系统 SHALL 独立于 AI 开关启动有界主线程重查（`[16ms, 45ms, 100ms, 180ms]`，最多 4 次），并复用现有 `showPanel`/`capturePreeditEndRect` 路径（`firstRect` 与 `attributes` 调用点均严格保持 `2` 处且限于 `isServerActive && marked.location != NSNotFound && marked.length > 0`）。获取有效坐标后立即吸附候选栏并重排灰字（零额外 LLM 请求）；失焦、`commitComposition`、`hidePalettes`、`commit` 或标识/版本变化时立即取消。

#### Scenario: AI 关闭时单字母首帧 `.zero` 仍能自动吸附回光标
- **WHEN** `aiClient.isEnabled == false` 且用户输入首字母 `b` 首帧返回 `.zero`、16ms 后宿主返回真实坐标
- **THEN** 候选栏无需第二次按键即可自动吸附到真实组合起点下方 `3–5 pt` 并停止后续重试

#### Scenario: 重查触发前失焦或版本变化时安全取消
- **WHEN** 待执行重试到期前发生 `deactivateServer`、`commitComposition`、`clientID` 变更或 `compositionVersion` 变更
- **THEN** 重试立即取消，不访问旧宿主且不重新弹窗

### Requirement: 候选栏更新后灰字同步二次避让
每当 `BluePanel.update(...)` 更新窗口矩形（含高亮切换、翻页、展开/收起、异步 `/rerank` 或坐标重查）且 `GhostPanel.hasSuggestion` 为真时，系统 MUST 同步依据最新 `BluePanel.frame` 与 `protectedLineRect` 重新布局 `GhostPanel`（零额外 LLM 请求），保证布局完成后两窗最终矩形不相交且不遮挡输入文字。

#### Scenario: 灰字可见时候选栏展开或重排变宽
- **WHEN** `GhostPanel` 可见期间 `BluePanel` 扩展为 3 行或因异步 `/rerank` 变宽/贴底翻转
- **THEN** `BluePanel.onFrameUpdated` 同步触发 `GhostPanel.relayout(...)`，两窗最终矩形互不相交

### Requirement: 带来源与输入框归属的 `VerifiedCaretAnchor` 隔离临时鼠标锚点
系统 SHALL 在 `VerifiedCaretAnchor` 中记录坐标来源（仅 `.liveHost` 或 `.estimated(steps:)`）、输入框标识（`bundleIdentifier + uniqueClientIdentifierString`）、所属屏幕矩形与原始 `.liveHost` 时间戳。`BluePanel` 的鼠标兜底位置 MUST 仅作临时显示用途（`provisionalDisplayAnchor`），严禁写入 `VerifiedCaretAnchor` 或跨提交按字宽累加。切换同应用内不同输入框、`activateServer`/`deactivateServer`/`commitComposition`、输入换行（`\r`/`\n`）、跨屏、估算超过 `2.5s` 或无实时坐标复用超过 `10s` 时，缓存锚点 MUST 被拒绝或失效。

#### Scenario: 鼠标兜底锚点绝不污染跨提交缓存与同应用新输入框
- **WHEN** 候选栏临时回退到鼠标位置后提交文本，或在同一应用内切换到具有不同 `uniqueClientIdentifierString` 的输入框
- **THEN** `VerifiedCaretAnchor` 不包含鼠标位置，且旧输入框坐标不会被新输入框复用

### Requirement: 宿主光标矩形有效性校验与跨词锚点复用
`firstRect(forCharacterRange:)` 与 `attributes(forCharacterIndex:lineHeightRectangle:)` 返回的原始宿主光标矩形 MUST 通过 `isValidLiveHostRect` 校验（`isValidOnScreen && rect.size.height >= 4.0 && rect.size.width >= 0.0`）；高度不足或负尺寸的伪矩形（如 `(0, 33, 0, 0)`、`size.height = -14` 或 `(window.minX, window.minY, 0, 0)`）MUST 被拒绝，不得跳过回退、取消 `caretRetry` 或写入 `.liveHost`。`showPanel` 首帧未获得有效宿主矩形时，若 `verifiedStartAnchor` 为空 SHALL 复用 `verifiedEndAnchor`；异步有界重查序列 SHALL 为 `[16ms, 45ms, 100ms, 180ms]`，几何日志 MUST NOT 记录任何用户输入文本或候选词。

#### Scenario: 拒绝 Electron 转换的 `0×0` 窗口角伪矩形
- **WHEN** `firstRect(forCharacterRange:)` 返回 `(0, 33, 0, 0)` 或 `(0, 949, 0, 0)`
- **THEN** `isValidLiveHostRect` 返回 `false`，继续执行 `attributes(forCharacterIndex:)` 回退并保持 `caretRetry` 激活以在真实坐标到达时吸附

#### Scenario: `commit()` 后下一词首帧复用 `verifiedEndAnchor`
- **WHEN** 上一词刚 `commit()`（`verifiedStartAnchor` 已清空、`verifiedEndAnchor` 可用）且新词首帧尚无实时宿主矩形
- **THEN** `showPanel` 复用 `verifiedEndAnchor` 作为初始位置，不回落到窗口角落

### Requirement: 记录污点隔离、选区安全拼接与删字核验
客户端 MUST 区分 `clearRecordable()`（新段落）与 `taintRecordable()`（当前段落不可可靠重建，持续禁用到 `Return`）。客户端 SHALL 维护 `recordableStartUTF16`：可证明选区替换位于本人提交片段内时仅更新该片段，绝不回填宿主原文；水平方向键、未验证光标跳转及 `Cmd` 快捷编辑 MUST 调用 `taintRecordable()`。无 `markedRange` 的等长 ASCII 提交 SHALL 通过 `expectedCaretUTF16` 校验。每次 `resetBackspaceBurst()` 前 MUST 先执行 `reconcilePendingBackspaceIfNeeded`，且回车上报前须核验 `hostObservedProgress`。

#### Scenario: 选区替换、光标移动与等长 ASCII 均不剥离字段名
- **WHEN** 用户在 `password=` 后执行选区替换为 `DemoPass42`、左移再右移后输入 `DemoPass42`、或无标记区等长 ASCII 组合上屏 `password` 再输入值
- **THEN** 绝不会仅上报 `DemoPass42` 或 `=DemoPass42` 导致敏感值落盘

#### Scenario: 快捷编辑或取消待处理退格后不残留已删文字
- **WHEN** 用户执行全选剪切等 `Cmd` 快捷编辑，或 `Option+Delete` 后立即开始拼音并退格取消
- **THEN** 被删除文本不再进入 `/record` 上报

### Requirement: 真实 `preedit` 宽度测量与无可见灰字时同步更新末端
当宿主起点坐标恢复时，即便当前无可见灰字，系统 SHALL 同步更新 `panel.compositionEndRect`。估算组合末端宽度的输入 MUST 取控制器实际显示的 `self.preedit`（不得使用缩略 `commitPreview`）；晚到预测回包 MUST 优先读取同版本最新末端锚点，禁止将未平移的 `verifiedStartAnchor` 直接当作末端使用。

#### Scenario: 预测先到或仅首字可用时晚到灰字不遮挡拼音
- **WHEN** 发送预测时尚无坐标而回包前宿主已返回首尾矩形，或宿主仅提供起点且 `self.preedit` 为 `"zhong guo"`（预览 `"中国"`）
- **THEN** 灰字按最新末端或真实 `self.preedit` 宽度定位，不覆盖已显示拼音

### Requirement: 替换前暂存基准锚点并严禁临时矩形转正
系统 MUST 禁止把无来源的屏内矩形或鼠标兜底位置重新包装为带新时间戳的 `VerifiedCaretAnchor`。`commitReplacingComposition` 在清空锚点前 SHALL 先暂存 `pendingReplacementBaseAnchor = verifiedStartAnchor`：整词替换从起点推算新末端，仅追加文字从旧末端推算。无真实宿主坐标时，组合态 `Tab` 采纳后两份缓存 MUST 仍为空。

#### Scenario: 无真实坐标 Tab 采纳不污染缓存且替换不多移一段
- **WHEN** 仅存在临时鼠标位置时执行 `Tab` 采纳，或在有起点 `0`、末端 `52 pt` 时执行整词替换
- **THEN** 无真实坐标场景下两份锚点缓存仍为空；有真实坐标替换场景下新锚点仅按起点加新词宽推算

### Requirement: 同应用切换输入框归属与会话代次隔离
`GhostPanel` 与 `SquirrelInputController` MUST 维护 `ownerClientID` 与 `clientSessionEpoch`。同应用内输入框标识变化（即便未先触发 `deactivateServer`）时，系统 SHALL 立即递增 `compositionVersion` 与 `clientSessionEpoch`、隐藏旧灰字、取消在途预测与重排并清理未确认缓冲。请求、展示与 `Tab`/`Shift+Tab` 采纳均 MUST 绑定同一输入框的标识。

#### Scenario: 同应用换框后首键 Tab 与晚到回包均不得插入旧建议
- **WHEN** 控制器从输入框 A 复用至 B 且未先触发 `deactivateServer`，用户立即按 `Tab` 或 A 的在途请求晚到
- **THEN** 旧灰字被拒绝展示与采纳，不向输入框 B 插入旧建议

### Requirement: 原始矩形符号校验、跨行分离保护、多屏精确查找与极窄视口回退
`isValidLiveHostRect` MUST 检查原始 `rect.size.height >= 4.0 && rect.size.width >= 0.0` 以拒绝负高度矩形。自动换行组合区 SHALL 为首行起点与末行末端分别建立保护矩形，行尾灰字置于末行末端右侧 `5 pt`。多屏查找 MUST 先在所有屏幕执行精确 `contains(origin)`，再执行精确正尺寸相交，全部失败才允许 `insetBy(-2, -2)` 容差回退，且 `BluePanel` 与 `GhostPanel` 共用同一屏幕结果。极窄视口上下均放不下多行 `BluePanel` 时，SHALL 紧凑退回单行高度以避免遮挡输入行。

#### Scenario: 负高度拒绝、跨行末行放置与多屏精确命中
- **WHEN** 宿主返回 `size.height = -14`、跨行首尾矩形 `(1100,440,8,20)` 与 `(160,416,0,20)`、或双屏边界 `x=1441`
- **THEN** 负高度被拒绝；跨行灰字放置在末行末端右侧而非上一行；双屏 `x=1441` 两窗均选中第二屏
