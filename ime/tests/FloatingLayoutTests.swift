import AppKit

final class LayoutTestDelegate: NSObject, NSApplicationDelegate {
  let panel: BluePanel? = BluePanel()
  let ghostPanel = GhostPanel()
}

extension NSApplication {
  var squirrelAppDelegate: LayoutTestDelegate { delegate as! LayoutTestDelegate }
}

private var passed = 0
private var failed = 0

private func expect(_ condition: Bool, _ message: String, line: Int = #line) {
  if condition {
    passed += 1
  } else {
    failed += 1
    fputs("FAIL [FloatingLayoutTests:\(line)]: \(message)\n", stderr)
  }
}

private func makeRows(_ words: [String], page: Int = 0) -> [CandidateRow] {
  [CandidateRow(page: page, words: words)]
}

private func makeExpandedRows() -> [CandidateRow] {
  [
    CandidateRow(page: 0, words: ["吧", "把", "别", "不", "变", "被", "并", "比", "本"]),
    CandidateRow(page: 1, words: ["半", "步", "表", "帮", "报", "白", "百", "部", "便"]),
    CandidateRow(page: 2, words: ["办", "包", "保", "北", "标", "波", "布", "病", "播"])
  ]
}

private func pumpRunLoop(_ seconds: TimeInterval) {
  RunLoop.main.run(until: Date().addingTimeInterval(seconds))
}

