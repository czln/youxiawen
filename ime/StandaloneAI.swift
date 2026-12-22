import Foundation

struct LocalModel: Codable, Equatable {
  let name: String
  let file: String
  let size: Int64
  let sha256: String
  let url: URL

  static func load(from url: URL) throws -> [LocalModel] {
    let models = try JSONDecoder().decode([LocalModel].self, from: Data(contentsOf: url))
    guard models.map(\.name) == ["Qwen3-0.6B-Base", "Qwen3-1.7B-Base"],
          models.allSatisfy({ $0.file == "\($0.name).Q4_K_M.gguf" && $0.size > 0 &&
            $0.url.scheme == "https" && $0.url.host == "huggingface.co" &&
            $0.url.lastPathComponent == $0.file && $0.sha256.count == 64 }) else {
      throw SetupError("模型清单不完整，请重新获取安装包。")
    }
    return models
  }
}

struct SetupError: LocalizedError {
  let message: String
  init(_ message: String) { self.message = message }
  var errorDescription: String? { message }
}

/// Common paths for the installer, the AI settings app and the input method.
/// A staged installation writes the same plist but never controls launchd.
struct StandaloneAI {
  static let appName = "有下文.app"
  static let binaryName = "Youxiawen"
  // Keep the existing TIS, preferences, LaunchAgent and user-data identities.
  static let identifier = "local.inputmethod.BlueRows"
  static let label = "local.inputmethod.BlueRows.ai"
  static let changed = Notification.Name("local.inputmethod.BlueRows.modelChanged")
  static let isBundled = Bundle.main.object(forInfoDictionaryKey: "BlueRowsStandalone") as? Bool == true
  static let current = StandaloneAI(home: FileManager.default.homeDirectoryForCurrentUser,
                                    app: Bundle.main.bundleURL)
  private let fm = FileManager.default
  let home: URL
  let app: URL
  let staged: Bool
  var legacyApp: URL { home.appendingPathComponent("Library/Input Methods/BlueRows.app") }
  var installedApp: URL? {
    [app, legacyApp].first { fm.fileExists(atPath: $0.path) }
  }
  var executable: URL { app.appendingPathComponent("Contents/MacOS/\(Self.binaryName)") }
  var support: URL { home.appendingPathComponent("Library/Application Support/BlueRowsIME") }
  var models: URL { support.appendingPathComponent("Models") }
  var selection: URL { models.appendingPathComponent("selected.txt") }
  var runtime: URL { app.appendingPathComponent("Contents/Resources/AI") }
  var plist: URL { home.appendingPathComponent("Library/LaunchAgents/\(Self.label).plist") }
  var catalog: URL { runtime.appendingPathComponent("models.json") }
  private var domain: String { "gui/\(getuid())" }
  private var job: String { "\(domain)/\(Self.label)" }

  init(home: URL, app: URL? = nil, staged: Bool = false) {
    self.home = home
    self.app = app ?? home.appendingPathComponent("Library/Input Methods/\(Self.appName)")
    self.staged = staged
  }

  var selectedModel: LocalModel? {
    guard let name = try? String(contentsOf: selection, encoding: .utf8),
          let catalog = try? LocalModel.load(from: catalog) else { return nil }
    return catalog.first { $0.file == name }
  }

  /// The setup app has its own signed catalog before the IME changes paths.
  /// A developer install predates selected.txt and stores its model in the agent.
  func setupSelection(in catalog: [LocalModel]) -> LocalModel? {
    guard installedApp != nil else { return nil }
    func regularFile(_ url: URL) -> Data? {
      guard let attrs = try? fm.attributesOfItem(atPath: url.path),
            attrs[.type] as? FileAttributeType == .typeRegular,
            (attrs[.size] as? NSNumber)?.intValue ?? Int.max < 1_048_576 else { return nil }
      return try? Data(contentsOf: url)
    }
    if let data = regularFile(selection), let choice = String(data: data, encoding: .utf8) {
      return catalog.first { $0.file == choice }
    }
    guard let bytes = regularFile(plist),
          let job = try? PropertyListSerialization.propertyList(from: bytes, format: nil) as? [String: Any],
          job["Label"] as? String == Self.label,
          let args = job["ProgramArguments"] as? [String], let flag = args.firstIndex(of: "--model"),
          flag + 1 < args.count else { return nil }
    let name = URL(fileURLWithPath: args[flag + 1]).lastPathComponent
    return catalog.first { $0.file == name }
  }

  var available: Bool {
    guard let choice = selectedModel,
          let attrs = try? fm.attributesOfItem(atPath: models.appendingPathComponent(choice.file).path),
          attrs[.type] as? FileAttributeType == .typeRegular,
          (attrs[.size] as? NSNumber)?.int64Value == choice.size else { return false }
    return ["bin/python3.12", "bin/llama-server"].allSatisfy {
      fm.isExecutableFile(atPath: runtime.appendingPathComponent($0).path)
    }
  }

  static func run(_ executable: URL, _ args: [String], quiet: Bool = true) throws -> Int32 {
    let process = Process()
    process.executableURL = executable
    process.arguments = args
    if quiet {
      process.standardOutput = FileHandle.nullDevice
      process.standardError = FileHandle.nullDevice
    }
    try process.run()
    process.waitUntilExit()
    return process.terminationStatus
  }

