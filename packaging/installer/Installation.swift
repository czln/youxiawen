import AppKit
import Carbon

struct InstallResult {
  var registered = true
  var model: LocalModel?
  var warning: String?
  var removed = false
}

/// All mutations are serialized, including changes made from the installed
/// settings helper. The staged CLI skips every system/session operation.
struct Installation {
  private struct RecoveryFailure: LocalizedError {
    let errorDescription: String?
  }
  let location: StandaloneAI
  let resources: URL
  let settingsOnly: Bool
  let progress: InstallProgress
  private let fm = FileManager.default
  private let identifier = StandaloneAI.identifier
  var installed: Bool { location.installedApp != nil }
  var catalog: URL { resources.appendingPathComponent("models.json") }
  var offline: URL { resources.appendingPathComponent("Models") }
  private var store: ModelStore {
    ModelStore(destination: location.models, offline: offline, progress: progress, allowNetwork: !location.staged)
  }

  private func protectPaths() throws {
    // Reject links (including dangling links) before any create/remove operation.
    let library = location.home.appendingPathComponent("Library")
    for directory in [library, library.appendingPathComponent("Application Support"), location.support,
                      location.models, location.app.deletingLastPathComponent(), location.app, location.legacyApp,
                      location.plist.deletingLastPathComponent()] {
      do {
        let attrs = try fm.attributesOfItem(atPath: directory.path)
        guard attrs[.type] as? FileAttributeType == .typeDirectory else {
          throw SetupError("路径 \(directory.lastPathComponent) 不是普通目录，已停止安装。")
        }
      } catch CocoaError.fileReadNoSuchFile { continue }
    }
    if fm.fileExists(atPath: location.app.path) && fm.fileExists(atPath: location.legacyApp.path) {
      throw SetupError("检测到新旧两个输入法程序。请先检查「输入法」目录，移走多余的副本后重试。")
    }
    if let app = location.installedApp {
      let infoPath = app.appendingPathComponent("Contents/Info.plist")
      let expected = app.path == location.legacyApp.path ? "BlueRows" : StandaloneAI.binaryName
      guard let info = try? Data(contentsOf: infoPath),
            let dict = try? PropertyListSerialization.propertyList(from: info, format: nil) as? [String: Any],
            dict["CFBundleIdentifier"] as? String == identifier,
            dict["CFBundleExecutable"] as? String == expected else {
        throw SetupError("输入法目录已有其他同名程序，请先移走该程序。")
      }
    }
    for file in [location.selection, location.plist] {
      do {
        let attrs = try fm.attributesOfItem(atPath: file.path)
        guard attrs[.type] as? FileAttributeType == .typeRegular,
              (attrs[.size] as? NSNumber)?.intValue ?? Int.max < 1_048_576 else {
          throw SetupError("无法安全读取 \(file.lastPathComponent)。")
        }
      } catch CocoaError.fileReadNoSuchFile { continue }
    }
    if fm.fileExists(atPath: location.plist.path) {
      let bytes = try Data(contentsOf: location.plist)
      guard let dict = try? PropertyListSerialization.propertyList(from: bytes, format: nil) as? [String: Any],
            dict["Label"] as? String == StandaloneAI.label else {
        throw SetupError("存在同名的其他后台配置，请先检查「启动项」。")
      }
    }
  }

  private func locked<T>(_ body: () throws -> T) throws -> T {
    try protectPaths()
    try StandaloneAI.ensureDirectory(location.support)
    let path = location.support.appendingPathComponent(".installation.lock").path
    let lock = open(path, O_CREAT | O_CLOEXEC | O_NOFOLLOW | O_RDWR, 0o600)
    guard lock >= 0 else { throw SetupError("无法打开安装目录。") }
    defer { close(lock) }
    guard flock(lock, LOCK_EX | LOCK_NB) == 0 else { throw SetupError("另一个安装或设置窗口正在工作，请稍后重试。") }
    return try body()
  }

