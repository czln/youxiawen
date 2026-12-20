有下文 AI 输入法 · 本机体验版

使用独立安装器时，打开「有下文安装器」，选择纯拼音或本地 AI，再点击「一键安装」。
首装会自动准备公共词库。在输入法菜单的「本地 AI 设置…」里可切换模型或停用后台。
升级、修复和卸载请重新打开安装器。构建及验收说明见 ../docs/standalone.md。

首屏横排九选。点右边的向下箭头或按 = 下翻，用向上箭头或 - 上翻。
单行和三行模式中，深蓝圆角底、白字标出当前候选词（含序号）。
展开后，浅蓝整行表示当前页；上下行只预览相邻页，与当前行的候选文字按列对齐。
边界只显示存在的页。
数字键用于选择当前页的候选字。用鼠标可点选任一行的候选字。开始新的输入会收回单行。

需要手动检查时，打开「有下文」的状态栏菜单并选择「更新词库」。
「词库更新设置…」可以关闭自动检查，或选择每天、每周、每 30 天。独立版首次安装默认关闭，开发版默认每周。
输入法运行时按周期检查，睡眠或退出期间到期会在唤醒或下次启动时补查。
手动与自动更新都会检查雾凇拼音中文词表和 web-slang 网络流行语词表。
流行语来源于 https://github.com/felixonmars/fcitx5-pinyin-zhwiki/releases 的 Rime 版。
任一词表有变更时，下载、校验、编译和试打验证
成功后才整体替换本机公共词库，当前正在输入的拼音可以照常打完。设置中可查看上次结果。

本程序改自 Squirrel 1.1.2 的输入控制器，采用 GPL-3.0，附原许可证。
对应上游：https://github.com/rime/squirrel/tree/1.1.2
应用自带 Rime 引擎、插件和 OpenCC 转换数据。雾凇词库与个人学习记录存放在
~/Library/Application Support/BlueRowsIME。

以下仅用于开发版手工构建，需要 Apple Silicon、Xcode 26.5、Squirrel 1.1.2 以及 librime 1.16.0 源码。
选择匹配的 Xcode；设置 RIME_HEADERS 为 librime 源码绝对路径，运行
zsh build.zsh /absolute/path/有下文.app
构建脚本从已安装的有下文、旧版 BlueRows.app 或鼠须管复制引擎，图标来自 Brand/。也可将 RIME_RUNTIME_APP 指向解包的应用。
构建独立试打窗口时，在输出路径后加 --preview。
安装到 ~/Library/Input Methods 后，在键盘设置添加「有下文」。
首次安装时需在 BlueRowsIME 数据目录准备 Rime 的 build、lua、opencc、en_dicts 和 custom_phrase.txt。
