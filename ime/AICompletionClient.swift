import AppKit
import Carbon
import InputMethodKit

/// Async HTTP client and per-app session buffer for local AI Tab completion & homophone reranking daemon.
final class AICompletionClient {
  struct Preset {
    let id: String
    let title: String
    let threshold: Double
  }

  enum DaemonState: Equatable {
    case unknown
    case online(model: String)
    case offline
  }

  static let presets: [Preset] = [
    Preset(id: "strict", title: "高确信（少而准）", threshold: 0.45),
    Preset(id: "balanced", title: "均衡体验（默认）", threshold: 0.20),
    Preset(id: "active", title: "积极提示（高频体验）", threshold: 0.12)
  ]

  static let launchAgentLabel = "local.inputmethod.BlueRows.ai"
  private static let baseURL = URL(string: "http://127.0.0.1:18181")!
  private static let asciiDebounceInterval: TimeInterval = 0.025
  private static let composingDebounceInterval: TimeInterval = 0.045
  private static let codeComposingDebounceInterval: TimeInterval = 0.015
  private static let backspaceDebounceInterval: TimeInterval = 0.060
  private static let caretMoveDebounceInterval: TimeInterval = 0.090
  private static let rerankDebounceInterval: TimeInterval = 0.008
  private static let idleResetInterval: TimeInterval = 120
  private static let historyIdleResetInterval: TimeInterval = 1800
  private static let maxHistoryItems = 4
  private static let maxHistoryItemChars = 120
  private static let maxRollingChars = 600
  private static let maxRecordableUTF16 = 4096
  private static let maxRecordBodyBytes = 65_536
  private static let maxFieldReadChars = 600
  private static let maxSuffixReadChars = 300
  private static let maxSplitContextChars = 600
  private static let sentenceDelimiters: Set<Character> = ["。", "！", "？", "!", "?", "\n"]
  private static let clauseContextDelimiters: Set<Character> = ["。", "！", "？", "!", "?", "\n"]

  // A Return after an unfinished credential assignment must not authorize
  // recording the value on the next line. Keep these keys aligned with corpus_extract.py.
  private static let unfinishedCredential: NSRegularExpression = {
    let prefix = #"(?:api|access|auth|refresh|bearer|id|session|csrf|oauth|bot|github|gh|hf|openai|anthropic|slack|jwt|user|admin|service|app|db|database|master|root|login|ssh|tls|ssl|webhook|signing|client|private|secret)"#
    let english = #"(?<![a-z0-9_])(?:[a-z0-9_]*(?:password|passwd|passphrase|secret)|(?:\#(prefix)[_-]?){1,2}(?:token|key)|(?:\#(prefix)[_-]?)?pwd|token)"#
    let quotes = [("\"", "\""), ("'", "'"), ("“", "”"), ("‘", "’"), ("＂", "＂"), ("＇", "＇")]
    let openValue = quotes.map { open, close in
      #"\#(open)(?:\\[\s\S]|[^\#(close)\\])*\\?"#
    }.joined(separator: "|")
    let pattern = #"(?:\#(english)|密码|口令|密钥|秘钥|令牌)["'“”‘’＂＇]?\s*[:：=＝是为]\s*(?:\#(openValue))?\z"#
    return try! NSRegularExpression(pattern: pattern, options: .caseInsensitive)
  }()

  private static let enabledKey = "aiEnabled"
  private static let rerankEnabledKey = "aiRerankEnabled"
  private static let presetKey = "aiPreset"

  typealias HTTPTransport = (URLRequest, @escaping (Data?, HTTPURLResponse?, Error?) -> Void) -> URLSessionDataTask?

  private struct AcceptedHistoryEntry {
    let seq: Int
    let text: String
    let time: Date
  }

  private struct AppBuffer {
    var sessionId: String = UUID().uuidString
    // Ephemeral inference context: used for /predict and /rerank ONLY, never sent to /record or recentHistory.
    var ephemeralContext: String = ""
    var preCompositionFieldText: String = ""
    var preCompositionSuffixText: String = ""
    var hasPreCompositionSnapshot: Bool = false
    // Recordable user-authored buffer: extended ONLY by sourced commits while isEnabled && !isSecureInputActive.
    // Paragraph-atomic (R2/R7/A3): never truncated by 600-char rolling cap; if > 4096 UTF-16 units or tainted, drop recording until Return.
    var recordableParagraph: String = ""
    var recordableSentence: String = ""
    var pendingRecordSentences: [String] = []
    var recordableOverflowed: Bool = false
    var recordableTainted: Bool = false
    // A plain Return is delivered to the host after our callback. Remember only its
    // offset so the next edit can verify that the host actually started a paragraph.
    var returnCaretUTF16: Int?
    var recordableStartUTF16: Int?
    var expectedCaretUTF16: Int?
    var acceptedTabInParagraph: Bool = false
    var hostObservedProgress: Bool = false
    // Server-ACK-gated multi-turn history ordered by monotonic record_seq.
    var acceptedHistoryEntries: [AcceptedHistoryEntry] = []
    var lastHistoryTime: Date = .distantPast
    var lastCommitTime: Date = .distantPast

    var recentHistory: [String] {
      acceptedHistoryEntries.map(\.text)
    }

    mutating func clearRecordable() {
      recordableParagraph = ""
      recordableSentence = ""
      pendingRecordSentences = []
      recordableOverflowed = false
      recordableTainted = false
      returnCaretUTF16 = nil
      recordableStartUTF16 = nil
      expectedCaretUTF16 = nil
      acceptedTabInParagraph = false
      hostObservedProgress = false
    }

    /// A3/C4: Marks the current paragraph unrecoverable for recording until the next paragraph boundary (Return).
    /// Preserves `recordableOverflowed` and prevents subsequent typing from starting a fake clean paragraph.
    mutating func taintRecordable() {
      recordableParagraph = ""
      recordableSentence = ""
      pendingRecordSentences = []
      returnCaretUTF16 = nil
      recordableStartUTF16 = nil
      expectedCaretUTF16 = nil
      acceptedTabInParagraph = false
      recordableTainted = true
    }

    mutating func clearAllVolatile() {
      ephemeralContext = ""
      preCompositionFieldText = ""
      preCompositionSuffixText = ""
      hasPreCompositionSnapshot = false
      clearRecordable()
      acceptedHistoryEntries = []
      lastHistoryTime = .distantPast
    }
  }

  private struct ComposingPayload: Encodable {
    let pinyin: String
    let preview: String
    let candidates: [String]
    let converted_prefix: String
  }

  private struct PredictRequest: Encodable {
    let app: String
    let session: String
    let history: [String]
    let in_msg: String
    let prefix: String
    let suffix: String
    let composing: ComposingPayload?
    let threshold: Double
    let req_id: Int
  }

  private struct PredictResponse: Decodable {
    let show: Bool
    let text: String
    let first_word: String
    let replace_composing: Bool?
    let matched_head: String?
    let score: Double
    let latency_ms: Double
    let req_id: Int
  }

  private struct RerankRequest: Encodable {
    let app: String
    let session: String
    let history: [String]
    let in_msg: String
    let prefix: String
    let suffix: String
    let pinyin: String
    let candidates: [String]
    let req_id: Int
  }

  private struct RerankResponse: Decodable {
    let changed: Bool
    let order: [Int]
    let candidates: [String]
    let top_score: Double?
    let latency_ms: Double
    let req_id: Int
  }

  private struct RecordRequest: Encodable {
    let app: String
    let session: String
    let text: String
    let sentences: [String]?
    let full_paragraph: String
    let accepted_tab: Bool
    let record_seq: Int
  }

  private struct RecordResponse: Decodable {
    let recorded: Bool?
    let reason: String?
    let allow_history: Bool?
    let record_seq: Int?
  }

  private struct HealthResponse: Decodable {
    let status: String
    let ready: Bool
    let model: String?
    let threshold: Double?
  }

  private let defaults: UserDefaults
  private let installation: StandaloneAI?
  private(set) var aiAvailable: Bool
  private let session: URLSession
  var predictTransport: HTTPTransport?
  var rerankTransport: HTTPTransport?
  var recordTransport: HTTPTransport?
  var secureInputProvider: () -> Bool = { IsSecureEventInputEnabled() }
  var hideGhostHandler: () -> Void = { NSApp.squirrelAppDelegate.ghostPanel.hide() }

  private var buffers: [String: AppBuffer] = [:]
  private var activeClientIDByApp: [String: String] = [:]
  private var debounceWorkItem: DispatchWorkItem?
  private var activeTask: URLSessionDataTask?
  private var currentReqId: Int = Int(Date().timeIntervalSince1970 * 1000)
  private var rerankDebounceWorkItem: DispatchWorkItem?
  private var rerankTask: URLSessionDataTask?
  private var currentRerankReqId: Int = Int(Date().timeIntervalSince1970 * 1000)
  private var currentRecordSeq: Int = 0
  private var recordEpoch: UInt64 = 0
  private var serviceStarting = false
  private var attemptedAutoStart = false

  private var lastComposingPrediction: String = ""
  private var lastComposingFirstWord: String = ""
  private var lastComposingMatchedHead: String = ""
  private var lastComposingPreview: String = ""
  private var lastComposingVersion: UInt64 = 0

  private var emaPredictLatencyMs: Double = 70.0
  private var previousCommitTimestamp: Date = .distantPast

  private var backspaceBurstActive = false
  private var backspaceBurstApp: String = ""
  private weak var backspaceBurstClient: IMKTextInput?
  private var backspaceBaseFieldText: String?
  private var backspaceBaseRecordableParagraph: String = ""
  private var backspaceBaseRecordableSentence: String = ""
  private var backspaceBasePendingSentences: [String] = []
  private var backspaceBaseRecordableOverflowed: Bool = false
  private var backspaceBaseExpectedCaretUTF16: Int?
  private var backspaceBaseAnchor: NSRect = .zero
  private var pendingBackspaceCount: Int = 0
  private var backspaceWasSelectionDelete: Bool = false
  private var backspaceHadOptionDelete: Bool = false
  private var backspaceNeedsRecordableReconcile: Bool = false

  private var caretMoveBurstActive = false
  private var caretMoveBurstApp: String = ""
  private var caretMoveBaseText: String?
  private var caretMoveBaseAnchor: NSRect = .zero
  private var pendingCaretDelta: Int = 0

  private(set) var daemonState: DaemonState = .unknown

  var isSecureInputActive: Bool { secureInputProvider() }

  var isEnabled: Bool {
    get { aiAvailable && defaults.bool(forKey: Self.enabledKey) }
    set {
      let wasEnabled = defaults.bool(forKey: Self.enabledKey)
      defaults.set(newValue, forKey: Self.enabledKey)
      if !newValue {
        recordEpoch &+= 1
        cancelPending()
        clearLastComposingPrediction()
        resetBackspaceBurst()
        resetCaretMoveBurst()
        for key in buffers.keys {
          buffers[key]?.clearAllVolatile()
        }
        hideGhostHandler()
      } else if !wasEnabled {
        recordEpoch &+= 1
        for key in buffers.keys {
          buffers[key]?.clearRecordable()
          buffers[key]?.preCompositionFieldText = ""
          buffers[key]?.preCompositionSuffixText = ""
          buffers[key]?.hasPreCompositionSnapshot = false
        }
        checkHealth()
      } else {
        checkHealth()
      }
    }
  }

  var isRerankEnabled: Bool {
    get { aiAvailable && defaults.bool(forKey: Self.rerankEnabledKey) }
    set {
      defaults.set(newValue, forKey: Self.rerankEnabledKey)
      if !newValue {
        cancelPendingRerank()
      }
    }
  }

  var preset: String {
    get {
      let value = defaults.string(forKey: Self.presetKey) ?? "balanced"
      return Self.presets.contains(where: { $0.id == value }) ? value : "balanced"
    }
    set {
      guard Self.presets.contains(where: { $0.id == newValue }) else { return }
      defaults.set(newValue, forKey: Self.presetKey)
      cancelPending()
      clearLastComposingPrediction()
      hideGhostHandler()
    }
  }

  var activePreset: Preset {
    Self.presets.first(where: { $0.id == preset }) ?? Self.presets[1]
  }

  var threshold: Double { activePreset.threshold }

  var menuStatusText: String {
    if !aiAvailable {
      return installation?.selectedModel == nil ? "纯拼音 · 未启用本地 AI" : "AI 组件缺失，请打开本地 AI 设置"
    }
    if isSecureInputActive { return "AI 服务：安全输入已暂停" }
    if !isEnabled && !isRerankEnabled { return "AI 续写和重排已关闭" }
    if serviceStarting { return "AI 服务：正在启动…" }
    switch daemonState {
    case .online(let model):
      return model.isEmpty ? "AI 服务：运行中" : "AI 服务：运行中（\(model)）"
    case .offline:
      return "AI 服务：未连接"
    case .unknown:
      return "AI 服务：检测中…"
    }
  }