  private func unpack(at stage: URL) throws -> URL {
    progress.update("正在校验安装包…", nil, false)
    try requireSpace(380_000_000, at: location.support)
    let payload = resources.appendingPathComponent("Youxiawen.zip")
    let expected = try String(contentsOf: resources.appendingPathComponent("Youxiawen.sha256"), encoding: .utf8)
    guard try sha256(payload) == expected.trimmingCharacters(in: .whitespacesAndNewlines) else {
      throw SetupError("安装包校验失败，请重新获取安装包。")
    }
    let app = stage.appendingPathComponent(StandaloneAI.appName)
    guard try StandaloneAI.run(URL(fileURLWithPath: "/usr/bin/ditto"), ["-x", "-k", payload.path, stage.path]) == 0,
          try StandaloneAI.run(URL(fileURLWithPath: "/usr/bin/codesign"),
                               ["--verify", "--deep", "--strict", app.path]) == 0 else {
      throw SetupError("安装包解压或签名验证失败，原程序未改动。")
    }
    let binary = app.appendingPathComponent("Contents/MacOS/\(StandaloneAI.binaryName)")
    progress.update("正在试打拼音、翻页和选词…", nil, false)
    guard try StandaloneAI.run(binary, ["--smoke-first-run", stage.appendingPathComponent("Probe").path]) == 0 else {
      throw SetupError("输入法未通过离线试打，原程序未改动。")
    }
    try StandaloneAI.ensureDirectory(location.app.deletingLastPathComponent())
    guard try StandaloneAI.run(binary, ["--prepare-profile", location.support.path]) == 0 else {
      throw SetupError("无法准备本机词库，请检查目录权限或等词库更新结束后重试。")
    }
    return app
  }

  // Stop only this user's exact installed bundle. Never kill by process name.
  private func quitOldCopy(uninstall: Bool) throws {
    guard !location.staged, let currentApp = location.installedApp else { return }
    try DispatchQueue.main.sync {
      let props = [kTISPropertyInputSourceID as String: identifier + ".Hans"] as CFDictionary
      let sources = TISCreateInputSourceList(props, true)?.takeRetainedValue() as? [TISInputSource] ?? []
      if let current = TISCopyCurrentKeyboardInputSource()?.takeRetainedValue(),
         let ptr = TISGetInputSourceProperty(current, kTISPropertyInputSourceID) {
        let id = Unmanaged<CFString>.fromOpaque(ptr).takeUnretainedValue() as String
        if id == identifier || id == identifier + ".Hans" {
          guard let ascii = TISCopyCurrentASCIICapableKeyboardInputSource()?.takeRetainedValue(),
                TISSelectInputSource(ascii) == noErr else {
            throw SetupError("请先切换到 ABC 或其他输入法，再重试。")
          }
        }
      }
      if uninstall {
        for source in sources {
          if let enabled = TISGetInputSourceProperty(source, kTISPropertyInputSourceIsEnabled),
             CFBooleanGetValue(Unmanaged<CFBoolean>.fromOpaque(enabled).takeUnretainedValue()),
             TISDisableInputSource(source) != noErr {
            throw SetupError("请在键盘设置移除「有下文」后重试。")
          }
        }
      }
    }
    let oldBinary = currentApp.path == location.legacyApp.path ? "BlueRows" : StandaloneAI.binaryName
    let target = currentApp.appendingPathComponent("Contents/MacOS/\(oldBinary)").resolvingSymlinksInPath()
    let apps = NSRunningApplication.runningApplications(withBundleIdentifier: identifier).filter {
      $0.executableURL?.resolvingSymlinksInPath().path == target.path
    }
    for app in apps { _ = app.terminate() }
    for _ in 0..<40 {
      if apps.allSatisfy(\.isTerminated) { return }
      Thread.sleep(forTimeInterval: 0.1)
    }
    throw SetupError("输入法仍在使用中，请切换输入法，必要时注销后重试。")
  }

  private func notify() {
    if !location.staged {
      DistributedNotificationCenter.default().postNotificationName(StandaloneAI.changed, object: nil,
        userInfo: nil, deliverImmediately: true)
    }
  }

