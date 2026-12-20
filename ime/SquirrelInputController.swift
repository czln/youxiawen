//
//  SquirrelInputController.swift
//  Squirrel
//
//  Created by Leo Liu on 5/7/24.
//

import Carbon
import InputMethodKit
import os

final class SquirrelInputController: IMKInputController, CandidateActions {
  private static let caretLayoutLogger = Logger(subsystem: "local.inputmethod.BlueRows", category: "CaretLayout")
  private static let keyRollOver = 50
  private static var unknownAppCnt: UInt = 0

  private weak var client: IMKTextInput?
  private let rimeAPI: RimeApi_stdbool = rime_get_api_stdbool().pointee
  private(set) var preedit: String = ""
  private var selRange: NSRange = .empty
  private var caretPos: Int = 0
  private var lastModifiers: NSEvent.ModifierFlags = .init()
  private var session: RimeSessionId = 0
  private var savedOptions: [String: Bool] = [:]
  private var schemaId: String = ""
  private var expandedInput: String?
  private var inlinePreedit = false
  private var inlineCandidate = false
  // for chord-typing
  private var chordKeyCodes: [UInt32] = .init(repeating: 0, count: SquirrelInputController.keyRollOver)
  private var chordModifiers: [UInt32] = .init(repeating: 0, count: SquirrelInputController.keyRollOver)
  private var chordKeyCount: Int = 0
  private var chordTimer: Timer?
  private var chordDuration: TimeInterval = 0
  private var currentApp: String = ""
  private let clientIdentity = InputClientIdentity()
  private(set) var currentClientID: String = ""
  private(set) var clientSessionEpoch: UInt64 = 0
  private var verifiedStartAnchor: VerifiedCaretAnchor?
  private var verifiedEndAnchor: VerifiedCaretAnchor?
  private var pendingReplacementBaseAnchor: VerifiedCaretAnchor?
  private var lastEstimationSourceAnchor: VerifiedCaretAnchor?
  private let caretRetry = CaretRetryCoordinator()
  private var lastPanelRows: [CandidateRow] = []
  private var lastPanelLabels: [String] = []
  private var lastPanelHighlighted: Int = 0
  private var lastPanelPage: Int = 0
  private var lastPanelLastPage: Bool = true
  private var lastPanelSize: Int = 0
  private var lastDisplayedPreedit: String = ""
  private var isSnappingPanelFromEndRect = false
  private var suppressNextAICommit = false
  private(set) var isServerActive = false
  private var lastTabAcceptTime: Date = .distantPast
  private var rerankRawPinyin: String = ""
  private var rerankConvertedPrefix: String = ""
  private var rerankBaseCandidates: [String] = []
  private var rerankOrder: [Int] = []
  private struct CompositionStateKey: Equatable {
    var rawPinyin: String
    var convertedPrefix: String
    var highlighted: Int
    var preview: String
    var candidates: [String]
    static let empty = CompositionStateKey(rawPinyin: "", convertedPrefix: "", highlighted: -1, preview: "", candidates: [])
  }
  private(set) var compositionVersion: UInt64 = 0
  private var lastCompositionStateKey: CompositionStateKey = .empty

