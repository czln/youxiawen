import Foundation

// URLProtocol exercises the real URLSession delegate without requiring a
// connection, a real model or any alteration of system network settings.
private final class Fixture: URLProtocol {
  static let bytes = Data("0123456789".utf8)
  override class func canInit(with request: URLRequest) -> Bool { true }
  override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
  override func stopLoading() {}
  override func startLoading() {
    let url = request.url!
    precondition(request.value(forHTTPHeaderField: "Range") == "bytes=4-")
    let full = url.lastPathComponent == "full"
    let invalid = url.lastPathComponent == "invalid"
    let status = full ? 200 : 206
    let headers = full ? ["Content-Length": "10"] :
      ["Content-Range": invalid ? "bytes 3-9/10" : "bytes 4-9/10", "Content-Length": "6"]
    let http = HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1", headerFields: headers)!
    client?.urlProtocol(self, didReceive: http, cacheStoragePolicy: .notAllowed)
    client?.urlProtocol(self, didLoad: full ? Self.bytes : Self.bytes.suffix(6))
    client?.urlProtocolDidFinishLoading(self)
  }
}

@main
struct ModelTests {
  static var passed = 0
  static func expect(_ condition: @autoclosure () throws -> Bool, _ message: String) throws {
    guard try condition() else { throw SetupError("FAILED: \(message)") }
    passed += 1
  }
  static func reject(_ operation: () throws -> Void) throws {
    do { try operation() } catch { passed += 1; return }
    throw SetupError("An invalid operation unexpectedly succeeded")
  }

