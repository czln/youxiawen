import SwiftUI

@MainActor
final class InstallerState: ObservableObject {
  let location: StandaloneAI
  let resources: URL
  let settingsOnly: Bool
  let models: [LocalModel]
  @Published var selected: LocalModel?
  @Published var useGPU: Bool
  @Published var localFile: URL?
  @Published var installed: Bool
  @Published var busy = false
  @Published var message = ""
  @Published var fraction: Double?
  @Published var canCancel = false
  @Published var deleteModels = false
  @Published var confirmRemoval = false
  @Published var result: InstallResult?
  @Published var failure: String?
  @Published var aiStatus = ""
  private var progress: InstallProgress?
  private var check: Task<Void, Never>?

  init(location: StandaloneAI, resources: URL, settingsOnly: Bool) throws {
    self.location = location
    self.resources = resources
    self.settingsOnly = settingsOnly
    models = try LocalModel.load(from: resources.appendingPathComponent("models.json"))
    installed = location.installedApp != nil
    selected = location.setupSelection(in: models)
    useGPU = location.usesGPU
  }

  var offline: Bool { FileManager.default.fileExists(atPath: resources.appendingPathComponent("Models").path) }
  var action: String { settingsOnly ? "应用设置" : (installed ? "更新或修复" : "一键安装") }
  var title: String { settingsOnly ? "有下文 · 本地 AI 设置" : "安装有下文 AI 输入法" }

  func modelDetail(_ model: LocalModel) -> String {
    let bytes = ByteCountFormatter.string(fromByteCount: model.size, countStyle: .file)
    let path = location.models.appendingPathComponent(model.file)
    let attrs = try? FileManager.default.attributesOfItem(atPath: path.path)
    if (attrs?[.size] as? NSNumber)?.int64Value == model.size { return "本机已有 · \(bytes)" }
    if localFile != nil && model == selected { return "本地导入 · " + bytes }
    return (offline ? "离线安装 · " : "下载 · ") + bytes
  }

  func chooseFile() {
    guard let selected else { return }
    let picker = NSOpenPanel()
    picker.canChooseDirectories = false
    picker.allowsMultipleSelection = false
    picker.message = "选择 \(selected.file)，导入前会校验版本和内容。"
    picker.prompt = "选择模型"
    if picker.runModal() == .OK { localFile = picker.url }
  }

  func start(removing: Bool = false) {
    guard !busy else { return }
    busy = true
    check?.cancel()
    failure = nil
    message = "正在准备…"
    fraction = nil
    let progress = InstallProgress { [weak self] message, fraction, cancellable in
      DispatchQueue.main.async {
        self?.message = message
        self?.fraction = fraction
        self?.canCancel = cancellable
      }
    }
    self.progress = progress
    let installer = Installation(location: location, resources: resources, settingsOnly: settingsOnly, progress: progress)
    let selection = selected
    let source = localFile
    let remove = deleteModels
    let gpu = useGPU
    Task {
      defer {
        busy = false
        canCancel = false
        self.progress = nil
        installed = location.installedApp != nil
      }
      do {
        let outcome = try await Task.detached(priority: .userInitiated) {
          if removing { return try installer.uninstall(deleteModels: remove) }
          return try installer.install(model: selection, localFile: source, deleteModels: remove, useGPU: gpu)
        }.value
        result = outcome
        selected = outcome.model
        localFile = nil
        deleteModels = false
        if let model = outcome.model { watchHealth(model) }
      } catch {
        failure = error.localizedDescription
      }
    }
  }

  func cancel() {
    progress?.cancel()
    canCancel = false
    message = "正在取消模型安装…"
  }

  private func watchHealth(_ model: LocalModel) {
    guard !location.staged else { return }
    aiStatus = "正在载入 \(model.name)，可以先用拼音打字。"
    check = Task {
      let session = URLSession(configuration: .ephemeral)
      defer { session.invalidateAndCancel() }
      let request = URLRequest(url: URL(string: "http://127.0.0.1:18181/health")!, timeoutInterval: 1)
      for _ in 0..<35 {
        if Task.isCancelled { return }
        if let (data, _) = try? await session.data(for: request),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           obj["model"] as? String == model.name, obj["ready"] as? Bool == true {
          aiStatus = "\(model.name) 已就绪，可在输入法菜单开关续写与重排。"
          return
        }
        try? await Task.sleep(nanoseconds: 1_000_000_000)
      }
      aiStatus = "AI 暂未就绪，拼音仍可用。请在输入法菜单重启 AI 服务，或重新安装模型。"
    }
  }