  // swiftlint:disable:next cyclomatic_complexity
  override func handle(_ event: NSEvent!, client sender: Any!) -> Bool {
    guard let event = event else { return false }
    isServerActive = true
    let modifiers = event.modifierFlags
    let changes = lastModifiers.symmetricDifference(modifiers)

    // Return true to indicate the the key input was received and dealt with.
    // Key processing will not continue in that case.  In other words the
    // system will not deliver a key down event to the application.
    // Returning false means the original key down will be passed on to the client.
    var handled = false

    if session == 0 || !rimeAPI.find_session(session) {
      createSession()
      if session == 0 {
        return false
      }
    }

    self.client ?= sender as? IMKTextInput
    let refreshingPanel = syncClientIdentity(with: client, handlingEvent: true)
    defer {
      // A shortcut or an early return may have skipped rimeUpdate(). Do not
      // leave another field's candidates on screen in that case.
      if refreshingPanel && lastPanelRows.isEmpty,
         let panel = NSApp.squirrelAppDelegate.panel, panel.inputController === self {
        panel.hide()
        panel.inputController = nil
      }
    }

    switch event.type {
    case .flagsChanged:
      if lastModifiers == modifiers {
        handled = true
        break
      }
      // print("[DEBUG] FLAGSCHANGED client: \(sender ?? "nil"), modifiers: \(modifiers)")
      var rimeModifiers: UInt32 = SquirrelKeycode.osxModifiersToRime(modifiers: modifiers)
      // For flags-changed event, keyCode is available since macOS 10.15
      // (#715)
      let rimeKeycode: UInt32 = SquirrelKeycode.osxKeycodeToRime(keycode: event.keyCode, keychar: nil, shift: false, caps: false)

      if changes.contains(.capsLock) {
        // NOTE: rime assumes XK_Caps_Lock to be sent before modifier changes,
        // while NSFlagsChanged event has the flag changed already.
        // so it is necessary to revert kLockMask.
        rimeModifiers ^= kLockMask.rawValue
        _ = processKey(rimeKeycode, modifiers: rimeModifiers)
      }

      // Need to process release before modifier down. Because
      // sometimes release event is delayed to next modifier keydown.
      var buffer = [(keycode: UInt32, modifier: UInt32)]()
      for flag in [NSEvent.ModifierFlags.shift, .control, .option, .command] where changes.contains(flag) {
        if modifiers.contains(flag) { // New modifier
          buffer.append((keycode: rimeKeycode, modifier: rimeModifiers))
        } else { // Release
          buffer.insert((keycode: rimeKeycode, modifier: rimeModifiers | kReleaseMask.rawValue), at: 0)
        }
      }
      for (keycode, modifier) in buffer {
        _ = processKey(keycode, modifiers: modifier)
      }

      lastModifiers = modifiers
      rimeUpdate()

    case .keyDown:
      let aiClient = NSApp.squirrelAppDelegate.aiClient
      let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel

      // ignore Command+X hotkeys, dismiss any stale ghost text, and taint current recordable paragraph (C4).
      if modifiers.contains(.command) {
        hideGhost()
        aiClient.didInvokeCommandShortcut(app: currentApp, client: client)
        break
      }

      if aiClient.isSecureInputActive {
        hideGhost()
      }

      let keyCode = event.keyCode
      let hasCtrlOrOpt = modifiers.contains(.control) || modifiers.contains(.option)
      let wasComposingBeforeKey = isComposing

      // Option+Tab cleanly dismisses any visible ghost without accepting.
      if ghostPanel.hasSuggestion && matchesSelfOrCurrentApp &&
         keyCode == UInt16(kVK_Tab) && modifiers.contains(.option) && !modifiers.contains(.control) {
        hideGhost()
        return false
      }

      // Handle composing-stage ghost keys (Tab / Shift+Tab atomically replace composition; Esc clears BOTH ghost & pinyin).
      if isComposingGhostVisibleForSelf {
        if keyCode == UInt16(kVK_Tab) && !hasCtrlOrOpt {
          // #5: Strictly reject stale composing ghost if compositionVersion moved on.
          guard ghostPanel.compositionVersion == 0 || ghostPanel.compositionVersion == compositionVersion else {
            hideGhost()
            return true
          }
          let fullText = ghostPanel.currentText
          guard !fullText.isEmpty else {
            hideGhost()
            return true
          }
          lastTabAcceptTime = Date()
          let prevAnchor = ghostPanel.currentAnchor
          let preInsertSel = isServerActive ? client?.selectedRange() : nil
          let preInsertMarked = isServerActive ? client?.markedRange() : nil
          if modifiers.contains(.shift) {
            let word = !ghostPanel.currentFirstWord.isEmpty && fullText.hasPrefix(ghostPanel.currentFirstWord)
              ? ghostPanel.currentFirstWord
              : GhostPanel.fallbackFirstWord(in: fullText)
            let remainder = String(fullText.dropFirst(word.count))
            let prevInlineSuffix = ghostPanel.hasInlineSuffix
            commitReplacingComposition(word)
            let nextAnchor = resolvedAnchorAfterInsert(word, previousAnchor: prevAnchor, fontSize: 15)
            recordEstimatedEndAnchor(nextAnchor)
            if !remainder.isEmpty {
              showGhostSuggestion(text: remainder, firstWord: GhostPanel.fallbackFirstWord(in: remainder),
                                  anchor: nextAnchor, isComposingGhost: false, matchedHead: "",
                                  hasInlineSuffix: prevInlineSuffix, compositionVersion: 0)
            }
            aiClient.didAcceptPartial(word: word, app: currentApp, client: client,
                                      controller: self, fallbackRect: nextAnchor,
                                      preInsertSelection: preInsertSel,
                                      preInsertMarkedRange: preInsertMarked,
                                      triggerPredict: remainder.isEmpty)
          } else {
            commitReplacingComposition(fullText)
            let nextAnchor = resolvedAnchorAfterInsert(fullText, previousAnchor: prevAnchor, fontSize: 15)
            recordEstimatedEndAnchor(nextAnchor)
            aiClient.didAcceptTab(text: fullText, app: currentApp, client: client,
                                  controller: self, fallbackRect: nextAnchor,
                                  preInsertSelection: preInsertSel,
                                  preInsertMarkedRange: preInsertMarked)
          }
          return true
        }

        if keyCode == UInt16(kVK_Escape) && !hasCtrlOrOpt {
          hideGhost()
          // Do NOT return true: fall through so Rime ALSO clears pinyin composition in one Esc press.
        }
      }

      // Handle post-commit ghost completion keys ONLY when not composing and our/app's ghost is visible.
      if isPostCommitGhostVisibleForSelf {
        if keyCode == UInt16(kVK_Tab) && !hasCtrlOrOpt {
          let fullText = ghostPanel.currentText
          guard !fullText.isEmpty else {
            hideGhost()
            break
          }
          lastTabAcceptTime = Date()
          let preInsertSel = isServerActive ? client?.selectedRange() : nil
          let preInsertMarked = isServerActive ? client?.markedRange() : nil
          if modifiers.contains(.shift) {
            let word = !ghostPanel.currentFirstWord.isEmpty && fullText.hasPrefix(ghostPanel.currentFirstWord)
              ? ghostPanel.currentFirstWord
              : GhostPanel.fallbackFirstWord(in: fullText)
            let remainder = String(fullText.dropFirst(word.count))
            let shiftX = GhostPanel.measureTextWidth(word, fontSize: 15)
            client?.insertText(word, replacementRange: .empty)
            let nextAnchor = resolvedAnchorAfterInsert(word, previousAnchor: ghostPanel.currentAnchor, fontSize: 15)
            recordEstimatedEndAnchor(nextAnchor)
            if remainder.isEmpty {
              ghostPanel.hide()
            } else {
              ghostPanel.updateRemaining(text: remainder, shiftX: shiftX, owner: self, ownerApp: currentApp)
            }
            aiClient.didAcceptPartial(word: word, app: currentApp, client: client,
                                      controller: self, fallbackRect: nextAnchor,
                                      preInsertSelection: preInsertSel,
                                      preInsertMarkedRange: preInsertMarked,
                                      triggerPredict: remainder.isEmpty)
          } else {
            let prevAnchor = ghostPanel.currentAnchor
            ghostPanel.hide()
            client?.insertText(fullText, replacementRange: .empty)
            let nextAnchor = resolvedAnchorAfterInsert(fullText, previousAnchor: prevAnchor, fontSize: 15)
            recordEstimatedEndAnchor(nextAnchor)
            aiClient.didAcceptTab(text: fullText, app: currentApp, client: client,
                                  controller: self, fallbackRect: nextAnchor,
                                  preInsertSelection: preInsertSel,
                                  preInsertMarkedRange: preInsertMarked)
          }
          return true
        }

        if keyCode == UInt16(kVK_Escape) && !hasCtrlOrOpt {
          hideGhost()
          return true
        }
      }

      // 250ms post-accept Tab guard: swallow eager duplicate Tab while lookahead /predict is in flight
      // so it does not indent Markdown lists in Codex/Notion.
      if !isComposing && !isPostCommitGhostVisibleForSelf &&
         keyCode == UInt16(kVK_Tab) && !modifiers.contains(.shift) && !hasCtrlOrOpt &&
         Date().timeIntervalSince(lastTabAcceptTime) < 0.25 {
        return true
      }

      // Return / Keypad Enter: Shift+Enter or Option+Enter inserts in-field newline preserving multi-line context;
      // plain Enter submits the message, archives history & resets rolling buffer.
      if !isComposing && (keyCode == UInt16(kVK_Return) || keyCode == UInt16(kVK_ANSI_KeypadEnter)) {
        if (modifiers.contains(.shift) || modifiers.contains(.option)) &&
           !modifiers.contains(.control) && !modifiers.contains(.command) {
          hideGhost()
          caretRetry.cancel()
          invalidateCaretAnchors()
          aiClient.didInsertNewline(app: currentApp, client: client)
        } else if !modifiers.contains(.shift) && !hasCtrlOrOpt {
          hideGhost()
          caretRetry.cancel()
          invalidateCaretAnchors()
          aiClient.didPressReturn(app: currentApp, client: client)
        }
      }

      // Direct ASCII type-through or immediate dismiss before normal Rime processing (post-commit ghost only;
      // composing ghost & lastComposingPrediction stay alive across Space/1-9 for 0.0ms instant handoff).
      var typeThrough: (typed: String, remainder: String, shiftX: CGFloat, prevAnchor: NSRect)?
      if isPostCommitGhostVisibleForSelf {
        if !hasCtrlOrOpt,
           (rimeAPI.get_option(session, "ascii_mode") || !(event.characters?.first?.isLetter ?? true)),
           let typed = event.characters,
           typed.count == 1,
           let ch = typed.first,
           ch.isASCII,
           !ch.isNewline,
           let scalar = ch.unicodeScalars.first,
           scalar.value >= 0x20 && scalar.value <= 0x7e,
           ghostPanel.currentText.hasPrefix(typed) {
          let remainder = String(ghostPanel.currentText.dropFirst(typed.count))
          let shiftX = GhostPanel.measureTextWidth(typed, fontSize: 15)
          typeThrough = (typed, remainder, shiftX, ghostPanel.currentAnchor)
          suppressNextAICommit = true
        } else {
          hideGhost()
        }
      } else if !isComposing {
        aiClient.cancelPending()
      }

      var keyChars = event.charactersIgnoringModifiers
      let capitalModifiers = modifiers.isSubset(of: [.shift, .capsLock])
      if let code = keyChars?.first,
         (capitalModifiers && !code.isLetter) || (!capitalModifiers && !code.isASCII) {
        keyChars = event.characters
      }
      // print("[DEBUG] KEYDOWN client: \(sender ?? "nil"), modifiers: \(modifiers), keyCode: \(keyCode), keyChars: [\(keyChars ?? "empty")]")

      // Map Space / 1-9 through active page-0 rerankOrder so displayed candidate is committed.
      if wasComposingBeforeKey && !rerankOrder.isEmpty && !hasCtrlOrOpt && !modifiers.contains(.command) && !modifiers.contains(.shift) {
        var ctx = RimeContext_stdbool.rimeStructInit()
        if rimeAPI.get_context(session, &ctx) {
          let livePage = Int(ctx.menu.page_no)
          let liveNum = Int(ctx.menu.num_candidates)
          let liveHighlight = Int(ctx.menu.highlighted_candidate_index)
          let liveRaw = rimeAPI.get_input(session).map { String(cString: $0) } ?? ""
          let selKeysStr = ctx.menu.select_keys.map({ String(cString: $0) }).flatMap({ $0.isEmpty ? nil : $0 }) ?? "123456789"
          _ = rimeAPI.free_context(&ctx)
          if livePage == 0 && liveRaw == rerankRawPinyin && liveNum == rerankOrder.count {
            if keyCode == UInt16(kVK_Space) {
              if liveHighlight >= 0 && liveHighlight < rerankOrder.count {
                let rimeCol = rerankOrder[liveHighlight]
                clearRerankState()
                if rimeAPI.select_candidate_on_current_page(session, rimeCol) {
                  rimeUpdate()
                  handled = true
                }
              }
            } else if let chars = event.charactersIgnoringModifiers, chars.count == 1, let ch = chars.first,
                      let col = Array(selKeysStr).firstIndex(of: ch), col < rerankOrder.count {
              let rimeCol = rerankOrder[col]
              clearRerankState()
              if rimeAPI.select_candidate_on_current_page(session, rimeCol) {
                rimeUpdate()
                handled = true
              }
            }
          }
        }
      }

      if !handled {
        // translate osx keyevents to rime keyevents
        if let char = keyChars?.first {
          let rimeKeycode = SquirrelKeycode.osxKeycodeToRime(keycode: keyCode, keychar: char,
                                                             shift: modifiers.contains(.shift),
                                                             caps: modifiers.contains(.capsLock))
          if rimeKeycode != 0 {
            let rimeModifiers = SquirrelKeycode.osxModifiersToRime(modifiers: modifiers)
            handled = processKey(rimeKeycode, modifiers: rimeModifiers)
            rimeUpdate()
          }
        }
      }

      suppressNextAICommit = false
      // Never leak raw Tab to the host app while Rime composition is active.
      if wasComposingBeforeKey && keyCode == UInt16(kVK_Tab) && !hasCtrlOrOpt {
        handled = true
      }
      if let tt = typeThrough {
        if !isComposing {
          let nextAnchor = resolvedAnchorAfterInsert(tt.typed, previousAnchor: tt.prevAnchor, fontSize: 15)
          recordEstimatedEndAnchor(nextAnchor)
          if tt.remainder.isEmpty {
            ghostPanel.hide()
          } else {
            ghostPanel.updateRemaining(text: tt.remainder, shiftX: tt.shiftX, owner: self, ownerApp: currentApp)
          }
          aiClient.didCommit(tt.typed, app: currentApp, client: client,
                             controller: self, fallbackRect: nextAnchor,
                             triggerPredict: tt.remainder.isEmpty)
        } else {
          hideGhost()
        }
      } else if wasComposingBeforeKey && !isComposing && keyCode == UInt16(kVK_Delete) && !modifiers.contains(.command) && !modifiers.contains(.control) {
        // Backspaced out of the last uncommitted pinyin letter: re-predict continuation for committed text.
        // Never seed VerifiedCaretAnchor from a provisional mouse fallback.
        let restoreRect = usableCaretAnchorForReuse?.rect ?? .zero
        aiClient.didExitCompositionViaBackspace(app: currentApp, client: client,
                                                controller: self, fallbackRect: restoreRect)
      } else if !wasComposingBeforeKey && !handled && !isComposing && keyCode == UInt16(kVK_Delete) && !modifiers.contains(.command) && !modifiers.contains(.control) {
        // Deleting committed text (plain Backspace or Option+Backspace): shift anchor left & re-predict after 60ms.
        aiClient.didBackspace(app: currentApp, client: client, controller: self,
                              isOptionDelete: modifiers.contains(.option))
      } else if !wasComposingBeforeKey && !handled && !isComposing &&
                (keyCode == UInt16(kVK_LeftArrow) || keyCode == UInt16(kVK_RightArrow)) &&
                !modifiers.contains(.command) && !modifiers.contains(.control) && !modifiers.contains(.shift) {
        // Moving caret horizontally into the middle of a line: coalesce 90ms and trigger FIM /predict.
        aiClient.didMoveCaretHorizontally(isLeft: keyCode == UInt16(kVK_LeftArrow),
                                          app: currentApp, client: client, controller: self)
      } else if !handled && !isComposing && !hasCtrlOrOpt && !modifiers.contains(.command) {
        // Track direct ASCII typing in AppBuffer when Rime passed the key through.
        if let typed = event.characters,
           typed.count == 1,
           let ch = typed.first,
           ch.isASCII,
           !ch.isNewline,
           let scalar = ch.unicodeScalars.first,
           scalar.value >= 0x20 && scalar.value <= 0x7e {
          if let shifted = usableCaretAnchorForEstimation?.estimatedShiftRight(
            by: GhostPanel.measureTextWidth(typed, fontSize: 16),
            forClientID: currentClientID,
            now: now()
          ) {
            verifiedEndAnchor = shifted
          }
          let preInsertSel = isServerActive ? client?.selectedRange() : nil
          let preInsertMarked = isServerActive ? client?.markedRange() : nil
          aiClient.didTypeASCII(typed, app: currentApp, client: client,
                                controller: self, fallbackRect: currentCaretAnchor,
                                preInsertSelection: preInsertSel,
                                preInsertMarkedRange: preInsertMarked)
        }
      }

    default:
      break
    }

    return handled
  }

