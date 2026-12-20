import AppKit

/// Provenance of a verified host-derived caret anchor.
/// Provisional mouse fallback positions are display-only and MUST NEVER be represented here.
enum CaretAnchorSource: Equatable {
  case liveHost
  case estimated(steps: Int)
}

/// Host-verified caret rectangle tagged with provenance, input-field identity, screen frame, and timestamp.
struct VerifiedCaretAnchor: Equatable {
  let rect: NSRect
  let source: CaretAnchorSource
  let clientID: String
  let screenFrame: NSRect
  let timestamp: TimeInterval

  /// Maximum age (seconds) from the last live host rect before width-based estimation is refused.
  static let maxEstimationAge: TimeInterval = 2.5
  /// Maximum age (seconds) before a cached anchor is considered too stale to reuse without a live rect.
  static let maxReuseAge: TimeInterval = 10.0

  static func isFiniteNonZero(_ rect: NSRect) -> Bool {
    guard rect.minX.isFinite, rect.minY.isFinite, rect.width.isFinite, rect.height.isFinite else {
      return false
    }
    return !(rect.minX == 0 && rect.minY == 0 && rect.width == 0 && rect.height == 0)
  }

  static func isValidOnScreen(_ rect: NSRect, screens: [NSRect] = NSScreen.screens.map(\.frame)) -> Bool {
    guard isFiniteNonZero(rect) else { return false }
    guard rect.size.width >= 0, rect.size.height >= 0 else { return false }
    return screens.contains(where: {
      $0.insetBy(dx: -2, dy: -2).contains(rect.origin) ||
        ($0.intersects(rect) && rect.size.width >= 0 && rect.size.height >= 0)
    })
  }

  /// Validates a host-reported caret / line-height rect.
  /// Rejects uninitialized window-corner conversions such as `(0, 33, 0, 0)` or `(0, 949, 0, 0)`
  /// AND negative raw `size.height` / `size.width` (D1: never rely on CoreGraphics abs-normalized `.height`/`.width`).
  static func isValidLiveHostRect(_ rect: NSRect, screens: [NSRect] = NSScreen.screens.map(\.frame)) -> Bool {
    guard rect.size.height >= 4.0, rect.size.width >= 0.0 else { return false }
    return isValidOnScreen(rect, screens: screens)
  }

  /// C1.2: Exact lookup across ALL screens first (origin containment, then positive-size intersection);
  /// only falls back to 2 pt edge tolerance when all exact checks miss.
  static func screenFrame(containing rect: NSRect, screens: [NSRect] = NSScreen.screens.map(\.frame)) -> NSRect? {
    guard isFiniteNonZero(rect), rect.size.width >= 0, rect.size.height >= 0 else { return nil }
    if let exactOrigin = screens.first(where: { $0.contains(rect.origin) }) {
      return exactOrigin
    }
    if rect.size.width > 0 && rect.size.height > 0,
       let exactIntersect = screens.first(where: { $0.intersects(rect) }) {
      return exactIntersect
    }
    if let tolerantOrigin = screens.first(where: { $0.insetBy(dx: -2, dy: -2).contains(rect.origin) }) {
      return tolerantOrigin
    }
    if let tolerantIntersect = screens.first(where: { $0.intersects(rect) }) {
      return tolerantIntersect
    }
    return nil
  }