  func selectSource() -> Bool {
    guard !location.staged else { return false }
    return (try? StandaloneAI.run(location.executable, ["--select"])) == 0
  }

  func keyboardSettings() {
    if !location.staged {
      NSWorkspace.shared.open(URL(string: "x-apple.systempreferences:com.apple.Keyboard-Settings.extension")!)
    }
  }
}

struct InstallerView: View {
  private static let productIcon = Bundle.main.url(forResource: "Youxiawen", withExtension: "icns")
    .flatMap(NSImage.init(contentsOf:)) ?? NSApp.applicationIconImage ?? NSImage()
  @ObservedObject var state: InstallerState
  @State private var sample = ""
  @FocusState private var typing: Bool

  var body: some View {
    VStack(alignment: .leading, spacing: 20) {
      HStack(spacing: 15) {
        Image(nsImage: Self.productIcon)
          .resizable().interpolation(.high).frame(width: 72, height: 72)
          .padding(-7).accessibilityHidden(true)
        VStack(alignment: .leading, spacing: 5) {
          Text(state.result == nil ? state.title : resultTitle).font(.system(size: 23, weight: .bold))
          Text(subtitle).foregroundStyle(.secondary)
        }
      }
      if let result = state.result {
        finish(result)
      } else {
        choices.disabled(state.busy)
        Spacer(minLength: 0)
        if state.busy {
          VStack(alignment: .leading, spacing: 8) {
            HStack {
              Text(state.message).lineLimit(1)
              Spacer()
              if state.canCancel {
                Button("取消模型安装") { state.cancel() }
              }
            }
            if let fraction = state.fraction { ProgressView(value: fraction) }
            else { ProgressView().progressViewStyle(.linear) }
          }.frame(height: 45)
        } else {
          HStack {
            if state.installed && !state.settingsOnly {
              Button("卸载…") { state.confirmRemoval = true }
            }
            Spacer()
            Button("取消") { NSApp.terminate(nil) }.keyboardShortcut(.cancelAction)
            Button(state.action) { state.start() }
              .keyboardShortcut(.defaultAction).buttonStyle(.borderedProminent)
          }.controlSize(.large)
        }
      }
    }
    .padding(30).frame(width: 550, height: 600)
    .background(Color(nsColor: .windowBackgroundColor))
    .alert("未能完成操作", isPresented: Binding(get: { state.failure != nil },
                                      set: { if !$0 { state.failure = nil } })) {
      Button("好") { state.failure = nil }
    } message: { Text(state.failure ?? "") }
    .sheet(isPresented: $state.confirmRemoval) {
      VStack(alignment: .leading, spacing: 18) {
        Text("卸载有下文？").font(.title2.bold())
        Text("将停用输入源并移除程序和 AI 后台。个人词库、短语和历史仍保存在本机。")
        Toggle("同时删除已安装的模型和下载缓存", isOn: $state.deleteModels)
        HStack {
          Spacer()
          Button("取消") { state.confirmRemoval = false; state.deleteModels = false }.keyboardShortcut(.cancelAction)
          Button("卸载", role: .destructive) { state.confirmRemoval = false; state.start(removing: true) }
        }
      }.padding(26).frame(width: 420)
    }
  }

  private var resultTitle: String {
    if state.result?.removed == true { return "已卸载有下文" }
    if state.settingsOnly { return "设置已更新" }
    return state.result?.registered == true ? "有下文已安装" : "还差一步 · 添加输入法"
  }
  private var subtitle: String {
    if state.result?.removed == true { return "个人词库、短语和历史已保留。" }
    if let result = state.result { return result.model?.name ?? "纯拼音 · 离线可用" }
    if state.settingsOnly { return "选择本机模型，或切回纯拼音。" }
    return state.installed ? "保留个人词库、短语和历史，更新当前账户的程序。" : "仅为当前账户安装，之后可在输入法菜单更改。"
  }

