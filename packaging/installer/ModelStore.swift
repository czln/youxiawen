import CryptoKit
import Foundation

typealias ProgressUpdate = (_ message: String, _ fraction: Double?, _ cancellable: Bool) -> Void

final class InstallProgress: @unchecked Sendable {
  let update: ProgressUpdate
  private let lock = NSLock()
  private var cancelled = false

  init(_ update: @escaping ProgressUpdate) { self.update = update }
  func cancel() { lock.withLock { cancelled = true } }
  var isCancelled: Bool { lock.withLock { cancelled } }
  func check() throws {
    if isCancelled { throw SetupError("已取消模型安装。下次可以继续下载。") }
  }
}

func requireSpace(_ bytes: Int64, at directory: URL) throws {
  let attrs = try FileManager.default.attributesOfFileSystem(forPath: directory.path)
  if let available = attrs[.systemFreeSize] as? NSNumber, available.int64Value < bytes + 32_000_000 {
    let amount = ByteCountFormatter.string(fromByteCount: bytes + 32_000_000, countStyle: .file)
    throw SetupError("可用空间不足，请至少保留 \(amount) 后重试。")
  }
}

func sha256(_ url: URL, progress: InstallProgress? = nil) throws -> String {
  let input = try FileHandle(forReadingFrom: url)
  defer { try? input.close() }
  var hash = SHA256()
  while let block = try input.read(upToCount: 1 << 20), !block.isEmpty {
    try progress?.check()
    hash.update(data: block)
  }
  return hash.finalize().map { String(format: "%02x", $0) }.joined()
}

struct ModelStore {
  let destination: URL
  let offline: URL
  let progress: InstallProgress
  let allowNetwork: Bool
  private let fm = FileManager.default

  private func size(_ file: URL) throws -> Int64? {
    do {
      let attrs = try fm.attributesOfItem(atPath: file.path)
      guard attrs[.type] as? FileAttributeType == .typeRegular,
            (attrs[.referenceCount] as? NSNumber)?.intValue == 1 else {
        throw SetupError("模型路径异常，未修改 \(file.lastPathComponent)。")
      }
      return (attrs[.size] as? NSNumber)?.int64Value
    } catch CocoaError.fileReadNoSuchFile { return nil }
  }

  func remove(_ models: [LocalModel]) throws {
    for model in models {
      for suffix in ["", ".part"] {
        let file = destination.appendingPathComponent(model.file + suffix)
        if try size(file) != nil { try fm.removeItem(at: file) }
      }
    }
  }

  func install(_ model: LocalModel, from local: URL? = nil) throws {
    try StandaloneAI.ensureDirectory(destination)
    let file = destination.appendingPathComponent(model.file)
    let part = file.appendingPathExtension("part")
    let source = local ?? offline.appendingPathComponent(model.file)
    let check: (URL) throws -> Bool = { path in
      self.progress.update("正在校验 \(model.name)…", nil, true)
      return try sha256(path, progress: self.progress) == model.sha256
    }
    if try size(file) == model.size, try check(file) { return }
    let offset = try size(part) ?? 0
    let hasOfflineModel = local != nil || fm.fileExists(atPath: source.path)
    if local?.standardizedFileURL == part.standardizedFileURL {
      throw SetupError("请选择完整的 GGUF 文件，不能导入正在下载的临时文件。")
    }
    if offset > model.size { try fm.removeItem(at: part) }
    try progress.check()
    if hasOfflineModel {
      try requireSpace(model.size, at: destination)
      guard try size(source) == model.size else { throw SetupError("模型大小不正确。请使用 \(model.file)。") }
      progress.update("正在复制本地模型…", 0, true)
      if fm.fileExists(atPath: part.path) { try fm.removeItem(at: part) }
      try fm.copyItem(at: source, to: part)
    } else if offset != model.size {
      guard allowNetwork else { throw SetupError("没有可用的离线模型。") }
      let start = min(try size(part) ?? 0, model.size)
      try requireSpace(model.size - start, at: destination)
      if start == 0 { try StandaloneAI.write(Data(), to: part) }
      let transfer = try ModelTransfer(model, file: part, offset: start, progress: progress)
      try transfer.download()
    }
    try progress.check()
    guard try size(part) == model.size, try check(part) else {
      try fm.removeItem(at: part)
      throw SetupError("模型大小或 SHA-256 校验失败，已丢弃未通过校验的文件。请重新安装模型。")
    }
    try progress.check()
    try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: part.path)
    guard rename(part.path, file.path) == 0 else { throw SetupError("无法保存模型，请检查磁盘空间和权限。") }
  }
}

