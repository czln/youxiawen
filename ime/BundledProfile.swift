import Foundation

/// Only standalone builds contain a public profile. Never copy a user's
/// learning databases or run a typing probe against their live profile.
enum BundledProfile {
  private static let fm = FileManager.default
  static let isStandalone = Bundle.main.object(forInfoDictionaryKey: "BlueRowsStandalone") as? Bool == true

  private static func failure(_ message: String) -> Error {
    NSError(domain: "BlueRows.Profile", code: 1, userInfo: [NSLocalizedDescriptionKey: message])
  }

  private static func attributes(_ url: URL, _ type: FileAttributeType) throws -> [FileAttributeKey: Any]? {
    do {
      let attrs = try fm.attributesOfItem(atPath: url.path)
      guard attrs[.type] as? FileAttributeType == type else {
        throw failure("词库路径类型异常，未覆盖 \(url.lastPathComponent)")
      }
      return attrs
    } catch CocoaError.fileReadNoSuchFile { return nil }
  }

  private static func directory(_ url: URL) throws {
    if try attributes(url, .typeDirectory) == nil {
      try fm.createDirectory(at: url, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    }
  }

  private static func missing(_ file: URL) throws -> Bool {
    let attrs = try attributes(file, .typeRegular)
    return (attrs?[.size] as? NSNumber)?.intValue ?? 0 == 0
  }

  // The three binary files form one unit. Mixing a new table with an
  // older prism after an incomplete update can break candidate selection.
  private static func prepareBuild(from source: URL, to build: URL) throws {
    let exists = try attributes(build, .typeDirectory) != nil
    let files = try fm.contentsOfDirectory(atPath: source.path)
    let missingNames = try files.filter { try missing(build.appendingPathComponent($0)) }
    guard !missingNames.isEmpty else { return }
    var replacements = Set(missingNames)
    for name in missingNames where name.hasSuffix(".bin") {
      let prefix = name.split(separator: ".")[0] + "."
      replacements.formUnion(files.filter { $0.hasPrefix(prefix) && $0.hasSuffix(".bin") })
    }
    let stage = build.deletingLastPathComponent().appendingPathComponent(".build-\(UUID().uuidString)")
    defer { try? fm.removeItem(at: stage) }
    if exists { try fm.copyItem(at: build, to: stage) }
    else { try directory(stage) }
    for name in replacements {
      let target = stage.appendingPathComponent(name)
      if fm.fileExists(atPath: target.path) { try fm.removeItem(at: target) }
      try fm.copyItem(at: source.appendingPathComponent(name), to: target)
    }
    if replacements.contains("rime_ice.table.bin") {
      let marker = stage.appendingPathComponent("public-dictionary.json")
      if fm.fileExists(atPath: marker.path) { try fm.removeItem(at: marker) }
    }
    guard renamex_np(stage.path, build.path, UInt32(exists ? RENAME_SWAP : RENAME_EXCL)) == 0 else {
      throw failure("无法切换本机词典（\(errno)）")
    }
  }

  private static func supplement(from source: URL, to destination: URL) throws {
    try directory(destination)
    for item in try fm.contentsOfDirectory(at: source, includingPropertiesForKeys: [.isDirectoryKey]) {
      let target = destination.appendingPathComponent(item.lastPathComponent)
      if try item.resourceValues(forKeys: [.isDirectoryKey]).isDirectory == true {
        try supplement(from: item, to: target)
      } else if try attributes(target, .typeRegular) == nil {
        let temp = destination.appendingPathComponent(".resource-\(UUID().uuidString)")
        defer { try? fm.removeItem(at: temp) }
        try fm.copyItem(at: item, to: temp)
        try fm.moveItem(at: temp, to: target)
      }
    }
  }

  static func prepare(_ path: String) throws {
    guard isStandalone else { return }
    let root = URL(fileURLWithPath: path, isDirectory: true)
    let source = Bundle.main.resourceURL!.appendingPathComponent("Profile")
    try directory(root)
    let lock = open(root.appendingPathComponent(".dictionary.lock").path,
                    O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0o600)
    guard lock >= 0 else { throw failure("无法打开词库锁") }
    defer { close(lock) }
    guard flock(lock, LOCK_EX | LOCK_NB) == 0 else {
      // An updater may be downloading data for several minutes. A running
      // installation can keep using the old, atomically published build.
      if fm.fileExists(atPath: root.appendingPathComponent("build/rime_ice.table.bin").path) { return }
      throw failure("正在准备词库，请稍后重试")
    }
    for name in ["lua", "en_dicts", "opencc"] {
      try supplement(from: source.appendingPathComponent(name), to: root.appendingPathComponent(name))
    }
    let phrase = root.appendingPathComponent("custom_phrase.txt")
    if try attributes(phrase, .typeRegular) == nil {
      try Data().write(to: phrase, options: .withoutOverwriting)
      try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: phrase.path)
    }
    try prepareBuild(from: source.appendingPathComponent("build"), to: root.appendingPathComponent("build"))
  }
}