  private var choices: some View {
    VStack(alignment: .leading, spacing: 10) {
      option(nil, "纯拼音", "九选、翻页和个人词库", "无需下载")
      option(state.models[0], "轻量 AI", "0.6B · 占用更少内存", state.modelDetail(state.models[0]))
      option(state.models[1], "标准 AI", "1.7B · 更大的本地模型", state.modelDetail(state.models[1]))
      Picker("本地 AI 推理设备", selection: $state.useGPU) {
        Text("GPU（Apple Metal，推荐）").tag(true)
        Text("CPU").tag(false)
      }.pickerStyle(.segmented).disabled(state.selected == nil)
      if state.selected == nil {
        Text("纯拼音不启动 AI 后台。词库随程序提供，可在输入法菜单检查更新。")
          .foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true).padding(.top, 6)
        if state.installed {
          Toggle("同时删除本机模型和下载缓存", isOn: $state.deleteModels)
        }
      } else {
        Text("AI 续写和重排会读取光标附近的文字，输入历史保存在本机。模型仅在本机运行。"
             + (state.offline || state.localFile != nil ? "" : "如缺少所选模型，安装器会访问 Hugging Face 获取文件。"))
          .foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true).padding(.top, 6)
        if !state.offline {
          HStack {
            Button("选择本地模型文件…") { state.chooseFile() }
            if let file = state.localFile {
              Text(file.lastPathComponent).lineLimit(1).truncationMode(.middle)
              Button("清除") { state.localFile = nil }
            }
          }.controlSize(.small)
        }
      }
    }
  }

  private func option(_ model: LocalModel?, _ title: String, _ description: String, _ size: String) -> some View {
    let active = state.selected == model
    return Button {
      if state.selected != model { state.localFile = nil }
      state.selected = model
      state.deleteModels = false
    } label: {
      HStack(spacing: 14) {
        Image(systemName: active ? "largecircle.fill.circle" : "circle")
          .font(.system(size: 18)).foregroundStyle(active ? Color.accentColor : .secondary)
        VStack(alignment: .leading, spacing: 5) {
          Text(title).font(.system(size: 15, weight: .semibold))
          Text(description).foregroundStyle(.secondary)
        }
        Spacer()
        Text(size).font(.callout.monospacedDigit()).foregroundStyle(.secondary)
      }
      .padding(.horizontal, 17).frame(height: 72)
      .background(active ? Color.accentColor.opacity(0.07) : Color(nsColor: .controlBackgroundColor),
                  in: RoundedRectangle(cornerRadius: 12))
      .overlay(RoundedRectangle(cornerRadius: 12).stroke(active ? Color.accentColor : Color.secondary.opacity(0.2),
                                                         lineWidth: active ? 1.6 : 1))
      .contentShape(Rectangle())
    }.buttonStyle(.plain).accessibilityAddTraits(active ? .isSelected : [])
  }

  @ViewBuilder private func finish(_ result: InstallResult) -> some View {
    VStack(alignment: .leading, spacing: 16) {
      if result.removed {
        Text("需要时再次打开安装器即可恢复使用。")
        Button("查看保留的数据") { NSWorkspace.shared.open(state.location.support) }
      } else {
        if let warning = result.warning {
          Label(warning, systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
        }
        if result.model != nil { Label(state.aiStatus, systemImage: "cpu") }
        if !state.settingsOnly {
          Text(result.registered ? "从菜单栏切换到「有下文」，也可以点击下方按钮直接试打。" :
                 "打开系统设置 → 键盘 → 输入法 → 编辑，点击 ＋，在简体中文下添加「有下文」。")
          HStack {
            Button("切换到有下文") {
              if state.selectSource() { typing = true }
              else { state.result?.registered = false }
            }
            Button("打开键盘设置…") { state.keyboardSettings() }
          }
          TextField("试试输入 nihao，再按空格选词", text: $sample)
            .controlSize(.large).focused($typing)
          Text("找不到输入源或光标旁仍显示旧图标时，请保存工作后注销并重新登录。")
            .font(.callout).foregroundStyle(.secondary)
        } else {
          Text("在输入法菜单选择「本地 AI 设置…」可再次更改。")
        }
      }
      Spacer()
      HStack {
        if !result.removed { Button("更改选项") { state.result = nil } }
        Spacer()
        Button("完成") { NSApp.terminate(nil) }.keyboardShortcut(.defaultAction).buttonStyle(.borderedProminent)
      }.controlSize(.large)
    }
  }
}