/// All callbacks run on the serial URLSession delegate queue. The worker
/// waits off the main thread, keeping the partial file on interruption.
final class ModelTransfer: NSObject, URLSessionDataDelegate, @unchecked Sendable {
  let model: LocalModel
  let progress: InstallProgress
  private let output: FileHandle
  private let done = DispatchSemaphore(value: 0)
  private var written: Int64
  private var failure: Error?
  private var lastUpdate = Date.distantPast

  init(_ model: LocalModel, file: URL, offset: Int64, progress: InstallProgress) throws {
    self.model = model
    self.progress = progress
    written = offset
    let fd = open(file.path, O_WRONLY | O_NOFOLLOW | O_CLOEXEC)
    guard fd >= 0 else { throw SetupError("无法写入临时模型文件。") }
    output = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    try output.seek(toOffset: UInt64(offset))
  }

  func download(configuration config: URLSessionConfiguration = .ephemeral) throws {
    var request = URLRequest(url: model.url)
    request.setValue("identity", forHTTPHeaderField: "Accept-Encoding")
    if written > 0 { request.setValue("bytes=\(written)-", forHTTPHeaderField: "Range") }
    config.httpCookieStorage = nil
    config.urlCredentialStorage = nil
    config.timeoutIntervalForRequest = 45
    config.timeoutIntervalForResource = 7200
    let session = URLSession(configuration: config, delegate: self, delegateQueue: nil)
    defer { session.invalidateAndCancel(); try? output.close() }
    let task = session.dataTask(with: request)
    progress.update("正在连接模型下载站…", Double(written) / Double(model.size), true)
    task.resume()
    while done.wait(timeout: .now() + 0.2) == .timedOut {
      if progress.isCancelled { task.cancel() }
    }
    try progress.check()
    if let failure { throw failure }
    try output.synchronize()
  }

  func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                  newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
    completionHandler(request.url?.scheme == "https" ? request : nil)
  }

  static func responseOffset(status: Int, range: String?, offset: Int64, size: Int64) throws -> Int64 {
    // Some CDNs ignore a Range header. A full response must replace the partial file.
    if status == 200 { return 0 }
    if status == 206, range == "bytes \(offset)-\(size - 1)/\(size)" { return offset }
    throw SetupError("下载站没有返回所需的模型内容（HTTP \(status)）。请稍后重试。")
  }

  func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive response: URLResponse,
                  completionHandler: @escaping (URLSession.ResponseDisposition) -> Void) {
    do {
      guard let http = response as? HTTPURLResponse else { throw SetupError("无法连接模型下载站。") }
      let offset = try Self.responseOffset(status: http.statusCode, range: http.value(forHTTPHeaderField: "Content-Range"),
                                           offset: written, size: model.size)
      guard response.expectedContentLength < 0 || response.expectedContentLength == model.size - offset else {
        throw SetupError("下载站返回的模型大小不正确。")
      }
      if offset != written {
        try output.truncate(atOffset: 0)
        written = 0
      }
      completionHandler(.allow)
    } catch {
      failure = error
      completionHandler(.cancel)
    }
  }

  func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
    guard failure == nil else { return }
    do {
      try progress.check()
      guard written + Int64(data.count) <= model.size else { throw SetupError("下载内容超过预期大小。") }
      try output.write(contentsOf: data)
      written += Int64(data.count)
      if Date().timeIntervalSince(lastUpdate) >= 0.1 {
        let fraction = Double(written) / Double(model.size)
        progress.update("正在下载 \(model.name) · \(Int(fraction * 100))%", fraction, true)
        lastUpdate = Date()
      }
    } catch {
      failure = error
      dataTask.cancel()
    }
  }

  func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
    if failure == nil { failure = error }
    done.signal()
  }
}
