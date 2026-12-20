import InputMethodKit
import Carbon

final class PilotDelegate: NSObject, NSApplicationDelegate {
  let panel: BluePanel? = BluePanel()
  let ghostPanel = GhostPanel()
  let aiClient = AICompletionClient()
  let config: SquirrelConfig? = SquirrelConfig()
  let updates = DictionaryUpdates()
  let controllers = NSHashTable<SquirrelInputController>.weakObjects()
  override init() {
    super.init()
    panel?.onFrameUpdated = { [weak self] _ in
      guard let self = self,
            let controller = self.panel?.inputController as? SquirrelInputController else { return }
      controller.relayoutVisibleGhostForPanelUpdate()
    }
  }
  func applicationDidFinishLaunching(_ notification: Notification) {
    updates.didInstall = { [weak self] in self?.reloadWhenIdle() }
    updates.schedule()
    if StandaloneAI.isBundled {
      DistributedNotificationCenter.default().addObserver(self, selector: #selector(didChangeModel(_:)),
        name: StandaloneAI.changed, object: nil, suspensionBehavior: .deliverImmediately)
    }
    aiClient.checkHealthAndAutoStartIfNeeded()
    NSWorkspace.shared.notificationCenter.addObserver(self, selector: #selector(didWake),
      name: NSWorkspace.didWakeNotification, object: nil)
  }
  @objc private func didWake() { updates.schedule() }
  @objc private func didChangeModel(_ notification: Notification) {
    aiClient.refreshInstallation(changed: true)
    for controller in controllers.allObjects { controller.didChangeAIModel() }
  }

  private func reloadWhenIdle() {
    let clients = controllers.allObjects
    if clients.contains(where: { $0.isComposing }) {
      DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in self?.reloadWhenIdle() }
      return
    }
    for client in clients { client.releaseDictionarySession() }
  }
  func loadSettings(for schema: String) { _ = config?.openBaseConfig() }
}

extension NSApplication {
  var squirrelAppDelegate: PilotDelegate { delegate as! PilotDelegate }
}

@main
struct Pilot {
  static let data = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/BlueRowsIME").path
  static let sourceID = "local.inputmethod.BlueRows"
  static let api = rime_get_api_stdbool().pointee

  static func initialize(_ path: String) {
    let shared = Bundle.main.bundleURL.appendingPathComponent("Contents/SharedSupport").path
    FileManager.default.changeCurrentDirectoryPath(shared)
    var traits = RimeTraits.rimeStructInit()
    traits.setCString(shared, to: \.shared_data_dir)
    traits.setCString(path, to: \.user_data_dir)
    traits.setCString("rime.bluerows", to: \.app_name)
    traits.setCString("", to: \.log_dir)
    traits.min_log_level = 2
    api.setup(&traits)
    api.initialize(nil)
  }

  static func smoke(_ path: String, firstRun: Bool = false) -> Bool {
    for key in ["InputMethodServerControllerClass", "InputMethodServerDelegateClass"] {
      guard let name = Bundle.main.object(forInfoDictionaryKey: key) as? String,
            NSClassFromString(name) == SquirrelInputController.self else {
        print("Invalid InputMethodKit class for \(key)")
        return false
      }
    }
    initialize(path)
    defer { api.finalize() }
    let session = api.create_session()
    defer { _ = api.destroy_session(session) }
    guard session != 0 else { return false }
    if !firstRun && !api.select_schema(session, "rime_ice") { return false }
    func snapshot() -> (Int, Bool, [CandidateRow])? {
      var context = RimeContext_stdbool.rimeStructInit()
      guard api.get_context(session, &context) else { return nil }
      defer { _ = api.free_context(&context) }
      let menu = context.menu
      guard menu.page_size == 9 else { return nil }
      let current = (0..<Int(menu.num_candidates)).map { String(cString: menu.candidates[$0].text) }
      return (Int(menu.page_no), menu.is_last_page, candidateRows(api: api, session: session,
        page: Int(menu.page_no), size: Int(menu.page_size), current: current,
        expanded: menu.page_no > 0, last: menu.is_last_page))
    }
    // A new user has no saved schema. Verify the actual default, without
    // forcing rime_ice or teaching these examples to a live profile.
    if firstRun {
      for (sequence, word) in [("nihao", "你好"), ("zhongguo", "中国"), ("hello", "hello")] {
        for byte in sequence.utf8 {
          guard api.process_key(session, Int32(byte), 0) else { return false }
        }
        guard let row = snapshot()?.2.first, row.words.contains(word) else {
          print("Missing first-run candidate for \(sequence)")
          return false
        }
        api.clear_composition(session)
      }
    }
    for byte in "shi".utf8 { guard api.process_key(session, Int32(byte), 0) else { return false } }
    guard let first = snapshot(), first.2.count == 1, first.2[0].words.count == 9,
          api.change_page(session, false), let second = snapshot(), second.0 == 1,
          second.2.map(\.page) == [0, 1, 2], second.2[0].words == first.2[0].words,
          api.change_page(session, false), let third = snapshot(), third.2[1].words == second.2[2].words,
          api.change_page(session, true), api.select_candidate(session, 18) else { return false }
    var commit = RimeCommit.rimeStructInit()
    guard api.get_commit(session, &commit) else { return false }
    defer { _ = api.free_commit(&commit) }
    return String(cString: commit.text) == second.2[2].words[0]
  }

