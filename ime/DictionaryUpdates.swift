import AppKit

// All scheduling and UI state belong to the input method's main run loop.
final class DictionaryUpdates {
  private let defaults: UserDefaults
  private var timer: Timer?
  private var worker: Process?
  var didInstall: (() -> Void)?

  private static let periods = [(0, "关闭"), (1, "每天"), (7, "每周"), (30, "每 30 天")]
  private var days: Int { defaults.integer(forKey: "dictionary.intervalDays") }
  var isUpdating: Bool { worker != nil }
  var menuStatus: String? {
    guard !isUpdating, defaults.object(forKey: "dictionary.finished") != nil else { return nil }
    if defaults.string(forKey: "dictionary.result")?.hasPrefix("更新失败") == true {
      return "上次更新失败，详情见设置"
    }
    return status
  }
  var status: String {
    if isUpdating { return "正在检查并更新公共词库…" }
    guard let result = defaults.string(forKey: "dictionary.result"),
          let date = defaults.object(forKey: "dictionary.finished") as? Date else { return "尚未检查公共词库" }
    return result + " · " + DateFormatter.localizedString(from: date, dateStyle: .short, timeStyle: .short)
  }

  init(defaults: UserDefaults = .standard) {
    self.defaults = defaults
    defaults.register(defaults: ["dictionary.intervalDays": StandaloneAI.isBundled ? 0 : 7])
  }

  func schedule() {
    timer?.invalidate()
    timer = nil
    guard days > 0, !isUpdating else { return }
    let success = defaults.object(forKey: "dictionary.success") as? Date ?? .distantPast
    let attempt = defaults.object(forKey: "dictionary.attempt") as? Date ?? .distantPast
    let due = max(success.addingTimeInterval(Double(days) * 86_400), attempt.addingTimeInterval(3600))
    timer = Timer.scheduledTimer(withTimeInterval: max(1, due.timeIntervalSinceNow), repeats: false) {
      [weak self] _ in self?.check()
    }
    timer?.tolerance = 30
  }

  func check() {
    guard !isUpdating else { return }
    timer?.invalidate()
    defaults.set(Date(), forKey: "dictionary.attempt")
    let child = Process()
    child.executableURL = Bundle.main.executableURL
    child.arguments = ["--update-dictionary", Pilot.data]
    child.qualityOfService = .utility
    let output = Pipe()
    child.standardOutput = output
    child.standardError = FileHandle.nullDevice
    worker = child
    child.terminationHandler = { [weak self] child in
      let detail = String(decoding: output.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        .trimmingCharacters(in: .whitespacesAndNewlines)
      DispatchQueue.main.async { self?.finish(code: child.terminationStatus, detail: detail) }
    }
    do { try child.run() }
    catch { finish(code: 1, detail: error.localizedDescription) }
  }

  private func finish(code: Int32, detail: String) {
    worker = nil
    let now = Date()
    let result: String
    if code == 0 || code == 10 {
      result = code == 0 ? "公共词库已更新" : "公共词库已是最新"
      defaults.set(now, forKey: "dictionary.success")
      if code == 0 { didInstall?() }
    } else {
      result = detail.isEmpty ? "更新失败，已保留原词库" : "更新失败，" + detail
    }
    defaults.set(result, forKey: "dictionary.result")
    defaults.set(now, forKey: "dictionary.finished")
    schedule()
  }

  func showSettings() {
    let alert = NSAlert()
    alert.messageText = "词库更新设置"
    alert.informativeText = "自动检查雾凇拼音和网络流行语词库的频率\n\n" + status
    let popup = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 220, height: 26))
    for (value, title) in Self.periods {
      popup.addItem(withTitle: title)
      popup.lastItem?.tag = value
    }
    popup.selectItem(withTag: days)
    popup.setAccessibilityLabel("自动更新频率")
    alert.accessoryView = popup
    alert.addButton(withTitle: "保存")
    alert.addButton(withTitle: "取消")
    NSApp.activate(ignoringOtherApps: true)
    guard alert.runModal() == .alertFirstButtonReturn else { return }
    defaults.set(popup.selectedTag(), forKey: "dictionary.intervalDays")
    schedule()
  }
}
