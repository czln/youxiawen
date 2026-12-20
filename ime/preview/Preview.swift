import AppKit

final class TrialField: NSTextView {
  weak var trial: Trial?
  override func keyDown(with event: NSEvent) {
    if !event.modifierFlags.contains(.command), let trial, trial.handle(event) { return }
    super.keyDown(with: event)
  }
}

@main final class Trial: NSObject, NSApplicationDelegate, NSWindowDelegate, CandidateActions {
  let api = rime_get_api_stdbool().pointee
  var session: RimeSessionId = 0
  let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 600, height: 290),
                        styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false)
  let field = TrialField(frame: NSRect(x: 22, y: 128, width: 556, height: 68))
  let panel = BluePanel()
  let reading = NSTextField(labelWithString: "")
  var expanded = false
  let temporary = FileManager.default.temporaryDirectory.appendingPathComponent("YouxiawenTrial-" + UUID().uuidString)

  static func main() {
    let app = NSApplication.shared
    let delegate = Trial()
    app.setActivationPolicy(.regular)
    app.delegate = delegate
    withExtendedLifetime(delegate) { app.run() }
  }
  func applicationDidFinishLaunching(_ notification: Notification) {
    window.title = "有下文 · 独立试打"
    window.isReleasedWhenClosed = false
    window.delegate = self
    window.center()
    let body = window.contentView!
    let title = NSTextField(labelWithString: "有下文")
    title.font = .systemFont(ofSize: 24, weight: .semibold)
    title.frame = NSRect(x: 22, y: 245, width: 550, height: 32)
    let hint = NSTextField(labelWithString: "输入 shi → 点右侧 ⌄ 或按 = 翻页 → 按 1–9 选中间行")
    hint.frame = NSRect(x: 23, y: 211, width: 554, height: 23)
    let note = NSTextField(labelWithString: "仅此窗口使用体验版，不改变其他 App 的输入法。关闭即丢弃试打内容。")
    note.textColor = .secondaryLabelColor
    note.font = .systemFont(ofSize: 12)
    note.frame = NSRect(x: 23, y: 10, width: 554, height: 20)
    reading.frame = NSRect(x: 22, y: 104, width: 555, height: 20)
    reading.textColor = .secondaryLabelColor
    field.isRichText = false
    field.textContainerInset = NSSize(width: 7, height: 6)
    field.font = .systemFont(ofSize: 20)
    field.setAccessibilityLabel("试打输入框")
    field.trial = self
    [title, hint, field, reading, note].forEach { body.addSubview($0) }
    panel.inputController = self
    panel.level = .floating
    let host = NSView(frame: NSRect(x: 22, y: 26, width: 556, height: 78))
    host.frame.size.height = 96
    host.frame.origin.y = 7
    note.frame.origin.y = 244
    note.frame.origin.x = 185
    note.frame.size.width = 395
    note.font = .systemFont(ofSize: 10)
    body.addSubview(host)
    panel.embeddedHost = host
    panel.hide()
    window.makeKeyAndOrderFront(nil)
    NSApp.activate(ignoringOtherApps: true)
    window.makeFirstResponder(field)
    let manager = FileManager.default
    let data = manager.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/BlueRowsIME")
    do {
      try manager.createDirectory(at: temporary, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
      for resource in ["build", "lua", "opencc", "custom_phrase.txt"] {
        guard manager.fileExists(atPath: data.appendingPathComponent(resource).path) else { throw CocoaError(.fileNoSuchFile) }
        try manager.createSymbolicLink(at: temporary.appendingPathComponent(resource), withDestinationURL: data.appendingPathComponent(resource))
      }
      try manager.copyItem(at: data.appendingPathComponent("en_dicts"), to: temporary.appendingPathComponent("en_dicts"))
    } catch { reading.stringValue = "无法载入本机体验词库"; return }
    var traits = RimeTraits.rimeStructInit()
    let share = Bundle.main.bundleURL.appendingPathComponent("Contents/SharedSupport").path
    manager.changeCurrentDirectoryPath(share)
    traits.setCString(share, to: \.shared_data_dir)
    traits.setCString(temporary.path, to: \.user_data_dir)
    traits.setCString("rime.bluepreview", to: \.app_name)
    traits.setCString("", to: \.log_dir)
    traits.min_log_level = 2
    api.setup(&traits)
    api.initialize(nil)
    session = api.create_session()
    if session == 0 || !api.select_schema(session, "rime_ice") { reading.stringValue = "无法启动雾凇拼音"; return }
    api.set_option(session, "ascii_mode", false)
    refresh()
  }
  func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
  func windowWillClose(_ notification: Notification) { panel.hide(); NSApp.terminate(nil) }
  func applicationWillTerminate(_ notification: Notification) {
    if session != 0 { _ = api.destroy_session(session); api.finalize() }
    try? FileManager.default.removeItem(at: temporary)
  }
  func handle(_ event: NSEvent) -> Bool {
    guard session != 0 else { return false }
    let composing = !(api.get_input(session).map { String(cString: $0) } ?? "").isEmpty
    let key: Int32
    switch event.keyCode {
    case 51 where composing: key = 0xff08
    case 53 where composing: key = 0xff1b
    case 36 where composing: key = 0xff0d
    case 121 where composing: return page(up: false)
    case 116 where composing: return page(up: true)
    default:
      guard let text = event.characters, text.utf8.count == 1, let ascii = text.utf8.first,
        composing || (97...122).contains(ascii) else { return false }
      key = Int32(ascii)
    }
    let result = api.process_key(session, key, 0)
    if result { refresh() }
    return result
  }
  func selectCandidate(_ index: Int) -> Bool {
    let result = api.select_candidate(session, index)
    refresh(); return result
  }
  func page(up: Bool) -> Bool {
    let result = api.change_page(session, up)
    refresh(); return result
  }
  func refresh() {
    var commit = RimeCommit.rimeStructInit()
    if api.get_commit(session, &commit) {
      field.insertText(String(cString: commit.text), replacementRange: field.selectedRange())
      _ = api.free_commit(&commit)
      expanded = false
    }
    var ctx = RimeContext_stdbool.rimeStructInit()
    guard api.get_context(session, &ctx) else { panel.hide(); return }
    defer { _ = api.free_context(&ctx) }
    let menu = ctx.menu
    let raw = ctx.composition.preedit.map { String(cString: $0) } ?? ""
    reading.stringValue = raw.isEmpty ? "拼音：等待输入" : "拼音：" + raw
    if menu.num_candidates == 0 { panel.hide(); expanded = false; return }
    let page = Int(menu.page_no), size = Int(menu.page_size)
    if page > 0 { expanded = true }
    let words = (0..<Int(menu.num_candidates)).map { String(cString: menu.candidates[$0].text) }
    let rows = candidateRows(api: api, session: session, page: page, size: size, current: words,
                             expanded: expanded, last: menu.is_last_page)
    panel.position = window.convertToScreen(NSRect(x: 22, y: 103, width: 1, height: 20))
    panel.update(rows: rows, labels: [], highlighted: Int(menu.highlighted_candidate_index), page: page,
                 last: menu.is_last_page, size: size)
  }
}
