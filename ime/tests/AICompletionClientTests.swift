import AppKit
import InputMethodKit

// Minimal host stubs so production AICompletionClient.swift and GhostPanel.swift compile standalone.
final class PilotDelegate: NSObject, NSApplicationDelegate {
  let ghostPanel = GhostPanel()
  let panel: BluePanel? = BluePanel()
  let presetSuite = "youxiawen.test.presets.\(UUID().uuidString)"
  lazy var aiClient = makeClient(presetSuite).0
}

final class BluePanel: NSPanel {
  var position = NSRect.zero
  var effectiveAnchor = NSRect.zero
}

extension NSApplication {
  var squirrelAppDelegate: PilotDelegate { delegate as! PilotDelegate }
}

final class SquirrelInputController: IMKInputController {
  var isServerActive = true
  var isComposing = false
  var preedit: String = ""
  var currentClientID: String = ""
  var clientSessionEpoch: UInt64 = 0
  var compositionVersion: UInt64 = 0
  var lastCaretRect = NSRect(x: 100, y: 200, width: 2, height: 18)
  var shownSuggestions: [(text: String, firstWord: String, version: UInt64, isComposing: Bool)] = []
  var lastShiftLeft: CGFloat = 0

  var currentCaretAnchor: NSRect { lastCaretRect }
  func shiftCaretAnchorLeft(by width: CGFloat) {
    lastShiftLeft += width
    lastCaretRect.origin.x = max(0, lastCaretRect.origin.x - width)
  }
  func setCaretAnchor(_ rect: NSRect) { lastCaretRect = rect }
  func refreshedPreeditEndRect(displayedPreedit: String) -> NSRect { lastCaretRect }

  func showGhostSuggestion(text: String, firstWord: String, anchor: NSRect,
                           isComposingGhost: Bool = false, matchedHead: String = "",
                           hasInlineSuffix: Bool = false, compositionVersion: UInt64 = 0) {
    if isComposingGhost {
      guard isComposing, (compositionVersion == 0 || compositionVersion == self.compositionVersion) else { return }
    } else {
      guard !isComposing else { return }
    }
    shownSuggestions.append((text, firstWord, compositionVersion, isComposingGhost))
  }

  func applyCandidateRerank(rawPinyin: String, convertedPrefix: String,
                            baseCandidates: [String], order: [Int]) {}
}

final class MockIMKTextInput: NSObject, IMKTextInput {
  var text: String = ""
  var sel: NSRange = NSRange(location: 0, length: 0)
  var marked: NSRange = NSRange(location: NSNotFound, length: 0)
  var mockLength: Int?
  var canReadText = true

  func insertText(_ string: Any!, replacementRange: NSRange) {}
  func setMarkedText(_ string: Any!, selectionRange: NSRange, replacementRange: NSRange) {}
  func selectedRange() -> NSRange { sel }
  func markedRange() -> NSRange { marked }
  func attributedSubstring(from range: NSRange) -> NSAttributedString! {
    guard canReadText else { return nil }
    let ns = text as NSString
    guard range.location != NSNotFound, range.location >= 0, range.length >= 0,
          range.location <= ns.length else { return nil }
    let len = min(range.length, ns.length - range.location)
    return NSAttributedString(string: ns.substring(with: NSRange(location: range.location, length: len)))
  }
  func length() -> Int { mockLength ?? (text as NSString).length }
  func firstRect(forCharacterRange aRange: NSRange, actualRange: NSRangePointer?) -> NSRect { .zero }
  func attributes(forCharacterIndex anIndex: Int, lineHeightRectangle lineRect: UnsafeMutablePointer<NSRect>!) -> [AnyHashable: Any]! {
    lineRect.pointee = .zero
    return [:]
  }
  func validAttributesForMarkedText() -> [Any]! { [] }
  func overrideKeyboard(withKeyboardNamed keyboardUniqueName: String!) {}
  func selectMode(_ modeIdentifier: String!) {}
  func supportsUnicode() -> Bool { true }
  func bundleIdentifier() -> String! { "com.test.mock" }
  func windowLevel() -> CGWindowLevel { 0 }
  func supportsProperty(_ property: TSMDocumentPropertyTag) -> Bool { false }
  func uniqueClientIdentifierString() -> String! { "mock-client" }
  func string(from range: NSRange, actualRange: NSRangePointer?) -> String! { nil }
  func characterIndex(for point: NSPoint, tracking mappingMode: IMKLocationToOffsetMappingMode, inMarkedRange: UnsafeMutablePointer<ObjCBool>!) -> Int { NSNotFound }
}

private var failed = 0
private var passed = 0
private func expect(_ cond: Bool, _ msg: String, line: Int = #line) {
  if cond {
    passed += 1
  } else {
    failed += 1
    fputs("FAIL [line \(line)]: \(msg)\n", stderr)
  }
}

private func pumpRunLoop(_ seconds: TimeInterval) {
  RunLoop.main.run(until: Date().addingTimeInterval(seconds))
}

private func makeClient(_ suite: String) -> (AICompletionClient, UserDefaults) {
  let defaults = UserDefaults(suiteName: suite)!
  defaults.removePersistentDomain(forName: suite)
  let client = AICompletionClient(defaults: defaults)
  client.secureInputProvider = { false }
  client.hideGhostHandler = {}
  return (client, defaults)
}

private func httpResp(_ status: Int) -> HTTPURLResponse {
  HTTPURLResponse(url: URL(string: "http://127.0.0.1:18181")!, statusCode: status, httpVersion: "HTTP/1.1", headerFields: nil)!
}

private func jsonData(_ obj: [String: Any]) -> Data {
  try! JSONSerialization.data(withJSONObject: obj)
}