  init(defaults: UserDefaults = .standard,
       installation: StandaloneAI? = StandaloneAI.isBundled ? .current : nil) {
    self.defaults = defaults
    self.installation = installation
    aiAvailable = installation?.available ?? true
    defaults.register(defaults: [
      Self.enabledKey: true,
      Self.rerankEnabledKey: true,
      Self.presetKey: "balanced"
    ])
    let config = URLSessionConfiguration.ephemeral
    config.timeoutIntervalForRequest = 1.5
    config.timeoutIntervalForResource = 1.5
    config.waitsForConnectivity = false
    config.httpMaximumConnectionsPerHost = 2
    config.requestCachePolicy = .reloadIgnoringLocalCacheData
    config.urlCache = nil
    self.session = URLSession(configuration: config)
  }

  // Refresh on installer notifications and when opening the menu, never on a keystroke.
  func refreshInstallation(changed: Bool = false) {
    guard let installation else { return }
    let available = installation.available
    guard changed || available != aiAvailable else { return }
    aiAvailable = available
    attemptedAutoStart = false
    recordEpoch &+= 1
    cancelPending()
    cancelPendingRerank()
    clearLastComposingPrediction()
    resetBackspaceBurst()
    resetCaretMoveBurst()
    buffers.removeAll()
    hideGhostHandler()
    daemonState = .unknown
    if available { checkHealthAndAutoStartIfNeeded() }
  }

  // MARK: - Portable Daemon Control (M2)

  static func resolveCtlScriptPath(
    infoDictionary: [String: Any]? = Bundle.main.infoDictionary,
    homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser,
    isExecutable: (String) -> Bool = { FileManager.default.isExecutableFile(atPath: $0) }
  ) -> String? {
    if infoDictionary?["BlueRowsStandalone"] as? Bool == true { return nil }
    if let configured = infoDictionary?["BlueRowsAICtlScript"] as? String,
       !configured.isEmpty,
       isExecutable(configured) {
      return configured
    }
    let appSupportScript = homeDirectory
      .appendingPathComponent("Library/Application Support/BlueRowsIME/ime_ctl.sh")
      .path
    if isExecutable(appSupportScript) {
      return appSupportScript
    }
    return nil
  }

  func checkHealthAndAutoStartIfNeeded() {
    guard isEnabled || (installation != nil && isRerankEnabled) else { return }
    checkHealth { [weak self] ready in
      guard let self = self, !ready, self.isEnabled || (self.installation != nil && self.isRerankEnabled),
            !self.attemptedAutoStart else { return }
      self.attemptedAutoStart = true
      self.startService()
    }
  }

  func checkHealth(completion: ((Bool) -> Void)? = nil) {
    guard aiAvailable else { completion?(false); return }
    let url = Self.baseURL.appendingPathComponent("health")
    var req = URLRequest(url: url, timeoutInterval: 1.5)
    req.httpMethod = "GET"
    let task = session.dataTask(with: req) { [weak self] data, response, error in
      var ready = false
      var newState: DaemonState = .offline
      if error == nil,
         let http = response as? HTTPURLResponse,
         http.statusCode == 200,
         let data = data,
         let decoded = try? JSONDecoder().decode(HealthResponse.self, from: data),
         decoded.ready {
        ready = true
        newState = .online(model: decoded.model ?? "")
      }
      DispatchQueue.main.async {
        self?.daemonState = newState
        completion?(ready)
      }
    }
    task.resume()
  }

  func startService() {
    runControlCommand("start")
  }

  func restartService() {
    runControlCommand("restart")
  }

  private func runControlCommand(_ action: String) {
    guard aiAvailable, !serviceStarting else { return }
    serviceStarting = true
    let installation = self.installation
    let scriptPath = installation == nil ? Self.resolveCtlScriptPath() : nil
    let plistPath = FileManager.default.homeDirectoryForCurrentUser
      .appendingPathComponent("Library/LaunchAgents/\(Self.launchAgentLabel).plist")
      .path
    let target = "gui/\(getuid())/\(Self.launchAgentLabel)"

    DispatchQueue.global(qos: .utility).async { [weak self] in
      if let installation {
        try? installation.start(restart: action == "restart")
      } else if let scriptPath = scriptPath {
        Self.runProcess(executable: "/bin/zsh", arguments: [scriptPath, action])
      } else {
        let domain = "gui/\(getuid())"
        if action == "restart" {
          Self.runProcess(executable: "/bin/launchctl", arguments: ["kickstart", "-k", target])
        } else {
          if FileManager.default.fileExists(atPath: plistPath) {
            Self.runProcess(executable: "/bin/launchctl", arguments: ["bootstrap", domain, plistPath])
          }
          Self.runProcess(executable: "/bin/launchctl", arguments: ["kickstart", target])
        }
      }
      DispatchQueue.main.async {
        guard let self = self else { return }
        self.serviceStarting = false
        self.pollHealthAfterStart(attemptsLeft: 6)
      }
    }
  }

