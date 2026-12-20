import CryptoKit
import Foundation

// Runs in a separate process and only fetches public dictionary data and its metadata.
enum DictionaryInstaller {
  private struct Entry: Decodable {
    let name: String
    let sha: String
    let size: Int
  }

  private struct SlangRelease: Decodable {
    struct Asset: Decodable {
      let name: String
      let size: Int
      let digest: String?
      let browser_download_url: URL
    }
    let assets: [Asset]
  }

  private static let names = ["8105", "base", "ext", "tencent", "others"].map { $0 + ".dict.yaml" }
  private static let slangName = "web-slang.dict.yaml"
  private static let marker = "public-dictionary.json"
  private static let manager = FileManager.default

  private static func error(_ message: String) -> NSError {
    NSError(domain: "BlueRows.Dictionary", code: 1, userInfo: [NSLocalizedDescriptionKey: message])
  }

  private static func fetch(_ url: URL, with session: URLSession) async throws -> Data {
    var request = URLRequest(url: url)
    request.setValue("Youxiawen-Dictionary", forHTTPHeaderField: "User-Agent")
    let (bytes, response) = try await session.data(for: request)
    guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
      throw error("词库服务器未能提供文件（HTTP \((response as? HTTPURLResponse)?.statusCode ?? 0)）")
    }
    return bytes
  }

  // Compare Git object IDs from the directory listing before compiling any downloaded data.
  private static func matches(_ data: Data, entry: Entry) -> Bool {
    guard data.count == entry.size else { return false }
    var hash = Insecure.SHA1()
    hash.update(data: Data("blob \(data.count)\0".utf8))
    hash.update(data: data)
    return hash.finalize().map { String(format: "%02x", $0) }.joined() == entry.sha
  }

  static func update(at root: URL) async throws -> Bool {
    let build = root.appendingPathComponent("build")
    let lock = open(root.appendingPathComponent(".dictionary.lock").path, O_RDWR | O_CREAT | O_CLOEXEC, 0o600)
    guard lock >= 0 else { throw error("无法打开本机词库目录") }
    defer { close(lock) }
    guard flock(lock, LOCK_EX | LOCK_NB) == 0 else { throw error("已有词库更新正在进行") }

    let stage = root.appendingPathComponent(".dictionary-staging")
    if manager.fileExists(atPath: stage.path) { try manager.removeItem(at: stage) }
    let config = URLSessionConfiguration.ephemeral
    config.httpCookieStorage = nil
    config.urlCredentialStorage = nil
    config.timeoutIntervalForRequest = 30
    config.timeoutIntervalForResource = 180
    let session = URLSession(configuration: config)
    defer { session.invalidateAndCancel() }
    let listing = URL(string: "https://api.github.com/repos/iDvel/rime-ice/contents/cn_dicts?ref=main")!
    let entries = try JSONDecoder().decode([Entry].self, from: try await fetch(listing, with: session))
    let tables = try names.map { name -> Entry in
      guard let entry = entries.first(where: { $0.name == name }), entry.size > 0 else {
        throw error("上游词库缺少 \(name)")
      }
      return entry
    }
    let releases = URL(string: "https://api.github.com/repos/felixonmars/fcitx5-pinyin-zhwiki/releases/latest")!
    let release = try JSONDecoder().decode(SlangRelease.self, from: try await fetch(releases, with: session))
    let slangAssets = release.assets.filter { $0.name.wholeMatch(of: /web-slang-[0-9]{8}\.dict\.yaml/) != nil }
    guard let slang = slangAssets.max(by: { $0.name < $1.name }), slang.size > 0,
          let digest = slang.digest, digest.wholeMatch(of: /sha256:[0-9a-f]{64}/) != nil,
          slang.browser_download_url.scheme == "https", slang.browser_download_url.host == "github.com" else {
      throw error("官方发布中没有可校验的网络流行语词表")
    }
    var hashes = Dictionary(uniqueKeysWithValues: tables.map { ($0.name, $0.sha) })
    hashes[slangName] = digest
    if let saved = try? Data(contentsOf: build.appendingPathComponent(marker)),
       (try? JSONDecoder().decode([String: String].self, from: saved)) == hashes { return false }

    let sources = stage.appendingPathComponent("cn_dicts")
    try manager.createDirectory(at: sources, withIntermediateDirectories: true,
                                attributes: [.posixPermissions: 0o700])
    defer { try? manager.removeItem(at: stage) }
    for table in tables {
      let url = URL(string: "https://raw.githubusercontent.com/iDvel/rime-ice/main/cn_dicts/")!
        .appendingPathComponent(table.name)
      let data = try await fetch(url, with: session)
      guard matches(data, entry: table) else { throw error("公共词表校验失败，请稍后重试") }
      try data.write(to: sources.appendingPathComponent(table.name))
    }
    let slangData = try await fetch(slang.browser_download_url, with: session)
    let checksum = SHA256.hash(data: slangData).map { String(format: "%02x", $0) }.joined()
    guard slangData.count == slang.size, "sha256:" + checksum == digest else {
      throw error("网络流行语词表校验失败，请稍后重试")
    }
    try slangData.write(to: sources.appendingPathComponent(slangName))

    let nextBuild = stage.appendingPathComponent("build")
    try manager.copyItem(at: build, to: nextBuild)
    let schemaName = "rime_ice.schema.yaml"
    let schema = stage.appendingPathComponent(schemaName)
    try manager.copyItem(at: build.appendingPathComponent(schemaName), to: schema)
    try manager.copyItem(at: build.appendingPathComponent("default.yaml"), to: stage.appendingPathComponent("default.yaml"))
    let template = Bundle.main.resourceURL!.appendingPathComponent("rime_ice.dict.yaml")
    try manager.copyItem(at: template, to: stage.appendingPathComponent("rime_ice.dict.yaml"))
    for suffix in ["table.bin", "reverse.bin", "prism.bin"] {
      try manager.removeItem(at: nextBuild.appendingPathComponent("rime_ice." + suffix))
    }
    Pilot.initialize(stage.path)
    Pilot.api.deployer_initialize(nil)
    let compiled = Pilot.api.deploy_schema(schema.path)
    Pilot.api.finalize()
    guard compiled else { throw error("本机词库编译失败") }

    // Only the dictionary binaries change. Keep the exact local schema and test in a new engine.
    try manager.removeItem(at: nextBuild.appendingPathComponent(schemaName))
    try manager.copyItem(at: schema, to: nextBuild.appendingPathComponent(schemaName))
    for directory in ["lua", "opencc", "en_dicts"] {
      try manager.copyItem(at: root.appendingPathComponent(directory), to: stage.appendingPathComponent(directory))
    }
    try Data().write(to: stage.appendingPathComponent("custom_phrase.txt"))
    let probe = Process()
    probe.executableURL = Bundle.main.executableURL!
    probe.arguments = ["--smoke", stage.path]
    try probe.run()
    probe.waitUntilExit()
    guard probe.terminationStatus == 0 else { throw error("新版词库未通过选词和翻页验证") }
    try JSONEncoder().encode(hashes).write(to: nextBuild.appendingPathComponent(marker), options: .atomic)
    guard renamex_np(nextBuild.path, build.path, UInt32(RENAME_SWAP)) == 0 else {
      throw error("无法切换本机词库（\(errno)）")
    }
    return true
  }
}