@main
struct TestRunner {
  static func main() {
    let app = NSApplication.shared
    let delegate = PilotDelegate()
    app.delegate = delegate

    // Exercise IMK's real selector dispatch. The sender is a command dictionary.
    do {
      let ai = delegate.aiClient
      let defaults = UserDefaults(suiteName: delegate.presetSuite)!
      defer { defaults.removePersistentDomain(forName: delegate.presetSuite) }
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      func presetMenu() -> NSMenu {
        let menu = NSMenu()
        menu.autoenablesItems = false
        ctrl.addAIPresetItems(to: menu)
        return menu
      }
      func checked() -> [String] {
        presetMenu().items.filter { $0.state == .on }.map(\.title)
      }
      expect(checked() == ["均衡体验（默认）"], "A fresh menu should select balanced")
      var thresholds: [Double] = []
      var lateReply: (() -> Void)?
      ai.predictTransport = { req, cb in
        let body = try! JSONSerialization.jsonObject(with: req.httpBody!) as! [String: Any]
        thresholds.append(body["threshold"] as? Double ?? -1)
        lateReply = {
          cb(jsonData(["show": true, "text": "提醒我", "first_word": "提醒", "score": 0.8,
                       "latency_ms": 10, "req_id": body["req_id"]!]), httpResp(200), nil)
        }
        return nil
      }
      input.text = "明天"
      for (id, title, threshold) in [("active", "积极提示（高频体验）", 0.12),
                                     ("strict", "高确信（少而准）", 0.45),
                                     ("balanced", "均衡体验（默认）", 0.20)] {
        let menu = presetMenu()
        guard let item = menu.item(withTitle: title) else {
          expect(false, "Missing preset menu item \(title)")
          continue
        }
        expect(item.target === ctrl, "The input controller should handle \(id)")
        ctrl.doCommand(by: item.action, command: [kIMKCommandMenuItemName as String: item,
                                                  kIMKCommandClientName as String: input])
        expect(checked() == [title], "Reopening the menu should check only \(id)")
        let reloaded = AICompletionClient(defaults: defaults, installation: nil)
        expect(reloaded.preset == id && reloaded.threshold == threshold, "Failed to persist \(id)")
        let before = NSRange(location: input.text.utf16.count, length: 0)
        input.text += "开会"
        input.sel = NSRange(location: input.text.utf16.count, length: 0)
        ai.didAcceptTab(text: "开会", app: "presets", client: input, controller: ctrl,
                        fallbackRect: ctrl.lastCaretRect, preInsertSelection: before)
      }
      expect(thresholds == [0.12, 0.45, 0.20], "Next prediction must use each selected threshold")

      let menu = presetMenu()
      let active = menu.item(withTitle: "积极提示（高频体验）")!
      menu.performActionForItem(at: menu.index(of: active))
      expect(ai.preset == "active", "Direct AppKit menu selection should also work")
      lateReply?()
      pumpRunLoop(0.03)
      expect(ctrl.shownSuggestions.isEmpty, "A late reply from the previous preset must be ignored")
      ctrl.isComposing = true
      input.marked = NSRange(location: input.sel.location, length: 2)
      ai.didUpdateComposition(rawPinyin: "ni", preview: "你", candidates: ["你"], app: "presets",
                              client: input, controller: ctrl, anchor: ctrl.lastCaretRect)
      pumpRunLoop(0.10)
      expect(thresholds.count == 4 && thresholds.last == 0.12, "Composing should use the new preset")

      ctrl.selectAIPreset(nil)
      ctrl.selectAIPreset([kIMKCommandMenuItemName as String: "invalid"])
      let invalid = NSMenuItem(title: "", action: active.action, keyEquivalent: "")
      for tag in [-1, AICompletionClient.presets.count] {
        invalid.tag = tag
        ctrl.selectAIPreset(invalid)
      }
      expect(ai.preset == "active", "Malformed commands should not change the selected preset")
      ai.isEnabled = false
      expect(presetMenu().items.allSatisfy { !$0.isEnabled }, "Disabled completion must disable presets")
      ctrl.selectAIPreset(menu.item(withTitle: "均衡体验（默认）"))
      expect(ai.preset == "active", "A stale menu must not change a disabled preset")
    }

    // IMK may mint a different identifier on every read, even for one ongoing composition.
    do {
      let identity = InputClientIdentity()
      let host = MockIMKTextInput()
      let anotherHost = MockIMKTextInput()
      let typing = (0..<13).map { _ in
        identity.resolve(for: host) { ProcessInfo.processInfo.globallyUniqueString }
      }
      expect(!typing[0].isEmpty && Set(typing).count == 1, "Typing must keep a single client identity")
      let another = identity.resolve(for: anotherHost) { nil }
      expect(!another.isEmpty && another != typing[0], "Two anonymous proxies must stay isolated")
      expect(identity.resolve(for: anotherHost) { " " } == another, "Blank and missing IDs should agree")
      let fieldA = identity.resolve(for: anotherHost) { " A " }
      expect(fieldA == "A" && fieldA != another, "An anonymous client can start reporting a field ID")
      var reads = 0
      let same = identity.resolve(for: anotherHost) { reads += 1; return "A" }
      expect(same == fieldA && reads == 1, "An unchanged stable field ID requires just one read")
      let fieldB = identity.resolve(for: anotherHost) { "B" }
      expect(fieldB == "B" && fieldA != fieldB, "A real field switch on the same proxy must be observed")
      expect(identity.resolve(for: host) { "B" } == fieldB, "A stable field ID may survive a proxy change")
      let fallback = identity.resolve(for: host) { nil }
      identity.reset()
      expect(identity.resolve(for: host) { nil } != fallback, "A new activation must not inherit an anonymous ID")
    }

    // Each accepted phrase must be included once in the next request. A
    // delayed reply from the previous cursor position cannot replace it.
    do {
      let (ai, _) = makeClient("youxiawen.test.phrases")
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      var requests: [[String: Any]] = []
      var replies: [(String) -> Void] = []
      ai.predictTransport = { req, cb in
        let body = try! JSONSerialization.jsonObject(with: req.httpBody!) as! [String: Any]
        requests.append(body)
        replies.append { text in
          cb(jsonData(["show": true, "text": text, "first_word": text, "score": 0.8,
                       "latency_ms": 24, "req_id": body["req_id"] as! Int]), httpResp(200), nil)
          pumpRunLoop(0.03)
        }
        return nil
      }
      input.text = "帮我把这个问题"
      input.sel = NSRange(location: input.text.utf16.count, length: 0)
      func accept(_ phrase: String) {
        let before = input.sel
        input.text += phrase
        input.sel.location = input.text.utf16.count
        ai.didAcceptTab(text: phrase, app: "phrases", client: input, controller: ctrl,
                        fallbackRect: ctrl.lastCaretRect, preInsertSelection: before)
      }
      accept("复现一下")
      expect(requests.count == 1, "Tab should immediately request a new phrase")
      if requests.count == 1 {
        expect(requests[0]["prefix"] as? String == input.text, "First phrase duplicated or missing")
        replies[0]("再提交")
        expect(ctrl.shownSuggestions.map { $0.text } == ["再提交"], "Next phrase should be visible")
        accept("再提交")
        expect(requests.count == 2, "Accepting twice should dispatch two requests")
        if requests.count == 2 {
          expect(requests[1]["prefix"] as? String == input.text, "Second phrase duplicated or missing")
          expect(requests[1]["session"] as? String == requests[0]["session"] as? String, "Session changed")
          replies[0]("过期建议")
          replies[1]("修复")
          expect(ctrl.shownSuggestions.map { $0.text } == ["再提交", "修复"], "Stale phrase displayed")
        }
      }
    }

    // Test #1: Server-ACK-gated recentHistory (rejected, timeout, allow_history=false, out-of-order seq)
    do {
      let (ai, _) = makeClient("bluerows.test.f1")
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      var capturedHandlers: [(seq: Int, text: String, full: String, cb: (Data?, HTTPURLResponse?, Error?) -> Void)] = []
      ai.recordTransport = { req, cb in
        let body = try! JSONSerialization.jsonObject(with: req.httpBody!) as! [String: Any]
        capturedHandlers.append((body["record_seq"] as! Int, body["text"] as! String, body["full_paragraph"] as? String ?? "", cb))
        return nil
      }

      // 1a: secret rejected by server -> never enters recentHistory
      ai.didCommit("密码是Pass42", app: "app1", client: input, controller: ctrl, fallbackRect: .zero, preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "app1")
      expect(capturedHandlers.count == 1, "Expected 1 record request for secret paragraph")
      expect(ai.recentHistorySnapshot(for: "app1").isEmpty, "History must be empty before server ACK")
      capturedHandlers[0].cb(jsonData(["recorded": false, "reason": "sensitive_dropped", "allow_history": false, "record_seq": capturedHandlers[0].seq]), httpResp(200), nil)
      pumpRunLoop(0.02)
      expect(ai.recentHistorySnapshot(for: "app1").isEmpty, "Rejected secret must NOT enter recentHistory")

      // 1b: timeout/network error -> fail closed
      ai.didCommit("超时句子测试", app: "app1", client: input, controller: ctrl, fallbackRect: .zero, preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "app1")
      capturedHandlers[1].cb(nil, nil, NSError(domain: NSURLErrorDomain, code: NSURLErrorTimedOut))
      pumpRunLoop(0.02)
      expect(ai.recentHistorySnapshot(for: "app1").isEmpty, "Timed-out record must NOT enter recentHistory")

      // 1c: out-of-order ACKs preserve chronological record_seq order
      ai.didCommit("第一句内容", app: "app1", client: input, controller: ctrl, fallbackRect: .zero, preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "app1")
      ai.didCommit("第二句内容", app: "app1", client: input, controller: ctrl, fallbackRect: .zero, preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "app1")
      let h2 = capturedHandlers[2]
      let h3 = capturedHandlers[3]
      h3.cb(jsonData(["recorded": true, "allow_history": true, "record_seq": h3.seq]), httpResp(200), nil)
      pumpRunLoop(0.02)
      h2.cb(jsonData(["recorded": true, "allow_history": true, "record_seq": h2.seq]), httpResp(200), nil)
      pumpRunLoop(0.02)
      expect(ai.recentHistorySnapshot(for: "app1") == ["第一句内容", "第二句内容"], "Out-of-order ACKs must preserve seq order, got \(ai.recentHistorySnapshot(for: "app1"))")

      // 1d: full_paragraph checked (even if empty line or short tail)
      ai.didCommit("短句。", app: "app1", client: input, controller: ctrl, fallbackRect: .zero, preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didCommit("好", app: "app1", client: input, controller: ctrl, fallbackRect: .zero, preInsertSelection: NSRange(location: 3, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "app1")
      let h4 = capturedHandlers.last!
      expect(h4.full.contains("短句。"), "full_paragraph must include complete paragraph for server check")
      h4.cb(jsonData(["recorded": false, "allow_history": false, "reason": "sensitive_dropped", "record_seq": h4.seq]), httpResp(200), nil)
      pumpRunLoop(0.02)
      expect(!ai.recentHistorySnapshot(for: "app1").contains(where: { $0.contains("短句") }), "allow_history=false must drop paragraph")
    }

    // Test #3: Foreign pre-existing doc text + type char + backspace + Return -> ZERO /record calls
    do {
      let (ai, _) = makeClient("bluerows.test.f3")
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      var recordCount = 0
      ai.recordTransport = { _, cb in
        recordCount += 1
        cb(jsonData(["recorded": true, "allow_history": true]), httpResp(200), nil)
        return nil
      }
      var lastPredictPrefix = ""
      ai.predictTransport = { req, cb in
        let body = try! JSONSerialization.jsonObject(with: req.httpBody!) as! [String: Any]
        lastPredictPrefix = body["prefix"] as? String ?? ""
        cb(jsonData(["show": false, "text": "", "first_word": "", "score": 0, "latency_ms": 1, "req_id": body["req_id"]!]), httpResp(200), nil)
        return nil
      }

      input.text = "外来段落"
      input.sel = NSRange(location: 4, length: 0)
      ai.didCommit("好", app: "app3", client: input, controller: ctrl, fallbackRect: .zero, preInsertSelection: NSRange(location: 4, length: 0), triggerPredict: false)
      input.text = "外来段落好"
      input.sel = NSRange(location: 5, length: 0)
      ai.didBackspace(app: "app3", client: input, controller: ctrl, isOptionDelete: false)
      input.text = "外来段落"
      input.sel = NSRange(location: 4, length: 0)
      pumpRunLoop(0.09)
      expect(lastPredictPrefix == "外来段落", "Ephemeral /predict must still see foreign doc context, got '\(lastPredictPrefix)'")
      expect(ai.recordableParagraphSnapshot(for: "app3").isEmpty, "Recordable paragraph must be empty after backspacing typed char")
      ai.didPressReturn(app: "app3")
      expect(recordCount == 0, "Foreign doc text must NEVER be sent to /record (got \(recordCount))")

      // Caret move also clears recordable buffer
      input.text = "已打字内容"
      input.sel = NSRange(location: 0, length: 0)
      ai.didCommit("已打字", app: "app3b", client: input, controller: ctrl, fallbackRect: .zero, preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didMoveCaretHorizontally(isLeft: true, app: "app3b", client: input, controller: ctrl)
      expect(ai.recordableParagraphSnapshot(for: "app3b").isEmpty, "Caret move must clear unverifiable recordable buffer")
      ai.didPressReturn(app: "app3b")
      expect(recordCount == 0, "Moved-caret text must NOT be recorded")
    }

    // Test #4: Disabled-period typing never recorded after re-enable
    do {
      let (ai, _) = makeClient("bluerows.test.f4")
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      var recordCount = 0
      ai.recordTransport = { _, cb in
        recordCount += 1
        cb(jsonData(["recorded": true, "allow_history": true]), httpResp(200), nil)
        return nil
      }
      ai.didCommit("之前输入", app: "app4", client: input, controller: ctrl, fallbackRect: .zero, preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.isEnabled = false
      expect(ai.recordableParagraphSnapshot(for: "app4").isEmpty, "Disabling AI must clear recordableParagraph")
      ai.didCommit("关闭期间秘密内容", app: "app4", client: input, controller: ctrl, fallbackRect: .zero, preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: true)
      ai.requestRerank(rawPinyin: "nihao", convertedPrefix: "", candidates: ["你好", "你号"], app: "app4", client: input, controller: ctrl)
      expect(ai.recordableParagraphSnapshot(for: "app4").isEmpty, "Disabled-period typing & rerank must NOT populate recordable buffer")
      ai.isEnabled = true
      ai.didPressReturn(app: "app4")
      expect(recordCount == 0, "Re-enabling and pressing Return must NOT record disabled-period typing (got \(recordCount))")
    }

    // Test #5: compositionVersion binding & remainder handoff validation
    do {
      let (ai, _) = makeClient("bluerows.test.f5")
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      input.text = "把"
      input.marked = NSRange(location: 1, length: 2)
      ctrl.isComposing = true
      ctrl.compositionVersion = 10

      var pendingCB: ((Data?, HTTPURLResponse?, Error?) -> Void)?
      var pendingReqId = 0
      ai.predictTransport = { req, cb in
        let body = try! JSONSerialization.jsonObject(with: req.httpBody!) as! [String: Any]
        pendingReqId = body["req_id"] as! Int
        pendingCB = cb
        return nil
      }

      ai.didUpdateComposition(rawPinyin: "ni", preview: "你", candidates: ["你"], compositionVersion: 10, app: "app5", client: input, controller: ctrl, anchor: ctrl.lastCaretRect)
      pumpRunLoop(0.06)
      expect(pendingCB != nil, "Composing /predict should have fired for ni")
      // User changes ni -> nihao (version bumps to 11) before reply arrives!
      ctrl.compositionVersion = 11
      pendingCB?(jsonData(["show": true, "text": "你好世界", "first_word": "你好", "replace_composing": true, "matched_head": "你", "score": 0.8, "latency_ms": 10, "req_id": pendingReqId]), httpResp(200), nil)
      pumpRunLoop(0.02)
      expect(ctrl.shownSuggestions.isEmpty, "Stale compositionVersion=10 reply MUST NOT display when live version is 11")

      // Remainder handoff mismatch rejection vs aligned handoff
      ctrl.compositionVersion = 12
      ai.didUpdateComposition(rawPinyin: "ri", preview: "日", candidates: ["日"], compositionVersion: 12, app: "app5", client: input, controller: ctrl, anchor: ctrl.lastCaretRect)
      pumpRunLoop(0.06)
      pendingCB?(jsonData(["show": true, "text": "日志已归档", "first_word": "日志", "replace_composing": true, "matched_head": "日", "score": 0.8, "latency_ms": 10, "req_id": pendingReqId]), httpResp(200), nil)
      pumpRunLoop(0.02)
      expect(ctrl.shownSuggestions.count == 1 && ctrl.shownSuggestions[0].text == "日志已归档", "Matching version=12 suggestion should display")

      // Mismatched commit (e.g. "日历" does not match prefix of "日志已归档")
      ctrl.isComposing = false
      ctrl.shownSuggestions.removeAll()
      ai.didCommit("日历", app: "app5", client: input, controller: ctrl, fallbackRect: ctrl.lastCaretRect, preInsertSelection: NSRange(location: 1, length: 0), triggerPredict: true)
      expect(ctrl.shownSuggestions.isEmpty, "Mismatched commit must NOT hand off remainder")

      // Aligned commit ("日志" matches prefix & matchedHead="日")
      ctrl.isComposing = true
      ctrl.compositionVersion = 13
      ai.didUpdateComposition(rawPinyin: "ri", preview: "日", candidates: ["日"], compositionVersion: 13, app: "app5", client: input, controller: ctrl, anchor: ctrl.lastCaretRect)
      pumpRunLoop(0.06)
      pendingCB?(jsonData(["show": true, "text": "日志已归档", "first_word": "日志", "replace_composing": true, "matched_head": "日", "score": 0.8, "latency_ms": 10, "req_id": pendingReqId]), httpResp(200), nil)
      pumpRunLoop(0.02)
      ctrl.isComposing = false
      ctrl.shownSuggestions.removeAll()
      ai.didCommit("日志", app: "app5", client: input, controller: ctrl, fallbackRect: ctrl.lastCaretRect, preInsertSelection: NSRange(location: 1, length: 0), triggerPredict: true)
      expect(ctrl.shownSuggestions.count == 1 && ctrl.shownSuggestions[0].text == "已归档", "Aligned commit must hand off remainder '已归档' immediately")
    }

    // Test #7: Selection delete ("你好[世界]") + emoji UTF-16 handling
    do {
      let (ai, _) = makeClient("bluerows.test.f7")
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      var capturedPrefix = ""
      ai.predictTransport = { req, cb in
        let body = try! JSONSerialization.jsonObject(with: req.httpBody!) as! [String: Any]
        capturedPrefix = body["prefix"] as? String ?? ""
        cb(jsonData(["show": false, "text": "", "first_word": "", "score": 0, "latency_ms": 1, "req_id": body["req_id"]!]), httpResp(200), nil)
        return nil
      }

      input.text = "你好世界"
      input.sel = NSRange(location: 2, length: 2) // "你好[世界]"
      ai.didBackspace(app: "app7", client: input, controller: ctrl, isOptionDelete: false)
      // After host deletes selection: text is "你好", sel is (2, 0). preText == postText == "你好"!
      input.text = "你好"
      input.sel = NSRange(location: 2, length: 0)
      pumpRunLoop(0.09)
      expect(capturedPrefix == "你好", "Selection delete must NOT double-deduct selectedLen; expected '你好', got '\(capturedPrefix)'")

      // Emoji / surrogate pair UTF-16 safety
      let emoji = "a👨‍👩‍👧‍👦b"
      let suffix = AICompletionClient.utf16Suffix(of: emoji, maxUTF16: 12)
      expect(!suffix.isEmpty && emoji.hasSuffix(suffix), "utf16Suffix must preserve valid grapheme boundaries for emoji")
      // Test #7: Selection delete ("你好[世界]") + emoji UTF-16 handling
      let comb = "e\u{0301}测试"
      let combSuffix = AICompletionClient.utf16Suffix(of: comb, maxUTF16: 2)
      expect(combSuffix == "测试", "utf16Suffix on combining text should yield '测试', got '\(combSuffix)'")
    }

    // Test R2 & R7.1: Paragraph-atomic /record, no mid-paragraph leaks, no duplicate on sentence-end+Return, >600-char intact, >4096 overflow drop
    do {
      let (ai, _) = makeClient("bluerows.test.r2")
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      var payloads: [[String: Any]] = []
      ai.recordTransport = { req, _ in
        let body = try! JSONSerialization.jsonObject(with: req.httpBody!) as! [String: Any]
        payloads.append(body)
        return nil
      }

      // R2a: punctuation mid-paragraph emits ZERO /record until Return; Return emits 1 atomic payload with sentences[]
      for ch in "password=Demo!HiddenPart42!" {
        ai.didCommit(String(ch), app: "r2a", client: input, controller: ctrl, fallbackRect: .zero,
                     preInsertSelection: NSRange(location: input.text.utf16.count, length: 0), triggerPredict: false)
        input.text.append(ch)
        input.sel = NSRange(location: input.text.utf16.count, length: 0)
      }
      expect(payloads.isEmpty, "R2a: punctuation mid-paragraph must NOT send /record before Return")
      ai.didPressReturn(app: "r2a", client: input)
      expect(payloads.count == 1, "R2a: Return must send exactly 1 atomic /record (got \(payloads.count))")
      expect(payloads[0]["full_paragraph"] as? String == "password=Demo!HiddenPart42!", "R2a: full_paragraph must be intact")
      expect((payloads[0]["sentences"] as? [String]) == ["password=Demo!", "HiddenPart42!"], "R2a: sentences must carry all sentences, got \(payloads[0]["sentences"] ?? "nil")")

      // R2b: Shift+Enter (didInsertNewline) must NOT send /record mid-paragraph
      payloads.removeAll()
      input.text = ""
      input.sel = NSRange(location: 0, length: 0)
      ai.didCommit("第一句。", app: "r2b", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didInsertNewline(app: "r2b", client: input)
      expect(payloads.isEmpty, "R2b: Shift+Enter must NOT emit /record mid-paragraph")
      ai.didCommit("第二句。", app: "r2b", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 5, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "r2b", client: input)
      expect(payloads.count == 1, "R2b: expected 1 atomic /record on Return after Shift+Enter")
      expect((payloads[0]["sentences"] as? [String]) == ["第一句。", "第二句。"], "R2b: expected both sentences in batch")

      // R7.1: "你好。" + Return emits exactly ONE /record (no duplicate)
      payloads.removeAll()
      ai.didCommit("你好。", app: "r7dup", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "r7dup", client: input)
      expect(payloads.count == 1, "R7.1: sentence-end + Return must send exactly 1 /record (got \(payloads.count))")
      expect(payloads[0]["text"] as? String == "你好。", "R7.1: text should be '你好。'")

      // R2c: 609-char paragraph keeps "password=DemoPass42" intact (no 600-char front truncation)
      payloads.removeAll()
      let longText = "password=DemoPass42" + String(repeating: "文", count: 590)
      ai.didCommit(longText, app: "r2long", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "r2long", client: input)
      expect(payloads.count == 1, "R2c: 609-char paragraph should emit 1 /record")
      expect((payloads[0]["full_paragraph"] as? String)?.hasPrefix("password=DemoPass42") == true, "R2c: full_paragraph must NOT lose leading key")
      expect((payloads[0]["text"] as? String)?.hasPrefix("password=DemoPass42") == true, "R2c: text must NOT lose leading key")

      // R2d: >4096 UTF-16 overflow drops entire paragraph instead of truncating front
      payloads.removeAll()
      let hugeText = "password=HugeSecret" + String(repeating: "文", count: 4100)
      ai.didCommit(hugeText, app: "r2huge", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "r2huge", client: input)
      expect(payloads.isEmpty, "R2d: >4096 UTF-16 paragraph must be dropped completely, never truncated")
    }

    // Test R3: Inline marked replacement cursor tracking (both implicit & explicit markedRange)
    do {
      let (ai, _) = makeClient("bluerows.test.r3")
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      var payloads: [[String: Any]] = []
      ai.recordTransport = { req, _ in
        payloads.append(try! JSONSerialization.jsonObject(with: req.httpBody!) as! [String: Any])
        return nil
      }

      // Case A: Implicit inline replacement (recheck_c845ada.swift pattern: no preInsertMarkedRange)
      input.text = "密码"
      input.sel = NSRange(location: 2, length: 0)
      ai.didCommit("密码", app: "r3a", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 5, length: 0), triggerPredict: false)
      for ch in "=DemoPass42" {
        let before = NSRange(location: input.text.utf16.count, length: 0)
        ai.didCommit(String(ch), app: "r3a", client: input, controller: ctrl, fallbackRect: .zero,
                     preInsertSelection: before, triggerPredict: false)
        input.text.append(ch)
        input.sel = NSRange(location: input.text.utf16.count, length: 0)
      }
      ai.didPressReturn(app: "r3a", client: input)
      expect(payloads.count == 1 && payloads[0]["full_paragraph"] as? String == "密码=DemoPass42",
             "R3a: inline replacement must preserve '密码=DemoPass42', got '\(payloads.first?["full_paragraph"] ?? "nil")'")

      // Case B: Explicit preInsertMarkedRange on commit + Tab/Shift+Tab
      payloads.removeAll()
      input.text = "头密码"
      input.sel = NSRange(location: 3, length: 0)
      ai.didCommit("头", app: "r3b", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0),
                   preInsertMarkedRange: NSRange(location: 0, length: 3), triggerPredict: false)
      ai.didAcceptTab(text: "密码", app: "r3b", client: input, controller: ctrl, fallbackRect: .zero,
                      preInsertSelection: NSRange(location: 6, length: 0),
                      preInsertMarkedRange: NSRange(location: 1, length: 5))
      ai.didPressReturn(app: "r3b", client: input)
      expect(payloads.count == 1 && payloads[0]["full_paragraph"] as? String == "头密码",
             "R3b: explicit markedRange must keep '头密码', got '\(payloads.first?["full_paragraph"] ?? "nil")'")

      // Case S2a: Equal-UTF16-length inline replacement without preInsertMarkedRange ("mm" -> "密码")
      payloads.removeAll()
      input.text = "密码"
      input.sel = NSRange(location: 2, length: 0)
      ai.didCommit("密码", app: "s2a", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 2, length: 0), triggerPredict: false)
      for ch in "=DemoPass42" {
        let before = NSRange(location: input.text.utf16.count, length: 0)
        ai.didCommit(String(ch), app: "s2a", client: input, controller: ctrl, fallbackRect: .zero,
                     preInsertSelection: before, triggerPredict: false)
        input.text.append(ch)
        input.sel = NSRange(location: input.text.utf16.count, length: 0)
      }
      ai.didPressReturn(app: "s2a", client: input)
      expect(payloads.count == 1 && payloads[0]["full_paragraph"] as? String == "密码=DemoPass42",
             "S2a: equal-length 'mm'->'密码' must preserve '密码=DemoPass42', got '\(payloads.first?["full_paragraph"] ?? "nil")'")

      // Case S2b: Equal-UTF16-length inline replacement ("mima" -> "密码管理")
      payloads.removeAll()
      input.text = "密码管理"
      input.sel = NSRange(location: 4, length: 0)
      ai.didCommit("密码管理", app: "s2b", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 4, length: 0), triggerPredict: false)
      for ch in "=DemoPass42" {
        let before = NSRange(location: input.text.utf16.count, length: 0)
        ai.didCommit(String(ch), app: "s2b", client: input, controller: ctrl, fallbackRect: .zero,
                     preInsertSelection: before, triggerPredict: false)
        input.text.append(ch)
        input.sel = NSRange(location: input.text.utf16.count, length: 0)
      }
      ai.didPressReturn(app: "s2b", client: input)
      expect(payloads.count == 1 && payloads[0]["full_paragraph"] as? String == "密码管理=DemoPass42",
             "S2b: equal-length 'mima'->'密码管理' must preserve '密码管理=DemoPass42', got '\(payloads.first?["full_paragraph"] ?? "nil")'")

      // Case S2c: Consecutive equal-length Chinese commits ("mm"->"密码", "mm"->"密码")
      payloads.removeAll()
      input.text = "密码"
      input.sel = NSRange(location: 2, length: 0)
      ai.didCommit("密码", app: "s2c", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 2, length: 0), triggerPredict: false)
      input.text = "密码密码"
      input.sel = NSRange(location: 4, length: 0)
      ai.didCommit("密码", app: "s2c", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 4, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "s2c", client: input)
      expect(payloads.count == 1 && payloads[0]["full_paragraph"] as? String == "密码密码",
             "S2c: consecutive equal-length inline commits must keep '密码密码', got '\(payloads.first?["full_paragraph"] ?? "nil")'")

      // Case S2d: Repeated ASCII pass-through (host updates after callback) keeps "aa"
      payloads.removeAll()
      input.text = ""
      input.sel = NSRange(location: 0, length: 0)
      ai.didTypeASCII("a", app: "s2d", client: input, controller: ctrl, fallbackRect: .zero,
                      preInsertSelection: NSRange(location: 0, length: 0))
      input.text = "a"
      input.sel = NSRange(location: 1, length: 0)
      ai.didTypeASCII("a", app: "s2d", client: input, controller: ctrl, fallbackRect: .zero,
                      preInsertSelection: NSRange(location: 1, length: 0))
      input.text = "aa"
      input.sel = NSRange(location: 2, length: 0)
      ai.didPressReturn(app: "s2d", client: input)
      expect(payloads.count == 1 && payloads[0]["full_paragraph"] as? String == "aa",
             "S2d: repeated ASCII pass-through must keep 'aa', got '\(payloads.first?["full_paragraph"] ?? "nil")'")

      // Case S2e: Repeated ASCII pass-through (host updates before callback) keeps "ss"
      payloads.removeAll()
      input.text = "s"
      input.sel = NSRange(location: 1, length: 0)
      ai.didTypeASCII("s", app: "s2e", client: input, controller: ctrl, fallbackRect: .zero,
                      preInsertSelection: NSRange(location: 0, length: 0))
      input.text = "ss"
      input.sel = NSRange(location: 2, length: 0)
      ai.didTypeASCII("s", app: "s2e", client: input, controller: ctrl, fallbackRect: .zero,
                      preInsertSelection: NSRange(location: 1, length: 0))
      ai.didPressReturn(app: "s2e", client: input)
      expect(payloads.count == 1 && payloads[0]["full_paragraph"] as? String == "ss",
             "S2e: repeated ASCII pass-through (pre-updated host) must keep 'ss', got '\(payloads.first?["full_paragraph"] ?? "nil")'")
    }

    // Test R5: Legacy daemon ACK lacking allow_history or record_seq MUST NOT populate recentHistory
    do {
      let (ai, _) = makeClient("bluerows.test.r5")
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      var captured: [(seq: Int, cb: (Data?, HTTPURLResponse?, Error?) -> Void)] = []
      ai.recordTransport = { req, cb in
        let body = try! JSONSerialization.jsonObject(with: req.httpBody!) as! [String: Any]
        captured.append((body["record_seq"] as! Int, cb))
        return nil
      }

      // Missing allow_history & record_seq (legacy daemon)
      ai.didCommit("旧服务测试句一", app: "r5", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "r5", client: input)
      captured[0].cb(jsonData(["recorded": true, "history_count": 1]), httpResp(200), nil)
      pumpRunLoop(0.02)
      expect(ai.recentHistorySnapshot(for: "r5").isEmpty, "R5: legacy ACK without allow_history/record_seq must NOT enter recentHistory")

      // Missing record_seq even with allow_history=true
      ai.didCommit("缺序号测试句二", app: "r5", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "r5", client: input)
      captured[1].cb(jsonData(["recorded": true, "allow_history": true]), httpResp(200), nil)
      pumpRunLoop(0.02)
      expect(ai.recentHistorySnapshot(for: "r5").isEmpty, "R5: ACK missing record_seq must NOT enter recentHistory")

      // Wrong record_seq
      ai.didCommit("错序号测试句三", app: "r5", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "r5", client: input)
      captured[2].cb(jsonData(["recorded": true, "allow_history": true, "record_seq": captured[2].seq + 99]), httpResp(200), nil)
      pumpRunLoop(0.02)
      expect(ai.recentHistorySnapshot(for: "r5").isEmpty, "R5: ACK with wrong record_seq must NOT enter recentHistory")

      // Valid explicit allow_history=true + matching record_seq
      ai.didCommit("合法确认测试句", app: "r5", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "r5", client: input)
      captured[3].cb(jsonData(["recorded": true, "allow_history": true, "record_seq": captured[3].seq]), httpResp(200), nil)
      pumpRunLoop(0.02)
      expect(ai.recentHistorySnapshot(for: "r5") == ["合法确认测试句"], "R5: valid ACK must enter recentHistory")
    }

    // Test R6: Highlight change (version bump) immediately hides stale composing ghost
    do {
      let (ai, _) = makeClient("bluerows.test.r6")
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      let ghostPanel = delegate.ghostPanel
      ai.predictTransport = { _, _ in nil }
      ctrl.isComposing = true
      ctrl.compositionVersion = 100
      ghostPanel.show(text: "你好世界", firstWord: "你好", anchor: ctrl.lastCaretRect,
                      owner: ctrl, ownerApp: "r6", isComposingGhost: true,
                      matchedHead: "你", hasInlineSuffix: false, compositionVersion: 100)
      expect(ghostPanel.hasSuggestion, "R6: precondition ghost must be visible")
      // User switches highlight on the same page -> compositionVersion bumps 100 -> 101
      ctrl.compositionVersion = 101
      ai.didUpdateComposition(rawPinyin: "ni", preview: "拟", candidates: ["拟", "你"],
                              compositionVersion: 101, app: "r6", client: input,
                              controller: ctrl, anchor: ctrl.lastCaretRect)
      expect(!ghostPanel.hasSuggestion, "R6: didUpdateComposition with bumped compositionVersion must immediately hide stale composing ghost")
    }

    // Test R7.2: Option+Delete word-delete reconciliation trims exact deleted word (never records "alpha bet")
    do {
      let (ai, _) = makeClient("bluerows.test.r7w")
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      var payloads: [[String: Any]] = []
      ai.predictTransport = { _, _ in nil }
      ai.recordTransport = { req, _ in
        payloads.append(try! JSONSerialization.jsonObject(with: req.httpBody!) as! [String: Any])
        return nil
      }

      for ch in "alpha beta" {
        let before = NSRange(location: input.text.utf16.count, length: 0)
        ai.didCommit(String(ch), app: "r7w", client: input, controller: ctrl, fallbackRect: .zero,
                     preInsertSelection: before, triggerPredict: false)
        input.text.append(ch)
        input.sel = NSRange(location: input.text.utf16.count, length: 0)
      }
      ai.didBackspace(app: "r7w", client: input, controller: ctrl, isOptionDelete: true)
      input.text = "alpha "
      input.sel = NSRange(location: input.text.utf16.count, length: 0)
      pumpRunLoop(0.18)
      ai.didPressReturn(app: "r7w", client: input)
      expect(payloads.count == 1 && payloads[0]["full_paragraph"] as? String == "alpha",
             "R7.2: Option+Delete 'beta' must record 'alpha', got '\(payloads.first?["full_paragraph"] ?? "nil")'")

      // Early Return before 60ms timer also reconciles Option+Delete accurately
      payloads.removeAll()
      input.text = ""
      input.sel = NSRange(location: 0, length: 0)
      for ch in "hello world" {
        let before = NSRange(location: input.text.utf16.count, length: 0)
        ai.didCommit(String(ch), app: "r7w2", client: input, controller: ctrl, fallbackRect: .zero,
                     preInsertSelection: before, triggerPredict: false)
        input.text.append(ch)
        input.sel = NSRange(location: input.text.utf16.count, length: 0)
      }
      ai.didBackspace(app: "r7w2", client: input, controller: ctrl, isOptionDelete: true)
      input.text = "hello "
      input.sel = NSRange(location: input.text.utf16.count, length: 0)
      ai.didPressReturn(app: "r7w2", client: input)
      expect(payloads.count == 1 && payloads[0]["full_paragraph"] as? String == "hello",
             "R7.2: immediate Return after Option+Delete must reconcile to 'hello', got '\(payloads.first?["full_paragraph"] ?? "nil")'")

      // Unverifiable Option+Delete (host text unchanged) fails closed -> zero /record
      payloads.removeAll()
      input.text = ""
      input.sel = NSRange(location: 0, length: 0)
      for ch in "secret word" {
        let before = NSRange(location: input.text.utf16.count, length: 0)
        ai.didCommit(String(ch), app: "r7w3", client: input, controller: ctrl, fallbackRect: .zero,
                     preInsertSelection: before, triggerPredict: false)
        input.text.append(ch)
        input.sel = NSRange(location: input.text.utf16.count, length: 0)
      }
      ai.didBackspace(app: "r7w3", client: input, controller: ctrl, isOptionDelete: true)
      // Host text never updated -> cannot verify word delete range -> must drop recordable
      pumpRunLoop(0.10)
      ai.didPressReturn(app: "r7w3", client: input)
      expect(payloads.isEmpty, "R7.2: unverifiable Option+Delete must fail closed (0 /record)")
    }

    // Test P3.3: utf16Suffix surrogate-pair boundary NEVER exceeds maxUTF16
    do {
      let s = "abc😄"
      let r1 = AICompletionClient.utf16Suffix(of: s, maxUTF16: 1)
      let r2 = AICompletionClient.utf16Suffix(of: s, maxUTF16: 2)
      let r3 = AICompletionClient.utf16Suffix(of: s, maxUTF16: 3)
      expect(r1 == "", "P3.3: utf16Suffix('abc😄', 1) must be '', got '\(r1)'")
      expect(r2 == "😄", "P3.3: utf16Suffix('abc😄', 2) must be '😄', got '\(r2)'")
      expect(r3 == "c😄", "P3.3: utf16Suffix('abc😄', 3) must be 'c😄', got '\(r3)'")
      expect(r1.utf16.count <= 1 && r2.utf16.count <= 2 && r3.utf16.count <= 3, "P3.3: result UTF-16 length must never exceed maxUTF16")
    }

    // Test A3, C2, C4, B3: Tainted paragraph, owned selection splice, inline ASCII, embedded newline, byte budget, cut/shortcut, Option+Delete->compose exit, client switch
    do {
      let (ai, _) = makeClient("bluerows.test.r37")
      let ctrl = SquirrelInputController()
      let input = MockIMKTextInput()
      var payloads: [(bytes: Int, body: [String: Any])] = []
      ai.predictTransport = { _, _ in nil }
      ai.rerankTransport = { _, _ in nil }
      ai.recordTransport = { req, _ in
        let raw = req.httpBody!
        payloads.append((raw.count, try! JSONSerialization.jsonObject(with: raw) as! [String: Any]))
        return nil
      }

      func resetInput() {
        input.text = ""
        input.sel = NSRange(location: 0, length: 0)
        input.marked = NSRange(location: NSNotFound, length: 0)
        payloads.removeAll()
      }
      func typeText(_ text: String, app: String) {
        for c in text {
          let sel = input.sel
          ai.didTypeASCII(String(c), app: app, client: input, controller: ctrl, fallbackRect: .zero,
                          preInsertSelection: sel, preInsertMarkedRange: input.marked)
          input.text = (input.text as NSString).replacingCharacters(in: sel, with: String(c))
          input.sel = NSRange(location: sel.location + 1, length: 0)
        }
      }

      // A3a: Owned selection replacement reconstructs full paragraph ("password=abc" -> replace "abc" with "DemoPass42")
      resetInput()
      typeText("password=abc", app: "a3sel")
      input.sel = NSRange(location: 9, length: 3)
      typeText("DemoPass42", app: "a3sel")
      ai.didPressReturn(app: "a3sel", client: input)
      expect(payloads.count == 1 && payloads[0].body["full_paragraph"] as? String == "password=DemoPass42",
             "A3a: owned selection replace must reconstruct 'password=DemoPass42', got '\(payloads.first?.body["full_paragraph"] ?? "nil")'")

      // A3b: Cursor move taints current paragraph -> typing "DemoPass42" sends 0 /record requests
      resetInput()
      typeText("password=", app: "a3cur")
      for left in [true, false] {
        ai.didMoveCaretHorizontally(isLeft: left, app: "a3cur", client: input, controller: ctrl)
        input.sel = NSRange(location: input.sel.location + (left ? -1 : 1), length: 0)
      }
      typeText("DemoPass42", app: "a3cur")
      ai.didPressReturn(app: "a3cur", client: input)
      expect(payloads.isEmpty, "A3b: cursor move must taint paragraph until Return (got \(payloads.count) payloads)")

      // A3c: Pre-updated equal-length ASCII inline commit without markedRange preserves "password=DemoPass42"
      resetInput()
      input.text = "password"
      input.sel = NSRange(location: 8, length: 0)
      ai.didCommit("password", app: "a3inl", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 8, length: 0), preInsertMarkedRange: nil, triggerPredict: false)
      typeText("=DemoPass42", app: "a3inl")
      ai.didPressReturn(app: "a3inl", client: input)
      expect(payloads.count == 1 && payloads[0].body["full_paragraph"] as? String == "password=DemoPass42",
             "A3c: inline ASCII commit must preserve 'password=DemoPass42', got '\(payloads.first?.body["full_paragraph"] ?? "nil")'")

      // A3d: Single commit with embedded newline keeps paragraph atomic (1 request on Return)
      resetInput()
      input.text = "password=\nDemoPass42"
      input.sel = NSRange(location: input.text.utf16.count, length: 0)
      ai.didCommit("password=\nDemoPass42", app: "a3ml", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      expect(payloads.isEmpty, "A3d: embedded newline must NOT flush mid-commit")
      ai.didPressReturn(app: "a3ml", client: input)
      expect(payloads.count == 1 && payloads[0].body["full_paragraph"] as? String == "password=\nDemoPass42",
             "A3d: embedded newline paragraph must emit 1 atomic payload, got \(payloads.count)")

      // C2: 4096 "文" fits under 65,536 bytes without 3x duplication; 4097 drops cleanly
      resetInput()
      let ok4096 = String(repeating: "文", count: 4096)
      ai.didCommit(ok4096, app: "c2ok", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "c2ok", client: input)
      expect(payloads.count == 1 && payloads[0].bytes <= 65_536 && payloads[0].body["sentences"] == nil,
             "C2: 4096 Chinese chars must emit 1 payload <= 65,536 bytes without sentences duplication (got count=\(payloads.count) bytes=\(payloads.first?.bytes ?? -1))")
      resetInput()
      ai.didCommit(String(repeating: "文", count: 4097), app: "c2over", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didPressReturn(app: "c2over", client: input)
      expect(payloads.isEmpty, "C2: 4097 Chinese chars must drop atomically")

      // C4a: External cut / wipe before Return drops record via read-only snapshot check
      resetInput()
      typeText("DraftText42", app: "c4cut")
      input.text = ""
      input.sel = NSRange(location: 0, length: 0)
      ai.didPressReturn(app: "c4cut", client: input)
      expect(payloads.isEmpty, "C4a: wiped field before Return must send 0 /record requests")

      // C4b: Command shortcut taints current paragraph
      resetInput()
      typeText("SecretDraft", app: "c4cmd")
      ai.didInvokeCommandShortcut(app: "c4cmd", client: input)
      typeText("More", app: "c4cmd")
      ai.didPressReturn(app: "c4cmd", client: input)
      expect(payloads.isEmpty, "C4b: Command shortcut must taint paragraph until Return")

      // C4c: Option+Delete immediately followed by starting pinyin + Backspace exit reconciles accurately
      resetInput()
      typeText("alpha BetaText42", app: "c4opt")
      ai.didBackspace(app: "c4opt", client: input, controller: ctrl, isOptionDelete: true)
      input.text = "alpha "
      input.sel = NSRange(location: input.text.utf16.count, length: 0)
      ctrl.isComposing = true
      ai.didUpdateComposition(rawPinyin: "ni", preview: "你", candidates: ["你"], app: "c4opt",
                              client: input, controller: ctrl, anchor: ctrl.lastCaretRect)
      ctrl.isComposing = false
      ai.didExitCompositionViaBackspace(app: "c4opt", client: input, controller: ctrl, fallbackRect: ctrl.lastCaretRect)
      ai.didPressReturn(app: "c4opt", client: input)
      expect(payloads.count == 1 && payloads[0].body["full_paragraph"] as? String == "alpha",
             "C4c: Option+Delete -> pinyin -> exit must reconcile to 'alpha', got '\(payloads.first?.body["full_paragraph"] ?? "nil")'")

      // B3: didSwitchInputClient drops stale buffers and ignores late reply from old clientSessionEpoch
      resetInput()
      ctrl.currentClientID = "app::fieldA"
      ctrl.clientSessionEpoch = 1
      ctrl.isComposing = true
      ctrl.shownSuggestions.removeAll()
      var staleCB: ((Data?, HTTPURLResponse?, Error?) -> Void)?
      var staleReqId = 0
      ai.predictTransport = { req, cb in
        let body = try! JSONSerialization.jsonObject(with: req.httpBody!) as! [String: Any]
        staleReqId = body["req_id"] as! Int
        staleCB = cb
        return nil
      }
      ai.didUpdateComposition(rawPinyin: "ni", preview: "你", candidates: ["你"], compositionVersion: 1,
                              app: "b3", client: input, controller: ctrl, anchor: ctrl.lastCaretRect)
      pumpRunLoop(0.06)
      ctrl.currentClientID = "app::fieldB"
      ctrl.clientSessionEpoch = 2
      ai.didSwitchInputClient(app: "b3", clientID: "app::fieldB", client: nil)
      staleCB?(jsonData(["show": true, "text": "旧框建议", "first_word": "旧框", "score": 0.9, "latency_ms": 5, "req_id": staleReqId]), httpResp(200), nil)
      pumpRunLoop(0.02)
      expect(ctrl.shownSuggestions.isEmpty, "B3: late /predict reply from old clientSessionEpoch must NOT display in new field")

      // V3 (RT5b): Pre-updated host non-marked selection replacement with emoji ("密码😀=abc" -> select (5,3) -> "DemoPass42")
      resetInput()
      ctrl.isComposing = false
      ctrl.currentClientID = "app::v3"
      ctrl.clientSessionEpoch = 1
      input.text = "密码😀=abc"
      input.sel = NSRange(location: 8, length: 0)
      ai.didCommit("密码😀=abc", app: "v3", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      // Simulate host applying non-marked selection replace BEFORE didCommit callback
      input.text = "密码😀=DemoPass42"
      input.sel = NSRange(location: 15, length: 0)
      ai.didCommit("DemoPass42", app: "v3", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 5, length: 3), preInsertMarkedRange: nil, triggerPredict: false)
      ai.didPressReturn(app: "v3", client: input)
      expect(payloads.count == 1 && payloads[0].body["full_paragraph"] as? String == "密码😀=DemoPass42",
             "V3: pre-updated non-marked selection replace must splice to '密码😀=DemoPass42', got '\(payloads.first?.body["full_paragraph"] ?? "nil")'")

      // V4a (RT6a): Option+Delete -> within 60ms type marked "ni" -> must NOT mistake marked pinyin for committed text
      resetInput()
      input.text = "alpha BetaText42"
      input.sel = NSRange(location: input.text.utf16.count, length: 0)
      ai.didCommit("alpha BetaText42", app: "v4a", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didBackspace(app: "v4a", client: input, controller: ctrl, isOptionDelete: true)
      input.text = "alpha ni"
      input.marked = NSRange(location: 6, length: 2)
      input.sel = NSRange(location: 8, length: 0)
      ctrl.isComposing = true
      ai.didUpdateComposition(rawPinyin: "ni", preview: "你", candidates: ["你"], app: "v4a",
                              client: input, controller: ctrl, anchor: ctrl.lastCaretRect)
      input.text = "alpha 你好"
      input.marked = NSRange(location: NSNotFound, length: 0)
      input.sel = NSRange(location: input.text.utf16.count, length: 0)
      ctrl.isComposing = false
      ai.didCommit("你好", app: "v4a", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 8, length: 0),
                   preInsertMarkedRange: NSRange(location: 6, length: 2), triggerPredict: false)
      ai.didPressReturn(app: "v4a", client: input)
      expect(payloads.count == 1 && payloads[0].body["full_paragraph"] as? String == "alpha 你好",
             "V4a: Option+Delete + marked 'ni' must preserve 'alpha 你好', got '\(payloads.first?.body["full_paragraph"] ?? "nil")'")

      // V4b (RT6b): Prefix collision ("alpha nihao42" -> Option+Delete -> marked "ni" -> commit "你好")
      resetInput()
      input.text = "alpha nihao42"
      input.sel = NSRange(location: input.text.utf16.count, length: 0)
      ai.didCommit("alpha nihao42", app: "v4b", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didBackspace(app: "v4b", client: input, controller: ctrl, isOptionDelete: true)
      input.text = "alpha ni"
      input.marked = NSRange(location: 6, length: 2)
      input.sel = NSRange(location: 8, length: 0)
      ctrl.isComposing = true
      ai.didUpdateComposition(rawPinyin: "ni", preview: "你", candidates: ["你"], app: "v4b",
                              client: input, controller: ctrl, anchor: ctrl.lastCaretRect)
      input.text = "alpha 你好"
      input.marked = NSRange(location: NSNotFound, length: 0)
      input.sel = NSRange(location: input.text.utf16.count, length: 0)
      ctrl.isComposing = false
      ai.didCommit("你好", app: "v4b", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 8, length: 0),
                   preInsertMarkedRange: NSRange(location: 6, length: 2), triggerPredict: false)
      ai.didPressReturn(app: "v4b", client: input)
      expect(payloads.count == 1 && payloads[0].body["full_paragraph"] as? String == "alpha 你好",
             "V4b: prefix-colliding marked 'ni' must NOT leave phantom 'ni', got '\(payloads.first?.body["full_paragraph"] ?? "nil")'")

      // V4c: Option+Delete emptying entire field (sel.location == 0) + 1-char pinyin capturePreCompositionSnapshot
      resetInput()
      input.text = "onlyword"
      input.sel = NSRange(location: 8, length: 0)
      ai.didCommit("onlyword", app: "v4c", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      ai.didBackspace(app: "v4c", client: input, controller: ctrl, isOptionDelete: true)
      input.text = "n"
      input.marked = NSRange(location: 0, length: 1)
      input.sel = NSRange(location: 1, length: 0)
      ai.capturePreCompositionSnapshot(app: "v4c", client: input)
      ai.cancelPending()
      input.text = "你好"
      input.marked = NSRange(location: NSNotFound, length: 0)
      input.sel = NSRange(location: 2, length: 0)
      ai.didCommit("你好", app: "v4c", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 1, length: 0),
                   preInsertMarkedRange: NSRange(location: 0, length: 1), triggerPredict: false)
      ai.didPressReturn(app: "v4c", client: input)
      expect(payloads.count == 1 && payloads[0].body["full_paragraph"] as? String == "你好",
             "V4c: full-field Option+Delete + 1-char pinyin must cleanly record '你好', got '\(payloads.first?.body["full_paragraph"] ?? "nil")'")

      // V5 (RT7): Cross-controller shared app buffer switch clears recordable state & preserves history
      resetInput()
      ai.recordActiveClientID(app: "v5", clientID: "v5::fieldA")
      ai.didCommit("password=", app: "v5", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: NSRange(location: 0, length: 0), triggerPredict: false)
      expect(ai.recordableParagraphSnapshot(for: "v5") == "password=", "V5 precondition: fieldA buffer populated")
      ai.didSwitchInputClient(app: "v5", clientID: "v5::fieldB", client: nil)
      expect(ai.recordableParagraphSnapshot(for: "v5").isEmpty && ai.activeClientID(for: "v5") == "v5::fieldB",
             "V5: switching clientID on same app must clear fieldA recordable buffer and update activeClientIDByApp")

      // A partial paragraph can be neither backfilled from the host nor recorded on its own.
      ai.predictTransport = { _, _ in nil }
      func setHost(_ text: String) {
        input.text = text
        input.sel = NSRange(location: text.utf16.count, length: 0)
      }
      resetInput()
      ai.recordActiveClientID(app: "roundtrip", clientID: "A")
      typeText("password=", app: "roundtrip")
      ai.didSwitchInputClient(app: "roundtrip", clientID: "B", client: nil)
      ai.didSwitchInputClient(app: "roundtrip", clientID: "A", client: nil)
      typeText("DemoPass42", app: "roundtrip")
      expect(ai.recordableParagraphSnapshot(for: "roundtrip").isEmpty, "A -> B -> A must not start recording a suffix")
      ai.didPressReturn(app: "roundtrip", client: input)
      expect(payloads.isEmpty, "A -> B -> A must not send a bare credential value")
      setHost("")
      typeText("FreshText", app: "roundtrip")
      ai.didPressReturn(app: "roundtrip", client: input)
      expect(payloads.count == 1 && payloads.first?.body["full_paragraph"] as? String == "FreshText",
             "A submit that clears the field must allow a new complete paragraph")

      for prefix in ["password=", "password=\n", "已有段落😀", String(repeating: "文", count: 700)] {
        resetInput()
        setHost(prefix)
        ai.didSwitchInputClient(app: "existing", clientID: UUID().uuidString, client: nil)
        typeText("DemoPass42", app: "existing")
        ai.didPressReturn(app: "existing", client: input)
        expect(payloads.isEmpty, "An existing or multiline prefix must prevent partial recording")
      }

      resetInput()
      setHost("password=")
      ai.didInsertNewline(app: "unknownStart", client: input)
      setHost("password=\n")
      typeText("DemoPass42", app: "unknownStart")
      ai.didPressReturn(app: "unknownStart", client: input)
      expect(payloads.isEmpty, "Shift+Return on an existing field must not create a new trusted paragraph")

      for separator in ["\n", "\r", "\r\n"] {
        resetInput()
        setHost("上一段😀")
        ai.didPressReturn(app: "newParagraph", client: input)
        setHost(input.text + separator)
        typeText("First", app: "newParagraph")
        ai.didInsertNewline(app: "newParagraph", client: input)
        setHost(input.text + "\n")
        typeText("Second", app: "newParagraph")
        ai.didPressReturn(app: "newParagraph", client: input)
        expect(payloads.count == 1 && payloads.first?.body["full_paragraph"] as? String == "First\nSecond",
               "Verified Return must allow a fresh multiline paragraph at a UTF-16 offset without backfilling")
      }

      resetInput()
      setHost("password")
      ai.didPressReturn(app: "notInserted", client: input)
      setHost("password=")
      typeText("DemoPass42", app: "notInserted")
      ai.didPressReturn(app: "notInserted", client: input)
      expect(payloads.isEmpty, "The expected cursor displacement alone cannot prove that Return inserted a newline")

      resetInput()
      setHost("password=")
      ai.didPressReturn(app: "switchAfterReturn", client: input)
      ai.didSwitchInputClient(app: "switchAfterReturn", clientID: "B", client: nil)
      setHost("password=\n")
      typeText("DemoPass42", app: "switchAfterReturn")
      ai.didPressReturn(app: "switchAfterReturn", client: input)
      expect(payloads.isEmpty, "A verified Return boundary cannot be shared across fields")

      resetInput()
      setHost("部分内容")
      ai.didPressReturn(app: "unreadable", client: input)
      setHost("部分内容\n")
      input.canReadText = false
      typeText("DemoPass42", app: "unreadable")
      input.canReadText = true
      ai.didPressReturn(app: "unreadable", client: input)
      expect(payloads.isEmpty, "A host refusing to expose the newline must keep the paragraph unrecordable")

      resetInput()
      input.sel = NSRange(location: NSNotFound, length: 0)
      ai.didCommit("DemoPass42", app: "noOrigin", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: input.sel, triggerPredict: false)
      setHost("password=DemoPass42")
      ai.didPressReturn(app: "noOrigin", client: input)
      expect(payloads.isEmpty, "Unknown initial selection must not authorize a new paragraph")

      resetInput()
      typeText("DemoPass42", app: "changedPrefix")
      setHost("password=DemoPass42")
      ai.didPressReturn(app: "changedPrefix", client: input)
      expect(payloads.isEmpty, "An external prefix added before Return must invalidate a matching suffix")

      resetInput()
      typeText("Header", app: "autoFill")
      ai.didInsertNewline(app: "autoFill", client: input)
      setHost("Header\npassword=")
      typeText("DemoPass42", app: "autoFill")
      ai.didPressReturn(app: "autoFill", client: input)
      expect(payloads.isEmpty, "Auto-filled text after an in-field newline must not be omitted from a recorded paragraph")

      for label in ["password=", "密码是", "token：", #"{"accessToken": "#, "client_secret＝“Blue Rain",
                    "API_KEY:", "令牌为", "说明：", "max_token:", "正常段落"] {
        resetInput()
        setHost(label)
        ai.didPressReturn(app: "lineLabel", client: input)
        setHost(label + "\n")
        typeText("Example42", app: "lineLabel")
        ai.didPressReturn(app: "lineLabel", client: input)
        let ordinary = ["说明：", "max_token:", "正常段落"].contains(label)
        expect(payloads.count == (ordinary ? 1 : 0), "Return after '\(label)' must distinguish an unfinished credential from ordinary labels")
      }

      resetInput()
      setHost("password=")
      ai.didPressReturn(app: "labelSubmit", client: input)
      setHost("")
      typeText("Fresh", app: "labelSubmit")
      ai.didPressReturn(app: "labelSubmit", client: input)
      expect(payloads.count == 1, "An empty field after submit must not carry a label over to the next message")

      resetInput()
      setHost("password")
      ai.didPressReturn(app: "replacedLine", client: input)
      setHost(input.text + "\n")
      typeText("DemoPass42", app: "replacedLine")
      setHost("password=DemoPass42")
      ai.didPressReturn(app: "replacedLine", client: input)
      expect(payloads.isEmpty, "Replacing the observed newline with '=' must invalidate the paragraph")

      resetInput()
      let longLine = String(repeating: "文", count: 750)
      setHost("上段😀")
      ai.didPressReturn(app: "longLines", client: input)
      setHost(input.text + "\r\n")
      typeText("Header", app: "longLines")
      ai.didInsertNewline(app: "longLines", client: input)
      setHost(input.text + "\r\n")
      let longSelection = input.sel
      setHost(input.text + longLine)
      ai.didCommit(longLine, app: "longLines", client: input, controller: ctrl, fallbackRect: .zero,
                   preInsertSelection: longSelection, triggerPredict: false)
      ai.didPressReturn(app: "longLines", client: input)
      expect(payloads.count == 1 && payloads.first?.body["full_paragraph"] as? String == "Header\n" + longLine,
             "A long multiline paragraph must survive CRLF normalization and the 600 UTF-16 unit context limit")

      for prefix in ["password=", ""] {
        resetInput()
        ai.didSwitchInputClient(app: "marked", clientID: UUID().uuidString, client: nil)
        setHost(prefix + "你好")
        ai.didCommit("你好", app: "marked", client: input, controller: ctrl, fallbackRect: .zero,
                     preInsertSelection: NSRange(location: prefix.utf16.count + 5, length: 0),
                     preInsertMarkedRange: NSRange(location: prefix.utf16.count, length: 5), triggerPredict: false)
        ai.didPressReturn(app: "marked", client: input)
        expect(payloads.count == (prefix.isEmpty ? 1 : 0), "A marked replacement must verify the start of composition")
      }
    }

    // Test M2: resolveCtlScriptPath must not fall back to a fixed developer home.
    do {
      let resolved = AICompletionClient.resolveCtlScriptPath(
        infoDictionary: [:],
        homeDirectory: URL(fileURLWithPath: "/nonexistent-home-dir"),
        isExecutable: { _ in false }
      )
      expect(resolved == nil, "M2: resolveCtlScriptPath must return nil when unconfigured (no hardcoded path)")
      let fromPlist = AICompletionClient.resolveCtlScriptPath(
        infoDictionary: ["BlueRowsAICtlScript": "/custom/ime_ctl.sh"],
        homeDirectory: URL(fileURLWithPath: "/nonexistent-home-dir"),
        isExecutable: { $0 == "/custom/ime_ctl.sh" }
      )
      expect(fromPlist == "/custom/ime_ctl.sh", "M2: resolveCtlScriptPath must prefer Info.plist key")
      let packaged = AICompletionClient.resolveCtlScriptPath(
        infoDictionary: ["BlueRowsStandalone": true, "BlueRowsAICtlScript": "/old/ime_ctl.sh"],
        isExecutable: { _ in true })
      expect(packaged == nil, "standalone must never launch a legacy script")
    }

    do {
      let root = FileManager.default.temporaryDirectory.appendingPathComponent("独立 & 试装 \(UUID())")
      let staged = StandaloneAI(home: root, staged: true)
      let defaults = UserDefaults(suiteName: "BlueRows.staged.\(UUID())")!
      defaults.register(defaults: ["aiEnabled": true, "aiRerankEnabled": true])
      let client = AICompletionClient(defaults: defaults, installation: staged)
      client.hideGhostHandler = {}
      expect(!client.isEnabled && !client.isRerankEnabled, "absent model disables both AI features")
      var health: Bool?
      client.checkHealth { health = $0 }
      expect(health == false, "pure pinyin performs no network health probe")
      let model = LocalModel(name: "mock", file: "mock.gguf", size: 32, sha256: "",
                             url: URL(string: "https://example.com")!)
      let data = try! staged.agentData(for: model)
      let agent = try! PropertyListSerialization.propertyList(from: data, format: nil) as! [String: Any]
      let args = agent["ProgramArguments"] as! [String]
      expect(args[0] == staged.runtime.appendingPathComponent("bin/python3.12").path &&
             args.contains(staged.models.appendingPathComponent(model.file).path),
             "LaunchAgent preserves Unicode, spaces and XML metacharacters")
      expect(args[1...3] == ["-I", "-S", "-B"] && !args.contains("--corpus"),
             "packaged interpreter is isolated and has no seed corpus argument")
      expect((agent["EnvironmentVariables"] as? [String: String])?["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin",
             "LaunchAgent PATH contains only system directories")
    }

    print("Swift tests: \(passed) passed, \(failed) failed")
    exit(failed == 0 ? 0 : 1)
  }
}