  private static func runProcess(executable: String, arguments: [String]) {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: executable)
    process.arguments = arguments
    process.standardOutput = FileHandle.nullDevice
    process.standardError = FileHandle.nullDevice
    do {
      try process.run()
      process.waitUntilExit()
    } catch {
      // Health poll below reflects offline status.
    }
  }

  private func pollHealthAfterStart(attemptsLeft: Int) {
    checkHealth { [weak self] ready in
      guard let self = self, !ready, attemptsLeft > 1 else { return }
      DispatchQueue.main.asyncAfter(deadline: .now() + 2.0) { [weak self] in
        self?.pollHealthAfterStart(attemptsLeft: attemptsLeft - 1)
      }
    }
  }

  // MARK: - Event Hooks

  func cancelPending() {
    debounceWorkItem?.cancel()
    debounceWorkItem = nil
    activeTask?.cancel()
    activeTask = nil
    currentReqId &+= 1
  }

  func cancelPendingRerank() {
    rerankDebounceWorkItem?.cancel()
    rerankDebounceWorkItem = nil
    rerankTask?.cancel()
    rerankTask = nil
    currentRerankReqId &+= 1
  }

  func clearLastComposingPrediction() {
    lastComposingPrediction = ""
    lastComposingFirstWord = ""
    lastComposingMatchedHead = ""
    lastComposingPreview = ""
    lastComposingVersion = 0
  }

  func clearComposingGhost(owner: AnyObject) {
    clearLastComposingPrediction()
    let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel
    if ghostPanel.owner === owner && ghostPanel.isComposingGhost {
      ghostPanel.hide()
    }
  }

  private func resetBackspaceBurst() {
    backspaceBurstActive = false
    backspaceBurstApp = ""
    backspaceBurstClient = nil
    backspaceBaseFieldText = nil
    backspaceBaseRecordableParagraph = ""
    backspaceBaseRecordableSentence = ""
    backspaceBasePendingSentences = []
    backspaceBaseRecordableOverflowed = false
    backspaceBaseExpectedCaretUTF16 = nil
    backspaceBaseAnchor = .zero
    pendingBackspaceCount = 0
    backspaceWasSelectionDelete = false
    backspaceHadOptionDelete = false
    backspaceNeedsRecordableReconcile = false
  }

  private func resetCaretMoveBurst() {
    caretMoveBurstActive = false
    caretMoveBurstApp = ""
    caretMoveBaseText = nil
    caretMoveBaseAnchor = .zero
    pendingCaretDelta = 0
  }

  func didSwitchApp(to app: String) {
    cancelPending()
    cancelPendingRerank()
    clearLastComposingPrediction()
    resetBackspaceBurst()
    resetCaretMoveBurst()
    hideGhostHandler()
    guard !app.isEmpty else { return }
    let now = Date()
    if var existing = buffers[app] {
      existing.preCompositionFieldText = ""
      existing.preCompositionSuffixText = ""
      existing.hasPreCompositionSnapshot = false
      if now.timeIntervalSince(existing.lastCommitTime) > Self.idleResetInterval {
        let keepHistory = now.timeIntervalSince(existing.lastHistoryTime) <= Self.historyIdleResetInterval
        existing = AppBuffer(
          acceptedHistoryEntries: keepHistory ? existing.acceptedHistoryEntries : [],
          lastHistoryTime: keepHistory ? existing.lastHistoryTime : .distantPast,
          lastCommitTime: now
        )
      }
      buffers[app] = existing
    }
  }

  func activeClientID(for app: String) -> String {
    let appKey = app.isEmpty ? "UnknownApp" : app
    return activeClientIDByApp[appKey] ?? ""
  }

  func recordActiveClientID(app: String, clientID: String) {
    guard !clientID.isEmpty else { return }
    let appKey = app.isEmpty ? "UnknownApp" : app
    activeClientIDByApp[appKey] = clientID
  }

  /// B3 / V5: Same-app input-field switch without deactivateServer (including across controllers).
  /// Cancels in-flight prediction/rerank, reconciles any pending backspace, clears unconfirmed field buffers.
  func didSwitchInputClient(app: String, clientID: String, client: IMKTextInput?) {
    let appKey = app.isEmpty ? "UnknownApp" : app
    if !clientID.isEmpty {
      activeClientIDByApp[appKey] = clientID
    }
    reconcilePendingBackspaceIfNeeded(app: appKey, client: client)
    cancelPending()
    cancelPendingRerank()
    clearLastComposingPrediction()
    resetBackspaceBurst()
    resetCaretMoveBurst()
    hideGhostHandler()
    if var existing = buffers[appKey] {
      existing.ephemeralContext = ""
      existing.preCompositionFieldText = ""
      existing.preCompositionSuffixText = ""
      existing.hasPreCompositionSnapshot = false
      existing.clearRecordable()
      existing.lastCommitTime = Date()
      buffers[appKey] = existing
    }
  }

  /// C4: Command shortcut (Cmd+A/X/V/Z etc.) may edit/delete text outside IME awareness.
  func didInvokeCommandShortcut(app: String, client: IMKTextInput? = nil) {
    let appKey = app.isEmpty ? "UnknownApp" : app
    reconcilePendingBackspaceIfNeeded(app: appKey, client: client)
    cancelPending()
    cancelPendingRerank()
    clearLastComposingPrediction()
    resetBackspaceBurst()
    resetCaretMoveBurst()
    hideGhostHandler()
    if var existing = buffers[appKey] {
      existing.taintRecordable()
      existing.lastCommitTime = Date()
      buffers[appKey] = existing
    }
  }

  func capturePreCompositionSnapshot(app: String, client: IMKTextInput?) {
    let appKey = app.isEmpty ? "UnknownApp" : app
    reconcilePendingBackspaceIfNeeded(app: appKey, client: client)
    guard isEnabled, !isSecureInputActive else { return }
    guard let snapshot = safePrecedingTextBeforeMarkedRange(from: client) else { return }
    var buf = freshBuffer(for: appKey)
    buf.preCompositionFieldText = snapshot
    buf.preCompositionSuffixText = safeFollowingTextAfterMarkedRange(from: client) ?? ""
    buf.hasPreCompositionSnapshot = true
    buffers[appKey] = buf
  }

  func didUpdateComposition(rawPinyin: String, preview: String, candidates: [String],
                            convertedPrefix: String = "",
                            compositionVersion: UInt64 = 0,
                            app: String, client: IMKTextInput?,
                            controller: SquirrelInputController, anchor: NSRect) {
    if isSecureInputActive || !isEnabled {
      cancelPending()
      clearComposingGhost(owner: controller)
      return
    }
    guard rawPinyin.count >= 2 else {
      cancelPending()
      clearComposingGhost(owner: controller)
      return
    }

    let appKey = app.isEmpty ? "UnknownApp" : app
    reconcilePendingBackspaceIfNeeded(app: appKey, client: client)
    cancelPending()
    // R6: Immediately hide any visible composing ghost when compositionVersion changes
    // (including same-page candidate highlight switches) so stale ghost cannot be Tab-accepted.
    let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel
    if compositionVersion == 0 ||
       (lastComposingVersion != 0 && lastComposingVersion != compositionVersion) ||
       (ghostPanel.owner === controller && ghostPanel.isComposingGhost && ghostPanel.compositionVersion != compositionVersion) {
      clearComposingGhost(owner: controller)
    } else {
      clearLastComposingPrediction()
    }
    resetBackspaceBurst()
    resetCaretMoveBurst()
    var buf = freshBuffer(for: appKey)
    if let snapshot = safePrecedingTextBeforeMarkedRange(from: client) {
      buf.preCompositionFieldText = snapshot
      buf.preCompositionSuffixText = safeFollowingTextAfterMarkedRange(from: client) ?? ""
      buf.hasPreCompositionSnapshot = true
      buffers[appKey] = buf
    }

    let reqId = currentReqId
    let activeThreshold = threshold
    let composingPayload = ComposingPayload(
      pinyin: rawPinyin,
      preview: preview,
      candidates: Array(candidates.prefix(5)),
      converted_prefix: convertedPrefix
    )
    let hasCodeChars = rawPinyin.contains(where: { $0.isUppercase || $0 == "_" || $0 == "." || $0 == "-" || $0 == "/" })
    let debounceDelay: TimeInterval
    if hasCodeChars {
      debounceDelay = Self.codeComposingDebounceInterval
    } else if emaPredictLatencyMs > 140.0 {
      debounceDelay = min(0.075, max(Self.composingDebounceInterval, Self.composingDebounceInterval + (emaPredictLatencyMs - 140.0) * 0.0005))
    } else {
      debounceDelay = Self.composingDebounceInterval
    }
    let fallbackContext = buf.hasPreCompositionSnapshot ? buf.preCompositionFieldText : buf.ephemeralContext
    let fallbackSuffix = buf.hasPreCompositionSnapshot ? buf.preCompositionSuffixText : ""
    let historySnapshot = activeHistory(in: buf)
    let sessionId = buf.sessionId
    let capturedVersion = compositionVersion
    let capturedPreview = preview
    let capturedClientID = controller.currentClientID
    let capturedEpoch = controller.clientSessionEpoch

    let workItem = DispatchWorkItem { [weak self, weak controller, weak client] in
      guard let self = self,
            reqId == self.currentReqId,
            self.isEnabled,
            !self.isSecureInputActive,
            let controller = controller,
            controller.isServerActive,
            controller.isComposing,
            controller.currentClientID == capturedClientID,
            controller.clientSessionEpoch == capturedEpoch,
            capturedVersion == 0 || controller.compositionVersion == capturedVersion else { return }
      let liveBeforeMarked = self.safePrecedingTextBeforeMarkedRange(from: client)
      let baseText = liveBeforeMarked ?? fallbackContext
      let (inMsg, prefix) = self.splitContext(baseText)
      let suffix = self.safeFollowingTextAfterMarkedRange(from: client) ?? fallbackSuffix
      // B1: Always measure controller's actual displayed `preedit` (e.g. "zhong guo", never Chinese preview "中国").
      let displayedForEnd = !controller.preedit.isEmpty
        ? controller.preedit
        : (composingPayload.preview.isEmpty ? composingPayload.pinyin : composingPayload.preview)
      let refreshedAnchor = controller.refreshedPreeditEndRect(displayedPreedit: displayedForEnd)
      let finalAnchor = GhostPanel.isValidAnchor(refreshedAnchor) ? refreshedAnchor : anchor
      self.sendPredict(
        PredictRequest(app: appKey, session: sessionId, history: historySnapshot,
                       in_msg: inMsg, prefix: prefix, suffix: suffix, composing: composingPayload,
                       threshold: activeThreshold, req_id: reqId),
        controller: controller,
        anchor: finalAnchor,
        expectComposing: true,
        compositionVersion: capturedVersion,
        composingPreview: capturedPreview,
        expectedClientID: capturedClientID,
        expectedClientEpoch: capturedEpoch
      )
    }

    debounceWorkItem = workItem
    DispatchQueue.main.asyncAfter(deadline: .now() + debounceDelay, execute: workItem)
  }

  func didCommit(_ text: String, app: String, client: IMKTextInput?,
                 controller: SquirrelInputController, fallbackRect: NSRect,
                 preInsertSelection: NSRange? = nil,
                 preInsertMarkedRange: NSRange? = nil,
                 triggerPredict: Bool = true,
                 isPassThrough: Bool = false) {
    guard !text.isEmpty else { return }
    if isSecureInputActive {
      cancelPending()
      cancelPendingRerank()
      clearLastComposingPrediction()
      resetBackspaceBurst()
      hideGhostHandler()
      return
    }
    let appKey = app.isEmpty ? "UnknownApp" : app
    reconcilePendingBackspaceIfNeeded(app: appKey, client: client)
    cancelPending()
    cancelPendingRerank()
    resetBackspaceBurst()
    resetCaretMoveBurst()

    let savedPred = lastComposingPrediction
    let savedFirstWord = lastComposingFirstWord
    let savedMatchedHead = lastComposingMatchedHead
    let savedPreview = lastComposingPreview
    let savedCompVersion = lastComposingVersion
    clearLastComposingPrediction()

    // #4: Do NOT buffer anything while AI completion is disabled (even if rerank stays enabled).
    guard isEnabled else { return }

    var buf = freshBuffer(for: appKey)
    let previousEphemeral = buf.ephemeralContext
    let preCompText = buf.hasPreCompositionSnapshot ? buf.preCompositionFieldText : ""
    let preCompSuffix = buf.hasPreCompositionSnapshot ? buf.preCompositionSuffixText : ""
    buf.preCompositionFieldText = ""
    buf.preCompositionSuffixText = ""
    buf.hasPreCompositionSnapshot = false

    // #3 & R3 & A3: Distinguish inline marked replacement, owned selection replacement, and ASCII pass-through.
    let caretResult = reconcileCommitCaret(
      text: text,
      preInsertSelection: preInsertSelection,
      preInsertMarkedRange: preInsertMarkedRange,
      isPassThrough: isPassThrough,
      client: client,
      controller: controller,
      buffer: &buf
    )

    appendText(text, app: appKey, buffer: &buf, isRecordable: !caretResult.alreadyUpdatedRecordable)

    if text.contains("\n") || text.contains("\r") {
      buf.expectedCaretUTF16 = nil
    } else {
      buf.expectedCaretUTF16 = caretResult.newExpectedCaret
    }

    buffers[appKey] = buf

    guard triggerPredict, !buf.ephemeralContext.isEmpty else { return }

    // #5: 0.0ms instant remainder handoff ONLY when committed text aligns with savedMatchedHead or savedPreview.
    if !savedPred.isEmpty && savedPred.hasPrefix(text) && isAlignedHandoff(committed: text, matchedHead: savedMatchedHead, preview: savedPreview) {
      let rem = String(savedPred.dropFirst(text.count))
      if !rem.isEmpty && GhostPanel.isValidAnchor(fallbackRect) {
        let remFirstWord: String
        if savedFirstWord.count > text.count && savedFirstWord.hasPrefix(text) {
          remFirstWord = String(savedFirstWord.dropFirst(text.count))
        } else {
          remFirstWord = GhostPanel.fallbackFirstWord(in: rem)
        }
        let handoffSuffix = resolveSuffix(liveSuffix: safeFollowingText(from: client),
                                          preCompositionSuffix: preCompSuffix,
                                          justCommitted: text)
        controller.showGhostSuggestion(text: rem, firstWord: remFirstWord, anchor: fallbackRect,
                                       isComposingGhost: false, matchedHead: "",
                                       hasInlineSuffix: Self.hasSameLineSuffix(handoffSuffix),
                                       compositionVersion: savedCompVersion)
        return
      }
    }

    let now = Date()
    let timeSincePrevCommit = now.timeIntervalSince(previousCommitTimestamp)
    previousCommitTimestamp = now

    let isSingleASCII = (text.count == 1 && (text.first?.isASCII == true))
    let commitDelay: TimeInterval
    if isSingleASCII {
      commitDelay = Self.asciiDebounceInterval
    } else if emaPredictLatencyMs > 125.0 && timeSincePrevCommit < 0.14 {
      commitDelay = min(0.055, max(0.025, (emaPredictLatencyMs - 110.0) * 0.0004))
    } else {
      commitDelay = 0
    }
    scheduleCommitPredict(
      app: appKey,
      sessionId: buf.sessionId,
      history: activeHistory(in: buf),
      ephemeralCommitted: buf.ephemeralContext,
      previousCommitted: previousEphemeral,
      preCompositionText: preCompText,
      preCompositionSuffix: preCompSuffix,
      justCommitted: text,
      client: client,
      controller: controller,
      fallbackRect: fallbackRect,
      delay: commitDelay
    )
  }

  private func isAlignedHandoff(committed: String, matchedHead: String, preview: String) -> Bool {
    guard !committed.isEmpty else { return false }
    if !matchedHead.isEmpty && (committed == matchedHead || matchedHead.hasPrefix(committed) || committed.hasPrefix(matchedHead)) {
      return true
    }
    if !preview.isEmpty && (committed == preview || preview.hasPrefix(committed)) {
      return true
    }
    return false
  }

  /// A fresh buffer may be the continuation of an existing field, including after
  /// A -> B -> A. Do not archive a suffix whose missing prefix could be a credential
  /// label. A pre-existing newline alone might be an in-paragraph Shift+Return.
  private func isParagraphStart(_ start: Int, afterReturnAt previous: Int?, client: IMKTextInput?,
                                live: String? = nil, caret: Int? = nil) -> Bool {
    if start == 0 { return true }
    guard start != NSNotFound, let previous, previous >= 0, previous < start,
          start - previous <= 2, let client else { return false }
    let separator: String?
    if let live, let caret, caret >= start, live.utf16.count >= caret - previous {
      let offset = live.utf16.count - (caret - previous)
      separator = (live as NSString).substring(with: NSRange(location: offset, length: start - previous))
    } else {
      separator = client.attributedSubstring(from: NSRange(location: previous, length: start - previous))?.string
    }
    guard separator?.utf16.count == start - previous else { return false }
    return separator == "\n" || separator == "\r" || separator == "\r\n"
  }

  private func beginRecordableParagraph(at start: Int?, client: IMKTextInput?, buffer: inout AppBuffer,
                                        live: String? = nil, caret: Int? = nil) {
    guard !buffer.recordableTainted, !buffer.recordableOverflowed,
          buffer.recordableParagraph.isEmpty else { return }
    guard let start, isParagraphStart(start, afterReturnAt: buffer.returnCaretUTF16, client: client,
                                      live: live, caret: caret) else {
      buffer.taintRecordable()
      return
    }
    buffer.recordableStartUTF16 = start
  }

  /// R3 / S2 / A3: Determines actual replacement start, next expected caret UTF-16 offset,
  /// and whether `buf.recordableParagraph` was already spliced in-place for an owned selection replace.
  private func reconcileCommitCaret(
    text: String,
    preInsertSelection: NSRange?,
    preInsertMarkedRange: NSRange?,
    isPassThrough: Bool = false,
    client: IMKTextInput?,
    controller: SquirrelInputController,
    buffer buf: inout AppBuffer
  ) -> (newExpectedCaret: Int?, alreadyUpdatedRecordable: Bool) {
    let textUTF16 = text.utf16.count
    let postSelRaw = controller.isServerActive ? client?.selectedRange() : nil
    let validPostSel: NSRange? = (postSelRaw != nil && postSelRaw!.location != NSNotFound) ? postSelRaw : nil
    let validPreMarked: NSRange? = (
      preInsertMarkedRange != nil &&
      preInsertMarkedRange!.location != NSNotFound &&
      preInsertMarkedRange!.length > 0
    ) ? preInsertMarkedRange : nil
    let validPreSel: NSRange? = (preInsertSelection != nil && preInsertSelection!.location != NSNotFound) ? preInsertSelection : nil
    let livePre = controller.isServerActive ? safePrecedingText(from: client) : nil

    if livePre?.isEmpty == false || (validPostSel?.location ?? 0) > 0 {
      buf.hostObservedProgress = true
    }

    let replaceStart: Int?
    let newExpectedCaret: Int?
    var isNonMarkedSelectionReplace = false
    // A3: When a pre-updated inline ASCII commit has no markedRange (e.g. "password" with expectedCaret == nil,
    // postSel == (8,0)), treat as inline replacement; keep post-updated repeated single-char commits in Branch (3).
    let allowSameLocationInline = !isPassThrough && (buf.expectedCaretUTF16 != validPostSel?.location)

    if let marked = validPreMarked {
      // (1) Explicit pre-insert marked range replacement (SquirrelInputController composing commit/Tab).
      replaceStart = marked.location
      if let post = validPostSel, post.length == 0, post.location == marked.location + textUTF16 {
        newExpectedCaret = post.location
      } else {
        newExpectedCaret = marked.location + textUTF16
      }
    } else if (validPreSel?.length ?? 0) == 0,
              let post = validPostSel,
              post.length == 0,
              post.location >= textUTF16,
              livePre?.hasSuffix(text) == true,
              (validPreSel == nil || post.location != validPreSel!.location || allowSameLocationInline) {
      // (2) Inline composition (or host commit) already replaced marked text before callback.
      replaceStart = post.location - textUTF16
      newExpectedCaret = post.location
    } else {
      // (3) ASCII pass-through (host updates after callback) or fallback without live suffix match.
      replaceStart = validPreSel?.location
      if let start = replaceStart {
        newExpectedCaret = start + textUTF16
      } else if let expected = buf.expectedCaretUTF16 {
        newExpectedCaret = expected + textUTF16
      } else {
        newExpectedCaret = nil
      }
      isNonMarkedSelectionReplace = (validPreSel != nil && validPreSel!.length > 0)
    }

    // A3: Selection replacement inside our own verified user-authored buffer splices ONLY our own text.
    if isNonMarkedSelectionReplace, let sel = validPreSel {
      if !buf.recordableTainted && !buf.recordableOverflowed,
         let start = buf.recordableStartUTF16,
         let end = buf.expectedCaretUTF16,
         end >= start,
         end - start == buf.recordableParagraph.utf16.count,
         sel.location >= start,
         sel.length <= Int.max - sel.location,
         sel.location + sel.length <= end {
        let relStart = sel.location - start
        let relEnd = relStart + sel.length
        let u16 = buf.recordableParagraph.utf16
        let startIdx = u16.index(u16.startIndex, offsetBy: relStart)
        let endIdx = u16.index(u16.startIndex, offsetBy: relEnd)
        if let sPos = startIdx.samePosition(in: buf.recordableParagraph),
           let ePos = endIdx.samePosition(in: buf.recordableParagraph) {
          let replaced = String(buf.recordableParagraph[..<sPos]) + text + String(buf.recordableParagraph[ePos...])
          if replaced.utf16.count > Self.maxRecordableUTF16 {
            buf.recordableParagraph = ""
            buf.recordableSentence = ""
            buf.pendingRecordSentences = []
            buf.recordableStartUTF16 = nil
            buf.expectedCaretUTF16 = nil
            buf.recordableOverflowed = true
          } else {
            buf.recordableParagraph = String(replaced)
            let split = Self.splitRecordableSentences(from: buf.recordableParagraph)
            buf.pendingRecordSentences = split.pending
            buf.recordableSentence = split.active
            buf.recordableStartUTF16 = start
          }
          return (newExpectedCaret, true)
        }
      }
      buf.taintRecordable()
      return (newExpectedCaret, true)
    }

    var hasCursorJump = false
    if let expected = buf.expectedCaretUTF16, let start = replaceStart {
      if start != expected {
        hasCursorJump = true
      }
    }
    if hasCursorJump {
      buf.taintRecordable()
    } else {
      beginRecordableParagraph(at: replaceStart, client: controller.isServerActive ? client : nil,
                               buffer: &buf, live: livePre, caret: validPostSel?.location)
    }
    return (newExpectedCaret, false)
  }

  func didTypeASCII(_ ch: String, app: String, client: IMKTextInput?,
                    controller: SquirrelInputController, fallbackRect: NSRect,
                    preInsertSelection: NSRange? = nil,
                    preInsertMarkedRange: NSRange? = nil) {
    guard !ch.isEmpty else { return }
    didCommit(ch, app: app, client: client, controller: controller,
              fallbackRect: fallbackRect, preInsertSelection: preInsertSelection,
              preInsertMarkedRange: preInsertMarkedRange, triggerPredict: true,
              isPassThrough: true)
  }

  /// Handles Backspace/Option+Backspace deleting committed text outside composition.
  /// #3: NEVER backfills `recordableParagraph` / `recordableSentence` from `safePrecedingText`.
  /// #7: Uses UTF-16 comparisons and separates selection delete (`preSel.length > 0`) from plain Backspace.
  func didBackspace(app: String, client: IMKTextInput?, controller: SquirrelInputController,
                    isOptionDelete: Bool) {
    cancelPending()
    cancelPendingRerank()
    clearLastComposingPrediction()
    resetCaretMoveBurst()
    hideGhostHandler()

    guard isEnabled, !isSecureInputActive, controller.isServerActive else {
      resetBackspaceBurst()
      return
    }

    let appKey = app.isEmpty ? "UnknownApp" : app
    var buf = freshBuffer(for: appKey)
    buf.preCompositionFieldText = ""
    buf.preCompositionSuffixText = ""
    buf.hasPreCompositionSnapshot = false

    let preSel = client?.selectedRange()
    let isSelectionDelete = (preSel != nil && preSel!.location != NSNotFound && preSel!.length > 0)

    if !backspaceBurstActive || backspaceBurstApp != appKey {
      backspaceBurstActive = true
      backspaceBurstApp = appKey
      backspaceBurstClient = client
      backspaceBaseFieldText = safePrecedingText(from: client)
      backspaceBaseRecordableParagraph = buf.recordableParagraph
      backspaceBaseRecordableSentence = buf.recordableSentence
      backspaceBasePendingSentences = buf.pendingRecordSentences
      backspaceBaseRecordableOverflowed = buf.recordableOverflowed
      backspaceBaseExpectedCaretUTF16 = buf.expectedCaretUTF16
      backspaceBaseAnchor = controller.currentCaretAnchor
      pendingBackspaceCount = 0
      backspaceWasSelectionDelete = isSelectionDelete
      backspaceHadOptionDelete = isOptionDelete
      backspaceNeedsRecordableReconcile = isOptionDelete
    } else {
      backspaceBurstClient = client ?? backspaceBurstClient
      if isSelectionDelete {
        backspaceWasSelectionDelete = true
      }
      if isOptionDelete {
        backspaceHadOptionDelete = true
        backspaceNeedsRecordableReconcile = true
      }
    }

    if isSelectionDelete {
      // #3 & #7: Selection may contain pre-existing foreign text; clear recordable buffer
      // and do NOT trim `ephemeralContext` because `safePrecedingText` already stops at `sel.location`.
      buf.clearRecordable()
      backspaceBaseRecordableParagraph = ""
      backspaceBaseRecordableSentence = ""
      backspaceBasePendingSentences = []
      backspaceBaseRecordableOverflowed = false
      backspaceBaseExpectedCaretUTF16 = nil
      backspaceNeedsRecordableReconcile = false
    } else {
      pendingBackspaceCount += 1
      var deletedChars = ""
      if !buf.ephemeralContext.isEmpty {
        let removed = buf.ephemeralContext.removeLast()
        deletedChars.insert(removed, at: deletedChars.startIndex)
      }
      if !backspaceHadOptionDelete {
        var removedRecordableUTF16 = 0
        if !buf.recordableParagraph.isEmpty {
          let removed = buf.recordableParagraph.removeLast()
          removedRecordableUTF16 = removed.utf16.count
        }
        let split = Self.splitRecordableSentences(from: buf.recordableParagraph)
        buf.pendingRecordSentences = split.pending
        buf.recordableSentence = split.active
        if let expected = buf.expectedCaretUTF16 {
          if removedRecordableUTF16 > 0 && expected >= removedRecordableUTF16 {
            buf.expectedCaretUTF16 = expected - removedRecordableUTF16
          } else {
            buf.expectedCaretUTF16 = nil
          }
        }
      }
      if !deletedChars.isEmpty {
        controller.shiftCaretAnchorLeft(by: GhostPanel.measureTextWidth(deletedChars, fontSize: 16))
      }
    }

    buf.lastCommitTime = Date()
    buffers[appKey] = buf

    let reqId = currentReqId
    let activeThreshold = threshold
    let baseFieldText = backspaceBaseFieldText
    let baseAnchor = backspaceBaseAnchor
    let totalBackspaceCount = pendingBackspaceCount
    let wasSelectionDelete = backspaceWasSelectionDelete
    let hadOptionDelete = backspaceHadOptionDelete
    let baseRecParagraph = backspaceBaseRecordableParagraph
    let baseRecOverflowed = backspaceBaseRecordableOverflowed
    let baseExpectedCaret = backspaceBaseExpectedCaretUTF16
    let sessionId = buf.sessionId
    let historySnapshot = activeHistory(in: buf)
    let optimisticEphemeral = buf.ephemeralContext
    let optimisticAnchor = controller.currentCaretAnchor
    let capturedClientID = controller.currentClientID
    let capturedEpoch = controller.clientSessionEpoch

    let workItem = DispatchWorkItem { [weak self, weak controller, weak client] in
      guard let self = self,
            reqId == self.currentReqId,
            self.isEnabled,
            !self.isSecureInputActive,
            let controller = controller,
            controller.isServerActive,
            !controller.isComposing,
            controller.currentClientID == capturedClientID,
            controller.clientSessionEpoch == capturedEpoch else { return }

      self.resetBackspaceBurst()

      let postSel = client?.selectedRange()
      if let loc = postSel?.location, loc != NSNotFound && loc == 0 {
        let followEmpty = self.safeFollowingText(from: client)?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true
        if var b = self.buffers[appKey] {
          b.ephemeralContext = ""
          b.clearRecordable()
          b.lastCommitTime = Date()
          self.buffers[appKey] = b
        }
        if followEmpty || !self.shouldPredictAfterBackspace("") {
          self.hideGhostHandler()
          return
        }
      }

      let remaining: String
      var finalAnchor = optimisticAnchor
      let postText = self.safeCommittedPrecedingText(from: client)
      if let post = postText, !post.isEmpty {
        if let base = baseFieldText {
          if post.utf16.count < base.utf16.count {
            // Host app already applied deletion (including Option+Backspace word delete).
            remaining = post
            if GhostPanel.isValidAnchor(baseAnchor) {
              let deletedUTF16 = base.utf16.count - post.utf16.count
              let deletedStr = Self.utf16Suffix(of: base, maxUTF16: deletedUTF16)
              var shifted = baseAnchor
              let minScreenX = GhostPanel.screen(for: baseAnchor)?.frame.minX ?? -.greatestFiniteMagnitude
              shifted.origin.x = max(minScreenX, shifted.origin.x - GhostPanel.measureTextWidth(deletedStr, fontSize: 16))
              shifted.size.width = 0
              finalAnchor = shifted
              controller.setCaretAnchor(shifted)
            }
            if hadOptionDelete || !wasSelectionDelete {
              if var b = self.buffers[appKey] {
                self.reconcileRecordableAfterDelete(
                  baseFieldText: base,
                  postText: post,
                  baseParagraph: baseRecParagraph,
                  baseOverflowed: baseRecOverflowed,
                  baseExpectedCaret: baseExpectedCaret,
                  buffer: &b
                )
                self.buffers[appKey] = b
              }
            }
          } else if post == base {
            if wasSelectionDelete {
              // #7: `safePrecedingText` stops at selection start, so `post == base` is already exact.
              remaining = post
            } else {
              // Electron/Chrome IPC lag on plain Backspace: drop only keystroke count (never selection length).
              let dropCount = min(post.count, max(1, totalBackspaceCount))
              remaining = String(post.dropLast(dropCount))
              if hadOptionDelete, var b = self.buffers[appKey] {
                // R7.2: Cannot verify Option+Delete word range when host text hasn't updated — fail closed.
                b.taintRecordable()
                self.buffers[appKey] = b
              }
            }
          } else {
            remaining = post
            if hadOptionDelete, var b = self.buffers[appKey] {
              b.taintRecordable()
              self.buffers[appKey] = b
            }
          }
        } else {
          remaining = post
          if hadOptionDelete, var b = self.buffers[appKey] {
            b.taintRecordable()
            self.buffers[appKey] = b
          }
        }
        // #3: Update EPHEMERAL inference context ONLY — never backfill `recordable*`!
        if var b = self.buffers[appKey] {
          b.ephemeralContext = Self.utf16Suffix(of: remaining, maxUTF16: Self.maxRollingChars)
          b.lastCommitTime = Date()
          self.buffers[appKey] = b
        }
      } else {
        if hadOptionDelete, var b = self.buffers[appKey] {
          b.taintRecordable()
          self.buffers[appKey] = b
        }
        remaining = optimisticEphemeral
      }

      let (inMsg, prefix) = self.splitContext(remaining)
      guard self.shouldPredictAfterBackspace(prefix) else {
        self.hideGhostHandler()
        return
      }
      let suffix = self.safeFollowingText(from: client) ?? ""
      self.sendPredict(
        PredictRequest(app: appKey, session: sessionId, history: historySnapshot,
                       in_msg: inMsg, prefix: prefix, suffix: suffix, composing: nil,
                       threshold: activeThreshold, req_id: reqId),
        controller: controller,
        anchor: finalAnchor,
        expectComposing: false,
        expectedClientID: capturedClientID,
        expectedClientEpoch: capturedEpoch
      )
    }

    debounceWorkItem = workItem
    DispatchQueue.main.asyncAfter(deadline: .now() + Self.backspaceDebounceInterval, execute: workItem)
  }

  /// Burst-coalesced 90ms re-prediction when LeftArrow/RightArrow moves the caret into the middle of a line.
  /// #3: Clears unverifiable `recordable*` buffer and updates ephemeral context ONLY.
  func didMoveCaretHorizontally(isLeft: Bool, app: String, client: IMKTextInput?,
                                controller: SquirrelInputController) {
    let appKey = app.isEmpty ? "UnknownApp" : app
    reconcilePendingBackspaceIfNeeded(app: appKey, client: client)
    cancelPending()
    cancelPendingRerank()
    clearLastComposingPrediction()
    resetBackspaceBurst()
    hideGhostHandler()

    guard isEnabled, !isSecureInputActive, controller.isServerActive else {
      resetCaretMoveBurst()
      return
    }

    var buf = freshBuffer(for: appKey)
    buf.taintRecordable()
    buffers[appKey] = buf

    if !caretMoveBurstActive || caretMoveBurstApp != appKey {
      caretMoveBurstActive = true
      caretMoveBurstApp = appKey
      caretMoveBaseText = safePrecedingText(from: client)
      caretMoveBaseAnchor = controller.currentCaretAnchor
      pendingCaretDelta = 0
    }
    pendingCaretDelta += isLeft ? -1 : 1

    let reqId = currentReqId
    let activeThreshold = threshold
    let baseText = caretMoveBaseText
    let baseAnchor = caretMoveBaseAnchor
    let sessionId = buf.sessionId
    let historySnapshot = activeHistory(in: buf)
    let capturedClientID = controller.currentClientID
    let capturedEpoch = controller.clientSessionEpoch

    let workItem = DispatchWorkItem { [weak self, weak controller, weak client] in
      guard let self = self,
            reqId == self.currentReqId,
            self.isEnabled,
            !self.isSecureInputActive,
            let controller = controller,
            controller.isServerActive,
            !controller.isComposing,
            controller.currentClientID == capturedClientID,
            controller.clientSessionEpoch == capturedEpoch else { return }

      self.resetCaretMoveBurst()

      let liveBefore = self.safePrecedingText(from: client) ?? ""
      let liveSuffix = self.safeFollowingText(from: client) ?? ""
      guard Self.hasSameLineSuffix(liveSuffix), !liveBefore.isEmpty else {
        return
      }

      // #3: Ephemeral context ONLY — never backfill `recordable*`.
      if var b = self.buffers[appKey] {
        b.ephemeralContext = Self.utf16Suffix(of: liveBefore, maxUTF16: Self.maxRollingChars)
        b.lastCommitTime = Date()
        self.buffers[appKey] = b
      }

      var finalAnchor = baseAnchor
      if let base = baseText, GhostPanel.isValidAnchor(baseAnchor) {
        if base.utf16.count > liveBefore.utf16.count {
          let crossed = Self.utf16Suffix(of: base, maxUTF16: base.utf16.count - liveBefore.utf16.count)
          if !crossed.contains("\n") && !crossed.contains("\r") {
            var shifted = baseAnchor
            let minScreenX = GhostPanel.screen(for: baseAnchor)?.frame.minX ?? -.greatestFiniteMagnitude
            shifted.origin.x = max(minScreenX, shifted.origin.x - GhostPanel.measureTextWidth(crossed, fontSize: 16))
            shifted.size.width = 0
            finalAnchor = shifted
            controller.setCaretAnchor(shifted)
          }
        } else if liveBefore.utf16.count > base.utf16.count {
          let crossed = Self.utf16Suffix(of: liveBefore, maxUTF16: liveBefore.utf16.count - base.utf16.count)
          if !crossed.contains("\n") && !crossed.contains("\r") {
            var shifted = baseAnchor
            shifted.origin.x += GhostPanel.measureTextWidth(crossed, fontSize: 16)
            shifted.size.width = 0
            finalAnchor = shifted
            controller.setCaretAnchor(shifted)
          }
        }
      }

      let (inMsg, prefix) = self.splitContext(liveBefore)
      guard self.shouldPredictAfterBackspace(prefix) else {
        return
      }
      self.sendPredict(
        PredictRequest(app: appKey, session: sessionId, history: historySnapshot,
                       in_msg: inMsg, prefix: prefix, suffix: liveSuffix, composing: nil,
                       threshold: activeThreshold, req_id: reqId),
        controller: controller,
        anchor: finalAnchor,
        expectComposing: false,
        expectedClientID: capturedClientID,
        expectedClientEpoch: capturedEpoch
      )
    }

    debounceWorkItem = workItem
    DispatchQueue.main.asyncAfter(deadline: .now() + Self.caretMoveDebounceInterval, execute: workItem)
  }

  /// Re-predicts continuation for existing committed text when Backspace deletes the last uncommitted pinyin letter.
  /// #3: NEVER backfills `recordable*` from `safePrecedingText`.
  func didExitCompositionViaBackspace(app: String, client: IMKTextInput?,
                                      controller: SquirrelInputController, fallbackRect: NSRect) {
    let appKey = app.isEmpty ? "UnknownApp" : app
    reconcilePendingBackspaceIfNeeded(app: appKey, client: client)
    cancelPending()
    cancelPendingRerank()
    clearLastComposingPrediction()
    resetBackspaceBurst()
    resetCaretMoveBurst()
    guard isEnabled, !isSecureInputActive, controller.isServerActive else { return }

    var buf = freshBuffer(for: appKey)
    let fallbackContext = buf.hasPreCompositionSnapshot ? buf.preCompositionFieldText : buf.ephemeralContext
    let fallbackSuffix = buf.hasPreCompositionSnapshot ? buf.preCompositionSuffixText : ""
    buf.preCompositionFieldText = ""
    buf.preCompositionSuffixText = ""
    buf.hasPreCompositionSnapshot = false
    buffers[appKey] = buf

    let reqId = currentReqId
    let activeThreshold = threshold
    let sessionId = buf.sessionId
    let historySnapshot = activeHistory(in: buf)
    let capturedClientID = controller.currentClientID
    let capturedEpoch = controller.clientSessionEpoch

    let workItem = DispatchWorkItem { [weak self, weak controller, weak client] in
      guard let self = self,
            reqId == self.currentReqId,
            self.isEnabled,
            !self.isSecureInputActive,
            let controller = controller,
            controller.isServerActive,
            !controller.isComposing,
            controller.currentClientID == capturedClientID,
            controller.clientSessionEpoch == capturedEpoch else { return }

      let postSel = client?.selectedRange()
      if let loc = postSel?.location, loc != NSNotFound && loc == 0 {
        self.hideGhostHandler()
        return
      }

      let liveText = self.safePrecedingText(from: client)
      let baseText = (liveText?.isEmpty == false) ? liveText! : fallbackContext
      let (inMsg, prefix) = self.splitContext(baseText)
      guard self.shouldPredictAfterBackspace(prefix) else {
        self.hideGhostHandler()
        return
      }
      let suffix = self.safeFollowingText(from: client) ?? fallbackSuffix
      self.sendPredict(
        PredictRequest(app: appKey, session: sessionId, history: historySnapshot,
                       in_msg: inMsg, prefix: prefix, suffix: suffix, composing: nil,
                       threshold: activeThreshold, req_id: reqId),
        controller: controller,
        anchor: fallbackRect,
        expectComposing: false,
        expectedClientID: capturedClientID,
        expectedClientEpoch: capturedEpoch
      )
    }

    debounceWorkItem = workItem
    DispatchQueue.main.asyncAfter(deadline: .now() + Self.composingDebounceInterval, execute: workItem)
  }

  static let listMarkerRegex = try! NSRegularExpression(pattern: #"^\s*(?:\d{1,3}[.)、]|[-*+•])\s*"#)

  static func stripLeadingListMarker(_ s: String) -> String {
    let range = NSRange(location: 0, length: s.utf16.count)
    return listMarkerRegex.stringByReplacingMatches(in: s, options: [], range: range, withTemplate: "")
  }

  private func shouldPredictAfterBackspace(_ prefix: String) -> Bool {
    let stripped = Self.stripLeadingListMarker(prefix)
    let trimmed = stripped.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return false }
    var hanCount = 0
    var alnumCount = 0
    for scalar in trimmed.unicodeScalars {
      if scalar.properties.isIdeographic {
        hanCount += 1
        if hanCount >= 1 { return true }
      }
    }
    var prevWasASCIILetter = false
    for ch in trimmed {
      if ch.isLetter || ch.isNumber {
        alnumCount += 1
        if alnumCount >= 2 { return true }
        prevWasASCIILetter = ch.isASCII && ch.isLetter
      } else {
        if prevWasASCIILetter && ch == "_" {
          return true
        }
        prevWasASCIILetter = false
      }
    }
    return false
  }

  /// R7.2: Reconciles any pending Option+Delete burst before Return/newline/next commit.
  /// Never backfills from host text; fails closed (clears recordable*) if alignment cannot be verified.
  private func reconcilePendingBackspaceIfNeeded(app: String, client: IMKTextInput?) {
    guard backspaceBurstActive, backspaceBurstApp == app, backspaceNeedsRecordableReconcile else {
      return
    }
    let activeClient = client ?? backspaceBurstClient
    let base = backspaceBaseFieldText
    let baseParagraph = backspaceBaseRecordableParagraph
    let baseOverflowed = backspaceBaseRecordableOverflowed
    let baseExpectedCaret = backspaceBaseExpectedCaretUTF16
    backspaceNeedsRecordableReconcile = false

    guard var b = buffers[app] else { return }
    guard let baseText = base,
          let postText = safeCommittedPrecedingText(from: activeClient),
          postText.utf16.count < baseText.utf16.count else {
      b.taintRecordable()
      buffers[app] = b
      return
    }
    reconcileRecordableAfterDelete(
      baseFieldText: baseText,
      postText: postText,
      baseParagraph: baseParagraph,
      baseOverflowed: baseOverflowed,
      baseExpectedCaret: baseExpectedCaret,
      buffer: &b
    )
    buffers[app] = b
  }

  /// R7.2: Trims exact verified UTF-16 suffix from `recordable*`, or clears it if unaligned.
  private func reconcileRecordableAfterDelete(
    baseFieldText: String,
    postText: String,
    baseParagraph: String,
    baseOverflowed: Bool,
    baseExpectedCaret: Int?,
    buffer b: inout AppBuffer
  ) {
    if baseOverflowed {
      b.clearRecordable()
      b.recordableOverflowed = true
      return
    }
    let deletedUTF16 = baseFieldText.utf16.count - postText.utf16.count
    guard deletedUTF16 > 0,
          baseFieldText.hasPrefix(postText),
          deletedUTF16 <= baseParagraph.utf16.count else {
      b.taintRecordable()
      return
    }
    let deletedStr = Self.utf16Suffix(of: baseFieldText, maxUTF16: deletedUTF16)
    guard deletedStr.utf16.count == deletedUTF16,
          baseParagraph.hasSuffix(deletedStr) else {
      b.taintRecordable()
      return
    }
    let u16 = baseParagraph.utf16
    let endIdx = u16.index(u16.endIndex, offsetBy: -deletedUTF16)
    guard let alignedEnd = endIdx.samePosition(in: baseParagraph) else {
      b.taintRecordable()
      return
    }
    let trimmedPara = String(baseParagraph[..<alignedEnd])
    b.recordableParagraph = trimmedPara
    let split = Self.splitRecordableSentences(from: trimmedPara)
    b.pendingRecordSentences = split.pending
    b.recordableSentence = split.active
    b.recordableOverflowed = false
    if trimmedPara.isEmpty {
      b.recordableStartUTF16 = nil
      b.expectedCaretUTF16 = nil
    } else if let expected = baseExpectedCaret, expected >= deletedUTF16 {
      b.expectedCaretUTF16 = expected - deletedUTF16
    } else {
      b.expectedCaretUTF16 = nil
    }
  }

  private static func splitRecordableSentences(from paragraph: String) -> (pending: [String], active: String) {
    var pending: [String] = []
    var active = ""
    for ch in paragraph {
      if ch == "\r" || ch == "\n" {
        let trimmed = active.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
          pending.append(trimmed)
        }
        active = ""
      } else {
        active.append(ch)
        if sentenceDelimiters.contains(ch) {
          let trimmed = active.trimmingCharacters(in: .whitespacesAndNewlines)
          if !trimmed.isEmpty {
            pending.append(trimmed)
          }
          active = ""
        }
      }
    }
    return (pending, active)
  }

  /// Handles Shift+Enter / Option+Enter (in-field newline): keeps paragraph intact for atomic
  /// validation on Return (R2) — NEVER sends `/record` mid-paragraph!
  func didInsertNewline(app: String, client: IMKTextInput? = nil) {
    let appKey = app.isEmpty ? "UnknownApp" : app
    reconcilePendingBackspaceIfNeeded(app: appKey, client: client)
    cancelPending()
    cancelPendingRerank()
    clearLastComposingPrediction()
    resetBackspaceBurst()
    resetCaretMoveBurst()
    hideGhostHandler()
    guard isEnabled else { return }

    var buf = freshBuffer(for: appKey)
    if !isSecureInputActive, buf.recordableParagraph.isEmpty {
      // An in-field newline can be the first key after entering a partially written document.
      let selection = client?.selectedRange()
      beginRecordableParagraph(at: selection?.length == 0 ? selection?.location : nil, client: client, buffer: &buf)
    }
    if !isSecureInputActive && !buf.recordableOverflowed && !buf.recordableTainted {
      let currentLine = buf.recordableSentence.trimmingCharacters(in: .whitespacesAndNewlines)
      if !currentLine.isEmpty {
        buf.pendingRecordSentences.append(currentLine)
      }
      buf.recordableSentence = ""
      if buf.recordableParagraph.utf16.count + 1 > Self.maxRecordableUTF16 {
        buf.recordableParagraph = ""
        buf.recordableSentence = ""
        buf.pendingRecordSentences = []
        buf.recordableStartUTF16 = nil
        buf.recordableOverflowed = true
      } else {
        buf.recordableParagraph.append("\n")
      }
    } else {
      buf.recordableSentence = ""
    }
    buf.ephemeralContext.append("\n")
    if buf.ephemeralContext.utf16.count > Self.maxRollingChars {
      buf.ephemeralContext = Self.utf16Suffix(of: buf.ephemeralContext, maxUTF16: Self.maxRollingChars)
    }
    buf.expectedCaretUTF16 = nil
    buf.preCompositionFieldText = ""
    buf.preCompositionSuffixText = ""
    buf.hasPreCompositionSnapshot = false
    buf.lastCommitTime = Date()
    buffers[appKey] = buf
  }

  func didAcceptTab(text: String, app: String, client: IMKTextInput?,
                    controller: SquirrelInputController, fallbackRect: NSRect,
                    preInsertSelection: NSRange? = nil,
                    preInsertMarkedRange: NSRange? = nil) {
    guard !text.isEmpty else { return }
    if isSecureInputActive {
      cancelPending()
      cancelPendingRerank()
      clearLastComposingPrediction()
      resetBackspaceBurst()
      hideGhostHandler()
      return
    }
    let appKey = app.isEmpty ? "UnknownApp" : app
    reconcilePendingBackspaceIfNeeded(app: appKey, client: client)
    cancelPending()
    cancelPendingRerank()
    clearLastComposingPrediction()
    resetBackspaceBurst()
    resetCaretMoveBurst()

    guard isEnabled else { return }

    var buf = freshBuffer(for: appKey)
    let previousEphemeral = buf.ephemeralContext
    let preCompText = buf.hasPreCompositionSnapshot ? buf.preCompositionFieldText : ""
    let preCompSuffix = buf.hasPreCompositionSnapshot ? buf.preCompositionSuffixText : ""
    buf.preCompositionFieldText = ""
    buf.preCompositionSuffixText = ""
    buf.hasPreCompositionSnapshot = false
    let caretResult = reconcileCommitCaret(
      text: text,
      preInsertSelection: preInsertSelection,
      preInsertMarkedRange: preInsertMarkedRange,
      client: client,
      controller: controller,
      buffer: &buf
    )
    buf.acceptedTabInParagraph = true
    appendText(text, app: appKey, buffer: &buf, isRecordable: !caretResult.alreadyUpdatedRecordable)
    buf.expectedCaretUTF16 = (text.contains("\n") || text.contains("\r")) ? nil : caretResult.newExpectedCaret
    buffers[appKey] = buf

    let (inMsg, prefix) = resolveContext(
      committed: buf.ephemeralContext,
      previousCommitted: previousEphemeral,
      preCompositionText: preCompText,
      justCommitted: text,
      client: client
    )
    guard !prefix.isEmpty else { return }
    let suffix = resolveSuffix(liveSuffix: safeFollowingText(from: client),
                               preCompositionSuffix: preCompSuffix,
                               justCommitted: text)

    schedulePredict(
      app: appKey,
      sessionId: buf.sessionId,
      history: activeHistory(in: buf),
      inMsg: inMsg,
      prefix: prefix,
      suffix: suffix,
      controller: controller,
      anchor: fallbackRect,
      immediate: true
    )
  }

  func didAcceptPartial(word: String, app: String, client: IMKTextInput?,
                        controller: SquirrelInputController, fallbackRect: NSRect,
                        preInsertSelection: NSRange? = nil,
                        preInsertMarkedRange: NSRange? = nil,
                        triggerPredict: Bool) {
    guard !word.isEmpty else { return }
    if isSecureInputActive {
      cancelPending()
      cancelPendingRerank()
      clearLastComposingPrediction()
      resetBackspaceBurst()
      hideGhostHandler()
      return
    }
    let appKey = app.isEmpty ? "UnknownApp" : app
    reconcilePendingBackspaceIfNeeded(app: appKey, client: client)
    cancelPending()
    cancelPendingRerank()
    clearLastComposingPrediction()
    resetBackspaceBurst()
    resetCaretMoveBurst()

    guard isEnabled else { return }

    var buf = freshBuffer(for: appKey)
    let previousEphemeral = buf.ephemeralContext
    let preCompText = buf.hasPreCompositionSnapshot ? buf.preCompositionFieldText : ""
    let preCompSuffix = buf.hasPreCompositionSnapshot ? buf.preCompositionSuffixText : ""
    buf.preCompositionFieldText = ""
    buf.preCompositionSuffixText = ""
    buf.hasPreCompositionSnapshot = false
    let caretResult = reconcileCommitCaret(
      text: word,
      preInsertSelection: preInsertSelection,
      preInsertMarkedRange: preInsertMarkedRange,
      client: client,
      controller: controller,
      buffer: &buf
    )
    buf.acceptedTabInParagraph = true
    appendText(word, app: appKey, buffer: &buf, isRecordable: !caretResult.alreadyUpdatedRecordable)
    buf.expectedCaretUTF16 = (word.contains("\n") || word.contains("\r")) ? nil : caretResult.newExpectedCaret
    buffers[appKey] = buf

    guard triggerPredict else { return }
    let (inMsg, prefix) = resolveContext(
      committed: buf.ephemeralContext,
      previousCommitted: previousEphemeral,
      preCompositionText: preCompText,
      justCommitted: word,
      client: client
    )
    guard !prefix.isEmpty else { return }
    let suffix = resolveSuffix(liveSuffix: safeFollowingText(from: client),
                               preCompositionSuffix: preCompSuffix,
                               justCommitted: word)

    schedulePredict(
      app: appKey,
      sessionId: buf.sessionId,
      history: activeHistory(in: buf),
      inMsg: inMsg,
      prefix: prefix,
      suffix: suffix,
      controller: controller,
      anchor: fallbackRect,
      immediate: true
    )
  }

  /// Check the whole UTF-16 span, even for a long or multiline paragraph. A
  /// matching last line alone can hide an auto-filled prefix. Keep the read
  /// bounded to the same 600-unit window used by the context reader.
  private func matchesRecordableParagraph(_ buffer: AppBuffer, endingAt caret: Int, client: IMKTextInput,
                                          live: String?) -> Bool {
    guard let start = buffer.recordableStartUTF16, caret != NSNotFound, caret > start,
          let live, isParagraphStart(start, afterReturnAt: buffer.returnCaretUTF16,
                                     client: client, live: live, caret: caret) else { return false }
    func matches(_ text: String) -> Bool {
      guard text.utf16.count == caret - start else { return false }
      let tail = Self.utf16Suffix(of: text, maxUTF16: Self.maxFieldReadChars)
      return !tail.isEmpty && live.hasSuffix(tail)
    }

    let paragraph = buffer.recordableParagraph
    if matches(paragraph) { return true }
    // The host may normalize line endings for Shift+Return or a multiline commit.
    let lines = paragraph.split(omittingEmptySubsequences: false) { $0 == "\n" || $0 == "\r" || $0 == "\r\n" }
    guard lines.count > 1 else { return false }
    return ["\n", "\r", "\r\n"].contains { matches(lines.joined(separator: $0)) }
  }

  func didPressReturn(app: String, client: IMKTextInput? = nil) {
    let appKey = app.isEmpty ? "UnknownApp" : app
    reconcilePendingBackspaceIfNeeded(app: appKey, client: client)
    cancelPending()
    cancelPendingRerank()
    clearLastComposingPrediction()
    resetBackspaceBurst()
    resetCaretMoveBurst()
    hideGhostHandler()
    let selection = isEnabled && !isSecureInputActive ? client?.selectedRange() : nil
    guard buffers[appKey] != nil || selection != nil else { return }
    var buf = buffers[appKey] ?? AppBuffer()
    let live: String?
    if let client, let sel = selection, sel.location != NSNotFound, sel.location > 0 {
      live = safeSubstring(from: client, endingAt: sel.location)
    } else {
      live = nil
    }

    // C4: Read-only pre-flush snapshot verification when host previously reported non-empty text/cursor progress.
    // Never backfills host text; drops via taintRecordable() if external select-all/cut wiped the field.
    if !buf.recordableTainted && !buf.recordableOverflowed && !buf.recordableParagraph.isEmpty,
       let activeClient = client, let sel = selection, buf.hostObservedProgress || sel.location != 0,
       !matchesRecordableParagraph(buf, endingAt: sel.location, client: activeClient, live: live) {
      buf.taintRecordable()
    }

    // R2 & R7.1: Emit ONE paragraph-atomic /record request containing all sentences + full_paragraph.
    flushRecordableParagraph(app: appKey, buffer: &buf)

    buf.ephemeralContext = ""
    buf.preCompositionFieldText = ""
    buf.preCompositionSuffixText = ""
    buf.hasPreCompositionSnapshot = false
    buf.clearRecordable()
    if let sel = selection, sel.length == 0 {
      if sel.location == 0 {
        buf.returnCaretUTF16 = 0
      } else if let live, live.utf16.count == min(sel.location, Self.maxFieldReadChars),
                Self.unfinishedCredential.firstMatch(in: live, range: NSRange(location: 0, length: live.utf16.count)) == nil {
        buf.returnCaretUTF16 = sel.location
      }
    }
    buf.lastCommitTime = Date()
    buffers[appKey] = buf
  }

  // MARK: - Test Inspection Helpers (Read-only)

  func recentHistorySnapshot(for app: String) -> [String] {
    guard let buf = buffers[app] else { return [] }
    return activeHistory(in: buf)
  }

  func recordableParagraphSnapshot(for app: String) -> String {
    buffers[app]?.recordableParagraph ?? ""
  }

  func ephemeralContextSnapshot(for app: String) -> String {
    buffers[app]?.ephemeralContext ?? ""
  }

  // MARK: - Buffer & Context Helpers

  private func activeHistory(in buf: AppBuffer) -> [String] {
    guard !buf.acceptedHistoryEntries.isEmpty else { return [] }
    let now = Date()
    guard now.timeIntervalSince(buf.lastHistoryTime) <= Self.historyIdleResetInterval else {
      return []
    }
    return buf.acceptedHistoryEntries.map(\.text)
  }

  private func freshBuffer(for app: String) -> AppBuffer {
    let now = Date()
    if var existing = buffers[app] {
      if now.timeIntervalSince(existing.lastCommitTime) > Self.idleResetInterval {
        let keepHistory = now.timeIntervalSince(existing.lastHistoryTime) <= Self.historyIdleResetInterval
        return AppBuffer(
          acceptedHistoryEntries: keepHistory ? existing.acceptedHistoryEntries : [],
          lastHistoryTime: keepHistory ? existing.lastHistoryTime : .distantPast,
          lastCommitTime: now
        )
      }
      existing.lastCommitTime = now
      return existing
    }
    return AppBuffer(lastCommitTime: now)
  }

  private func acceptHistory(seq: Int, text: String, app: String, epoch: UInt64) {
    guard epoch == self.recordEpoch, isEnabled, !isSecureInputActive else { return }
    let cleaned = text.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !cleaned.isEmpty else { return }
    let capped = cleaned.count > Self.maxHistoryItemChars
      ? String(cleaned.suffix(Self.maxHistoryItemChars))
      : cleaned
    let appKey = app.isEmpty ? "UnknownApp" : app
    var buf = buffers[appKey] ?? AppBuffer(lastCommitTime: Date())
    let now = Date()
    if now.timeIntervalSince(buf.lastHistoryTime) > Self.historyIdleResetInterval {
      buf.acceptedHistoryEntries = []
    }
    if !buf.acceptedHistoryEntries.contains(where: { $0.seq == seq }) {
      buf.acceptedHistoryEntries.append(AcceptedHistoryEntry(seq: seq, text: capped, time: now))
      buf.acceptedHistoryEntries.sort(by: { $0.seq < $1.seq })
      // Deduplicate consecutive identical entries after seq ordering.
      var deduped: [AcceptedHistoryEntry] = []
      deduped.reserveCapacity(buf.acceptedHistoryEntries.count)
      for entry in buf.acceptedHistoryEntries {
        if deduped.last?.text != entry.text {
          deduped.append(entry)
        }
      }
      if deduped.count > Self.maxHistoryItems {
        deduped.removeFirst(deduped.count - Self.maxHistoryItems)
      }
      buf.acceptedHistoryEntries = deduped
      buf.lastHistoryTime = now
    }
    buffers[appKey] = buf
  }

  /// R2 & R7.1 & A3 & C2: Sends ONE atomic /record payload for the entire paragraph (or drops if overflowed/tainted).
  /// Eliminates 3x duplication across `text`, `sentences`, and `full_paragraph`.
  private func flushRecordableParagraph(app: String, buffer: inout AppBuffer) {
    guard isEnabled, !isSecureInputActive, !buffer.recordableOverflowed, !buffer.recordableTainted else { return }
    let fullParagraph = buffer.recordableParagraph.trimmingCharacters(in: .whitespacesAndNewlines)
    guard fullParagraph.count >= 2 else { return }

    var allSentences: [String] = []
    for s in buffer.pendingRecordSentences {
      let trimmed = s.trimmingCharacters(in: .whitespacesAndNewlines)
      if trimmed.count >= 2 {
        allSentences.append(trimmed)
      }
    }
    let tail = buffer.recordableSentence.trimmingCharacters(in: .whitespacesAndNewlines)
    if tail.count >= 2 {
      allSentences.append(tail)
    }

    let recordText: String
    let payloadSentences: [String]?
    if allSentences.count <= 1 {
      recordText = allSentences.first ?? fullParagraph
      payloadSentences = nil
    } else {
      recordText = ""
      payloadSentences = allSentences
    }

    sendRecord(
      app: app,
      sessionId: buffer.sessionId,
      text: recordText,
      sentences: payloadSentences,
      fullParagraph: fullParagraph,
      historyCandidate: fullParagraph,
      acceptedTab: buffer.acceptedTabInParagraph
    )
  }

  private func appendText(_ text: String, app: String, buffer: inout AppBuffer, isRecordable: Bool) {
    buffer.lastCommitTime = Date()
    for ch in text {
      if ch == "\r" || ch == "\n" {
        // A3: Embedded newlines in a single commit stay within the current atomic paragraph
        // instead of flushing separate mid-commit /record requests.
        if isRecordable && isEnabled && !isSecureInputActive && !buffer.recordableOverflowed && !buffer.recordableTainted {
          let sentence = buffer.recordableSentence.trimmingCharacters(in: .whitespacesAndNewlines)
          if !sentence.isEmpty {
            buffer.pendingRecordSentences.append(sentence)
          }
          buffer.recordableSentence = ""
          if buffer.recordableParagraph.utf16.count + 1 > Self.maxRecordableUTF16 {
            buffer.recordableParagraph = ""
            buffer.recordableSentence = ""
            buffer.pendingRecordSentences = []
            buffer.recordableStartUTF16 = nil
            buffer.recordableOverflowed = true
          } else {
            buffer.recordableParagraph.append("\n")
          }
        }
        buffer.ephemeralContext = ""
      } else {
        buffer.ephemeralContext.append(ch)
        if isRecordable && isEnabled && !isSecureInputActive && !buffer.recordableOverflowed && !buffer.recordableTainted {
          if buffer.recordableParagraph.utf16.count + ch.utf16.count > Self.maxRecordableUTF16 {
            // R2: Never truncate the front off recordable text; drop recording for this whole paragraph.
            buffer.recordableParagraph = ""
            buffer.recordableSentence = ""
            buffer.pendingRecordSentences = []
            buffer.recordableStartUTF16 = nil
            buffer.recordableOverflowed = true
          } else {
            buffer.recordableSentence.append(ch)
            buffer.recordableParagraph.append(ch)
            if Self.sentenceDelimiters.contains(ch) {
              let sentence = buffer.recordableSentence.trimmingCharacters(in: .whitespacesAndNewlines)
              if !sentence.isEmpty {
                buffer.pendingRecordSentences.append(sentence)
              }
              buffer.recordableSentence = ""
            }
          }
        }
      }
    }
    if buffer.ephemeralContext.utf16.count > Self.maxRollingChars {
      buffer.ephemeralContext = Self.utf16Suffix(of: buffer.ephemeralContext, maxUTF16: Self.maxRollingChars)
    }
  }

  private func resolveContext(committed: String, previousCommitted: String,
                              preCompositionText: String, justCommitted: String,
                              client: IMKTextInput?) -> (String, String) {
    if let fieldText = safePrecedingText(from: client), !fieldText.isEmpty {
      if !justCommitted.isEmpty && fieldText.hasSuffix(justCommitted) {
        return splitContext(fieldText)
      }
      if !preCompositionText.isEmpty {
        return splitContext(preCompositionText + justCommitted)
      }
      return splitContext(fieldText + justCommitted)
    }
    if !preCompositionText.isEmpty {
      return splitContext(preCompositionText + justCommitted)
    }
    _ = previousCommitted
    return splitContext(committed)
  }

  /// Returns true iff the text after the cursor on the SAME line has at least one non-whitespace char.
  static func hasSameLineSuffix(_ suffix: String) -> Bool {
    guard !suffix.isEmpty else { return false }
    let firstLine = suffix.prefix(while: { $0 != "\n" && $0 != "\r" })
    return firstLine.contains(where: { !$0.isWhitespace })
  }

  /// P3.3: Advances forward to the next valid Unicode scalar boundary when `rawStart` splits a surrogate pair,
  /// guaranteeing `result.utf16.count <= maxUTF16`.
  static func utf16Suffix(of str: String, maxUTF16: Int) -> String {
    guard maxUTF16 > 0 else { return "" }
    let u16 = str.utf16
    if u16.count <= maxUTF16 { return str }
    var cursor = u16.index(u16.endIndex, offsetBy: -maxUTF16)
    while cursor < u16.endIndex {
      if let aligned = cursor.samePosition(in: str) {
        return String(str[aligned...])
      }
      cursor = u16.index(after: cursor)
    }
    return ""
  }

  private func resolveSuffix(liveSuffix: String?, preCompositionSuffix: String,
                             justCommitted: String) -> String {
    if let live = liveSuffix, !live.isEmpty {
      if !justCommitted.isEmpty && live.hasPrefix(justCommitted) {
        return String(live.dropFirst(justCommitted.count))
      }
      return live
    }
    if !preCompositionSuffix.isEmpty {
      return preCompositionSuffix
    }
    return liveSuffix ?? ""
  }

  private func safeFollowingText(from client: IMKTextInput?) -> String? {
    guard let client = client else { return nil }
    let docLen = client.length()
    let sel = client.selectedRange()
    guard sel.location != NSNotFound, sel.location >= 0,
          sel.length != NSNotFound, sel.length >= 0,
          sel.length <= Int.max - sel.location else { return nil }
    let afterLoc = sel.location + sel.length
    let readLen: Int
    if docLen != NSNotFound && docLen > 0 {
      guard afterLoc < docLen else { return "" }
      readLen = min(docLen - afterLoc, Self.maxSuffixReadChars)
    } else {
      readLen = Self.maxSuffixReadChars
    }
    guard readLen > 0 else { return "" }
    return client.attributedSubstring(from: NSRange(location: afterLoc, length: readLen))?.string ?? ""
  }

  private func safeFollowingTextAfterMarkedRange(from client: IMKTextInput?) -> String? {
    guard let client = client else { return nil }
    let docLen = client.length()
    let marked = client.markedRange()
    guard marked.location != NSNotFound, marked.location >= 0,
          marked.length != NSNotFound, marked.length >= 0,
          marked.length <= Int.max - marked.location else { return nil }
    let afterLoc = marked.location + marked.length
    let readLen: Int
    if docLen != NSNotFound && docLen > 0 {
      guard afterLoc < docLen else { return "" }
      readLen = min(docLen - afterLoc, Self.maxSuffixReadChars)
    } else {
      readLen = Self.maxSuffixReadChars
    }
    guard readLen > 0 else { return "" }
    return client.attributedSubstring(from: NSRange(location: afterLoc, length: readLen))?.string ?? ""
  }

  /// V4: Returns committed text preceding the cursor, EXCLUDING any active marked pinyin range.
  /// Returns `""` cleanly when `selectedRange().location == 0` so full-field deletion reconciles accurately.
  private func safeCommittedPrecedingText(from client: IMKTextInput?) -> String? {
    guard let client = client else { return nil }
    let marked = client.markedRange()
    if marked.location != NSNotFound {
      return safePrecedingTextBeforeMarkedRange(from: client)
    }
    let sel = client.selectedRange()
    guard sel.location != NSNotFound else { return nil }
    if sel.location == 0 {
      return ""
    }
    return safeSubstring(from: client, endingAt: sel.location)
  }

  private func safePrecedingText(from client: IMKTextInput?) -> String? {
    guard let client = client else { return nil }
    let sel = client.selectedRange()
    guard sel.location != NSNotFound, sel.location > 0 else { return nil }
    return safeSubstring(from: client, endingAt: sel.location)
  }

  private func safePrecedingTextBeforeMarkedRange(from client: IMKTextInput?) -> String? {
    guard let client = client else { return nil }
    let marked = client.markedRange()
    guard marked.location != NSNotFound else { return nil }
    if marked.location == 0 {
      return ""
    }
    return safeSubstring(from: client, endingAt: marked.location)
  }

  private func safeSubstring(from client: IMKTextInput, endingAt endLoc: Int) -> String? {
    let maxLen = min(endLoc, Self.maxFieldReadChars)
    guard maxLen > 0, endLoc >= maxLen else { return nil }
    let queryRange = NSRange(location: endLoc - maxLen, length: maxLen)
    guard let attr = client.attributedSubstring(from: queryRange) else { return nil }
    let str = attr.string
    guard !str.isEmpty else { return nil }
    if str.utf16.count > Self.maxFieldReadChars {
      return Self.utf16Suffix(of: str, maxUTF16: Self.maxFieldReadChars)
    }
    return str
  }

  private func splitContext(_ raw: String) -> (String, String) {
    let text = raw.count > Self.maxSplitContextChars ? String(raw.suffix(Self.maxSplitContextChars)) : raw
    if let lastBoundary = text.lastIndex(where: { Self.clauseContextDelimiters.contains($0) }) {
      let after = text.index(after: lastBoundary)
      let inMsg = String(text[..<after]).trimmingCharacters(in: .newlines)
      let prefix = String(text[after...])
      return (inMsg, prefix)
    }
    return ("", text)
  }

  // MARK: - HTTP Requests

  private func scheduleCommitPredict(app: String, sessionId: String, history: [String],
                                     ephemeralCommitted: String, previousCommitted: String,
                                     preCompositionText: String, preCompositionSuffix: String,
                                     justCommitted: String,
                                     client: IMKTextInput?, controller: SquirrelInputController,
                                     fallbackRect: NSRect, delay: TimeInterval) {
    guard isEnabled, !isSecureInputActive, controller.isServerActive else { return }
    currentReqId &+= 1
    let reqId = currentReqId
    let activeThreshold = threshold
    let capturedClientID = controller.currentClientID
    let capturedEpoch = controller.clientSessionEpoch

    let workItem = DispatchWorkItem { [weak self, weak controller, weak client] in
      guard let self = self,
            reqId == self.currentReqId,
            self.isEnabled,
            !self.isSecureInputActive,
            let controller = controller,
            controller.isServerActive,
            !controller.isComposing,
            controller.currentClientID == capturedClientID,
            controller.clientSessionEpoch == capturedEpoch else { return }
      let (inMsg, prefix) = self.resolveContext(
        committed: ephemeralCommitted,
        previousCommitted: previousCommitted,
        preCompositionText: preCompositionText,
        justCommitted: justCommitted,
        client: client
      )
      guard self.shouldPredictAfterBackspace(prefix) else { return }
      let suffix = self.resolveSuffix(liveSuffix: self.safeFollowingText(from: client),
                                      preCompositionSuffix: preCompositionSuffix,
                                      justCommitted: justCommitted)
      self.sendPredict(
        PredictRequest(app: app, session: sessionId, history: history,
                       in_msg: inMsg, prefix: prefix, suffix: suffix, composing: nil,
                       threshold: activeThreshold, req_id: reqId),
        controller: controller,
        anchor: fallbackRect,
        expectComposing: false,
        compositionVersion: 0,
        composingPreview: "",
        expectedClientID: capturedClientID,
        expectedClientEpoch: capturedEpoch
      )
    }

    debounceWorkItem = workItem
    if delay <= 0 {
      DispatchQueue.main.async(execute: workItem)
    } else {
      DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: workItem)
    }
  }

  private func schedulePredict(app: String, sessionId: String, history: [String],
                               inMsg: String, prefix: String, suffix: String = "",
                               controller: SquirrelInputController, anchor: NSRect, immediate: Bool) {
    guard isEnabled, !isSecureInputActive, shouldPredictAfterBackspace(prefix) else { return }
    currentReqId &+= 1
    let reqId = currentReqId
    let activeThreshold = threshold
    let capturedClientID = controller.currentClientID
    let capturedEpoch = controller.clientSessionEpoch

    let dispatchBlock = { [weak self, weak controller] in
      guard let self = self,
            reqId == self.currentReqId,
            self.isEnabled,
            !self.isSecureInputActive,
            let controller = controller,
            controller.isServerActive,
            !controller.isComposing,
            controller.currentClientID == capturedClientID,
            controller.clientSessionEpoch == capturedEpoch else { return }
      self.sendPredict(
        PredictRequest(app: app, session: sessionId, history: history,
                       in_msg: inMsg, prefix: prefix, suffix: suffix, composing: nil,
                       threshold: activeThreshold, req_id: reqId),
        controller: controller,
        anchor: anchor,
        expectComposing: false,
        compositionVersion: 0,
        composingPreview: "",
        expectedClientID: capturedClientID,
        expectedClientEpoch: capturedEpoch
      )
    }

    if immediate {
      dispatchBlock()
    } else {
      let workItem = DispatchWorkItem(block: dispatchBlock)
      debounceWorkItem = workItem
      DispatchQueue.main.asyncAfter(deadline: .now() + Self.asciiDebounceInterval, execute: workItem)
    }
  }

  private func sendPredict(_ payload: PredictRequest, controller: SquirrelInputController,
                           anchor: NSRect, expectComposing: Bool,
                           compositionVersion: UInt64 = 0, composingPreview: String = "",
                           expectedClientID: String? = nil, expectedClientEpoch: UInt64? = nil) {
    let url = Self.baseURL.appendingPathComponent("predict")
    var req = URLRequest(url: url, timeoutInterval: 1.5)
    req.httpMethod = "POST"
    req.setValue("application/json", forHTTPHeaderField: "Content-Type")
    guard let body = try? JSONEncoder().encode(payload) else { return }
    req.httpBody = body

    let expectedReqId = payload.req_id
    let boundClientID = expectedClientID ?? controller.currentClientID
    let boundEpoch = expectedClientEpoch ?? controller.clientSessionEpoch
    let handler: (Data?, HTTPURLResponse?, Error?) -> Void = { [weak self, weak controller] data, response, error in
      if let err = error as NSError?, err.code == NSURLErrorCancelled {
        return
      }
      guard error == nil,
            let http = response,
            http.statusCode == 200,
            let data = data,
            let decoded = try? JSONDecoder().decode(PredictResponse.self, from: data) else {
        DispatchQueue.main.async {
          guard let self = self else { return }
          if error != nil, expectedReqId == self.currentReqId {
            self.daemonState = .offline
          }
        }
        return
      }

      DispatchQueue.main.async {
        guard let self = self else { return }
        if case .offline = self.daemonState { self.daemonState = .online(model: "") }
        if case .unknown = self.daemonState { self.daemonState = .online(model: "") }
        if decoded.latency_ms > 5.0 {
          self.emaPredictLatencyMs = 0.75 * self.emaPredictLatencyMs + 0.25 * min(decoded.latency_ms, 500.0)
        }
        guard expectedReqId == self.currentReqId,
              decoded.req_id == self.currentReqId,
              self.isEnabled,
              !self.isSecureInputActive,
              let controller = controller,
              controller.isServerActive,
              controller.currentClientID == boundClientID,
              controller.clientSessionEpoch == boundEpoch else { return }

        let inlineSuffix = Self.hasSameLineSuffix(payload.suffix)
        if expectComposing {
          // #5: Bind reply strictly to live compositionVersion.
          guard controller.isComposing,
                (compositionVersion == 0 || controller.compositionVersion == compositionVersion) else { return }
          if decoded.show && !decoded.text.isEmpty {
            let isCompGhost = decoded.replace_composing ?? true
            let head = decoded.matched_head ?? ""
            self.lastComposingPrediction = decoded.text
            self.lastComposingFirstWord = decoded.first_word
            self.lastComposingMatchedHead = head
            self.lastComposingPreview = composingPreview
            self.lastComposingVersion = compositionVersion
            controller.showGhostSuggestion(text: decoded.text, firstWord: decoded.first_word,
                                           anchor: anchor, isComposingGhost: isCompGhost, matchedHead: head,
                                           hasInlineSuffix: inlineSuffix,
                                           compositionVersion: compositionVersion)
          } else {
            self.clearComposingGhost(owner: controller)
          }
        } else {
          guard !controller.isComposing else { return }
          if decoded.show && !decoded.text.isEmpty {
            controller.showGhostSuggestion(text: decoded.text, firstWord: decoded.first_word,
                                           anchor: anchor, isComposingGhost: false, matchedHead: "",
                                           hasInlineSuffix: inlineSuffix,
                                           compositionVersion: 0)
          } else {
            self.hideGhostHandler()
          }
        }
      }
    }

    if let transport = predictTransport {
      activeTask = transport(req, handler)
    } else {
      let task = session.dataTask(with: req) { data, response, error in
        handler(data, response as? HTTPURLResponse, error)
      }
      activeTask = task
      task.resume()
    }
  }

  // MARK: - Candidate Reranking (separate req_id & task from /predict)

  func requestRerank(rawPinyin: String, convertedPrefix: String, candidates: [String],
                     app: String, client: IMKTextInput?, controller: SquirrelInputController) {
    guard isRerankEnabled, !isSecureInputActive, controller.isServerActive,
          rawPinyin.count >= 2, candidates.count >= 2 else {
      cancelPendingRerank()
      return
    }

    cancelPendingRerank()
    let appKey = app.isEmpty ? "UnknownApp" : app
    // #4: When AI completion is disabled, read live client context directly without mutating buffers.
    let fallbackContext: String
    let fallbackSuffix: String
    let historySnapshot: [String]
    let sessionId: String
    if isEnabled {
      var buf = freshBuffer(for: appKey)
      if let snapshot = safePrecedingTextBeforeMarkedRange(from: client) {
        buf.preCompositionFieldText = snapshot
        buf.preCompositionSuffixText = safeFollowingTextAfterMarkedRange(from: client) ?? ""
        buf.hasPreCompositionSnapshot = true
        buffers[appKey] = buf
      }
      fallbackContext = buf.hasPreCompositionSnapshot ? buf.preCompositionFieldText : buf.ephemeralContext
      fallbackSuffix = buf.hasPreCompositionSnapshot ? buf.preCompositionSuffixText : ""
      historySnapshot = activeHistory(in: buf)
      sessionId = buf.sessionId
    } else {
      fallbackContext = ""
      fallbackSuffix = ""
      historySnapshot = []
      sessionId = "rerank-only"
    }

    let reqId = currentRerankReqId
    let candidateSnapshot = candidates
    let capturedClientID = controller.currentClientID
    let capturedEpoch = controller.clientSessionEpoch

    let workItem = DispatchWorkItem { [weak self, weak controller, weak client] in
      guard let self = self,
            reqId == self.currentRerankReqId,
            self.isRerankEnabled,
            !self.isSecureInputActive,
            let controller = controller,
            controller.isServerActive,
            controller.isComposing,
            controller.currentClientID == capturedClientID,
            controller.clientSessionEpoch == capturedEpoch else { return }

      let liveBeforeMarked = self.safePrecedingTextBeforeMarkedRange(from: client)
      let baseText = (liveBeforeMarked ?? fallbackContext) + convertedPrefix
      let (inMsg, prefix) = self.splitContext(baseText)
      let suffix = self.safeFollowingTextAfterMarkedRange(from: client) ?? fallbackSuffix

      if inMsg.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty &&
         Self.stripLeadingListMarker(prefix).trimmingCharacters(in: .whitespacesAndNewlines).isEmpty &&
         historySnapshot.isEmpty &&
         suffix.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
        return
      }

      self.sendRerank(
        RerankRequest(app: appKey, session: sessionId, history: historySnapshot,
                      in_msg: inMsg, prefix: prefix, suffix: suffix, pinyin: rawPinyin,
                      candidates: candidateSnapshot, req_id: reqId),
        convertedPrefix: convertedPrefix,
        controller: controller,
        expectedClientID: capturedClientID,
        expectedClientEpoch: capturedEpoch
      )
    }

    rerankDebounceWorkItem = workItem
    DispatchQueue.main.asyncAfter(deadline: .now() + Self.rerankDebounceInterval, execute: workItem)
  }

  private func sendRerank(_ payload: RerankRequest, convertedPrefix: String,
                          controller: SquirrelInputController,
                          expectedClientID: String? = nil, expectedClientEpoch: UInt64? = nil) {
    let url = Self.baseURL.appendingPathComponent("rerank")
    var req = URLRequest(url: url, timeoutInterval: 1.5)
    req.httpMethod = "POST"
    req.setValue("application/json", forHTTPHeaderField: "Content-Type")
    guard let body = try? JSONEncoder().encode(payload) else { return }
    req.httpBody = body

    let expectedReqId = payload.req_id
    let boundClientID = expectedClientID ?? controller.currentClientID
    let boundEpoch = expectedClientEpoch ?? controller.clientSessionEpoch
    let handler: (Data?, HTTPURLResponse?, Error?) -> Void = { [weak self, weak controller] data, response, error in
      if let err = error as NSError?, err.code == NSURLErrorCancelled {
        return
      }
      guard error == nil,
            let http = response,
            http.statusCode == 200,
            let data = data,
            let decoded = try? JSONDecoder().decode(RerankResponse.self, from: data) else {
        return
      }

      DispatchQueue.main.async {
        guard let self = self,
              expectedReqId == self.currentRerankReqId,
              decoded.req_id == self.currentRerankReqId,
              self.isRerankEnabled,
              !self.isSecureInputActive,
              let controller = controller,
              controller.isServerActive,
              controller.isComposing,
              controller.currentClientID == boundClientID,
              controller.clientSessionEpoch == boundEpoch,
              decoded.changed else { return }
        controller.applyCandidateRerank(
          rawPinyin: payload.pinyin,
          convertedPrefix: convertedPrefix,
          baseCandidates: payload.candidates,
          order: decoded.order
        )
      }
    }

    if let transport = rerankTransport {
      rerankTask = transport(req, handler)
    } else {
      let task = session.dataTask(with: req) { data, response, error in
        handler(data, response as? HTTPURLResponse, error)
      }
      rerankTask = task
      task.resume()
    }
  }

  private func sendRecord(app: String, sessionId: String, text: String,
                          sentences: [String]?,
                          fullParagraph: String, historyCandidate: String?,
                          acceptedTab: Bool) {
    guard isEnabled, !isSecureInputActive, !text.isEmpty || !fullParagraph.isEmpty else { return }
    currentRecordSeq &+= 1
    let seq = currentRecordSeq
    let epoch = self.recordEpoch
    let url = Self.baseURL.appendingPathComponent("record")
    var req = URLRequest(url: url, timeoutInterval: 1.5)
    req.httpMethod = "POST"
    req.setValue("application/json", forHTTPHeaderField: "Content-Type")
    let payload = RecordRequest(app: app, session: sessionId, text: text,
                                sentences: sentences,
                                full_paragraph: fullParagraph,
                                accepted_tab: acceptedTab, record_seq: seq)
    guard let body = try? JSONEncoder().encode(payload),
          body.count <= Self.maxRecordBodyBytes else { return }
    req.httpBody = body

    let handler: (Data?, HTTPURLResponse?, Error?) -> Void = { [weak self] data, response, error in
      // #1 & R5: Require explicit allow_history == true AND matching record_seq AND no sensitive_dropped!
      // Legacy daemons missing allow_history or record_seq MUST NOT populate recentHistory.
      guard error == nil,
            let http = response,
            http.statusCode == 200,
            let data = data,
            let decoded = try? JSONDecoder().decode(RecordResponse.self, from: data) else {
        return
      }
      if decoded.reason == "sensitive_dropped" || decoded.allow_history == false {
        return
      }
      guard decoded.allow_history == true,
            let returnedSeq = decoded.record_seq,
            returnedSeq == seq else {
        return
      }
      guard let candidate = historyCandidate, !candidate.isEmpty else {
        return
      }
      DispatchQueue.main.async {
        self?.acceptHistory(seq: returnedSeq, text: candidate, app: app, epoch: epoch)
      }
    }

    if let transport = recordTransport {
      _ = transport(req, handler)
    } else {
      session.dataTask(with: req) { data, response, error in
        handler(data, response as? HTTPURLResponse, error)
      }.resume()
    }
  }
}