  func selectCandidate(_ index: Int) -> Bool {
    if isComposing && !rerankOrder.isEmpty && index >= 0 && index < rerankOrder.count {
      var ctx = RimeContext_stdbool.rimeStructInit()
      if rimeAPI.get_context(session, &ctx) {
        let livePage = Int(ctx.menu.page_no)
        let liveNum = Int(ctx.menu.num_candidates)
        let liveRaw = rimeAPI.get_input(session).map { String(cString: $0) } ?? ""
        _ = rimeAPI.free_context(&ctx)
        if livePage == 0 && liveRaw == rerankRawPinyin && liveNum == rerankOrder.count {
          let rimeIdx = rerankOrder[index]
          clearRerankState()
          let success = rimeAPI.select_candidate(session, rimeIdx)
          if success {
            rimeUpdate()
          }
          return success
        }
      }
    }
    clearRerankState()
    let success = rimeAPI.select_candidate(session, index)
    if success {
      rimeUpdate()
    }
    return success
  }

  // swiftlint:disable:next identifier_name
  func page(up: Bool) -> Bool {
    var handled = false
    handled = rimeAPI.change_page(session, up)
    if handled {
      rimeUpdate()
    }
    return handled
  }

  func moveCaret(forward: Bool) -> Bool {
    let currentCaretPos = rimeAPI.get_caret_pos(session)
    guard let input = rimeAPI.get_input(session) else { return false }
    if forward {
      if currentCaretPos <= 0 {
        return false
      }
      rimeAPI.set_caret_pos(session, currentCaretPos - 1)
    } else {
      let inputStr = String(cString: input)
      if currentCaretPos >= inputStr.utf8.count {
        return false
      }
      rimeAPI.set_caret_pos(session, currentCaretPos + 1)
    }
    rimeUpdate()
    return true
  }

  override func recognizedEvents(_ sender: Any!) -> Int {
    // print("[DEBUG] recognizedEvents:")
    return Int(NSEvent.EventTypeMask.Element(arrayLiteral: .keyDown, .flagsChanged).rawValue)
  }

  override func activateServer(_ sender: Any!) {
    isServerActive = true
    caretRetry.cancel()
    invalidateCaretAnchors()
    clearPanelSnapshot()
    self.client ?= sender as? IMKTextInput
    clientIdentity.reset()
    clientSessionEpoch &+= 1
    syncClientIdentity(with: client)
    NSApp.squirrelAppDelegate.panel?.clearProvisionalState()
    // print("[DEBUG] activateServer:")
    var keyboardLayout = NSApp.squirrelAppDelegate.config?.getString("keyboard_layout") ?? ""
    if keyboardLayout == "last" || keyboardLayout == "" {
      keyboardLayout = ""
    } else if keyboardLayout == "default" {
      keyboardLayout = "com.apple.keylayout.ABC"
    } else if !keyboardLayout.hasPrefix("com.apple.keylayout.") {
      keyboardLayout = "com.apple.keylayout.\(keyboardLayout)"
    }
    if keyboardLayout != "" {
      client?.overrideKeyboard(withKeyboardNamed: keyboardLayout)
    }
    preedit = ""
  }

  override init!(server: IMKServer!, delegate: Any!, client: Any!) {
    self.client = client as? IMKTextInput
    // print("[DEBUG] initWithServer: \(server ?? .init()) delegate: \(delegate ?? "nil") client:\(client ?? "nil")")
    super.init(server: server, delegate: delegate, client: client)
    NSApp.squirrelAppDelegate.controllers.add(self)
    createSession()
  }

  override func deactivateServer(_ sender: Any!) {
    // print("[DEBUG] deactivateServer: \(sender ?? "nil")")
    isServerActive = false
    caretRetry.cancel()
    invalidateCaretAnchors()
    clearPanelSnapshot()
    clearRerankState()
    hideGhost()
    hidePalettes()
    commitComposition(sender)
    client = nil
  }

  override func hidePalettes() {
    caretRetry.cancel()
    clearPanelSnapshot()
    expandedInput = nil
    clearRerankState()
    if let panel = NSApp.squirrelAppDelegate.panel, panel.inputController === self {
      panel.hide()
      panel.inputController = nil
    }
    let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel
    if ghostPanel.owner === self {
      ghostPanel.hide()
    }
    super.hidePalettes()
  }

  /*!
   @method
   @abstract   Called when a user action was taken that ends an input session.
   Typically triggered by the user selecting a new input method
   or keyboard layout.
   @discussion When this method is called your controller should send the
   current input buffer to the client via a call to
   insertText:replacementRange:.  Additionally, this is the time
   to clean up if that is necessary.
   */
  override func commitComposition(_ sender: Any!) {
    isServerActive = false
    clientIdentity.reset()
    caretRetry.cancel()
    invalidateCaretAnchors()
    clearPanelSnapshot()
    self.client ?= sender as? IMKTextInput
    // print("[DEBUG] commitComposition: \(sender ?? "nil")")
    // Never commit ghost text during composition finalization.
    clearRerankState()
    hideGhost()
    // Commit raw input ONLY when a non-empty composition actually exists.
    if session != 0 {
      if let input = rimeAPI.get_input(session), input.pointee != 0 {
        let raw = String(cString: input)
        if !raw.isEmpty {
          commit(string: raw, triggerAI: false)
        }
        rimeAPI.clear_composition(session)
      }
    }
  }