  static func main() throws {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("BlueRows tests & 测试 \(UUID())")
    try StandaloneAI.ensureDirectory(root)
    defer { try? fm.removeItem(at: root) }
    let progress = InstallProgress { _, _, _ in }
    let source = root.appendingPathComponent("source.gguf")
    try Fixture.bytes.write(to: source)
    let hash = try sha256(source)
    func model(_ variant: String) -> LocalModel {
      LocalModel(name: "fixture", file: "fixture.gguf", size: 10, sha256: hash,
                 url: URL(string: "https://test.invalid/\(variant)")!)
    }
    for mode in ["resume", "full", "invalid", "cancel"] {
      let file = root.appendingPathComponent("test.part")
      try Fixture.bytes.prefix(4).write(to: file)
      let p = InstallProgress { _, _, _ in }
      if mode == "cancel" { p.cancel() }
      let transfer = try ModelTransfer(model(mode), file: file, offset: 4, progress: p)
      let config = URLSessionConfiguration.ephemeral
      config.protocolClasses = [Fixture.self]
      if mode == "invalid" || mode == "cancel" {
        try reject { try transfer.download(configuration: config) }
        try expect(Data(contentsOf: file) == Fixture.bytes.prefix(4), "\(mode) damaged existing partial download")
      } else {
        try transfer.download(configuration: config)
        try expect(Data(contentsOf: file) == Fixture.bytes, "incorrect \(mode) data")
      }
    }
    try reject { try requireSpace(1_000_000_000_000_000, at: root) }
    let dest = root.appendingPathComponent("Models")
    let store = ModelStore(destination: dest, offline: root.appendingPathComponent("missing"),
                           progress: progress, allowNetwork: false)
    let file = dest.appendingPathComponent("fixture.gguf")
    let part = file.appendingPathExtension("part")
    let item = model("local")
    try reject { try store.install(item) }
    try store.install(item, from: source)
    try expect(Data(contentsOf: file) == Fixture.bytes, "local import")
    try expect((fm.attributesOfItem(atPath: file.path)[.posixPermissions] as? NSNumber)?.intValue == 0o600,
               "model permissions")
    try store.install(item) // reuse validated cache without a source
    try Data("9876543210".utf8).write(to: file)
    let bad = root.appendingPathComponent("bad.gguf")
    try Data("1234567890".utf8).write(to: bad)
    try reject { try store.install(item, from: bad) }
    try expect(Data(contentsOf: file) == Data("9876543210".utf8), "failed verification replaced old file")
    try expect(!fm.fileExists(atPath: part.path), "failed checksum left a broken partial file")
    try fm.createSymbolicLink(at: part, withDestinationURL: source)
    try reject { try store.install(item, from: source) }
    try expect(Data(contentsOf: source) == Fixture.bytes, "symlink escaped model directory")
    try fm.removeItem(at: part)
    try Fixture.bytes.write(to: part)
    try store.install(item)
    try expect(Data(contentsOf: file) == Fixture.bytes, "completed partial file did not recover")
    try store.remove([item])
    try expect(!fm.fileExists(atPath: file.path), "delete managed weight")

    // Inject a fixture that passes the copy step but isn't in the app's
    // signed model catalog. This forces a failure AFTER the app swap.
    if CommandLine.arguments.count == 2 {
      let resources = URL(fileURLWithPath: CommandLine.arguments[1])
      let location = StandaloneAI(home: root.appendingPathComponent("account"), staged: true)
      let installer = Installation(location: location, resources: resources, settingsOnly: false, progress: progress)
      _ = try installer.install(model: nil)
      let oldFile = location.app.appendingPathComponent("prior-app-marker")
      try Data("old".utf8).write(to: oldFile)
      try StandaloneAI.ensureDirectory(location.models)
      try StandaloneAI.ensureDirectory(location.plist.deletingLastPathComponent())
      let cpuPlist = try location.agentData(for: item, useGPU: false)
      let cpuConfig = try PropertyListSerialization.propertyList(from: cpuPlist, format: nil) as! [String: Any]
      let cpuArgs = cpuConfig["ProgramArguments"] as! [String]
      try expect(cpuArgs[cpuArgs.firstIndex(of: "--n-gpu-layers")! + 1] == "0", "CPU no offload")
      try expect(cpuArgs[cpuArgs.firstIndex(of: "--llama-port")! + 1] == "0", "private server port")
      try StandaloneAI.write(cpuPlist, to: location.plist)
      try expect(!location.usesGPU, "CPU choice persisted")
      let priorCPU = try location.agentData(for: item)
      let priorArgs = (try PropertyListSerialization.propertyList(from: priorCPU, format: nil) as! [String: Any])["ProgramArguments"] as! [String]
      try expect(priorArgs[priorArgs.firstIndex(of: "--n-gpu-layers")! + 1] == "0", "restart preserves CPU selection")
      let originalPlist = try location.agentData(for: item, useGPU: true)
      try StandaloneAI.write(originalPlist, to: location.plist)
      try StandaloneAI.write(Data("prior".utf8), to: location.selection)
      do {
        _ = try installer.install(model: item, localFile: source)
        throw SetupError("expected rollback")
      } catch {
        try expect(error.localizedDescription.contains("本地模型或推理程序不完整"), "failed before swap: \(error)")
      }
      try expect(Data(contentsOf: oldFile) == Data("old".utf8), "old app not restored")
      try expect(Data(contentsOf: location.plist) == originalPlist, "old plist not restored")
      try expect(Data(contentsOf: location.selection) == Data("prior".utf8), "old choice not restored")

      // Simulate a pre-rename installation, including the installer-independent
      // developer model selection. Never touch an actual login item or IME.
      let legacy = location.legacyApp
      try fm.moveItem(at: location.app, to: legacy)
      let info = legacy.appendingPathComponent("Contents/Info.plist")
      var meta = try PropertyListSerialization.propertyList(from: Data(contentsOf: info), format: nil) as! [String: Any]
      meta["CFBundleExecutable"] = "BlueRows"
      meta["CFBundleName"] = "三行拼音"
      try PropertyListSerialization.data(fromPropertyList: meta, format: .xml, options: 0).write(to: info)
      try fm.moveItem(at: legacy.appendingPathComponent("Contents/MacOS/Youxiawen"),
                      to: legacy.appendingPathComponent("Contents/MacOS/BlueRows"))
      try fm.removeItem(at: location.selection)
      let models = try LocalModel.load(from: installer.catalog)
      let legacyAgent = try location.agentData(for: models[1])
      try StandaloneAI.write(legacyAgent, to: location.plist)
      try expect(installer.installed && location.setupSelection(in: models) == models[1], "developer AI selection")
      try StandaloneAI.write(Data(models[0].file.utf8), to: location.selection)
      try expect(location.setupSelection(in: models) == models[0], "standalone selection takes precedence")
      let marker = legacy.appendingPathComponent("prior-app-marker")
      try StandaloneAI.ensureDirectory(location.app)
      try reject { _ = try installer.install(model: nil) }
      try expect(Data(contentsOf: marker) == Data("old".utf8), "conflict overwrote previous app")
      try fm.removeItem(at: location.app)
      try reject { _ = try installer.install(model: item, localFile: source) }
      try expect(Data(contentsOf: marker) == Data("old".utf8), "migration failed to restore original name")
      try expect(!fm.fileExists(atPath: location.app.path), "incomplete migration left a duplicate app")
      try expect(Data(contentsOf: location.plist) == legacyAgent, "migration failed to restore agent")
      try expect(location.setupSelection(in: models) == models[0], "migration lost selected model")
      _ = try installer.install(model: nil)
      try expect(!fm.fileExists(atPath: legacy.path) && fm.isExecutableFile(atPath: location.executable.path),
                 "successful migration must leave exactly the renamed input method")
      let fresh = StandaloneAI(home: root.appendingPathComponent("fresh"), staged: true)
      let freshInstall = Installation(location: fresh, resources: resources, settingsOnly: false, progress: progress)
      let outcome = try freshInstall.install(model: item, localFile: source)
      try expect(outcome.warning != nil && outcome.model == nil && freshInstall.installed,
                 "fresh activation failure must retain basic typing")
      try expect(!fm.fileExists(atPath: fresh.plist.path), "failed activation left an agent")
    }
    print("Model transfer and recovery: \(passed) assertions passed")
  }
}