  private func launchctl(_ args: String...) throws -> Bool {
    guard !staged else { throw SetupError("隔离安装不能操作系统后台。") }
    return try Self.run(URL(fileURLWithPath: "/bin/launchctl"), args) == 0
  }

  static func ensureDirectory(_ url: URL) throws {
    try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true,
                                            attributes: [.posixPermissions: 0o700])
    guard try FileManager.default.attributesOfItem(atPath: url.path)[.type] as? FileAttributeType == .typeDirectory else {
      throw SetupError("无法使用目录 \(url.lastPathComponent)，请检查它是否为符号链接。")
    }
  }

  static func write(_ bytes: Data, to url: URL) throws {
    try bytes.write(to: url, options: .atomic)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
  }

  /// Legacy installations default to Metal. The managed launch agent keeps
  /// the chosen execution mode even after a daemon or machine restart.
  var usesGPU: Bool {
    guard let attrs = try? fm.attributesOfItem(atPath: plist.path),
          attrs[.type] as? FileAttributeType == .typeRegular,
          (attrs[.size] as? NSNumber)?.intValue ?? Int.max < 1_048_576,
          let bytes = try? Data(contentsOf: plist),
          let job = try? PropertyListSerialization.propertyList(from: bytes, format: nil) as? [String: Any],
          job["Label"] as? String == Self.label,
          let args = job["ProgramArguments"] as? [String],
          let index = args.firstIndex(of: "--n-gpu-layers"), index + 1 < args.count else { return true }
    return args[index + 1] != "0"
  }

  func agentData(for model: LocalModel, useGPU: Bool? = nil) throws -> Data {
    let log = support.appendingPathComponent("ai_daemon.log").path
    let args = [
      runtime.appendingPathComponent("bin/python3.12").path, "-I", "-S", "-B",
      runtime.appendingPathComponent("tools/ai_daemon.py").path,
      "--host", "127.0.0.1", "--port", "18181", "--llama-port", "0",
      "--n-gpu-layers", (useGPU ?? usesGPU) ? "99" : "0",
      "--model", models.appendingPathComponent(model.file).path,
      "--history", support.appendingPathComponent("ai_history.jsonl").path,
      "--llama-log", support.appendingPathComponent("llama_server.log").path
    ]
    // plist serialization preserves whitespace, Unicode and characters such as & and <.
    let job: [String: Any] = [
      "Label": Self.label, "ProgramArguments": args, "WorkingDirectory": support.path,
      "EnvironmentVariables": ["HOME": home.path, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                                "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"],
      "RunAtLoad": true, "KeepAlive": ["SuccessfulExit": false], "ThrottleInterval": 30,
      "Umask": 0o077, "StandardOutPath": log, "StandardErrorPath": log
    ]
    return try PropertyListSerialization.data(fromPropertyList: job, format: .xml, options: 0)
  }

  func unload() throws {
    guard !staged, try launchctl("print", job) else { return }
    guard try launchctl("bootout", job) else { throw SetupError("无法停止有下文的 AI 服务，请稍后重试。") }
    for _ in 0..<40 {
      if try !launchctl("print", job) { return }
      Thread.sleep(forTimeInterval: 0.1)
    }
    throw SetupError("AI 服务仍在退出，请稍后重试。")
  }

  func bootstrap() throws {
    if staged { return }
    guard try launchctl("bootstrap", domain, plist.path) else {
      throw SetupError("AI 后台未能启动。请在系统设置中允许有下文在后台运行，再到「本地 AI 设置」重试。")
    }
  }

  /// Caller holds the installation lock while switching models.
  func configure(_ model: LocalModel?, useGPU: Bool = true) throws {
    if let model {
      try Self.ensureDirectory(models)
      try Self.ensureDirectory(plist.deletingLastPathComponent())
      try Self.write(Data(model.file.utf8), to: selection)
      guard available else { throw SetupError("本地模型或推理程序不完整。") }
      try Self.write(try agentData(for: model, useGPU: useGPU), to: plist)
      try bootstrap()
    } else {
      for path in [selection, plist] where fm.fileExists(atPath: path.path) {
        try fm.removeItem(at: path)
      }
    }
  }

  /// Invoked only for standalone binaries. Never resolve a developer script.
  func start(restart: Bool) throws {
    let lock = open(support.appendingPathComponent(".installation.lock").path,
                    O_CREAT | O_CLOEXEC | O_NOFOLLOW | O_RDWR, 0o600)
    guard lock >= 0 else { throw SetupError("无法打开安装目录。") }
    defer { close(lock) }
    guard flock(lock, LOCK_EX | LOCK_NB) == 0 else { return }
    guard available, let model = selectedModel else { throw SetupError("请先安装本地 AI 模型。") }
    if try launchctl("print", job) {
      if try !launchctl("kickstart", restart ? "-k" : "-p", job) {
        throw SetupError("无法启动 AI 后台。")
      }
    } else {
      try Self.ensureDirectory(plist.deletingLastPathComponent())
      try Self.write(try agentData(for: model), to: plist)
      try bootstrap()
    }
  }
}