  override func menu() -> NSMenu! {
    let updates = NSApp.squirrelAppDelegate.updates
    let aiClient = NSApp.squirrelAppDelegate.aiClient
    aiClient.refreshInstallation()
    aiClient.checkHealth()

    let menu = NSMenu()
    menu.autoenablesItems = false
    let update = menu.addItem(withTitle: updates.isUpdating ? "正在更新词库…" : "更新词库",
                              action: #selector(updateDictionary), keyEquivalent: "")
    update.target = self
    update.isEnabled = !updates.isUpdating
    let settings = menu.addItem(withTitle: "词库更新设置…", action: #selector(dictionarySettings), keyEquivalent: "")
    settings.target = self
    if let status = updates.menuStatus {
      menu.addItem(withTitle: status, action: nil, keyEquivalent: "").isEnabled = false
    }

    menu.addItem(.separator())

    if StandaloneAI.isBundled {
      let settings = menu.addItem(withTitle: "本地 AI 设置…", action: #selector(showAISettings), keyEquivalent: "")
      settings.target = self
      if !aiClient.aiAvailable {
        menu.addItem(withTitle: aiClient.menuStatusText, action: nil, keyEquivalent: "").isEnabled = false
        return menu
      }
    }
    let aiToggle = menu.addItem(withTitle: "AI Tab 续写", action: #selector(toggleAI), keyEquivalent: "")
    aiToggle.target = self
    aiToggle.state = aiClient.isEnabled ? .on : .off

    let rerankToggle = menu.addItem(withTitle: "AI 同音词重排", action: #selector(toggleAIRerank), keyEquivalent: "")
    rerankToggle.target = self
    rerankToggle.state = aiClient.isRerankEnabled ? .on : .off

    for (index, preset) in AICompletionClient.presets.enumerated() {
      let item = menu.addItem(withTitle: preset.title, action: #selector(selectAIPreset(_:)), keyEquivalent: "")
      item.target = self
      item.tag = index
      item.state = aiClient.preset == preset.id ? .on : .off
      item.isEnabled = aiClient.isEnabled
    }

    menu.addItem(.separator())

    let statusItem = menu.addItem(withTitle: aiClient.menuStatusText, action: nil, keyEquivalent: "")
    statusItem.isEnabled = false

    let isOnline: Bool
    if case .online = aiClient.daemonState {
      isOnline = true
    } else {
      isOnline = false
    }
    let serviceAction = menu.addItem(
      withTitle: isOnline ? "重启 AI 续写服务" : "启动 AI 续写服务",
      action: isOnline ? #selector(restartAIService) : #selector(startAIService),
      keyEquivalent: ""
    )
    serviceAction.target = self

    return menu
  }
  @objc func updateDictionary() { NSApp.squirrelAppDelegate.updates.check() }
  @objc func showAISettings() {
    let helper = Bundle.main.bundleURL.appendingPathComponent("Contents/Helpers/有下文 AI 设置.app")
    NSWorkspace.shared.openApplication(at: helper, configuration: NSWorkspace.OpenConfiguration())
  }
  @objc func dictionarySettings() {
    DispatchQueue.main.async { NSApp.squirrelAppDelegate.updates.showSettings() }
  }
  @objc func toggleAI() {
    let aiClient = NSApp.squirrelAppDelegate.aiClient
    aiClient.isEnabled.toggle()
  }
  func didChangeAIModel() {
    clearRerankState()
    if isServerActive && isComposing { rimeUpdate() }
  }
  @objc func toggleAIRerank() {
    let aiClient = NSApp.squirrelAppDelegate.aiClient
    aiClient.isRerankEnabled.toggle()
    if !aiClient.isRerankEnabled {
      clearRerankState()
      if isComposing { rimeUpdate() }
    }
  }
  @objc func selectAIPreset(_ sender: NSMenuItem) {
    let presets = AICompletionClient.presets
    guard sender.tag >= 0 && sender.tag < presets.count else { return }
    NSApp.squirrelAppDelegate.aiClient.preset = presets[sender.tag].id
  }
  @objc func startAIService() {
    NSApp.squirrelAppDelegate.aiClient.startService()
  }
  @objc func restartAIService() {
    NSApp.squirrelAppDelegate.aiClient.restartService()
  }

  func showGhostSuggestion(text: String, firstWord: String, anchor: NSRect,
                           isComposingGhost: Bool = false, matchedHead: String = "",
                           hasInlineSuffix: Bool = false, compositionVersion: UInt64 = 0) {
    if isComposingGhost {
      guard isComposing, (compositionVersion == 0 || compositionVersion == self.compositionVersion) else { return }
    } else {
      guard !isComposing else { return }
    }
    let panel = NSApp.squirrelAppDelegate.panel
    let resolved: NSRect
    let startRect: NSRect
    if isComposingGhost {
      // B1: Never fall back directly to raw verifiedStartAnchor for a composing ghost;
      // refresh/estimate the end of the ACTUAL displayed preedit first.
      let displayedForEnd = !preedit.isEmpty ? preedit : lastDisplayedPreedit
      let refreshedEnd: NSRect
      if !displayedForEnd.isEmpty {
        refreshedEnd = capturePreeditEndRect(displayedPreedit: displayedForEnd)
      } else {
        refreshedEnd = .zero
      }
      if GhostPanel.isValidOnScreenAnchor(refreshedEnd) {
        resolved = refreshedEnd
      } else if GhostPanel.isValidOnScreenAnchor(anchor) {
        let isRawStart = verifiedStartAnchor.map {
          VerifiedCaretAnchor.framesApproximatelyEqual(anchor, $0.rect, tolerance: 1.0)
        } ?? false
        resolved = isRawStart ? .zero : anchor
      } else if let end = verifiedEndAnchor, end.isUsable(forClientID: currentClientID, now: now()) {
        resolved = end.rect
      } else if let panel = panel, !panel.isProvisionalAnchor,
                GhostPanel.isValidOnScreenAnchor(panel.compositionEndRect) {
        resolved = panel.compositionEndRect
      } else if let panel = panel, panel.isProvisionalAnchor,
                GhostPanel.isValidOnScreenAnchor(panel.provisionalDisplayAnchor) {
        // Display-only provisional fallback while frame-0 caret retry is pending; NEVER written to VerifiedCaretAnchor.
        resolved = panel.provisionalDisplayAnchor
      } else {
        resolved = .zero
      }
      if let start = verifiedStartAnchor, start.isUsable(forClientID: currentClientID, now: now()) {
        startRect = start.rect
      } else if let panel = panel, !panel.isProvisionalAnchor, GhostPanel.isValidOnScreenAnchor(panel.position) {
        startRect = panel.position
      } else {
        startRect = .zero
      }
    } else {
      if GhostPanel.isValidOnScreenAnchor(anchor) {
        resolved = anchor
      } else if let verified = usableCaretAnchorForReuse {
        resolved = verified.rect
      } else {
        resolved = .zero
      }
      startRect = .zero
    }
    guard GhostPanel.isValidAnchor(resolved) else { return }
    NSApp.squirrelAppDelegate.ghostPanel.show(text: text, firstWord: firstWord, anchor: resolved, owner: self,
                                              ownerApp: currentApp, ownerClientID: currentClientID,
                                              isComposingGhost: isComposingGhost,
                                              matchedHead: matchedHead, hasInlineSuffix: hasInlineSuffix,
                                              compositionVersion: compositionVersion,
                                              compositionStartRect: startRect)
  }

  /// Synchronously re-layouts a visible or layout-suppressed `GhostPanel` whenever `BluePanel` updates its frame (no LLM call).
  func relayoutVisibleGhostForPanelUpdate() {
    guard let panel = NSApp.squirrelAppDelegate.panel, panel.inputController === self else { return }
    let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel
    guard ghostPanel.canRelayout, ghostPanel.owner === self else { return }
    if ghostPanel.isComposingGhost {
      guard isComposing, (ghostPanel.compositionVersion == 0 || ghostPanel.compositionVersion == compositionVersion) else {
        ghostPanel.hide()
        return
      }
    }
    let protectedLine = panel.lastProtectedLineRect
    let verifiedStart = (!panel.isProvisionalAnchor && GhostPanel.isValidOnScreenAnchor(panel.position)) ? panel.position : .zero
    ghostPanel.relayout(
      panelFrame: panel.isVisible ? panel.frame : nil,
      panelFlippedAbove: panel.lastFlippedAbove,
      protectedLineRect: protectedLine.height > 0 ? protectedLine : nil,
      compositionStartRect: verifiedStart,
      visibleFrame: panel.lastVisibleFrame.width > 0 ? panel.lastVisibleFrame : nil
    )
  }

  static func orderedCandidatesAndPreview(
    displayCandidates: [String],
    highlighted: Int,
    convertedPrefix: String,
    commitPreview: String,
    useRerankedPreview: Bool
  ) -> (ordered: [String], preview: String) {
    var ordered = displayCandidates
    if highlighted > 0 && highlighted < ordered.count {
      let chosen = ordered.remove(at: highlighted)
      ordered.insert(chosen, at: 0)
    }
    let preview: String
    if useRerankedPreview, !displayCandidates.isEmpty {
      let clamped = min(max(0, highlighted), displayCandidates.count - 1)
      preview = convertedPrefix + displayCandidates[clamped]
    } else {
      preview = commitPreview
    }
    return (ordered, preview)
  }

  private func bumpCompositionVersion(
    rawPinyin: String,
    convertedPrefix: String,
    highlighted: Int,
    preview: String,
    orderedCandidates: [String]
  ) {
    let nextKey = CompositionStateKey(
      rawPinyin: rawPinyin,
      convertedPrefix: convertedPrefix,
      highlighted: highlighted,
      preview: preview,
      candidates: orderedCandidates
    )
    guard lastCompositionStateKey != nextKey else { return }
    compositionVersion &+= 1
    lastCompositionStateKey = nextKey
    let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel
    if ghostPanel.isComposingGhost && matchesSelfOrCurrentApp && ghostPanel.compositionVersion != compositionVersion {
      ghostPanel.hide()
    }
  }

  func clearRerankState() {
    rerankRawPinyin = ""
    rerankConvertedPrefix = ""
    rerankBaseCandidates = []
    rerankOrder = []
  }

  private static func isValidNonIdentityOrder(_ order: [Int], count: Int) -> Bool {
    guard count >= 2, order.count == count, Set(order).count == count else { return false }
    guard order.allSatisfy({ $0 >= 0 && $0 < count }) else { return false }
    return order != Array(0..<count)
  }

  /// Applies a validated page-0 homophone permutation directly to BluePanel without host IPC or setMarkedText.
  func applyCandidateRerank(rawPinyin: String, convertedPrefix: String,
                            baseCandidates: [String], order: [Int]) {
    let aiClient = NSApp.squirrelAppDelegate.aiClient
    guard isServerActive, isComposing, session != 0,
          aiClient.isRerankEnabled, !aiClient.isSecureInputActive,
          Self.isValidNonIdentityOrder(order, count: baseCandidates.count) else { return }

    var ctx = RimeContext_stdbool.rimeStructInit()
    guard rimeAPI.get_context(session, &ctx) else { return }
    defer { _ = rimeAPI.free_context(&ctx) }

    guard Int(ctx.menu.page_no) == 0 else { return }
    let liveRaw = rimeAPI.get_input(session).map { String(cString: $0) } ?? ""
    guard liveRaw == rawPinyin else { return }

    let livePreedit = ctx.composition.preedit.map({ String(cString: $0) }) ?? ""
    let liveStart = String.Index(livePreedit.utf8.index(livePreedit.utf8.startIndex, offsetBy: Int(ctx.composition.sel_start)), within: livePreedit) ?? livePreedit.startIndex
    let liveConvertedPrefix = String(livePreedit[..<liveStart])
    guard liveConvertedPrefix == convertedPrefix else { return }

    let numCandidates = Int(ctx.menu.num_candidates)
    guard numCandidates == baseCandidates.count else { return }
    var liveCandidates = [String]()
    liveCandidates.reserveCapacity(numCandidates)
    for i in 0..<numCandidates {
      liveCandidates.append(ctx.menu.candidates[i].text.map { String(cString: $0) } ?? "")
    }
    guard liveCandidates == baseCandidates else { return }

    var labels = [String]()
    // swiftlint:disable identifier_name
    if let select_keys = ctx.menu.select_keys {
      labels = String(cString: select_keys).map { String($0) }
    } else if let select_labels = ctx.select_labels {
      let pageSize = Int(ctx.menu.page_size)
      for i in 0..<pageSize {
        labels.append(select_labels[i].map { String(cString: $0) } ?? "")
      }
    }
    // swiftlint:enable identifier_name

    rerankRawPinyin = rawPinyin
    rerankConvertedPrefix = convertedPrefix
    rerankBaseCandidates = baseCandidates
    rerankOrder = order

    let displayCandidates = order.map { baseCandidates[$0] }
    let highlighted = Int(ctx.menu.highlighted_candidate_index)
    let pageSize = Int(ctx.menu.page_size)
    let lastPage = ctx.menu.is_last_page
    let (orderedCandidates, preview) = Self.orderedCandidatesAndPreview(
      displayCandidates: displayCandidates,
      highlighted: highlighted,
      convertedPrefix: convertedPrefix,
      commitPreview: "",
      useRerankedPreview: true
    )
    bumpCompositionVersion(
      rawPinyin: rawPinyin,
      convertedPrefix: convertedPrefix,
      highlighted: highlighted,
      preview: preview,
      orderedCandidates: orderedCandidates
    )
    let rows = candidateRows(api: rimeAPI, session: session, page: 0, size: pageSize,
                             current: displayCandidates, expanded: false, last: lastPage)
    lastPanelRows = rows
    lastPanelLabels = labels
    lastPanelHighlighted = highlighted
    lastPanelPage = 0
    lastPanelLastPage = lastPage
    lastPanelSize = pageSize
    if (NSApp.squirrelAppDelegate.panel?.isProvisionalAnchor ?? true) || caretRetry.isActive {
      showPanel(rows: rows, labels: labels, highlighted: highlighted,
                page: 0, lastPage: lastPage, size: pageSize, isRetry: false)
    } else {
      NSApp.squirrelAppDelegate.panel?.update(rows: rows, labels: labels, highlighted: highlighted,
                                              page: 0, last: lastPage, size: pageSize)
    }

    let baseAnchor = usableCaretAnchorForEstimation?.rect ?? .zero
    var endAnchor = NSRect.zero
    if GhostPanel.isValidAnchor(baseAnchor) {
      endAnchor = baseAnchor
      if usableCaretAnchorForEstimation == verifiedStartAnchor {
        endAnchor.origin.x += GhostPanel.measureTextWidth(self.preedit.isEmpty ? livePreedit : self.preedit, fontSize: 16) + 6
      }
      endAnchor.size.width = 0
    }
    aiClient.didUpdateComposition(
      rawPinyin: rawPinyin,
      preview: preview,
      candidates: Array(orderedCandidates.prefix(5)),
      convertedPrefix: convertedPrefix,
      compositionVersion: compositionVersion,
      app: currentApp,
      client: client,
      controller: self,
      anchor: endAnchor
    )
  }

  func refreshedPreeditEndRect(displayedPreedit: String) -> NSRect {
    capturePreeditEndRect(displayedPreedit: displayedPreedit)
  }

  var currentCaretAnchor: NSRect { usableCaretAnchorForReuse?.rect ?? .zero }

  func shiftCaretAnchorLeft(by width: CGFloat) {
    guard width > 0 else { return }
    guard let shifted = usableCaretAnchorForEstimation?.estimatedShiftLeft(
      by: width,
      forClientID: currentClientID,
      now: now()
    ) else { return }
    verifiedEndAnchor = shifted
  }

  func setCaretAnchor(_ rect: NSRect) {
    recordEstimatedEndAnchor(rect)
  }

  var isComposing: Bool {
    guard session != 0, let input = rimeAPI.get_input(session) else { return false }
    return input.pointee != 0
  }

  func releaseDictionarySession() {
    guard session != 0 else { return }
    for option in ["ascii_mode", "ascii_punct", "traditionalization", "emoji", "full_shape", "search_single_char"] {
      savedOptions[option] = rimeAPI.get_option(session, option)
    }
    destroySession()
  }

  deinit {
    destroySession()
  }
}

private extension SquirrelInputController {

  func onChordTimer(_: Timer) {
    // chord release triggered by timer
    var processedKeys = false
    if chordKeyCount > 0 && session != 0 {
      // simulate key-ups
      for i in 0..<chordKeyCount {
        let handled = rimeAPI.process_key(session, Int32(chordKeyCodes[i]), Int32(chordModifiers[i] | kReleaseMask.rawValue))
        if handled {
          processedKeys = true
        }
      }
    }
    clearChord()
    if processedKeys {
      rimeUpdate()
    }
  }

  func updateChord(keycode: UInt32, modifiers: UInt32) {
    // print("[DEBUG] update chord: {\(chordKeyCodes)} << \(keycode)")
    for i in 0..<chordKeyCount where chordKeyCodes[i] == keycode {
      return
    }
    if chordKeyCount >= Self.keyRollOver {
      // you are cheating. only one human typist (fingers <= 10) is supported.
      return
    }
    chordKeyCodes[chordKeyCount] = keycode
    chordModifiers[chordKeyCount] = modifiers
    chordKeyCount += 1
    // reset timer
    if let timer = chordTimer, timer.isValid {
      timer.invalidate()
    }
    chordDuration = 0.1
    if let duration = NSApp.squirrelAppDelegate.config?.getDouble("chord_duration"), duration > 0 {
      chordDuration = duration
    }
    chordTimer = Timer.scheduledTimer(withTimeInterval: chordDuration, repeats: false, block: onChordTimer)
  }

  func clearChord() {
    chordKeyCount = 0
    if let timer = chordTimer {
      if timer.isValid {
        timer.invalidate()
      }
      chordTimer = nil
    }
  }

  func createSession() {
    let app = client?.bundleIdentifier() ?? {
      SquirrelInputController.unknownAppCnt &+= 1
      return "UnknownApp\(SquirrelInputController.unknownAppCnt)"
    }()
    currentApp = app
    currentClientID = computeClientID(from: client)
    session = rimeAPI.create_session()
    schemaId = ""

    if session != 0 {
      updateAppOptions()
      for (option, value) in savedOptions { rimeAPI.set_option(session, option, value) }
      savedOptions.removeAll()
    }
  }

  func updateAppOptions() {
    if currentApp == "" {
      return
    }
    if let appOptions = NSApp.squirrelAppDelegate.config?.getAppOptions(currentApp) {
      for (key, value) in appOptions {
        rimeAPI.set_option(session, key, value)
      }
    }
  }

  func destroySession() {
    // print("[DEBUG] destroySession:")
    if session != 0 {
      _ = rimeAPI.destroy_session(session)
      session = 0
    }
    clearChord()
  }

  func processKey(_ rimeKeycode: UInt32, modifiers rimeModifiers: UInt32) -> Bool {
    // TODO add special key event preprocessing here

    // with linear candidate list, arrow keys may behave differently.
    if let panel = NSApp.squirrelAppDelegate.panel {
      if panel.linear != rimeAPI.get_option(session, "_linear") {
        rimeAPI.set_option(session, "_linear", panel.linear)
      }
      // with vertical text, arrow keys may behave differently.
      if panel.vertical != rimeAPI.get_option(session, "_vertical") {
        rimeAPI.set_option(session, "_vertical", panel.vertical)
      }
    }

    let handled = rimeAPI.process_key(session, Int32(rimeKeycode), Int32(rimeModifiers))
    // print("[DEBUG] rime_keycode: \(rimeKeycode), rime_modifiers: \(rimeModifiers), handled = \(handled)")

    // TODO add special key event postprocessing here

    if !handled {
      let isVimBackInCommandMode = rimeKeycode == XK_Escape || ((rimeModifiers & kControlMask.rawValue != 0) && (rimeKeycode == XK_c || rimeKeycode == XK_C || rimeKeycode == XK_bracketleft))
      if isVimBackInCommandMode && rimeAPI.get_option(session, "vim_mode") &&
          !rimeAPI.get_option(session, "ascii_mode") {
        rimeAPI.set_option(session, "ascii_mode", true)
        // print("[DEBUG] turned Chinese mode off in vim-like editor's command mode")
      }
    } else {
      let isChordingKey = switch Int32(rimeKeycode) {
      case XK_space...XK_asciitilde, XK_Control_L, XK_Control_R, XK_Alt_L, XK_Alt_R, XK_Shift_L, XK_Shift_R:
        true
      default:
        false
      }
      if isChordingKey && rimeAPI.get_option(session, "_chord_typing") {
        updateChord(keycode: rimeKeycode, modifiers: rimeModifiers)
      } else if (rimeModifiers & kReleaseMask.rawValue) == 0 {
        // non-chording key pressed
        clearChord()
      }
    }

    return handled
  }

  func rimeConsumeCommittedText() {
    var commitText = RimeCommit.rimeStructInit()
    if rimeAPI.get_commit(session, &commitText) {
      if let text = commitText.text {
        commit(string: String(cString: text))
      }
      _ = rimeAPI.free_commit(&commitText)
    }
  }

  // swiftlint:disable:next cyclomatic_complexity
  func rimeUpdate() {
    // print("[DEBUG] rimeUpdate")
    rimeConsumeCommittedText()

    var status = RimeStatus_stdbool.rimeStructInit()
    if rimeAPI.get_status(session, &status) {
      // enable schema specific ui style
      // swiftlint:disable:next identifier_name
      if let schema_id = status.schema_id, schemaId == "" || schemaId != String(cString: schema_id) {
        schemaId = String(cString: schema_id)
        NSApp.squirrelAppDelegate.loadSettings(for: schemaId)
        // inline preedit
        if let panel = NSApp.squirrelAppDelegate.panel {
          inlinePreedit = (panel.inlinePreedit && !rimeAPI.get_option(session, "no_inline")) || rimeAPI.get_option(session, "inline")
          inlineCandidate = panel.inlineCandidate && !rimeAPI.get_option(session, "no_inline")
          // if not inline, embed soft cursor in preedit string
          rimeAPI.set_option(session, "soft_cursor", !inlinePreedit)
        }
      }
      _ = rimeAPI.free_status(&status)
    }

    var ctx = RimeContext_stdbool.rimeStructInit()
    if rimeAPI.get_context(session, &ctx) {
      // update preedit text
      let preedit = ctx.composition.preedit.map({ String(cString: $0) }) ?? ""

      let start = String.Index(preedit.utf8.index(preedit.utf8.startIndex, offsetBy: Int(ctx.composition.sel_start)), within: preedit) ?? preedit.startIndex
      let end = String.Index(preedit.utf8.index(preedit.utf8.startIndex, offsetBy: Int(ctx.composition.sel_end)), within: preedit) ?? preedit.startIndex
      let caretPos = String.Index(preedit.utf8.index(preedit.utf8.startIndex, offsetBy: Int(ctx.composition.cursor_pos)), within: preedit) ?? preedit.startIndex

      if inlineCandidate {
        var candidatePreview = ctx.commit_text_preview.map { String(cString: $0) } ?? ""
        let endOfCandidatePreview = candidatePreview.endIndex
        if inlinePreedit {
          // 左移光標後的情形：
          // preedit:             ^已選某些字[xiang zuo yi dong]|guangbiao$
          // commit_text_preview: ^已選某些字向左移動$
          // candidate_preview:   ^已選某些字[向左移動]|guangbiao$
          // 繼續翻頁至指定更短字詞的情形：
          // preedit:             ^已選某些字[xiang zuo]yidong|guangbiao$
          // commit_text_preview: ^已選某些字向左yidong$
          // candidate_preview:   ^已選某些字[向左]yidong|guangbiao$
          // 光標移至當前段落最左端的情形：
          // preedit:             ^已選某些字|[xiang zuo yi dong guang biao]$
          // commit_text_preview: ^已選某些字向左移動光標$
          // candidate_preview:   ^已選某些字|[向左移動光標]$
          // 討論：
          // preedit 與 commit_text_preview 中“已選某些字”部分一致
          // 因此，選中範圍即正在翻譯的碼段“向左移動”中，兩者的 start 值一致
          // 光標位置的範圍是 start ..= endOfCandidatePreview
          if caretPos >= end && caretPos < preedit.endIndex {
            // 從 preedit 截取光標後未翻譯的編碼“guangbiao”
            candidatePreview += preedit[caretPos...]
          }
        } else {
          // 翻頁至指定更短字詞的情形：
          // preedit:             ^已選某些字[xiang zuo]yidong|guangbiao$
          // commit_text_preview: ^已選某些字向左yidongguangbiao$
          // candidate_preview:   ^已選某些字[向左???]|$
          // 光標移至當前段落最左端，繼續翻頁至指定更短字詞的情形：
          // preedit:             ^已選某些字|[xiang zuo]yidongguangbiao$
          // commit_text_preview: ^已選某些字向左yidongguangbiao$
          // candidate_preview:   ^已選某些字|[向左]???$
          // FIXME: add librime APIs to support preview candidate without remaining code.
        }
        // preedit can contain additional prompt text before start:
        // ^(prompt)[selection]$
        let start = min(start, candidatePreview.endIndex)
        // caret can be either before or after the selected range.
        let caretPos = caretPos <= start ? caretPos : endOfCandidatePreview
        show(preedit: candidatePreview,
             selRange: NSRange(location: start.utf16Offset(in: candidatePreview),
                               length: candidatePreview.utf16.distance(from: start, to: candidatePreview.endIndex)),
             caretPos: caretPos.utf16Offset(in: candidatePreview))
      } else {
        if inlinePreedit {
          show(preedit: preedit, selRange: NSRange(location: start.utf16Offset(in: preedit), length: preedit.utf16.distance(from: start, to: end)), caretPos: caretPos.utf16Offset(in: preedit))
        } else {
          // TRICKY: display a non-empty string to prevent iTerm2 from echoing
          // each character in preedit. note this is a full-shape space U+3000;
          // using half shape characters like "..." will result in an unstable
          // baseline when composing Chinese characters.
          show(preedit: preedit.isEmpty ? "" : "　", selRange: NSRange(location: 0, length: 0), caretPos: 0)
        }
      }

      // update candidates
      let numCandidates = Int(ctx.menu.num_candidates)
      var candidates = [String]()
      for i in 0..<numCandidates {
        let candidate = ctx.menu.candidates[i]
        candidates.append(candidate.text.map { String(cString: $0) } ?? "")
      }
      var labels = [String]()
      // swiftlint:disable identifier_name
      if let select_keys = ctx.menu.select_keys {
        labels = String(cString: select_keys).map { String($0) }
      } else if let select_labels = ctx.select_labels {
        let pageSize = Int(ctx.menu.page_size)
        for i in 0..<pageSize {
          labels.append(select_labels[i].map { String(cString: $0) } ?? "")
        }
      }
      // swiftlint:enable identifier_name
      let page = Int(ctx.menu.page_no)
      let lastPage = ctx.menu.is_last_page
      let highlighted = Int(ctx.menu.highlighted_candidate_index)
      let commitPreview = ctx.commit_text_preview.map { String(cString: $0) } ?? ""
      let rawPinyin = rimeAPI.get_input(session).map { String(cString: $0) } ?? ""
      let convertedPrefix = String(preedit[..<start])
      let aiClient = NSApp.squirrelAppDelegate.aiClient

      let displayCandidates: [String]
      if page == 0 && candidates.count >= 2 && aiClient.isRerankEnabled && !aiClient.isSecureInputActive {
        if rerankRawPinyin == rawPinyin && rerankConvertedPrefix == convertedPrefix &&
           rerankBaseCandidates == candidates && Self.isValidNonIdentityOrder(rerankOrder, count: candidates.count) {
          displayCandidates = rerankOrder.map { candidates[$0] }
        } else {
          clearRerankState()
          displayCandidates = candidates
          if rawPinyin.count >= 2 {
            aiClient.requestRerank(rawPinyin: rawPinyin, convertedPrefix: convertedPrefix,
                                   candidates: candidates, app: currentApp,
                                   client: client, controller: self)
          }
        }
      } else {
        clearRerankState()
        displayCandidates = candidates
      }

      if expandedInput != preedit { expandedInput = nil }
      if page > 0 { expandedInput = preedit }
      let (orderedCandidates, effectivePreview) = Self.orderedCandidatesAndPreview(
        displayCandidates: displayCandidates,
        highlighted: highlighted,
        convertedPrefix: convertedPrefix,
        commitPreview: commitPreview,
        useRerankedPreview: (highlighted >= 0 && highlighted < displayCandidates.count && !rerankOrder.isEmpty)
      )
      bumpCompositionVersion(
        rawPinyin: rawPinyin,
        convertedPrefix: convertedPrefix,
        highlighted: highlighted,
        preview: effectivePreview,
        orderedCandidates: orderedCandidates
      )
      let rows = candidateRows(api: rimeAPI, session: session, page: page, size: Int(ctx.menu.page_size),
                               current: displayCandidates, expanded: !preedit.isEmpty && expandedInput == preedit, last: lastPage)
      showPanel(rows: rows, labels: labels, highlighted: highlighted,
                page: page, lastPage: lastPage, size: Int(ctx.menu.page_size))

      // Pinyin composition-stage live prediction & pre-composition context snapshot.
      if rawPinyin.count >= 2 {
        let endAnchor = capturePreeditEndRect(displayedPreedit: self.preedit.isEmpty ? preedit : self.preedit)
        aiClient.didUpdateComposition(
          rawPinyin: rawPinyin,
          preview: effectivePreview,
          candidates: Array(orderedCandidates.prefix(5)),
          convertedPrefix: convertedPrefix,
          compositionVersion: compositionVersion,
          app: currentApp,
          client: client,
          controller: self,
          anchor: endAnchor
        )
      } else if rawPinyin.isEmpty {
        // Only clear composing ghost; preserve any 0.0ms post-commit remainder ghost installed above.
        aiClient.clearComposingGhost(owner: self)
      } else {
        // #5: ni -> n branch reconciles any pending Option+Delete before cancelling in-flight /predict.
        aiClient.capturePreCompositionSnapshot(app: currentApp, client: client)
        aiClient.cancelPending()
        aiClient.clearComposingGhost(owner: self)
      }
      _ = rimeAPI.free_context(&ctx)
    } else {
      hidePalettes()
    }
  }

  func commit(string: String, triggerAI: Bool = true) {
    guard let client = client else { return }
    caretRetry.cancel()
    clearPanelSnapshot()
    clearRerankState()
    // print("[DEBUG] commitString: \(string)")
    guard !string.isEmpty else {
      preedit = ""
      hidePalettes()
      if !triggerAI {
        hideGhost()
      }
      return
    }
    let preCommitVerifiedStart = verifiedStartAnchor
    let preCommitVerifiedEnd = verifiedEndAnchor
    let preInsertSel = isServerActive ? client.selectedRange() : nil
    let preInsertMarked = isServerActive ? client.markedRange() : nil
    client.insertText(string, replacementRange: .empty)
    preedit = ""
    verifiedStartAnchor = nil
    hidePalettes()
    guard triggerAI, !suppressNextAICommit, isServerActive else {
      if !triggerAI {
        hideGhost()
      }
      return
    }
    if string.contains("\n") || string.contains("\r") {
      invalidateCaretAnchors()
      NSApp.squirrelAppDelegate.aiClient.didCommit(string, app: currentApp, client: client,
                                                   controller: self, fallbackRect: .zero,
                                                   preInsertSelection: preInsertSel,
                                                   preInsertMarkedRange: preInsertMarked)
      return
    }
    let shift = GhostPanel.measureTextWidth(string, fontSize: 16)
    let timestamp = now()
    // NEVER seed or shift from a provisional mouse fallback anchor!
    let baseVerified = (preCommitVerifiedStart?.isUsableForEstimation(forClientID: currentClientID, now: timestamp) == true ? preCommitVerifiedStart : nil)
      ?? (preCommitVerifiedEnd?.isUsableForEstimation(forClientID: currentClientID, now: timestamp) == true ? preCommitVerifiedEnd : nil)
    let shiftedVerified = baseVerified?.estimatedShiftRight(by: shift, forClientID: currentClientID, now: timestamp)
    verifiedEndAnchor = shiftedVerified
    let anchor = shiftedVerified?.rect ?? .zero
    NSApp.squirrelAppDelegate.aiClient.didCommit(string, app: currentApp, client: client,
                                                 controller: self, fallbackRect: anchor,
                                                 preInsertSelection: preInsertSel,
                                                 preInsertMarkedRange: preInsertMarked)
  }

  var matchesSelfOrCurrentApp: Bool {
    let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel
    if !currentClientID.isEmpty && !ghostPanel.ownerClientID.isEmpty && ghostPanel.ownerClientID != currentClientID {
      return false
    }
    return ghostPanel.owner === self || (!currentApp.isEmpty && ghostPanel.ownerApp == currentApp)
  }

  var isPostCommitGhostVisibleForSelf: Bool {
    guard !isComposing else { return false }
    let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel
    return ghostPanel.hasSuggestion && matchesSelfOrCurrentApp
  }

  var isComposingGhostVisibleForSelf: Bool {
    guard isComposing else { return false }
    let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel
    return ghostPanel.hasSuggestion && matchesSelfOrCurrentApp && ghostPanel.isComposingGhost &&
      (ghostPanel.compositionVersion == 0 || ghostPanel.compositionVersion == compositionVersion)
  }

  /// Atomically replaces the active markedRange with `text` (no intermediate setMarkedText("") call).
  func commitReplacingComposition(_ text: String) {
    caretRetry.cancel()
    clearPanelSnapshot()
    // B2: Stash verified composition start before clearing so whole-composition replacement shifts from start (not end!).
    if let start = verifiedStartAnchor, start.isUsableForEstimation(forClientID: currentClientID, now: now()) {
      pendingReplacementBaseAnchor = start
    } else {
      pendingReplacementBaseAnchor = nil
    }
    lastEstimationSourceAnchor = nil
    verifiedStartAnchor = nil
    verifiedEndAnchor = nil
    clearRerankState()
    compositionVersion &+= 1
    lastCompositionStateKey = .empty
    if session != 0 {
      rimeAPI.clear_composition(session)
    }
    client?.insertText(text, replacementRange: .empty)
    preedit = ""
    selRange = .empty
    caretPos = 0
    if let panel = NSApp.squirrelAppDelegate.panel, panel.inputController === self {
      panel.hide()
      panel.inputController = nil
    }
    let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel
    if ghostPanel.owner === self {
      ghostPanel.hide()
    }
    NSApp.squirrelAppDelegate.aiClient.clearLastComposingPrediction()
  }

  func hideGhost() {
    compositionVersion &+= 1
    lastCompositionStateKey = .empty
    let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel
    if matchesSelfOrCurrentApp {
      ghostPanel.hide()
    }
    NSApp.squirrelAppDelegate.aiClient.clearLastComposingPrediction()
    NSApp.squirrelAppDelegate.aiClient.cancelPending()
  }

  func capturePreeditEndRect(displayedPreedit: String) -> NSRect {
    // B1: Always measure controller's actual displayed preedit when non-empty (e.g. "zhong guo", not "中国").
    let effectivePreedit = !self.preedit.isEmpty ? self.preedit : displayedPreedit
    lastDisplayedPreedit = effectivePreedit
    if isServerActive, let client = client {
      let marked = client.markedRange()
      if marked.location != NSNotFound && marked.length > 0 {
        var endRect = client.firstRect(
          forCharacterRange: NSRange(location: marked.location + marked.length - 1, length: 1),
          actualRange: nil
        )
        if !GhostPanel.isValidLiveHostRect(endRect) {
          endRect = .zero
          client.attributes(forCharacterIndex: max(0, marked.length - 1), lineHeightRectangle: &endRect)
        }
        if GhostPanel.isValidLiveHostRect(endRect) {
          var afterLastChar = endRect
          afterLastChar.origin.x = endRect.maxX + 2
          afterLastChar.size.width = 0
          recordLiveEndAnchor(afterLastChar)
          snapPanelFromLiveEndRectIfProvisional(liveEndRect: afterLastChar, displayedPreedit: effectivePreedit)
          return afterLastChar
        }
      }
    }
    // Estimate ONLY from a fresh, client-matched VerifiedCaretAnchor (never provisional mouse fallback).
    if let start = verifiedStartAnchor, start.isUsableForEstimation(forClientID: currentClientID, now: now()) {
      var shifted = start.rect
      shifted.origin.x += GhostPanel.measureTextWidth(effectivePreedit, fontSize: 16) + 6
      shifted.size.width = 0
      return shifted
    }
    if let end = verifiedEndAnchor, end.isUsableForEstimation(forClientID: currentClientID, now: now()) {
      return end.rect
    }
    return .zero
  }

  func resolvedAnchorAfterInsert(_ text: String, previousAnchor: NSRect, fontSize: CGFloat) -> NSRect {
    // B2: Consume stashed composition start first on whole-composition replacement; otherwise shift from verified end/start.
    // NEVER wrap an unverified raw NSRect (such as provisional mouse fallback) into a VerifiedCaretAnchor!
    _ = previousAnchor
    let timestamp = now()
    let sourceAnchor: VerifiedCaretAnchor?
    if let replacementStart = pendingReplacementBaseAnchor {
      pendingReplacementBaseAnchor = nil
      sourceAnchor = replacementStart.isUsableForEstimation(forClientID: currentClientID, now: timestamp) ? replacementStart : nil
    } else {
      sourceAnchor = usableCaretAnchorForEstimation
    }
    lastEstimationSourceAnchor = sourceAnchor
    if let base = sourceAnchor,
       let shifted = base.estimatedShiftRight(
         by: GhostPanel.measureTextWidth(text, fontSize: fontSize),
         forClientID: currentClientID,
         now: timestamp
       ) {
      return shifted.rect
    }
    lastEstimationSourceAnchor = nil
    return .zero
  }

  func show(preedit: String, selRange: NSRange, caretPos: Int) {
    guard let client = client else { return }
    // print("[DEBUG] showPreeditString: '\(preedit)'")
    if self.preedit == preedit && self.caretPos == caretPos && self.selRange == selRange {
      return
    }

    let utf16Len = preedit.utf16.count
    let start = (selRange.location == NSNotFound || selRange.location < 0) ? 0 : min(selRange.location, utf16Len)
    let clampedCaret = max(0, min(caretPos, utf16Len))

    self.preedit = preedit
    self.caretPos = clampedCaret
    self.selRange = (selRange.location == NSNotFound || selRange.location < 0)
      ? NSRange(location: 0, length: 0)
      : NSRange(location: start, length: min(max(0, selRange.length), utf16Len - start))

    if preedit.isEmpty {
      client.setMarkedText(NSAttributedString(string: ""), selectionRange: NSRange(location: 0, length: 0), replacementRange: .empty)
      return
    }

    // print("[DEBUG] selRange.location = \(start), caretPos = \(clampedCaret)")
    let attrString = NSMutableAttributedString(string: preedit)
    if start > 0 {
      let convertedRange = NSRange(location: 0, length: start)
      if let attrs = mark(forStyle: kTSMHiliteConvertedText, at: convertedRange) as? [NSAttributedString.Key: Any] {
        attrString.setAttributes(attrs, range: convertedRange)
      }
    }
    let remainingRange = NSRange(location: start, length: utf16Len - start)
    if remainingRange.length > 0,
       let attrs = mark(forStyle: kTSMHiliteSelectedRawText, at: remainingRange) as? [NSAttributedString.Key: Any] {
      attrString.setAttributes(attrs, range: remainingRange)
    }
    client.setMarkedText(attrString, selectionRange: NSRange(location: clampedCaret, length: 0), replacementRange: .empty)
  }

  // swiftlint:disable:next function_parameter_count
  @discardableResult
  func showPanel(rows: [CandidateRow], labels: [String], highlighted: Int, page: Int, lastPage: Bool, size: Int, isRetry: Bool = false) -> Bool {
    // print("[DEBUG] showPanelWithPreedit:...:")
    guard let client = client else { return false }
    var inputPos = NSRect.zero
    var gotLiveHostRect = false
    if let panel = NSApp.squirrelAppDelegate.panel {
      guard !rows.isEmpty else {
        caretRetry.cancel()
        clearPanelSnapshot()
        if panel.inputController === self { panel.hide(); panel.inputController = nil }
        return false
      }
      if !isRetry {
        let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel
        if ghostPanel.owner === self && !ghostPanel.isComposingGhost { ghostPanel.hide() }
      }
      if isServerActive {
        let marked = client.markedRange()
        if marked.location != NSNotFound && marked.length > 0 {
          let firstRect = client.firstRect(
            forCharacterRange: NSRange(location: marked.location, length: 1),
            actualRange: nil
          )
          var attrRect = NSRect.zero
          if GhostPanel.isValidLiveHostRect(firstRect) {
            inputPos = firstRect
          } else {
            client.attributes(forCharacterIndex: 0, lineHeightRectangle: &attrRect)
            if GhostPanel.isValidLiveHostRect(attrRect) {
              inputPos = attrRect
            } else {
              inputPos = .zero
            }
          }
          gotLiveHostRect = GhostPanel.isValidLiveHostRect(inputPos)
          Self.caretLayoutLogger.info("showPanel marked=(\(marked.location, privacy: .public),\(marked.length, privacy: .public)) firstRect=(\(firstRect.origin.x, privacy: .public),\(firstRect.origin.y, privacy: .public),\(firstRect.size.width, privacy: .public),\(firstRect.size.height, privacy: .public)) attrRect=(\(attrRect.origin.x, privacy: .public),\(attrRect.origin.y, privacy: .public),\(attrRect.size.width, privacy: .public),\(attrRect.size.height, privacy: .public)) live=\(gotLiveHostRect, privacy: .public) retry=\(isRetry, privacy: .public)")
        }
      }
      if gotLiveHostRect {
        recordLiveStartAnchor(inputPos)
        caretRetry.cancel()
        // B1: Refresh end rect immediately even when no ghost is visible yet so a late reply never overlaps preedit.
        if isComposing && !isSnappingPanelFromEndRect {
          let displayedForEnd = !preedit.isEmpty ? preedit : lastDisplayedPreedit
          if !displayedForEnd.isEmpty {
            isSnappingPanelFromEndRect = true
            _ = capturePreeditEndRect(displayedPreedit: displayedForEnd)
            isSnappingPanelFromEndRect = false
          }
        }
      } else {
        // On retry, avoid redundant redraw/flicker if the host still has no valid rect.
        if isRetry { return false }
        let ts = now()
        if let verified = verifiedStartAnchor, verified.isUsable(forClientID: currentClientID, now: ts) {
          inputPos = verified.rect
        } else if let prevEnd = verifiedEndAnchor, prevEnd.isUsable(forClientID: currentClientID, now: ts) {
          inputPos = prevEnd.rect
        } else {
          inputPos = .zero
        }
      }
      lastPanelRows = rows
      lastPanelLabels = labels
      lastPanelHighlighted = highlighted
      lastPanelPage = page
      lastPanelLastPage = lastPage
      lastPanelSize = size

      panel.position = inputPos
      if let liveEnd = verifiedEndAnchor,
         liveEnd.isUsable(forClientID: currentClientID, now: now()),
         gotLiveHostRect,
         abs(liveEnd.rect.minY - inputPos.minY) <= max(inputPos.height, 20) {
        panel.compositionEndRect = liveEnd.rect
      } else {
        panel.compositionEndRect = .zero
      }
      panel.inputController = self
      panel.update(rows: rows, labels: labels, highlighted: highlighted, page: page, last: lastPage, size: size)

      if !gotLiveHostRect && isComposing && isServerActive {
        let capturedClientID = currentClientID
        let capturedVersion = compositionVersion
        caretRetry.startIfNeeded(
          clientID: capturedClientID,
          compositionVersion: capturedVersion,
          isContextValid: { [weak self] in
            guard let self = self else { return false }
            return self.isServerActive && self.isComposing &&
              self.currentClientID == capturedClientID &&
              self.compositionVersion == capturedVersion &&
              !self.lastPanelRows.isEmpty
          },
          attemptQuery: { [weak self] in
            guard let self = self else { return true }
            let resolved = self.showPanel(
              rows: self.lastPanelRows,
              labels: self.lastPanelLabels,
              highlighted: self.lastPanelHighlighted,
              page: self.lastPanelPage,
              lastPage: self.lastPanelLastPage,
              size: self.lastPanelSize,
              isRetry: true
            )
            if resolved {
              let ghostPanel = NSApp.squirrelAppDelegate.ghostPanel
              if ghostPanel.hasSuggestion && ghostPanel.isComposingGhost && ghostPanel.owner === self {
                let endRect = self.capturePreeditEndRect(displayedPreedit: self.lastDisplayedPreedit.isEmpty ? self.preedit : self.lastDisplayedPreedit)
                if GhostPanel.isValidOnScreenAnchor(endRect), let panel = NSApp.squirrelAppDelegate.panel {
                  ghostPanel.relayout(
                    panelFrame: panel.isVisible ? panel.frame : nil,
                    panelFlippedAbove: panel.lastFlippedAbove,
                    protectedLineRect: panel.lastProtectedLineRect.height > 0 ? panel.lastProtectedLineRect : nil,
                    compositionEndRect: endRect,
                    compositionStartRect: !panel.isProvisionalAnchor ? panel.position : .zero,
                    visibleFrame: panel.lastVisibleFrame.width > 0 ? panel.lastVisibleFrame : nil
                  )
                }
              }
            }
            return resolved
          }
        )
      }
      return gotLiveHostRect
    }
    return false
  }

  func now() -> TimeInterval {
    ProcessInfo.processInfo.systemUptime
  }

  func computeClientID(from target: IMKTextInput?) -> String {
    guard let target else { return "" }
    let unique = clientIdentity.resolve(for: target) {
      target.uniqueClientIdentifierString()
    }
    return VerifiedCaretAnchor.makeClientID(bundleID: currentApp, uniqueID: unique)
  }

  /// Returns true when the current event must refresh or dismiss the existing panel.
  @discardableResult
  func syncClientIdentity(with target: IMKTextInput?, handlingEvent: Bool = false) -> Bool {
    var refreshPanel = false
    let previousApp = currentApp
    if let app = target?.bundleIdentifier(), currentApp != app {
      currentApp = app
      clientIdentity.reset()
      caretRetry.cancel()
      invalidateCaretAnchors()
      clearPanelSnapshot()
      NSApp.squirrelAppDelegate.panel?.clearProvisionalState()
      NSApp.squirrelAppDelegate.aiClient.didSwitchApp(to: app)
      updateAppOptions()
    }
    let nextClientID = computeClientID(from: target)
    let aiClient = NSApp.squirrelAppDelegate.aiClient
    let prevSharedClientID = aiClient.activeClientID(for: currentApp)
    if !nextClientID.isEmpty && (nextClientID != currentClientID || (!prevSharedClientID.isEmpty && prevSharedClientID != nextClientID)) {
      let hadPreviousClient = !currentClientID.isEmpty || (!prevSharedClientID.isEmpty && prevSharedClientID != nextClientID)
      currentClientID = nextClientID
      clientSessionEpoch &+= 1
      compositionVersion &+= 1
      lastCompositionStateKey = .empty
      clearRerankState()
      caretRetry.cancel()
      invalidateCaretAnchors()
      clearPanelSnapshot()
      if let panel = NSApp.squirrelAppDelegate.panel {
        if hadPreviousClient && panel.inputController === self {
          // Field isolation is immediate. Keep the Rime window on screen only
          // through this synchronous event so new rows can replace it in place.
          refreshPanel = handlingEvent && previousApp == currentApp && isComposing && panel.isVisible
          if refreshPanel {
            panel.clearProvisionalState()
          } else {
            panel.hide()
            panel.inputController = nil
          }
        } else {
          panel.clearProvisionalState()
        }
      }
      if hadPreviousClient {
        NSApp.squirrelAppDelegate.ghostPanel.hide()
        aiClient.didSwitchInputClient(app: currentApp, clientID: nextClientID, client: nil)
      } else {
        aiClient.recordActiveClientID(app: currentApp, clientID: nextClientID)
      }
    } else if !nextClientID.isEmpty && prevSharedClientID.isEmpty {
      aiClient.recordActiveClientID(app: currentApp, clientID: nextClientID)
    }
    return refreshPanel
  }

  func invalidateCaretAnchors() {
    verifiedStartAnchor = nil
    verifiedEndAnchor = nil
    pendingReplacementBaseAnchor = nil
    lastEstimationSourceAnchor = nil
  }

  func clearPanelSnapshot() {
    lastPanelRows = []
    lastPanelLabels = []
    lastPanelHighlighted = 0
    lastPanelPage = 0
    lastPanelLastPage = true
    lastPanelSize = 0
    lastDisplayedPreedit = ""
  }

  var usableCaretAnchorForReuse: VerifiedCaretAnchor? {
    let timestamp = now()
    if let end = verifiedEndAnchor, end.isUsable(forClientID: currentClientID, now: timestamp) {
      return end
    }
    if let start = verifiedStartAnchor, start.isUsable(forClientID: currentClientID, now: timestamp) {
      return start
    }
    return nil
  }

  var usableCaretAnchorForEstimation: VerifiedCaretAnchor? {
    let timestamp = now()
    if let end = verifiedEndAnchor, end.isUsableForEstimation(forClientID: currentClientID, now: timestamp) {
      return end
    }
    if let start = verifiedStartAnchor, start.isUsableForEstimation(forClientID: currentClientID, now: timestamp) {
      return start
    }
    return nil
  }

  func recordLiveStartAnchor(_ rect: NSRect) {
    guard !currentClientID.isEmpty,
          let screenFrame = VerifiedCaretAnchor.screenFrame(containing: rect) else { return }
    verifiedStartAnchor = VerifiedCaretAnchor(
      rect: rect,
      source: .liveHost,
      clientID: currentClientID,
      screenFrame: screenFrame,
      timestamp: now()
    )
  }

  func recordLiveEndAnchor(_ rect: NSRect) {
    guard !currentClientID.isEmpty,
          let screenFrame = VerifiedCaretAnchor.screenFrame(containing: rect) else { return }
    verifiedEndAnchor = VerifiedCaretAnchor(
      rect: rect,
      source: .liveHost,
      clientID: currentClientID,
      screenFrame: screenFrame,
      timestamp: now()
    )
  }

  func recordEstimatedEndAnchor(_ rect: NSRect) {
    // B2: Only create an estimated VerifiedCaretAnchor when backed by a real host-derived source anchor.
    guard !currentClientID.isEmpty,
          GhostPanel.isValidOnScreenAnchor(rect),
          let screenFrame = VerifiedCaretAnchor.screenFrame(containing: rect) else { return }
    let originSource = lastEstimationSourceAnchor ?? verifiedEndAnchor ?? verifiedStartAnchor
    lastEstimationSourceAnchor = nil
    guard let origin = originSource,
          origin.isUsableForEstimation(forClientID: currentClientID, now: now()) else {
      return
    }
    let timestamp = origin.timestamp
    let prevSteps: Int
    if case .estimated(let s) = origin.source {
      prevSteps = s
    } else {
      prevSteps = 0
    }
    verifiedEndAnchor = VerifiedCaretAnchor(
      rect: rect,
      source: .estimated(steps: prevSteps + 1),
      clientID: currentClientID,
      screenFrame: screenFrame,
      timestamp: timestamp
    )
  }

  func snapPanelFromLiveEndRectIfProvisional(liveEndRect: NSRect, displayedPreedit: String) {
    guard !isSnappingPanelFromEndRect,
          isServerActive, isComposing,
          !lastPanelRows.isEmpty,
          let panel = NSApp.squirrelAppDelegate.panel,
          panel.inputController === self,
          panel.isVisible,
          panel.isProvisionalAnchor else { return }
    isSnappingPanelFromEndRect = true
    defer { isSnappingPanelFromEndRect = false }
    let snapped = showPanel(
      rows: lastPanelRows,
      labels: lastPanelLabels,
      highlighted: lastPanelHighlighted,
      page: lastPanelPage,
      lastPage: lastPanelLastPage,
      size: lastPanelSize,
      isRetry: true
    )
    if !snapped {
      // Host returned live end rect while start rect remained empty: snap visible panel near live line (display-only).
      var approxStart = liveEndRect
      let minScreenX = VerifiedCaretAnchor.screenFrame(containing: liveEndRect)?.minX
        ?? (GhostPanel.screen(for: liveEndRect)?.frame.minX ?? -.greatestFiniteMagnitude)
      approxStart.origin.x = max(minScreenX, liveEndRect.origin.x - GhostPanel.measureTextWidth(displayedPreedit, fontSize: 16) - 6)
      panel.position = approxStart
      panel.compositionEndRect = liveEndRect
      panel.update(
        rows: lastPanelRows,
        labels: lastPanelLabels,
        highlighted: lastPanelHighlighted,
        page: lastPanelPage,
        last: lastPanelLastPage,
        size: lastPanelSize
      )
    }
  }
}