@main
struct FloatingLayoutTestRunner {
  static func main() {
    let app = NSApplication.shared
    let delegate = LayoutTestDelegate()
    app.delegate = delegate
    let panel = delegate.panel!
    let ghost = delegate.ghostPanel
    let owner = NSObject()

    // Ensure at least one usable screen coordinate space exists in test env.
    let activeScreenFrame = NSScreen.screens.first?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
    let activeFullScreenFrame = NSScreen.screens.first?.frame ?? activeScreenFrame

    // =========================================================================
    // Scenario 1: Single-letter `b` frame-0 .zero -> frame-1 real rect snapping
    //             with AI both ON and OFF + cancellation on deactivateServer
    // =========================================================================
    do {
      final class ManualScheduler {
        var scheduled: [(delay: TimeInterval, work: DispatchWorkItem)] = []
        func schedule(delay: TimeInterval, block: @escaping () -> Void) -> DispatchWorkItem {
          let item = DispatchWorkItem(block: block)
          scheduled.append((delay, item))
          return item
        }
        func fireNext() -> Bool {
          while !scheduled.isEmpty {
            let entry = scheduled.removeFirst()
            if !entry.work.isCancelled {
              entry.work.perform()
              return true
            }
          }
          return false
        }
      }

      for aiEnabled in [true, false] {
        let sched = ManualScheduler()
        let retry = CaretRetryCoordinator(scheduleWork: sched.schedule)
        let clientID = VerifiedCaretAnchor.makeClientID(bundleID: "com.openai.codex", uniqueID: "field-right")
        let serverActive = true
        let composing = true
        let version: UInt64 = 1
        var hostStartRect: NSRect = .zero
        var verifiedStart: VerifiedCaretAnchor?
        var ghostRelayoutCount = 0
        let llmRequestCount = 0

        // Frame 0: host returns .zero -> BluePanel displays provisionally, retry scheduled regardless of aiEnabled.
        panel.position = .zero
        panel.update(rows: makeRows(["吧", "把", "别"]), labels: [], highlighted: 0, page: 0, last: false, size: 9)
        expect(panel.isProvisionalAnchor, "AI=\(aiEnabled): frame-0 .zero must mark BluePanel as provisional")
        expect(!panel.provisionalDisplayAnchor.equalTo(.zero), "AI=\(aiEnabled): provisional display anchor should be set for rendering")
        expect(verifiedStart == nil, "AI=\(aiEnabled): provisional fallback must NOT create VerifiedCaretAnchor")

        retry.startIfNeeded(
          clientID: clientID,
          compositionVersion: version,
          isContextValid: { serverActive && composing && version == 1 },
          attemptQuery: {
            if VerifiedCaretAnchor.isValidOnScreen(hostStartRect) {
              verifiedStart = VerifiedCaretAnchor(rect: hostStartRect, source: .liveHost, clientID: clientID,
                                                  screenFrame: activeFullScreenFrame, timestamp: 100)
              panel.position = hostStartRect
              panel.update(rows: makeRows(["吧", "把", "别"]), labels: [], highlighted: 0, page: 0, last: false, size: 9)
              ghostRelayoutCount += 1
              return true
            }
            return false
          }
        )
        expect(sched.scheduled.count == 1 && abs(sched.scheduled[0].delay - 0.016) < 0.0001,
               "AI=\(aiEnabled): first retry delay must be 16ms")

        // Frame 1 (16ms): host now reports real right-side Codex caret rect!
        hostStartRect = NSRect(x: activeScreenFrame.minX + activeScreenFrame.width * 0.72,
                               y: activeScreenFrame.minY + 260, width: 8, height: 20)
        expect(sched.fireNext(), "AI=\(aiEnabled): first retry should fire")
        expect(!panel.isProvisionalAnchor, "AI=\(aiEnabled): BluePanel must snap out of provisional mode")
        expect(abs(panel.frame.minX - hostStartRect.minX) < 1.0,
               "AI=\(aiEnabled): BluePanel must snap to real caret minX (\(hostStartRect.minX)), got \(panel.frame.minX)")
        let gapBelow = hostStartRect.minY - panel.frame.maxY
        expect(gapBelow >= 3.0 && gapBelow <= 5.0,
               "AI=\(aiEnabled): BluePanel must sit 3–5 pt below line, got \(gapBelow)")
        expect(verifiedStart?.source == .liveHost, "AI=\(aiEnabled): VerifiedCaretAnchor must be tagged .liveHost")
        expect(ghostRelayoutCount == 1 && llmRequestCount == 0,
               "AI=\(aiEnabled): retry must relayout without triggering extra LLM requests")
        expect(!retry.isActive, "AI=\(aiEnabled): retry must stop immediately after acquiring live rect")
        panel.hide()
      }

      // 1b: Exhausts strictly at 3 retries [16ms, 45ms, 100ms] when host stays .zero (no infinite polling)
      do {
        let sched = ManualScheduler()
        let retry = CaretRetryCoordinator(scheduleWork: sched.schedule)
        var attempts = 0
        var delaysSeen: [TimeInterval] = []
        retry.startIfNeeded(clientID: "app::f1", compositionVersion: 2, isContextValid: { true }, attemptQuery: {
          attempts += 1
          return false
        })
        while let first = sched.scheduled.first {
          delaysSeen.append(first.delay)
          _ = sched.fireNext()
        }
        expect(attempts == 4, "Bounded retry must stop after exactly 4 attempts, got \(attempts)")
        expect(delaysSeen.count == 4 &&
               abs(delaysSeen[0] - 0.016) < 0.0001 &&
               abs(delaysSeen[1] - 0.045) < 0.0001 &&
               abs(delaysSeen[2] - 0.100) < 0.0001 &&
               abs(delaysSeen[3] - 0.180) < 0.0001,
               "Retry delays must be [16ms, 45ms, 100ms, 180ms], got \(delaysSeen)")
      }

      // 1c: Cancel before retry fires on deactivateServer / commitComposition / clientID or version change
      do {
        let sched = ManualScheduler()
        let retry = CaretRetryCoordinator(scheduleWork: sched.schedule)
        var hostQueriedAfterDeactivate = false
        var isServerActive = true
        retry.startIfNeeded(clientID: "com.openai.codex::f1", compositionVersion: 7,
                            isContextValid: { isServerActive },
                            attemptQuery: {
                              hostQueriedAfterDeactivate = true
                              return true
                            })
        isServerActive = false
        retry.cancel()
        _ = sched.fireNext()
        expect(!hostQueriedAfterDeactivate, "Deactivated server must NEVER be queried by pending retry")
        expect(!retry.isActive, "Retry must be inactive after cancel")

        // Context invalidation without explicit cancel (e.g. compositionVersion mismatch)
        var liveVersion: UInt64 = 7
        var queriedStaleVersion = false
        retry.startIfNeeded(clientID: "com.openai.codex::f1", compositionVersion: 7,
                            isContextValid: { liveVersion == 7 },
                            attemptQuery: {
                              queriedStaleVersion = true
                              return true
                            })
        liveVersion = 8
        _ = sched.fireNext()
        expect(!queriedStaleVersion, "Stale compositionVersion must abort retry without querying host")
      }
    }

    // =========================================================================
    // Scenario 2: End-of-line 4–6 pt gap & Mid-sentence above-line placement
    // =========================================================================
    do {
      let bounds = NSRect(x: 0, y: 0, width: 1440, height: 900)
      let startRect = NSRect(x: 300, y: 400, width: 8, height: 20)
      let endRect = NSRect(x: 342, y: 400, width: 0, height: 20)
      let panelSize = NSSize(width: 420, height: 34)
      let ghostSize = NSSize(width: 180, height: 22)

      let eol = FloatingLayoutCoordinator.computeLayout(FloatingLayoutRequest(
        visibleFrame: bounds,
        compositionStartRect: startRect,
        compositionEndRect: endRect,
        panelSize: panelSize,
        ghostDesiredSize: ghostSize,
        hasInlineSuffix: false
      ))
      expect(eol.panelFrame != nil && eol.ghostFrame != nil, "EOL layout must place both panel and ghost")
      if let pf = eol.panelFrame, let gf = eol.ghostFrame {
        let panelGap = startRect.minY - pf.maxY
        let ghostGap = gf.minX - endRect.maxX
        expect(panelGap >= 3.0 && panelGap <= 5.0, "EOL panel must sit 3–5 pt below line, got \(panelGap)")
        expect(ghostGap >= 4.0 && ghostGap <= 6.0, "EOL ghost must sit 4–6 pt right of compositionEndRect.maxX, got \(ghostGap)")
        expect(!gf.intersects(pf), "EOL ghost and panel must not intersect")
        expect(!gf.intersects(eol.protectedLineRect), "EOL ghost must not intersect protected preedit line")
      }

      // Mid-sentence: ghost sits 3–4 pt above line so right-hand inline suffix text stays visible!
      let mid = FloatingLayoutCoordinator.computeLayout(FloatingLayoutRequest(
        visibleFrame: bounds,
        compositionStartRect: startRect,
        compositionEndRect: endRect,
        panelSize: panelSize,
        ghostDesiredSize: ghostSize,
        hasInlineSuffix: true
      ))
      expect(mid.panelFrame != nil && mid.ghostFrame != nil, "Mid-sentence layout must place both panel and ghost")
      if let pf = mid.panelFrame, let gf = mid.ghostFrame {
        let aboveGap = gf.minY - endRect.maxY
        expect(aboveGap >= 3.0 && aboveGap <= 4.0, "Mid-sentence ghost must sit 3–4 pt above line, got \(aboveGap)")
        expect(!gf.intersects(pf), "Mid-sentence ghost and panel must not intersect")
        expect(!gf.intersects(mid.protectedLineRect), "Mid-sentence ghost must not overlap text line")
        expect(gf.minY > endRect.maxY, "Mid-sentence ghost must not occlude right-hand text on line")
      }

      // Mid-sentence near bottom edge where BluePanel flips ABOVE the line:
      let bottomStart = NSRect(x: 300, y: 12, width: 8, height: 20)
      let bottomEnd = NSRect(x: 340, y: 12, width: 0, height: 20)
      let flippedMid = FloatingLayoutCoordinator.computeLayout(FloatingLayoutRequest(
        visibleFrame: bounds,
        compositionStartRect: bottomStart,
        compositionEndRect: bottomEnd,
        panelSize: panelSize,
        ghostDesiredSize: ghostSize,
        hasInlineSuffix: true
      ))
      expect(flippedMid.panelFlippedAbove, "Bottom-edge BluePanel must flip above the line")
      if let pf = flippedMid.panelFrame, let gf = flippedMid.ghostFrame {
        expect(!gf.intersects(pf), "Flipped mid-sentence ghost must not intersect BluePanel")
        expect(!gf.intersects(flippedMid.protectedLineRect), "Flipped mid-sentence ghost must not intersect protected line")
        expect(bounds.contains(gf) && bounds.contains(pf), "Both windows must stay inside visibleFrame")
      }
    }

    // =========================================================================
    // Scenario 3: BluePanel resize/expand/flip/rerank dynamically re-layouts
    //             visible GhostPanel with zero intersection (no LLM call)
    // =========================================================================
    do {
      var relayoutCalls = 0
      panel.onFrameUpdated = { updatedPanel in
        if ghost.hasSuggestion {
          relayoutCalls += 1
          ghost.relayout(
            panelFrame: updatedPanel.isVisible ? updatedPanel.frame : nil,
            panelFlippedAbove: updatedPanel.lastFlippedAbove,
            protectedLineRect: updatedPanel.lastProtectedLineRect.height > 0 ? updatedPanel.lastProtectedLineRect : nil,
            compositionStartRect: !updatedPanel.isProvisionalAnchor ? updatedPanel.position : .zero,
            visibleFrame: updatedPanel.lastVisibleFrame.width > 0 ? updatedPanel.lastVisibleFrame : nil
          )
        }
      }

      let caretStart = NSRect(x: activeScreenFrame.minX + 220, y: activeScreenFrame.minY + 18, width: 8, height: 20)
      let caretEnd = NSRect(x: activeScreenFrame.minX + 265, y: activeScreenFrame.minY + 18, width: 0, height: 20)
      panel.position = caretStart
      panel.compositionEndRect = caretEnd
      // 1-row panel near bottom edge -> flips above line
      panel.update(rows: makeRows(["拼音", "频因", "品因"]), labels: [], highlighted: 0, page: 0, last: false, size: 9)
      expect(panel.lastFlippedAbove, "Near-bottom panel must flip above line")

      ghost.show(text: "这是一个很长的联想续写测试句", firstWord: "这是", anchor: caretEnd, owner: owner,
                 ownerApp: "com.test.app", isComposingGhost: true, hasInlineSuffix: true, compositionVersion: 1,
                 compositionStartRect: caretStart)
      expect(ghost.hasSuggestion, "GhostPanel must be visible")
      expect(!ghost.frame.intersects(panel.frame), "Initial flipped ghost must not overlap panel")
      expect(!ghost.frame.intersects(panel.lastProtectedLineRect), "Initial flipped ghost must not overlap preedit line")

      // Expand to 3 rows (paging / expand) -> BluePanel grows taller upward!
      panel.update(rows: makeExpandedRows(), labels: [], highlighted: 2, page: 1, last: false, size: 9)
      expect(relayoutCalls >= 1, "BluePanel.update must synchronously trigger GhostPanel relayout")
      expect(!ghost.hasSuggestion || !ghost.frame.intersects(panel.frame),
             "Expanded 3-row panel must never intersect visible GhostPanel (ghost=\(ghost.frame), panel=\(panel.frame))")
      expect(!ghost.hasSuggestion || !ghost.frame.intersects(panel.lastProtectedLineRect),
             "Expanded 3-row panel relayout must never let GhostPanel overlap preedit line")

      // Rerank simulation (word lengths change drastically, panel widens)
      let widened = ["非常长的第一候选词示例", "第二个很长的同音词", "第三个候选项", "第四个", "第五个"]
      panel.update(rows: makeRows(widened), labels: [], highlighted: 1, page: 0, last: false, size: 9)
      expect(!ghost.hasSuggestion || !ghost.frame.intersects(panel.frame),
             "Rerank-widened panel must never intersect visible GhostPanel")
      expect(!ghost.hasSuggestion || !ghost.frame.intersects(panel.lastProtectedLineRect),
             "Rerank-widened panel must never overlap preedit line")

      // Collapse back to 1 row
      panel.update(rows: makeRows(["拼", "品"]), labels: [], highlighted: 0, page: 0, last: true, size: 9)
      expect(!ghost.hasSuggestion || !ghost.frame.intersects(panel.frame),
             "Collapsed panel must never intersect visible GhostPanel")

      panel.onFrameUpdated = nil
      ghost.hide()
      panel.hide()
    }

    // =========================================================================
    // Scenario 4: Right-edge truncation (>= 88pt), relocation (< 88pt), and
    //             suppression when no non-overlapping slot fits in visibleFrame
    // =========================================================================
    do {
      let bounds = NSRect(x: 0, y: 0, width: 1440, height: 900)
      let panelSize = NSSize(width: 300, height: 34)
      let ghostSize = NSSize(width: 240, height: 22)

      // 4a: 130 pt available on right (>= 88 pt) -> keep inline right slot, shrink maxAllowedWidth, NEVER shift left over preedit!
      let start4a = NSRect(x: 1240, y: 400, width: 8, height: 20)
      let end4a = NSRect(x: 1305, y: 400, width: 0, height: 20)
      let res4a = FloatingLayoutCoordinator.computeLayout(FloatingLayoutRequest(
        visibleFrame: bounds,
        compositionStartRect: start4a,
        compositionEndRect: end4a,
        panelSize: panelSize,
        ghostDesiredSize: ghostSize,
        hasInlineSuffix: false
      ))
      expect(res4a.ghostFrame != nil, "Right-edge with 130pt available must keep ghost visible")
      if let gf = res4a.ghostFrame, let maxW = res4a.ghostMaxAllowedWidth {
        expect(gf.minX >= end4a.maxX + 4.0, "Right-edge truncation must stay right of endRect (minX=\(gf.minX), end=\(end4a.maxX))")
        expect(gf.maxX <= bounds.maxX + 0.5, "Truncated ghost must stay inside visibleFrame.maxX")
        expect(maxW <= bounds.maxX - end4a.maxX && maxW >= 88, "maxAllowedWidth must shrink to availRight (got \(maxW))")
        expect(!gf.intersects(res4a.protectedLineRect), "Truncated ghost must NEVER overlap preedit line")
        expect(res4a.panelFrame.map { !gf.intersects($0) } ?? true, "Truncated ghost must not intersect panel")
      }

      // 4b: Real GhostPanel truncation near right edge actually shrinks pill width <= availRight
      let realEnd = NSRect(x: activeScreenFrame.maxX - 135, y: activeScreenFrame.midY, width: 0, height: 20)
      let realStart = NSRect(x: realEnd.minX - 60, y: realEnd.minY, width: 8, height: 20)
      ghost.show(text: "这是一段非常非常长的测试续写建议文字用于在右边缘触发截断效果", firstWord: "这是",
                 anchor: realEnd, owner: owner, ownerApp: "com.test.app", isComposingGhost: false,
                 hasInlineSuffix: false, compositionStartRect: realStart, visibleFrameOverride: activeScreenFrame)
      expect(ghost.hasSuggestion, "Real GhostPanel with 130pt on right should stay visible and truncate")
      expect(ghost.frame.minX >= realEnd.maxX + 4.0, "Real truncated GhostPanel must NOT shift left over preedit")
      expect(ghost.frame.maxX <= activeScreenFrame.maxX + 0.5, "Real truncated GhostPanel must fit inside visibleFrame")
      expect(!ghost.frame.intersects(ghost.currentProtectedLineRect), "Real truncated GhostPanel must not overlap protectedLineRect")
      ghost.hide()

      // 4c: Only 40 pt available on right (< 88 pt) -> relocate above line (NOT shifted left over preedit!)
      let start4c = NSRect(x: 1350, y: 400, width: 8, height: 20)
      let end4c = NSRect(x: 1395, y: 400, width: 0, height: 20)
      let res4c = FloatingLayoutCoordinator.computeLayout(FloatingLayoutRequest(
        visibleFrame: bounds,
        compositionStartRect: start4c,
        compositionEndRect: end4c,
        panelSize: panelSize,
        ghostDesiredSize: ghostSize,
        hasInlineSuffix: false
      ))
      expect(res4c.ghostFrame != nil, "Right-edge < 88pt should relocate vertically")
      if let gf = res4c.ghostFrame {
        expect(gf.minY > res4c.protectedLineRect.maxY, "Relocated ghost should sit above protectedLineRect (gf=\(gf), line=\(res4c.protectedLineRect))")
        expect(!gf.intersects(res4c.protectedLineRect), "Relocated ghost must NOT overlap preedit text")
        expect(res4c.panelFrame.map { !gf.intersects($0) } ?? true, "Relocated ghost must not intersect panel")
        expect(bounds.contains(gf), "Relocated ghost must fit inside visibleFrame")
      }

      // 4d: Tiny screen where NO non-overlapping slot fits -> suppress GhostPanel (nil)!
      let tinyBounds = NSRect(x: 0, y: 0, width: 220, height: 60)
      let tinyStart = NSRect(x: 10, y: 36, width: 8, height: 20)
      let tinyEnd = NSRect(x: 190, y: 36, width: 0, height: 20)
      let res4d = FloatingLayoutCoordinator.computeLayout(FloatingLayoutRequest(
        visibleFrame: tinyBounds,
        compositionStartRect: tinyStart,
        compositionEndRect: tinyEnd,
        panelSize: NSSize(width: 210, height: 34),
        ghostDesiredSize: NSSize(width: 150, height: 22),
        hasInlineSuffix: false
      ))
      expect(res4d.panelFrame != nil, "BluePanel must always win priority #1 even in tiny bounds")
      expect(res4d.ghostFrame == nil, "GhostPanel must be suppressed when no non-overlapping slot fits")
    }

    // =========================================================================
    // Scenario 5: Provisional mouse anchor never pollutes VerifiedCaretAnchor;
    //             same-app field switch, staleness, newline, and multi-screen
    // =========================================================================
    do {
      let screenA = NSRect(x: 0, y: 0, width: 1440, height: 900)
      let screenB = NSRect(x: 1440, y: 0, width: 1920, height: 1080)
      let screens = [screenA, screenB]

      let field1 = VerifiedCaretAnchor.makeClientID(bundleID: "com.openai.codex", uniqueID: "input-box-1")
      let field2 = VerifiedCaretAnchor.makeClientID(bundleID: "com.openai.codex", uniqueID: "input-box-2")
      expect(field1 != field2, "Same-app different uniqueClientIdentifierString must produce distinct clientIDs")

      let live = VerifiedCaretAnchor(
        rect: NSRect(x: 800, y: 300, width: 8, height: 20),
        source: .liveHost,
        clientID: field1,
        screenFrame: screenA,
        timestamp: 10.0
      )

      // Valid on same field, same screen, fresh timestamp
      expect(live.isUsable(forClientID: field1, now: 10.5, screens: screens), "Fresh live anchor on same field must be usable")
      expect(live.isUsableForEstimation(forClientID: field1, now: 11.5, screens: screens), "1.5s old live anchor must be usable for estimation")

      // Rejected on same-app input-field switch!
      expect(!live.isUsable(forClientID: field2, now: 10.1, screens: screens),
             "Switching input boxes within the SAME app must invalidate cached anchor")

      // Estimation expires strictly at > 2.5s even after intermediate shifts!
      let shift1 = live.estimatedShiftRight(by: 32, forClientID: field1, now: 11.0, screens: screens)
      expect(shift1 != nil && shift1!.source == .estimated(steps: 1), "Shift 1 must tag source .estimated(steps: 1)")
      expect(shift1!.timestamp == 10.0, "Estimated anchor must preserve original live-host timestamp")
      expect(shift1!.estimatedShiftRight(by: 16, forClientID: field1, now: 12.6, screens: screens) == nil,
             "Estimation MUST be rejected after > 2.5s from original live rect")

      // Reuse without live rect expires strictly at > 10s
      expect(live.isUsable(forClientID: field1, now: 19.9, screens: screens), "9.9s old anchor still reusable")
      expect(!live.isUsable(forClientID: field1, now: 20.1, screens: screens), "> 10s old anchor MUST be rejected")

      // Multi-screen mismatch rejected (anchor claimed screenB while rect is on screenA, or shift crosses screens)
      let wrongScreen = VerifiedCaretAnchor(rect: live.rect, source: .liveHost, clientID: field1,
                                            screenFrame: screenB, timestamp: 10.0)
      expect(!wrongScreen.isUsable(forClientID: field1, now: 10.5, screens: screens),
             "Anchor whose screenFrame disagrees with current screen must be rejected")
      let nearBoundary = VerifiedCaretAnchor(rect: NSRect(x: 1430, y: 300, width: 0, height: 20),
                                             source: .liveHost, clientID: field1, screenFrame: screenA, timestamp: 10.0)
      expect(nearBoundary.estimatedShiftRight(by: 40, forClientID: field1, now: 10.5, screens: screens) == nil,
             "Width estimation crossing onto another screen must be rejected")

      // Provisional mouse fallback in BluePanel must remain display-only
      panel.position = .zero
      panel.update(rows: makeRows(["吧", "把"]), labels: [], highlighted: 0, page: 0, last: true, size: 9)
      expect(panel.isProvisionalAnchor, "Zero position must trigger provisional mouse fallback")
      expect(panel.provisionalDisplayAnchor != .zero, "provisionalDisplayAnchor should hold display-only location")
      panel.hide()
      expect(panel.provisionalDisplayAnchor == .zero && panel.isProvisionalAnchor,
             "hide() must clear provisional display state")
    }

    // =========================================================================
    // Red-team regressions: U2 (rerank vs retry), U3 (negative-origin monitor),
    //                       U4 (layout-suppressed ghost restore), U5 (anonymous host ID)
    // =========================================================================
    do {
      // U2: async /rerank bumps compositionVersion V1->V2 while provisional:
      // retry MUST re-arm under V2 and preserve reranked rows instead of reverting to stale rows.
      final class ManualScheduler {
        var scheduled: [(delay: TimeInterval, work: DispatchWorkItem)] = []
        func schedule(delay: TimeInterval, block: @escaping () -> Void) -> DispatchWorkItem {
          let item = DispatchWorkItem(block: block)
          scheduled.append((delay, item))
          return item
        }
        func fireNext() -> Bool {
          while !scheduled.isEmpty {
            let entry = scheduled.removeFirst()
            if !entry.work.isCancelled {
              entry.work.perform()
              return true
            }
          }
          return false
        }
      }
      let sched = ManualScheduler()
      let retry = CaretRetryCoordinator(scheduleWork: sched.schedule)
      var liveVersion: UInt64 = 1
      var lastRows = ["吧", "把", "别"]
      var snappedRows: [String] = []
      retry.startIfNeeded(
        clientID: "com.openai.codex::f1",
        compositionVersion: liveVersion,
        isContextValid: { liveVersion == 1 },
        attemptQuery: { false }
      )
      // Simulate async /rerank arriving before frame-1 retry: bumps version 1->2, updates lastRows, re-arms retry.
      liveVersion = 2
      lastRows = ["把", "吧", "别"]
      retry.startIfNeeded(
        clientID: "com.openai.codex::f1",
        compositionVersion: liveVersion,
        isContextValid: { liveVersion == 2 },
        attemptQuery: {
          snappedRows = lastRows
          return true
        }
      )
      expect(retry.targetCompositionVersion == 2 && retry.isActive, "U2: retry must re-arm under bumped compositionVersion=2")
      expect(sched.fireNext(), "U2: re-armed retry should fire")
      expect(snappedRows == ["把", "吧", "别"], "U2: retry must snap with reranked rows, got \(snappedRows)")

      // U3: External monitor left of primary (negative frame.minX = -1920)
      let leftScreen = NSRect(x: -1920, y: 0, width: 1920, height: 1080)
      let primaryScreen = NSRect(x: 0, y: 0, width: 1440, height: 900)
      let multiScreens = [leftScreen, primaryScreen]
      let leftCaret = VerifiedCaretAnchor(
        rect: NSRect(x: -800, y: 300, width: 8, height: 20),
        source: .liveHost,
        clientID: "com.test.app::left",
        screenFrame: leftScreen,
        timestamp: 5.0
      )
      let shiftedLeft = leftCaret.estimatedShiftLeft(by: 30, forClientID: "com.test.app::left", now: 5.5, screens: multiScreens)
      expect(shiftedLeft != nil && abs(shiftedLeft!.rect.origin.x - (-830)) < 0.01,
             "U3: left-shift on negative-origin monitor must yield -830, got \(String(describing: shiftedLeft?.rect.origin.x))")
      let clampedEdge = leftCaret.estimatedShiftLeft(by: 5000, forClientID: "com.test.app::left", now: 5.5, screens: multiScreens)
      expect(clampedEdge != nil && abs(clampedEdge!.rect.origin.x - (-1920)) < 0.01,
             "U3: left-shift beyond monitor edge must clamp to -1920 (never 0), got \(String(describing: clampedEdge?.rect.origin.x))")
      let leftLayout = FloatingLayoutCoordinator.computeLayout(FloatingLayoutRequest(
        visibleFrame: leftScreen,
        compositionStartRect: NSRect(x: -800, y: 300, width: 8, height: 20),
        compositionEndRect: NSRect(x: -750, y: 300, width: 0, height: 20),
        panelSize: NSSize(width: 300, height: 34),
        ghostDesiredSize: NSSize(width: 180, height: 22),
        hasInlineSuffix: false
      ))
      if let pf = leftLayout.panelFrame, let gf = leftLayout.ghostFrame {
        expect(leftScreen.contains(pf) && leftScreen.contains(gf) && !pf.intersects(gf),
               "U3: negative-origin monitor layout must keep both panels inside leftScreen without overlap")
      } else {
        expect(false, "U3: negative-origin monitor layout should place both panels")
      }

      // U4: Layout-suppressed GhostPanel preserves metadata & restores automatically when space opens up
      let tiny = NSRect(x: 0, y: 0, width: 220, height: 60)
      let tinyPanel = NSRect(x: 5, y: 2, width: 210, height: 34)
      let tinyEnd = NSRect(x: 190, y: 38, width: 0, height: 20)
      let tinyStart = NSRect(x: 10, y: 38, width: 8, height: 20)
      ghost.show(text: "完整保留联想文字", firstWord: "完整", anchor: tinyEnd, owner: owner,
                 ownerApp: "com.test.u4", isComposingGhost: true, matchedHead: "完",
                 hasInlineSuffix: false, compositionVersion: 42,
                 compositionStartRect: tinyStart, panelFrameOverride: tinyPanel,
                 panelFlippedAboveOverride: false, visibleFrameOverride: tiny)
      expect(!ghost.isVisible && ghost.isLayoutSuppressed, "U4: constrained layout must suppress GhostPanel without destroying it")
      expect(!ghost.hasSuggestion, "U4: suppressed ghost must report hasSuggestion == false (no blind Tab accept)")
      expect(ghost.canRelayout, "U4: suppressed ghost must report canRelayout == true")
      expect(ghost.currentText == "完整保留联想文字" && ghost.currentFirstWord == "完整" &&
             ghost.matchedHead == "完" && ghost.compositionVersion == 42 && ghost.owner === owner &&
             ghost.ownerApp == "com.test.u4",
             "U4: suppression must preserve all ghost metadata")
      ghost.relayout(panelFrame: NSRect(x: 300, y: 360, width: 300, height: 34),
                     panelFlippedAbove: false,
                     protectedLineRect: FloatingLayoutCoordinator.protectedLineRect(start: NSRect(x: 300, y: 400, width: 8, height: 20),
                                                                                  end: NSRect(x: 340, y: 400, width: 0, height: 20)),
                     compositionEndRect: NSRect(x: 340, y: 400, width: 0, height: 20),
                     compositionStartRect: NSRect(x: 300, y: 400, width: 8, height: 20),
                     visibleFrame: NSRect(x: 0, y: 0, width: 1440, height: 900))
      expect(ghost.isVisible && !ghost.isLayoutSuppressed && ghost.hasSuggestion,
             "U4: relayout with ample room must restore suppressed GhostPanel")
      expect(ghost.currentText == "完整保留联想文字" && ghost.compositionVersion == 42,
             "U4: restored GhostPanel must retain original text and compositionVersion")
      ghost.hide()
      expect(!ghost.isLayoutSuppressed && !ghost.canRelayout && ghost.currentText.isEmpty,
             "U4: explicit hide() must clear suppression flag and all metadata")

      // U5: Anonymous host fallback ID never produces empty clientID
      let anon1 = VerifiedCaretAnchor.makeClientID(bundleID: "UnknownApp1", uniqueID: "7f00001")
      let anon2 = VerifiedCaretAnchor.makeClientID(bundleID: "UnknownApp1", uniqueID: "7f00002")
      expect(!anon1.isEmpty && anon1 != anon2, "U5: anonymous host clientID must be non-empty and instance-distinct")
      let anonAnchor = VerifiedCaretAnchor(rect: NSRect(x: 200, y: 200, width: 8, height: 20),
                                           source: .liveHost, clientID: anon1,
                                           screenFrame: primaryScreen, timestamp: 1.0)
      expect(anonAnchor.isUsable(forClientID: anon1, now: 1.5, screens: [primaryScreen]),
             "U5: anonymous host anchor must be usable for same client instance")
      expect(!anonAnchor.isUsable(forClientID: anon2, now: 1.5, screens: [primaryScreen]),
             "U5: anonymous host anchor must NOT leak to a different client instance")

      // Live host zero-height window-corner rejection (Electron/Antigravity (0, 33, 0, 0) / (0, 949, 0, 0))
      expect(!VerifiedCaretAnchor.isValidLiveHostRect(NSRect(x: 0, y: 33, width: 0, height: 0), screens: [primaryScreen]),
             "Zero-height (0, 33, 0, 0) must be rejected as live host rect")
      expect(!VerifiedCaretAnchor.isValidLiveHostRect(NSRect(x: 0, y: 949, width: 0, height: 0), screens: [primaryScreen]),
             "Zero-height (0, 949, 0, 0) must be rejected as live host rect")
      expect(!VerifiedCaretAnchor.isValidLiveHostRect(NSRect(x: 480, y: 140, width: 12, height: 0), screens: [primaryScreen]),
             "Zero-height line rect must be rejected as live host rect")
      expect(!VerifiedCaretAnchor.isValidLiveHostRect(NSRect(x: 480, y: 140, width: 12, height: 2), screens: [primaryScreen]),
             "Sub-4pt line rect must be rejected as live host rect")
      expect(VerifiedCaretAnchor.isValidLiveHostRect(NSRect(x: 480, y: 140, width: 12, height: 22), screens: [primaryScreen]),
             "Normal glyph line rect (12x22) must be accepted as live host rect")
      expect(VerifiedCaretAnchor.isValidLiveHostRect(NSRect(x: 480, y: 140, width: 0, height: 18), screens: [primaryScreen]),
             "Normal I-beam caret rect (0x18) must be accepted as live host rect")

      // Retry schedule has 4 bounded steps [16ms, 45ms, 100ms, 180ms] and snaps when bogus (0,33,0,0) transitions to real rect
      expect(CaretRetryCoordinator.defaultDelays == [0.016, 0.045, 0.100, 0.180],
             "CaretRetryCoordinator.defaultDelays must be [0.016, 0.045, 0.100, 0.180]")
      var scheduledCallbacks: [(TimeInterval, () -> Void)] = []
      let retryZeroHeight = CaretRetryCoordinator(scheduleWork: { delay, block in
        let item = DispatchWorkItem {}
        scheduledCallbacks.append((delay, block))
        return item
      })
      let hostSequence: [NSRect] = [
        NSRect(x: 0, y: 33, width: 0, height: 0),
        NSRect(x: 480, y: 140, width: 12, height: 22)
      ]
      var seqIdx = 0
      var snappedRect: NSRect = .zero
      let frame0Live = VerifiedCaretAnchor.isValidLiveHostRect(hostSequence[seqIdx], screens: [primaryScreen])
      expect(!frame0Live, "Frame 0 bogus (0,33,0,0) must arm retry instead of caching")
      retryZeroHeight.startIfNeeded(clientID: "com.google.antigravity::1", compositionVersion: 1, isContextValid: { true }) {
        seqIdx += 1
        let candidate = hostSequence[min(seqIdx, hostSequence.count - 1)]
        if VerifiedCaretAnchor.isValidLiveHostRect(candidate, screens: [primaryScreen]) {
          snappedRect = candidate
          return true
        }
        return false
      }
      expect(scheduledCallbacks.count == 1 && abs(scheduledCallbacks[0].0 - 0.016) < 0.0001,
             "First retry must schedule at 16ms")
      scheduledCallbacks[0].1()
      expect(snappedRect == NSRect(x: 480, y: 140, width: 12, height: 22) && !retryZeroHeight.isActive,
             "16ms retry must snap to real (480, 140, 12, 22) and cancel retry")

      // Post-commit word-to-word continuity: verifiedEndAnchor remains usable when verifiedStartAnchor is nil
      let postCommitEnd = VerifiedCaretAnchor(rect: NSRect(x: 520, y: 140, width: 0, height: 22),
                                              source: .estimated(steps: 1),
                                              clientID: "com.google.antigravity::1",
                                              screenFrame: primaryScreen, timestamp: 10.0)
      let startCandidate: VerifiedCaretAnchor? = nil
      let fallbackPicked = (startCandidate?.isUsable(forClientID: "com.google.antigravity::1", now: 10.3, screens: [primaryScreen]) == true ? startCandidate : nil)
        ?? (postCommitEnd.isUsable(forClientID: "com.google.antigravity::1", now: 10.3, screens: [primaryScreen]) ? postCommitEnd : nil)
      expect(fallbackPicked?.rect == NSRect(x: 520, y: 140, width: 0, height: 22),
             "Frame 0 after commit must reuse usable verifiedEndAnchor when verifiedStartAnchor is nil")

      // D1: Negative raw size.height / size.width MUST be rejected (never fooled by CoreGraphics abs-normalized .height/.width)
      expect(!VerifiedCaretAnchor.isValidLiveHostRect(NSRect(x: 200, y: 300, width: 12, height: -14), screens: [primaryScreen]),
             "D1: negative raw size.height (-14) must be rejected")
      expect(!VerifiedCaretAnchor.isValidLiveHostRect(NSRect(x: 200, y: 300, width: -5, height: 18), screens: [primaryScreen]),
             "D1: negative raw size.width (-5) must be rejected")
      expect(!VerifiedCaretAnchor.isValidOnScreen(NSRect(x: 200, y: 300, width: 12, height: -14), screens: [primaryScreen]),
             "D1: isValidOnScreen must reject negative raw size.height")

      // C1.1: Wrapped multi-line preedit places EOL ghost 5 pt after end.maxX (not start.maxX)
      let wrapStart = NSRect(x: 1100, y: 440, width: 8, height: 20)
      let wrapEnd = NSRect(x: 160, y: 416, width: 0, height: 20)
      let wrapResult = FloatingLayoutCoordinator.computeLayout(FloatingLayoutRequest(
        visibleFrame: primaryScreen,
        compositionStartRect: wrapStart,
        compositionEndRect: wrapEnd,
        panelSize: NSSize(width: 460, height: 34),
        ghostDesiredSize: NSSize(width: 196, height: 24)
      ))
      if let gf = wrapResult.ghostFrame {
        expect(abs(gf.minX - (wrapEnd.maxX + 5)) < 0.5,
               "C1.1: wrapped multi-line ghost must be 5 pt right of end.maxX, got dx=\(gf.minX - wrapEnd.maxX)")
      } else {
        expect(false, "C1.1: wrapped multi-line ghost should have a valid slot after end.maxX")
      }

      // C1.2: Exact screen match beats 2 pt edge tolerance on adjacent screens
      let adjScreen = NSRect(x: 1440, y: 0, width: 1440, height: 900)
      let boundaryAnchor = NSRect(x: 1441, y: 255, width: 8, height: 18)
      let pickedScreen = VerifiedCaretAnchor.screenFrame(containing: boundaryAnchor, screens: [primaryScreen, adjScreen])
      expect(pickedScreen == adjScreen,
             "C1.2: anchor at x=1441 must pick adjacent screen (minX=1440), got \(String(describing: pickedScreen?.minX))")

      // D2: Short viewport compacts multi-row panel height to avoid covering protected text line
      let shortResult = FloatingLayoutCoordinator.computeLayout(FloatingLayoutRequest(
        visibleFrame: NSRect(x: 0, y: 0, width: 320, height: 110),
        compositionStartRect: NSRect(x: 100, y: 42, width: 8, height: 20),
        compositionEndRect: NSRect(x: 150, y: 42, width: 0, height: 20),
        panelSize: NSSize(width: 310, height: 94),
        ghostDesiredSize: NSSize(width: 196, height: 24)
      ))
      expect(shortResult.panelFrame != nil && !shortResult.panelFrame!.intersects(shortResult.protectedLineRect),
             "D2: compacted panel in short 320x110 viewport must NOT cover protected line (panel=\(String(describing: shortResult.panelFrame)) line=\(shortResult.protectedLineRect))")

      // B3: GhostPanel stores ownerClientID and clears it on hide()
      ghost.show(text: "归属测试建议", firstWord: "归属", anchor: NSRect(x: 400, y: 400, width: 0, height: 20),
                 owner: owner, ownerApp: "com.test.b3", ownerClientID: "com.test.b3::fieldA",
                 isComposingGhost: false, visibleFrameOverride: primaryScreen)
      expect(ghost.ownerClientID == "com.test.b3::fieldA", "B3: GhostPanel must record ownerClientID")
      ghost.hide()
      expect(ghost.ownerClientID.isEmpty, "B3: GhostPanel.hide() must clear ownerClientID")
    }

    // Smoke runloop drain to verify no stray timers crash
    pumpRunLoop(0.01)

    print("FloatingLayoutTests: \(passed) passed, \(failed) failed")
    exit(failed == 0 ? 0 : 1)
  }
}