  static func main() {
    let args = CommandLine.arguments
    if args.count == 3 && ["--prepare-profile", "--smoke", "--smoke-first-run"].contains(args[1]) {
      do { try BundledProfile.prepare(args[2]) }
      catch { print(error.localizedDescription); exit(1) }
      if args[1] == "--prepare-profile" { exit(0) }
      exit(smoke(args[2], firstRun: args[1] == "--smoke-first-run") ? 0 : 1)
    }
    if args.count == 3 && args[1] == "--update-dictionary" {
      let root = URL(fileURLWithPath: args[2], isDirectory: true)
      Task {
        do {
          let changed = try await DictionaryInstaller.update(at: root)
          exit(changed ? 0 : 10)
        } catch {
          print(error.localizedDescription)
          exit(1)
        }
      }
      dispatchMain()
    }
    if args.dropFirst().first == "--register" {
      let status = TISRegisterInputSource(Bundle.main.bundleURL as CFURL)
      print("register: \(status)")
      let filter = [kTISPropertyInputSourceID as String: sourceID + ".Hans"] as CFDictionary
      // Registration can be asynchronous. An existing source on upgrade
      // may already be enabled, in which case no second request is needed.
      for _ in 0..<12 {
        if let sources = TISCreateInputSourceList(filter, true)?.takeRetainedValue() as? [TISInputSource],
           let source = sources.first {
          if let enabled = TISGetInputSourceProperty(source, kTISPropertyInputSourceIsEnabled),
             CFBooleanGetValue(Unmanaged<CFBoolean>.fromOpaque(enabled).takeUnretainedValue()) { exit(0) }
          let result = TISEnableInputSource(source)
          print("enable: \(result)")
          exit(result == noErr ? 0 : 1)
        }
        Thread.sleep(forTimeInterval: 0.1)
      }
      exit(1)
    }
    if args.dropFirst().first == "--select" {
      let filter = [kTISPropertyInputSourceID as String: sourceID + ".Hans"] as CFDictionary
      guard let sources = TISCreateInputSourceList(filter, false)?.takeRetainedValue() as? [TISInputSource] else { exit(1) }
      guard let source = sources.first else { exit(1) }
      let result = TISSelectInputSource(source)
      print("select: \(result)")
      exit(result == noErr ? 0 : 1)
    }
    do { try BundledProfile.prepare(data) }
    catch { NSLog("有下文: %@", error.localizedDescription); exit(1) }
    let app = NSApplication.shared
    let delegate = PilotDelegate()
    app.delegate = delegate
    app.setActivationPolicy(.accessory)
    initialize(data)
    _ = delegate.config?.openBaseConfig()
    guard let server = IMKServer(name: sourceID + "_Connection", bundleIdentifier: sourceID) else { exit(1) }
    withExtendedLifetime((server, delegate)) { app.run() }
    api.finalize()
  }
}