  static func makeClientID(bundleID: String?, uniqueID: String?) -> String {
    let bundle = (bundleID ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let unique = (uniqueID ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    if !bundle.isEmpty && !unique.isEmpty {
      return "\(bundle)::\(unique)"
    }
    return unique.isEmpty ? bundle : unique
  }

  static func framesApproximatelyEqual(_ a: NSRect, _ b: NSRect, tolerance: CGFloat = 2.0) -> Bool {
    abs(a.minX - b.minX) <= tolerance &&
      abs(a.minY - b.minY) <= tolerance &&
      abs(a.width - b.width) <= tolerance &&
      abs(a.height - b.height) <= tolerance
  }

  func isUsable(
    forClientID targetClientID: String,
    now: TimeInterval,
    maxAge: TimeInterval = VerifiedCaretAnchor.maxReuseAge,
    screens: [NSRect] = NSScreen.screens.map(\.frame)
  ) -> Bool {
    guard !clientID.isEmpty, !targetClientID.isEmpty, clientID == targetClientID else { return false }
    let age = now - timestamp
    guard age >= -1.0, age <= maxAge else { return false }
    guard Self.isFiniteNonZero(rect) else { return false }
    guard let currentScreen = Self.screenFrame(containing: rect, screens: screens) else { return false }
    return Self.framesApproximatelyEqual(currentScreen, screenFrame)
  }

  func isUsableForEstimation(
    forClientID targetClientID: String,
    now: TimeInterval,
    screens: [NSRect] = NSScreen.screens.map(\.frame)
  ) -> Bool {
    isUsable(forClientID: targetClientID, now: now, maxAge: Self.maxEstimationAge, screens: screens)
  }

  func estimatedShiftRight(
    by width: CGFloat,
    forClientID targetClientID: String,
    now: TimeInterval,
    screens: [NSRect] = NSScreen.screens.map(\.frame)
  ) -> VerifiedCaretAnchor? {
    guard width >= 0, width.isFinite else { return nil }
    guard isUsableForEstimation(forClientID: targetClientID, now: now, screens: screens) else { return nil }
    var shifted = rect
    shifted.origin.x += width
    shifted.size.width = 0
    return makeEstimatedAnchor(shifted: shifted, screens: screens)
  }

  func estimatedShiftLeft(
    by width: CGFloat,
    forClientID targetClientID: String,
    now: TimeInterval,
    screens: [NSRect] = NSScreen.screens.map(\.frame)
  ) -> VerifiedCaretAnchor? {
    guard width >= 0, width.isFinite else { return nil }
    guard isUsableForEstimation(forClientID: targetClientID, now: now, screens: screens) else { return nil }
    var shifted = rect
    shifted.origin.x = max(screenFrame.minX, shifted.origin.x - width)
    shifted.size.width = 0
    return makeEstimatedAnchor(shifted: shifted, screens: screens)
  }

  private func makeEstimatedAnchor(shifted: NSRect, screens: [NSRect]) -> VerifiedCaretAnchor? {
    guard let shiftedScreen = Self.screenFrame(containing: shifted, screens: screens),
          Self.framesApproximatelyEqual(shiftedScreen, screenFrame) else {
      return nil
    }
    let nextSteps: Int
    switch source {
    case .liveHost: nextSteps = 1
    case .estimated(let steps): nextSteps = steps + 1
    }
    // Preserve the original live-host timestamp so repeated estimates expire strictly relative to real proof.
    return VerifiedCaretAnchor(
      rect: shifted,
      source: .estimated(steps: nextSteps),
      clientID: clientID,
      screenFrame: screenFrame,
      timestamp: timestamp
    )
  }
}

/// Inputs for joint dual-window placement of `BluePanel` and `GhostPanel`.
struct FloatingLayoutRequest {
  var visibleFrame: NSRect
  var compositionStartRect: NSRect
  var compositionEndRect: NSRect
  var panelSize: NSSize?
  var ghostDesiredSize: NSSize?
  var ghostMinWidth: CGFloat = FloatingLayoutCoordinator.defaultGhostMinWidth
  var hasInlineSuffix: Bool = false
  var panelLineGap: CGFloat = FloatingLayoutCoordinator.defaultPanelLineGap
  var ghostInlineGap: CGFloat = FloatingLayoutCoordinator.defaultGhostInlineGap
  var ghostVerticalGap: CGFloat = FloatingLayoutCoordinator.defaultGhostVerticalGap
  var ghostMidSentenceGap: CGFloat = FloatingLayoutCoordinator.defaultGhostMidSentenceGap
}

/// Joint layout result guaranteeing `BluePanel` and `GhostPanel` never intersect each other or the protected text line.
struct FloatingLayoutResult: Equatable {
  let panelFrame: NSRect?
  let panelFlippedAbove: Bool
  let ghostFrame: NSRect?
  let ghostMaxAllowedWidth: CGFloat?
  let protectedLineRect: NSRect
}

enum FloatingLayoutCoordinator {
  static let defaultPanelLineGap: CGFloat = 4
  static let defaultGhostInlineGap: CGFloat = 5
  static let defaultGhostVerticalGap: CGFloat = 4
  static let defaultGhostMidSentenceGap: CGFloat = 3
  static let defaultGhostMinWidth: CGFloat = 88
  static let defaultLineHeight: CGFloat = 20
  static let panelSideGap: CGFloat = 6

  /// Returns true when start and end rects span across a soft-wrapped line boundary.
  static func isWrappedMultiLine(
    start: NSRect,
    end: NSRect,
    defaultLineHeight: CGFloat = FloatingLayoutCoordinator.defaultLineHeight
  ) -> Bool {
    guard VerifiedCaretAnchor.isFiniteNonZero(start),
          VerifiedCaretAnchor.isFiniteNonZero(end) else { return false }
    let lineH = max(start.size.height, end.size.height, defaultLineHeight)
    return end.minX + 4 < start.minX || abs(end.midY - start.midY) > lineH * 0.6
  }

  /// C1.1: Builds separate obstacle rects for wrapped multi-line preedit so the end-line ghost
  /// aligns immediately after `end.maxX` instead of jumping back to `start.maxX` on the previous line.
  static func protectedLineRects(
    start: NSRect,
    end: NSRect,
    visibleFrame: NSRect = .zero,
    defaultLineHeight: CGFloat = FloatingLayoutCoordinator.defaultLineHeight
  ) -> [NSRect] {
    guard isWrappedMultiLine(start: start, end: end, defaultLineHeight: defaultLineHeight) else {
      let single = protectedLineRect(start: start, end: end, defaultLineHeight: defaultLineHeight)
      return single.width > 0 && single.height > 0 ? [single] : []
    }
    let startH = max(start.size.height > 0 ? start.size.height : defaultLineHeight, defaultLineHeight)
    let endH = max(end.size.height > 0 ? end.size.height : defaultLineHeight, defaultLineHeight)
    let hasBounds = visibleFrame.width > 0 && visibleFrame.height > 0
    let startWidth = hasBounds ? max(1, visibleFrame.maxX - start.minX) : max(1, start.size.width)
    let endMinX = hasBounds ? visibleFrame.minX : end.minX
    let endWidth = max(1, end.maxX - endMinX)
    return [
      NSRect(x: start.minX, y: start.minY, width: startWidth, height: startH),
      NSRect(x: endMinX, y: end.minY, width: endWidth, height: endH)
    ]
  }

  /// Builds a non-empty barrier rect covering the active preedit / caret line so `intersects` is always meaningful.
  static func protectedLineRect(
    start: NSRect,
    end: NSRect,
    defaultLineHeight: CGFloat = FloatingLayoutCoordinator.defaultLineHeight
  ) -> NSRect {
    let hasStart = VerifiedCaretAnchor.isFiniteNonZero(start)
    let hasEnd = VerifiedCaretAnchor.isFiniteNonZero(end)
    let baseStart = hasStart ? start : end
    let baseEnd = hasEnd ? end : start
    guard VerifiedCaretAnchor.isFiniteNonZero(baseStart) else { return .zero }

    if hasStart && hasEnd && isWrappedMultiLine(start: baseStart, end: baseEnd, defaultLineHeight: defaultLineHeight) {
      let endH = max(baseEnd.size.height > 0 ? baseEnd.size.height : defaultLineHeight, defaultLineHeight)
      return NSRect(x: baseEnd.minX, y: baseEnd.minY, width: max(1, baseEnd.maxX - baseEnd.minX), height: endH)
    }

    let minX = min(baseStart.minX, baseEnd.minX)
    let maxX = max(baseStart.maxX, baseEnd.maxX)
    let minY = min(baseStart.minY, baseEnd.minY)
    let maxRectHeight = max(baseStart.size.height, baseEnd.size.height)
    let rawMaxY = max(baseStart.maxY, baseEnd.maxY)
    let effectiveHeight = max(rawMaxY - minY, maxRectHeight > 0 ? maxRectHeight : defaultLineHeight)
    return NSRect(x: minX, y: minY, width: max(1, maxX - minX), height: effectiveHeight)
  }

  static let defaultCompactPanelHeight: CGFloat = 34

  static func computePanelFrame(
    visibleFrame: NSRect,
    compositionStartRect: NSRect,
    lineRect: NSRect? = nil,
    panelSize: NSSize,
    panelLineGap: CGFloat = defaultPanelLineGap,
    compactPanelHeight: CGFloat = defaultCompactPanelHeight
  ) -> (frame: NSRect, flippedAbove: Bool) {
    let anchor = VerifiedCaretAnchor.isFiniteNonZero(compositionStartRect)
      ? compositionStartRect
      : (lineRect ?? .zero)
    let effectiveLineMinY = lineRect.flatMap({ $0.size.height > 0 ? min($0.minY, anchor.minY) : nil }) ?? anchor.minY
    let effectiveLineMaxY = lineRect.flatMap({ $0.size.height > 0 ? max($0.maxY, anchor.maxY) : nil }) ?? anchor.maxY

    let left = clamp(anchor.minX, min: visibleFrame.minX, max: max(visibleFrame.minX, visibleFrame.maxX - panelSize.width))
    let belowY = effectiveLineMinY - panelSize.height - panelLineGap
    let aboveY = effectiveLineMaxY + panelLineGap
    var height = panelSize.height
    let bottom: CGFloat
    let flippedAbove: Bool
    if belowY >= visibleFrame.minY {
      bottom = belowY
      flippedAbove = false
    } else if aboveY + panelSize.height <= visibleFrame.maxY {
      bottom = aboveY
      flippedAbove = true
    } else {
      // D2: When a multi-row panel fits neither below nor above the line inside a short viewport,
      // compact toward a single row (compactPanelHeight) so it avoids overlapping the input line.
      let availBelow = effectiveLineMinY - panelLineGap - visibleFrame.minY
      let availAbove = visibleFrame.maxY - (effectiveLineMaxY + panelLineGap)
      if compactPanelHeight > 0 && panelSize.height > compactPanelHeight {
        if availBelow >= compactPanelHeight {
          height = min(panelSize.height, availBelow)
          bottom = effectiveLineMinY - height - panelLineGap
          flippedAbove = false
        } else if availAbove >= compactPanelHeight {
          height = min(panelSize.height, availAbove)
          bottom = effectiveLineMaxY + panelLineGap
          flippedAbove = true
        } else {
          bottom = clamp(belowY, min: visibleFrame.minY, max: max(visibleFrame.minY, visibleFrame.maxY - panelSize.height))
          flippedAbove = bottom >= (effectiveLineMinY + effectiveLineMaxY) / 2
        }
      } else {
        bottom = clamp(belowY, min: visibleFrame.minY, max: max(visibleFrame.minY, visibleFrame.maxY - panelSize.height))
        flippedAbove = bottom >= (effectiveLineMinY + effectiveLineMaxY) / 2
      }
    }
    return (NSRect(x: left, y: bottom, width: panelSize.width, height: height), flippedAbove)
  }

  static func computeLayout(_ request: FloatingLayoutRequest) -> FloatingLayoutResult {
    let bounds = request.visibleFrame
    let start = request.compositionStartRect
    let end = VerifiedCaretAnchor.isFiniteNonZero(request.compositionEndRect) ? request.compositionEndRect : start
    let wrapped = isWrappedMultiLine(start: start, end: end)
    let lineObstacles = protectedLineRects(start: start, end: end, visibleFrame: bounds)
    let lineRect = wrapped ? (lineObstacles.last ?? protectedLineRect(start: start, end: end)) : protectedLineRect(start: start, end: end)
    let extraLineObstacles = wrapped && lineObstacles.count > 1 ? Array(lineObstacles.dropLast()) : []

    let panelFrame: NSRect?
    let panelFlippedAbove: Bool
    if let pSize = request.panelSize, pSize.width > 0, pSize.height > 0 {
      let panelLine = wrapped ? lineObstacles.first : lineRect
      let placed = computePanelFrame(
        visibleFrame: bounds,
        compositionStartRect: start,
        lineRect: panelLine,
        panelSize: pSize,
        panelLineGap: request.panelLineGap
      )
      panelFrame = placed.frame
      panelFlippedAbove = placed.flippedAbove
    } else {
      panelFrame = nil
      panelFlippedAbove = false
    }

    guard let gSize = request.ghostDesiredSize, gSize.width > 0, gSize.height > 0 else {
      return FloatingLayoutResult(
        panelFrame: panelFrame,
        panelFlippedAbove: panelFlippedAbove,
        ghostFrame: nil,
        ghostMaxAllowedWidth: nil,
        protectedLineRect: lineRect
      )
    }

    let ghost = computeGhostFrame(
      visibleFrame: bounds,
      compositionEndRect: end,
      protectedLineRect: lineRect,
      panelFrame: panelFrame,
      panelFlippedAbove: panelFlippedAbove,
      ghostDesiredSize: gSize,
      ghostMinWidth: request.ghostMinWidth,
      hasInlineSuffix: request.hasInlineSuffix,
      ghostInlineGap: request.ghostInlineGap,
      ghostVerticalGap: request.ghostVerticalGap,
      ghostMidSentenceGap: request.ghostMidSentenceGap,
      extraObstacles: extraLineObstacles
    )

    return FloatingLayoutResult(
      panelFrame: panelFrame,
      panelFlippedAbove: panelFlippedAbove,
      ghostFrame: ghost.frame,
      ghostMaxAllowedWidth: ghost.maxAllowedWidth,
      protectedLineRect: lineRect
    )
  }

  /// Computes a strictly non-overlapping `GhostPanel` frame against both `panelFrame` and `protectedLineRect`.
  /// Returns `(nil, nil)` when no non-overlapping slot fits inside `visibleFrame`.
  static func computeGhostFrame(
    visibleFrame bounds: NSRect,
    compositionEndRect endRect: NSRect,
    protectedLineRect lineRect: NSRect,
    panelFrame: NSRect?,
    panelFlippedAbove: Bool,
    ghostDesiredSize gSize: NSSize,
    ghostMinWidth: CGFloat = defaultGhostMinWidth,
    hasInlineSuffix: Bool,
    ghostInlineGap: CGFloat = defaultGhostInlineGap,
    ghostVerticalGap: CGFloat = defaultGhostVerticalGap,
    ghostMidSentenceGap: CGFloat = defaultGhostMidSentenceGap,
    extraObstacles: [NSRect] = []
  ) -> (frame: NSRect?, maxAllowedWidth: CGFloat?) {
    guard gSize.width > 0, gSize.height > 0, bounds.width > 0, bounds.height > 0 else {
      return (nil, nil)
    }
    var obstacles: [NSRect] = []
    if lineRect.width > 0 && lineRect.height > 0 { obstacles.append(lineRect) }
    for extra in extraObstacles where extra.width > 0 && extra.height > 0 {
      obstacles.append(extra)
    }
    if let pf = panelFrame, pf.width > 0 && pf.height > 0 { obstacles.append(pf) }

    func trySlot(x: CGFloat, y: CGFloat, maxWidth: CGFloat, allowLeftShift: Bool) -> (frame: NSRect, maxAllowedWidth: CGFloat)? {
      guard maxWidth >= ghostMinWidth else { return nil }
      let width = min(gSize.width, maxWidth)
      let clampedX: CGFloat
      if allowLeftShift {
        clampedX = clamp(x, min: bounds.minX, max: max(bounds.minX, bounds.maxX - width))
      } else {
        clampedX = x
      }
      let candidate = NSRect(x: clampedX, y: y, width: width, height: gSize.height)
      if isNonOverlapping(candidate, inside: bounds, avoiding: obstacles) {
        return (candidate, maxWidth)
      }
      return nil
    }

    if hasInlineSuffix {
      // Mid-sentence: prioritize 3–4 pt above the line so right-hand text is never occluded.
      let aboveLineY = max(endRect.maxY, lineRect.maxY) + ghostMidSentenceGap
      let rightAlignedAvail = bounds.maxX - endRect.maxX
      if rightAlignedAvail >= ghostMinWidth,
         let placed = trySlot(x: endRect.maxX, y: aboveLineY, maxWidth: rightAlignedAvail, allowLeftShift: false) {
        return placed
      }
      // Shifting leftward ABOVE the line never occludes the text line itself.
      if let placed = trySlot(x: endRect.maxX, y: aboveLineY, maxWidth: bounds.width, allowLeftShift: true) {
        return placed
      }
      if let pf = panelFrame {
        if panelFlippedAbove {
          // BluePanel occupies above-line; try above BluePanel, then right/left of BluePanel, then below line.
          let abovePanelY = pf.maxY + ghostVerticalGap
          if let placed = trySlot(x: endRect.maxX, y: abovePanelY, maxWidth: bounds.width, allowLeftShift: true) {
            return placed
          }
          let rightOfPanelX = pf.maxX + panelSideGap
          if let placed = trySlot(x: rightOfPanelX, y: aboveLineY, maxWidth: bounds.maxX - rightOfPanelX, allowLeftShift: false) {
            return placed
          }
          let leftOfPanelAvail = pf.minX - panelSideGap - bounds.minX
          if leftOfPanelAvail >= ghostMinWidth {
            let w = min(gSize.width, leftOfPanelAvail)
            let x = pf.minX - panelSideGap - w
            if let placed = trySlot(x: x, y: aboveLineY, maxWidth: leftOfPanelAvail, allowLeftShift: false) {
              return placed
            }
          }
          let belowLineY = lineRect.minY - gSize.height - ghostMidSentenceGap
          if let placed = trySlot(x: endRect.maxX, y: belowLineY, maxWidth: bounds.width, allowLeftShift: true) {
            return placed
          }
        } else {
          // Normal BluePanel below line, but top edge blocked above-line slot: try below BluePanel.
          let belowPanelY = pf.minY - gSize.height - ghostVerticalGap
          if let placed = trySlot(x: endRect.maxX, y: belowPanelY, maxWidth: bounds.width, allowLeftShift: true) {
            return placed
          }
        }
      } else {
        // No panel visible and top edge blocked above-line slot: place below line.
        let belowLineY = lineRect.minY - gSize.height - ghostMidSentenceGap
        if let placed = trySlot(x: endRect.maxX, y: belowLineY, maxWidth: bounds.width, allowLeftShift: true) {
          return placed
        }
      }
      return (nil, nil)
    }

    // End-of-line: 4–6 pt right of compositionEndRect.maxX. NEVER shift leftward over protectedLineRect!
    let rawX = max(endRect.maxX + ghostInlineGap, lineRect.maxX + 1)
    let availRight = bounds.maxX - rawX
    let rawY = endRect.height > 0 ? round(endRect.midY - gSize.height / 2) : round(endRect.minY)
    let baseY = clamp(rawY, min: bounds.minY, max: max(bounds.minY, bounds.maxY - gSize.height))

    if availRight >= ghostMinWidth {
      if let placed = trySlot(x: rawX, y: baseY, maxWidth: availRight, allowLeftShift: false) {
        return placed
      }
      // If a tall pill dipped slightly into a flipped/adjacent panel, nudge strictly vertically within the right slot.
      if let pf = panelFrame {
        let clearAboveY = pf.maxY + 2
        if let placed = trySlot(x: rawX, y: clearAboveY, maxWidth: availRight, allowLeftShift: false) {
          return placed
        }
        let clearBelowY = pf.minY - gSize.height - 2
        if let placed = trySlot(x: rawX, y: clearBelowY, maxWidth: availRight, allowLeftShift: false) {
          return placed
        }
      }
    }

    // Right space too narrow (< ghostMinWidth) or blocked: relocate vertically without overlapping preedit or BluePanel.
    let aboveLineY = max(endRect.maxY, lineRect.maxY) + ghostVerticalGap
    let preferredRelocX = endRect.minX
    if let placed = trySlot(x: preferredRelocX, y: aboveLineY, maxWidth: bounds.width, allowLeftShift: true) {
      return placed
    }
    if let pf = panelFrame {
      if panelFlippedAbove {
        let belowLineY = lineRect.minY - gSize.height - ghostVerticalGap
        if let placed = trySlot(x: preferredRelocX, y: belowLineY, maxWidth: bounds.width, allowLeftShift: true) {
          return placed
        }
        let abovePanelY = pf.maxY + ghostVerticalGap
        if let placed = trySlot(x: preferredRelocX, y: abovePanelY, maxWidth: bounds.width, allowLeftShift: true) {
          return placed
        }
      } else {
        let belowPanelY = pf.minY - gSize.height - ghostVerticalGap
        if let placed = trySlot(x: preferredRelocX, y: belowPanelY, maxWidth: bounds.width, allowLeftShift: true) {
          return placed
        }
      }
      // Fallback: beside BluePanel if clear of both BluePanel and protectedLineRect.
      let rightOfPanelX = pf.maxX + panelSideGap
      if let placed = trySlot(x: rightOfPanelX, y: round(pf.midY - gSize.height / 2), maxWidth: bounds.maxX - rightOfPanelX, allowLeftShift: false) {
        return placed
      }
      let leftOfPanelAvail = pf.minX - panelSideGap - bounds.minX
      if leftOfPanelAvail >= ghostMinWidth {
        let w = min(gSize.width, leftOfPanelAvail)
        if let placed = trySlot(x: pf.minX - panelSideGap - w, y: round(pf.midY - gSize.height / 2), maxWidth: leftOfPanelAvail, allowLeftShift: false) {
          return placed
        }
      }
    } else {
      let belowLineY = lineRect.minY - gSize.height - ghostVerticalGap
      if let placed = trySlot(x: preferredRelocX, y: belowLineY, maxWidth: bounds.width, allowLeftShift: true) {
        return placed
      }
    }

    // No non-overlapping slot fits inside visibleFrame: suppress GhostPanel so BluePanel & user text win.
    return (nil, nil)
  }

  static func isNonOverlapping(
    _ candidate: NSRect,
    inside visibleFrame: NSRect,
    avoiding obstacles: [NSRect]
  ) -> Bool {
    guard candidate.width > 0, candidate.height > 0 else { return false }
    let eps: CGFloat = 0.5
    guard candidate.minX >= visibleFrame.minX - eps,
          candidate.maxX <= visibleFrame.maxX + eps,
          candidate.minY >= visibleFrame.minY - eps,
          candidate.maxY <= visibleFrame.maxY + eps else {
      return false
    }
    for obs in obstacles where obs.width > 0 && obs.height > 0 {
      if candidate.intersects(obs) { return false }
    }
    return true
  }

  private static func clamp(_ value: CGFloat, min lower: CGFloat, max upper: CGFloat) -> CGFloat {
    Swift.max(lower, Swift.min(value, upper))
  }
}

/// Bounded main-queue retry coordinator for hosts that return `.zero` caret rects on composition frame 0.
/// Completely independent of AI completion enablement.
final class CaretRetryCoordinator {
  static let defaultDelays: [TimeInterval] = [0.016, 0.045, 0.100, 0.180]

  private let delays: [TimeInterval]
  private let scheduleWork: (TimeInterval, @escaping () -> Void) -> DispatchWorkItem
  private var activeWorkItem: DispatchWorkItem?
  private(set) var generation: UInt64 = 0
  private(set) var targetClientID: String = ""
  private(set) var targetCompositionVersion: UInt64 = 0
  private(set) var attemptIndex: Int = 0
  var isActive: Bool { activeWorkItem != nil }

  init(
    delays: [TimeInterval] = CaretRetryCoordinator.defaultDelays,
    scheduleWork: ((TimeInterval, @escaping () -> Void) -> DispatchWorkItem)? = nil
  ) {
    self.delays = delays
    self.scheduleWork = scheduleWork ?? { delay, block in
      let item = DispatchWorkItem(block: block)
      DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: item)
      return item
    }
  }

  /// Starts a bounded retry sequence for `(clientID, compositionVersion)`.
  /// If a retry sequence is already running for the exact same identity and version, it is preserved.
  func startIfNeeded(
    clientID: String,
    compositionVersion: UInt64,
    isContextValid: @escaping () -> Bool,
    attemptQuery: @escaping () -> Bool
  ) {
    guard !delays.isEmpty else { return }
    if activeWorkItem != nil && targetClientID == clientID && targetCompositionVersion == compositionVersion {
      return
    }
    cancel()
    targetClientID = clientID
    targetCompositionVersion = compositionVersion
    attemptIndex = 0
    scheduleNext(generation: generation, isContextValid: isContextValid, attemptQuery: attemptQuery)
  }

  func cancel() {
    generation &+= 1
    activeWorkItem?.cancel()
    activeWorkItem = nil
    targetClientID = ""
    targetCompositionVersion = 0
    attemptIndex = 0
  }

  private func scheduleNext(
    generation expectedGen: UInt64,
    isContextValid: @escaping () -> Bool,
    attemptQuery: @escaping () -> Bool
  ) {
    guard attemptIndex < delays.count else {
      activeWorkItem = nil
      return
    }
    let delay = delays[attemptIndex]
    attemptIndex += 1
    activeWorkItem = scheduleWork(delay) { [weak self] in
      guard let self = self, self.generation == expectedGen else { return }
      self.activeWorkItem = nil
      guard isContextValid() else {
        self.cancel()
        return
      }
      if attemptQuery() {
        self.cancel()
        return
      }
      guard self.generation == expectedGen else { return }
      self.scheduleNext(generation: expectedGen, isContextValid: isContextValid, attemptQuery: attemptQuery)
    }
  }
}