  private func commit(_ newApp: URL?, model: LocalModel?, useGPU: Bool = true, retireTo retired: URL? = nil) throws {
    let uninstall = retired != nil
    let previous = location.installedApp
    let files = [location.plist, location.selection]
    let backups: [(URL, Data?)] = try files.map { url in
      (url, fm.fileExists(atPath: url.path) ? try Data(contentsOf: url) : nil)
    }
    if newApp != nil || uninstall { try quitOldCopy(uninstall: uninstall) }
    try location.unload()
    // Exchange at the existing path first. During migration the new name must
    // be free, and the old copy stays in the private stage until activation.
    let destination = previous ?? location.app
    let flags = UInt32(previous != nil ? RENAME_SWAP : RENAME_EXCL)
    var switched = false, renamed = false
    do {
      if let newApp {
        guard renamex_np(newApp.path, destination.path, flags) == 0 else {
          throw SetupError("无法切换输入法文件，请检查磁盘空间和目录权限。")
        }
        switched = true
        if destination.path != location.app.path {
          guard renamex_np(destination.path, location.app.path, UInt32(RENAME_EXCL)) == 0 else {
            throw SetupError("无法迁移到有下文，请检查输入法目录是否存在同名程序。")
          }
          renamed = true
        }
      }
      try location.configure(model, useGPU: useGPU)
      if let previous, let retired {
        try fm.moveItem(at: previous, to: retired)
      }
    } catch {
      let original = error
      do {
        try location.unload()
        if switched, let newApp {
          guard (!renamed || renamex_np(location.app.path, destination.path, UInt32(RENAME_EXCL)) == 0),
                renamex_np(destination.path, newApp.path, flags) == 0 else {
            throw SetupError("无法恢复原程序。已保留暂存目录 \(newApp.deletingLastPathComponent().path)。")
          }
        }
        for (url, backup) in backups {
          if let backup { try StandaloneAI.write(backup, to: url) }
          else if fm.fileExists(atPath: url.path) { try fm.removeItem(at: url) }
        }
        if backups[0].1 != nil { try location.bootstrap() }
      } catch {
        throw RecoveryFailure(errorDescription: "\(original.localizedDescription) 恢复时遇到问题，请重新运行安装器。\(error.localizedDescription)")
      }
      throw original
    }
    notify()
  }

  func install(model: LocalModel?, localFile: URL? = nil, deleteModels: Bool = false, useGPU: Bool = true) throws -> InstallResult {
    try locked {
      let stage = location.support.appendingPathComponent(".install-\(UUID().uuidString)")
      try StandaloneAI.ensureDirectory(stage)
      var preserveStage = false
      defer { if !preserveStage { try? fm.removeItem(at: stage) } }
      if settingsOnly && !fm.fileExists(atPath: location.app.path) {
        throw SetupError("未找到已安装的有下文，请先运行安装器。")
      }
      let newApp = settingsOnly ? nil : try unpack(at: stage)
      var result = InstallResult(model: model)
      if let model {
        do { try store.install(model, from: localFile) }
        catch {
          // Keep an existing installation untouched. On a fresh machine make
          // basic typing available even if the optional model cannot be fetched.
          if installed { throw error }
          result.model = nil
          result.warning = "已安装纯拼音。\(error.localizedDescription)"
        }
      }
      progress.update(result.model == nil ? "正在配置纯拼音…" : "正在启用本地 AI…", nil, false)
      let previousApp = installed
      do {
        try commit(newApp, model: result.model, useGPU: useGPU)
      } catch {
        // Keep the original app if a failed swap could not be reversed.
        if error is RecoveryFailure {
          preserveStage = previousApp && newApp != nil
          throw error
        }
        guard !previousApp, !installed, let newApp, result.model != nil,
              fm.fileExists(atPath: newApp.path) else { throw error }
        result.warning = "已安装纯拼音。\(error.localizedDescription)"
        result.model = nil
        try commit(newApp, model: nil)
      }
      if deleteModels && result.model == nil { try store.remove(try LocalModel.load(from: catalog)) }
      if !settingsOnly && !location.staged {
        progress.update("正在启用「有下文」…", nil, false)
        result.registered = (try? StandaloneAI.run(location.executable, ["--register"])) == 0
      }
      return result
    }
  }

  func uninstall(deleteModels: Bool) throws -> InstallResult {
    guard !settingsOnly else { throw SetupError("请使用安装器卸载。") }
    return try locked {
      progress.update("正在停用输入源和本地 AI…", nil, false)
      let retired = location.support.appendingPathComponent(".uninstall-\(UUID().uuidString)")
      try commit(nil, model: nil, retireTo: retired)
      if fm.fileExists(atPath: retired.path) { try fm.removeItem(at: retired) }
      if deleteModels { try store.remove(try LocalModel.load(from: catalog)) }
      return InstallResult(removed: true)
    }
  }
}
