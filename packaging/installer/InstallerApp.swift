import SwiftUI

@main
@MainActor
final class InstallerApp: NSObject, NSApplicationDelegate, NSWindowDelegate {
  private var window: NSWindow!
  private var state: InstallerState!
  private var snapshot: URL?

  static func main() {
    let args = Array(CommandLine.arguments.dropFirst())
    let resources = Bundle.main.resourceURL!
    let settings = Bundle.main.bundleIdentifier == "local.inputmethod.BlueRows.settings"
    var location = StandaloneAI(home: FileManager.default.homeDirectoryForCurrentUser)
    let delegate = InstallerApp()
    if args.first == "--test-root" {
      do {
        guard args.count >= 3 else { throw SetupError("Missing test root or action") }
        let home = URL(fileURLWithPath: args[1], isDirectory: true).resolvingSymlinksInPath()
        let marker = home.appendingPathComponent(".bluerows-test")
        guard home.path != location.home.resolvingSymlinksInPath().path,
              try String(contentsOf: marker, encoding: .utf8) == "isolated" else {
          throw SetupError("Refusing to stage outside a marked test directory")
        }
        location = StandaloneAI(home: home, staged: true)
        if args[2] == "snapshot" {
          delegate.snapshot = home.appendingPathComponent("installer.png")
        } else {
          let progress = InstallProgress { msg, _, _ in print(msg) }
          let installer = Installation(location: location, resources: resources, settingsOnly: settings, progress: progress)
          let models = try LocalModel.load(from: installer.catalog)
          let result: InstallResult
          let gpu = !args.contains("--cpu")
          let localFile: URL?
          if let index = args.firstIndex(of: "--model-file"), index + 1 < args.count {
            localFile = URL(fileURLWithPath: args[index + 1])
          } else { localFile = nil }
          switch args[2] {
          case "basic": result = try installer.install(model: nil, deleteModels: args.last == "--delete-models")
          case "light": result = try installer.install(model: models[0], localFile: localFile, useGPU: gpu)
          case "standard": result = try installer.install(model: models[1], localFile: localFile, useGPU: gpu)
          case "uninstall": result = try installer.uninstall(deleteModels: args.last == "--delete-models")
          default: throw SetupError("Unknown staging action")
          }
          if let warning = result.warning { print(warning); exit(3) }
          print(result.removed ? "Uninstalled" : result.model?.name ?? "Basic")
          exit(0)
        }
      } catch { print(error.localizedDescription); exit(1) }
    }
    let app = NSApplication.shared
    do { delegate.state = try InstallerState(location: location, resources: resources, settingsOnly: settings) }
    catch {
      let alert = NSAlert(error: error)
      alert.runModal()
      exit(1)
    }
    app.delegate = delegate
    app.setActivationPolicy(delegate.snapshot == nil ? .regular : .accessory)
    withExtendedLifetime(delegate) { app.run() }
  }

  func applicationDidFinishLaunching(_ notification: Notification) {
    let host = NSHostingView(rootView: InstallerView(state: state))
    window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 550, height: 600),
                      styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false)
    window.delegate = self
    window.title = state.title
    window.titlebarAppearsTransparent = true
    window.titleVisibility = .hidden
    window.contentView = host
    window.center()
    window.isReleasedWhenClosed = false
    if let snapshot {
      host.layoutSubtreeIfNeeded()
      DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) {
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { exit(2) }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        guard let bytes = bitmap.representation(using: .png, properties: [:]) else { exit(2) }
        do { try bytes.write(to: snapshot); exit(0) } catch { exit(2) }
      }
      return
    }
    let menu = NSMenu()
    let appMenu = NSMenu()
    appMenu.addItem(withTitle: "退出", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
    menu.addItem(withTitle: state.title, action: nil, keyEquivalent: "").submenu = appMenu
    let edit = NSMenu(title: "编辑")
    for (title, action, key) in [("剪切", #selector(NSText.cut(_:)), "x"),
                                 ("复制", #selector(NSText.copy(_:)), "c"),
                                 ("粘贴", #selector(NSText.paste(_:)), "v"),
                                 ("全选", #selector(NSText.selectAll(_:)), "a")] {
      edit.addItem(withTitle: title, action: action, keyEquivalent: key)
    }
    menu.addItem(withTitle: edit.title, action: nil, keyEquivalent: "").submenu = edit
    NSApp.mainMenu = menu
    window.makeKeyAndOrderFront(nil)
    NSApp.activate(ignoringOtherApps: true)
  }

  func windowShouldClose(_ sender: NSWindow) -> Bool { !state.busy }
  func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
    state.busy ? .terminateCancel : .terminateNow
  }
  func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
}
