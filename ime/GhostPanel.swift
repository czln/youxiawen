import AppKit
import NaturalLanguage

private final class GhostPillView: NSView {
  private static let ghostFont = NSFont.systemFont(ofSize: 15, weight: .regular)
  private static let badgeFont = NSFont.systemFont(ofSize: 11, weight: .medium)
  private static let horizontalPadding: CGFloat = 7
  private static let verticalPadding: CGFloat = 2
  private static let badgeGap: CGFloat = 6
  private static let badgePadX: CGFloat = 4
  private static let badgePadY: CGFloat = 1
  private static let maxTextWidth: CGFloat = 380

  private let text: String
  private let paragraph: NSParagraphStyle
  let textSize: NSSize
  let badgeSize: NSSize
  let desiredSize: NSSize

  init(text: String, maxAllowedWidth: CGFloat, preferredHeight: CGFloat) {
    self.text = text
    let p = NSMutableParagraphStyle()
    p.lineBreakMode = .byTruncatingTail
    p.alignment = .left
    self.paragraph = p

    let rawBadge = ("⇥" as NSString).size(withAttributes: [.font: Self.badgeFont])
    let bSize = NSSize(width: ceil(rawBadge.width) + Self.badgePadX * 2,
                       height: ceil(rawBadge.height) + Self.badgePadY * 2)
    self.badgeSize = bSize

    let chromeWidth = Self.horizontalPadding * 2 + Self.badgeGap + bSize.width
    let maxText = max(40, min(Self.maxTextWidth, maxAllowedWidth - chromeWidth))
    let rawText = (text as NSString).boundingRect(
      with: NSSize(width: maxText, height: 100),
      options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine],
      attributes: [.font: Self.ghostFont, .paragraphStyle: p]
    ).size
    let tSize = NSSize(width: ceil(min(maxText, max(1, rawText.width))),
                       height: ceil(max(Self.ghostFont.ascender - Self.ghostFont.descender, rawText.height)))
    self.textSize = tSize

    let width = ceil(chromeWidth + tSize.width)
    let height = ceil(max(preferredHeight, max(tSize.height, bSize.height) + Self.verticalPadding * 2))
    self.desiredSize = NSSize(width: width, height: height)

    super.init(frame: NSRect(origin: .zero, size: desiredSize))
    wantsLayer = false
  }

  required init?(coder: NSCoder) { nil }

  override var isOpaque: Bool { false }

  override func draw(_ dirtyRect: NSRect) {
    let isDark = effectiveAppearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua

    let fillColor = isDark
      ? NSColor(white: 0.14, alpha: 0.88)
      : NSColor(white: 0.93, alpha: 0.96)
    let borderColor = isDark
      ? NSColor(white: 1.0, alpha: 0.16)
      : NSColor(white: 0.0, alpha: 0.20)
    let textColor = isDark
      ? NSColor(white: 0.78, alpha: 0.92)
      : NSColor(white: 0.35, alpha: 0.95)
    let badgeBg = isDark
      ? NSColor(white: 1.0, alpha: 0.12)
      : NSColor(white: 0.0, alpha: 0.07)
    let badgeFg = isDark
      ? NSColor(white: 0.75, alpha: 0.90)
      : NSColor(white: 0.42, alpha: 0.88)

    let pillRect = bounds.insetBy(dx: 0.5, dy: 0.5)
    let path = NSBezierPath(roundedRect: pillRect, xRadius: 5, yRadius: 5)
    fillColor.setFill()
    path.fill()
    borderColor.setStroke()
    path.lineWidth = 0.75
    path.stroke()

    let textY = round((bounds.height - textSize.height) / 2)
    let textRect = NSRect(x: Self.horizontalPadding, y: textY,
                          width: max(0, bounds.width - Self.horizontalPadding * 2 - Self.badgeGap - badgeSize.width),
                          height: textSize.height)
    (text as NSString).draw(in: textRect, withAttributes: [
      .font: Self.ghostFont,
      .foregroundColor: textColor,
      .paragraphStyle: paragraph
    ])

    let badgeRect = NSRect(
      x: bounds.width - Self.horizontalPadding - badgeSize.width,
      y: round((bounds.height - badgeSize.height) / 2),
      width: badgeSize.width,
      height: badgeSize.height
    )
    let badgePath = NSBezierPath(roundedRect: badgeRect, xRadius: 3, yRadius: 3)
    badgeBg.setFill()
    badgePath.fill()

    let symbol = "⇥" as NSString
    let symSize = symbol.size(withAttributes: [.font: Self.badgeFont])
    symbol.draw(
      at: NSPoint(x: badgeRect.minX + round((badgeRect.width - symSize.width) / 2),
                  y: badgeRect.minY + round((badgeRect.height - symSize.height) / 2)),
      withAttributes: [.font: Self.badgeFont, .foregroundColor: badgeFg]
    )
  }

  static func textWidth(_ text: String, fontSize: CGFloat = 15) -> CGFloat {
    let font = NSFont.systemFont(ofSize: fontSize, weight: .regular)
    return ceil((text as NSString).size(withAttributes: [.font: font]).width)
  }
}

/// Non-activating borderless floating pill showing AI ghost continuation next to the caret.
final class GhostPanel: NSPanel {
  weak var owner: AnyObject?
  private(set) var ownerApp: String = ""
  private(set) var ownerClientID: String = ""
  private(set) var currentText: String = ""
  private(set) var currentFirstWord: String = ""
  private(set) var currentAnchor: NSRect = .zero
  private(set) var isComposingGhost: Bool = false
  private(set) var matchedHead: String = ""
  private(set) var hasInlineSuffix: Bool = false
  private(set) var compositionVersion: UInt64 = 0
  private(set) var currentCompositionStartRect: NSRect = .zero
  private(set) var currentProtectedLineRect: NSRect = .zero
  private(set) var currentMaxAllowedWidth: CGFloat = 420
  private(set) var isLayoutSuppressed: Bool = false
  private var isUpdatingLayout = false

  var hasSuggestion: Bool { isVisible && !isLayoutSuppressed && !currentText.isEmpty }
  var canRelayout: Bool { (isVisible || isLayoutSuppressed) && !currentText.isEmpty }

  override var canBecomeKey: Bool { false }
  override var canBecomeMain: Bool { false }

  init() {
    super.init(contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: true)
    isOpaque = false
    backgroundColor = .clear
    hasShadow = false
    ignoresMouseEvents = true
    hidesOnDeactivate = false
    animationBehavior = .none
    level = NSWindow.Level(rawValue: Int(CGShieldingWindowLevel()))
    collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient, .ignoresCycle]
  }

  func show(text: String, firstWord: String, anchor: NSRect, owner: AnyObject,
            ownerApp: String = "", ownerClientID: String = "", isComposingGhost: Bool = false, matchedHead: String = "",
            hasInlineSuffix: Bool = false, compositionVersion: UInt64 = 0,
            compositionStartRect: NSRect = .zero,
            protectedLineRect: NSRect? = nil,
            panelFrameOverride: NSRect? = nil,
            panelFlippedAboveOverride: Bool? = nil,
            visibleFrameOverride: NSRect? = nil) {
    guard !isUpdatingLayout else { return }
    isUpdatingLayout = true
    defer { isUpdatingLayout = false }

    let cleaned = text.trimmingCharacters(in: .newlines)
    guard !cleaned.isEmpty else {
      hide()
      return
    }
    guard Self.isValidAnchor(anchor) else {
      hide()
      return
    }
    let bounds: NSRect
    if let override = visibleFrameOverride, override.width > 0, override.height > 0 {
      bounds = override
    } else if let screen = Self.screen(for: anchor) {
      bounds = screen.visibleFrame
    } else {
      hide()
      return
    }

    let candPanel = NSApp.squirrelAppDelegate.panel
    let activePanelFrame: NSRect?
    if let override = panelFrameOverride {
      activePanelFrame = override.width > 0 && override.height > 0 ? override : nil
    } else if let panel = candPanel, panel.isVisible {
      activePanelFrame = panel.frame
    } else {
      activePanelFrame = nil
    }

    let resolvedFirstWord = firstWord.isEmpty || !cleaned.hasPrefix(firstWord)
      ? Self.fallbackFirstWord(in: cleaned)
      : firstWord

    #if HAS_FLOATING_LAYOUT_COORDINATOR
    let startForLine: NSRect
    if VerifiedCaretAnchor.isFiniteNonZero(compositionStartRect) {
      startForLine = compositionStartRect
    } else if isComposingGhost, let panel = candPanel, panel.isVisible,
              VerifiedCaretAnchor.isFiniteNonZero(panel.effectiveAnchor) {
      startForLine = panel.effectiveAnchor
    } else {
      startForLine = anchor
    }
    let wrappedLine = FloatingLayoutCoordinator.isWrappedMultiLine(start: startForLine, end: anchor)
    let lineObstacles = FloatingLayoutCoordinator.protectedLineRects(start: startForLine, end: anchor, visibleFrame: bounds)
    let lineRect: NSRect
    let extraObstacles: [NSRect]
    if let override = protectedLineRect, override.width > 0, override.height > 0 {
      lineRect = override
      extraObstacles = wrappedLine && lineObstacles.count > 1 ? Array(lineObstacles.dropLast()) : []
    } else if wrappedLine && !lineObstacles.isEmpty {
      lineRect = lineObstacles.last!
      extraObstacles = lineObstacles.count > 1 ? Array(lineObstacles.dropLast()) : []
    } else {
      lineRect = FloatingLayoutCoordinator.protectedLineRect(start: startForLine, end: anchor)
      extraObstacles = []
    }

    let panelFlippedAbove: Bool
    if let override = panelFlippedAboveOverride {
      panelFlippedAbove = override
    } else if let pf = activePanelFrame {
      panelFlippedAbove = pf.midY >= lineRect.midY
    } else {
      panelFlippedAbove = false
    }

    let preferredHeight: CGFloat = anchor.height > 8 ? min(26, max(20, ceil(anchor.height) + 2)) : 22
    let defaultMaxAllowedWidth = max(120, min(420, bounds.width * 0.45))
    var pill = GhostPillView(text: cleaned, maxAllowedWidth: defaultMaxAllowedWidth, preferredHeight: preferredHeight)
    var appliedMaxWidth = defaultMaxAllowedWidth

    var placement = FloatingLayoutCoordinator.computeGhostFrame(
      visibleFrame: bounds,
      compositionEndRect: anchor,
      protectedLineRect: lineRect,
      panelFrame: activePanelFrame,
      panelFlippedAbove: panelFlippedAbove,
      ghostDesiredSize: pill.desiredSize,
      hasInlineSuffix: hasInlineSuffix,
      extraObstacles: extraObstacles
    )

    guard var target = placement.frame else {
      // No non-overlapping slot fits inside visibleFrame: suppress window while preserving metadata for relayout.
      suppressForLayout(
        text: cleaned, firstWord: resolvedFirstWord, anchor: anchor, owner: owner,
        ownerApp: ownerApp, ownerClientID: ownerClientID, isComposingGhost: isComposingGhost, matchedHead: matchedHead,
        hasInlineSuffix: hasInlineSuffix, compositionVersion: compositionVersion,
        compositionStartRect: compositionStartRect, protectedLineRect: lineRect,
        maxAllowedWidth: appliedMaxWidth
      )
      return
    }

    if let maxAllowed = placement.maxAllowedWidth, maxAllowed < pill.desiredSize.width - 0.5 {
      appliedMaxWidth = max(FloatingLayoutCoordinator.defaultGhostMinWidth, min(defaultMaxAllowedWidth, floor(maxAllowed)))
      pill = GhostPillView(text: cleaned, maxAllowedWidth: appliedMaxWidth, preferredHeight: preferredHeight)
      placement = FloatingLayoutCoordinator.computeGhostFrame(
        visibleFrame: bounds,
        compositionEndRect: anchor,
        protectedLineRect: lineRect,
        panelFrame: activePanelFrame,
        panelFlippedAbove: panelFlippedAbove,
        ghostDesiredSize: pill.desiredSize,
        hasInlineSuffix: hasInlineSuffix,
        extraObstacles: extraObstacles
      )
      guard let shrunkFrame = placement.frame else {
        suppressForLayout(
          text: cleaned, firstWord: resolvedFirstWord, anchor: anchor, owner: owner,
          ownerApp: ownerApp, ownerClientID: ownerClientID, isComposingGhost: isComposingGhost, matchedHead: matchedHead,
          hasInlineSuffix: hasInlineSuffix, compositionVersion: compositionVersion,
          compositionStartRect: compositionStartRect, protectedLineRect: lineRect,
          maxAllowedWidth: appliedMaxWidth
        )
        return
      }
      target = shrunkFrame
    }
    #else
    let lineRect = protectedLineRect ?? anchor
    let preferredHeight: CGFloat = anchor.height > 8 ? min(26, max(20, ceil(anchor.height) + 2)) : 22
    let appliedMaxWidth = max(120, min(420, bounds.width * 0.45))
    let pill = GhostPillView(text: cleaned, maxAllowedWidth: appliedMaxWidth, preferredHeight: preferredHeight)
    let size = pill.desiredSize
    let x: CGFloat
    let y: CGFloat
    if hasInlineSuffix {
      x = max(bounds.minX, min(anchor.maxX, bounds.maxX - size.width))
      let aboveCaretY = anchor.maxY + 3
      y = aboveCaretY + size.height <= bounds.maxY
        ? aboveCaretY
        : max(bounds.minY, min(anchor.minY - size.height - 3, bounds.maxY - size.height))
    } else {
      let rawX = anchor.maxX + 3
      x = rawX + size.width > bounds.maxX ? max(bounds.minX, bounds.maxX - size.width) : rawX
      let rawY = anchor.height > 0 ? round(anchor.midY - size.height / 2) : round(anchor.minY)
      y = max(bounds.minY, min(rawY, bounds.maxY - size.height))
    }
    var target = NSRect(x: x, y: y, width: size.width, height: size.height)
    if let candFrame = activePanelFrame, target.intersects(candFrame) {
      let aboveY = candFrame.maxY + 4
      let rightX = candFrame.maxX + 6
      let belowY = candFrame.minY - size.height - 4
      if aboveY + size.height <= bounds.maxY {
        target.origin.y = aboveY
      } else if rightX + size.width <= bounds.maxX {
        target.origin.x = rightX
      } else if belowY >= bounds.minY {
        target.origin.y = belowY
      } else {
        suppressForLayout(
          text: cleaned, firstWord: resolvedFirstWord, anchor: anchor, owner: owner,
          ownerApp: ownerApp, ownerClientID: ownerClientID, isComposingGhost: isComposingGhost, matchedHead: matchedHead,
          hasInlineSuffix: hasInlineSuffix, compositionVersion: compositionVersion,
          compositionStartRect: compositionStartRect, protectedLineRect: lineRect,
          maxAllowedWidth: appliedMaxWidth
        )
        return
      }
      target.origin.x = max(bounds.minX, min(target.origin.x, bounds.maxX - size.width))
    }
    #endif

    self.owner = owner
    self.ownerApp = ownerApp
    self.ownerClientID = ownerClientID
    self.currentText = cleaned
    self.currentFirstWord = resolvedFirstWord
    self.currentAnchor = anchor
    self.isComposingGhost = isComposingGhost
    self.matchedHead = matchedHead
    self.hasInlineSuffix = hasInlineSuffix
    self.compositionVersion = compositionVersion
    self.currentCompositionStartRect = compositionStartRect
    self.currentProtectedLineRect = lineRect
    self.currentMaxAllowedWidth = appliedMaxWidth
    self.isLayoutSuppressed = false

    contentView = pill
    setFrame(target, display: true, animate: false)
    if NSApp.isHidden { NSApp.unhideWithoutActivation() }
    if !isVisible {
      orderFrontRegardless()
    }
    displayIfNeeded()
  }

  private func suppressForLayout(text: String, firstWord: String, anchor: NSRect, owner: AnyObject,
                                 ownerApp: String, ownerClientID: String, isComposingGhost: Bool, matchedHead: String,
                                 hasInlineSuffix: Bool, compositionVersion: UInt64,
                                 compositionStartRect: NSRect, protectedLineRect: NSRect,
                                 maxAllowedWidth: CGFloat) {
    self.owner = owner
    self.ownerApp = ownerApp
    self.ownerClientID = ownerClientID
    self.currentText = text
    self.currentFirstWord = firstWord
    self.currentAnchor = anchor
    self.isComposingGhost = isComposingGhost
    self.matchedHead = matchedHead
    self.hasInlineSuffix = hasInlineSuffix
    self.compositionVersion = compositionVersion
    self.currentCompositionStartRect = compositionStartRect
    self.currentProtectedLineRect = protectedLineRect
    self.currentMaxAllowedWidth = maxAllowedWidth
    self.isLayoutSuppressed = true
    if isVisible {
      orderOut(nil)
    }
  }

  /// Synchronously re-layouts a visible or layout-suppressed ghost suggestion after `BluePanel` moves/resizes/flips or caret retry resolves.
  /// Zero LLM requests.
  func relayout(panelFrame: NSRect?, panelFlippedAbove: Bool,
                protectedLineRect: NSRect? = nil,
                compositionEndRect: NSRect? = nil,
                compositionStartRect: NSRect? = nil,
                visibleFrame: NSRect? = nil) {
    guard canRelayout, let owner = owner else { return }
    let endRect = compositionEndRect.flatMap({ Self.isValidAnchor($0) ? $0 : nil }) ?? currentAnchor
    let startRect = compositionStartRect.flatMap({ Self.isValidAnchor($0) ? $0 : nil }) ?? currentCompositionStartRect
    show(
      text: currentText,
      firstWord: currentFirstWord,
      anchor: endRect,
      owner: owner,
      ownerApp: ownerApp,
      ownerClientID: ownerClientID,
      isComposingGhost: isComposingGhost,
      matchedHead: matchedHead,
      hasInlineSuffix: hasInlineSuffix,
      compositionVersion: compositionVersion,
      compositionStartRect: startRect,
      protectedLineRect: protectedLineRect,
      panelFrameOverride: panelFrame,
      panelFlippedAboveOverride: panelFlippedAbove,
      visibleFrameOverride: visibleFrame
    )
  }

  func updateRemaining(text: String, shiftX: CGFloat, owner: AnyObject, ownerApp: String = "") {
    guard !text.isEmpty else {
      hide()
      return
    }
    var shifted = currentAnchor
    shifted.origin.x += shiftX
    shifted.size.width = 0
    show(text: text, firstWord: Self.fallbackFirstWord(in: text), anchor: shifted, owner: owner,
         ownerApp: ownerApp.isEmpty ? self.ownerApp : ownerApp,
         ownerClientID: self.ownerClientID,
         isComposingGhost: false, matchedHead: "", hasInlineSuffix: self.hasInlineSuffix)
  }

  func hide() {
    currentText = ""
    currentFirstWord = ""
    isComposingGhost = false
    matchedHead = ""
    hasInlineSuffix = false
    compositionVersion = 0
    currentCompositionStartRect = .zero
    currentProtectedLineRect = .zero
    currentMaxAllowedWidth = 420
    isLayoutSuppressed = false
    owner = nil
    ownerApp = ""
    ownerClientID = ""
    if isVisible {
      orderOut(nil)
    }
  }

  static func isValidAnchor(_ rect: NSRect) -> Bool {
    #if HAS_FLOATING_LAYOUT_COORDINATOR
    VerifiedCaretAnchor.isFiniteNonZero(rect)
    #else
    guard rect.minX.isFinite, rect.minY.isFinite, rect.width.isFinite, rect.height.isFinite else {
      return false
    }
    return !(rect.minX == 0 && rect.minY == 0 && rect.width == 0 && rect.height == 0)
    #endif
  }

  static func isValidOnScreenAnchor(_ rect: NSRect) -> Bool {
    #if HAS_FLOATING_LAYOUT_COORDINATOR
    VerifiedCaretAnchor.isValidOnScreen(rect)
    #else
    guard isValidAnchor(rect), rect.size.width >= 0, rect.size.height >= 0 else { return false }
    return NSScreen.screens.contains(where: {
      $0.frame.insetBy(dx: -2, dy: -2).contains(rect.origin) ||
        ($0.frame.intersects(rect) && rect.size.width >= 0 && rect.size.height >= 0)
    })
    #endif
  }

  static func isValidLiveHostRect(_ rect: NSRect) -> Bool {
    #if HAS_FLOATING_LAYOUT_COORDINATOR
    VerifiedCaretAnchor.isValidLiveHostRect(rect)
    #else
    guard rect.size.height >= 4.0, rect.size.width >= 0.0 else { return false }
    return isValidOnScreenAnchor(rect)
    #endif
  }

  static func measureTextWidth(_ text: String, fontSize: CGFloat = 15) -> CGFloat {
    GhostPillView.textWidth(text, fontSize: fontSize)
  }

  static func fallbackFirstWord(in text: String) -> String {
    guard !text.isEmpty else { return "" }
    let tokenizer = NLTokenizer(unit: .word)
    tokenizer.string = text
    let range = tokenizer.tokenRange(at: text.startIndex)
    if range.lowerBound == text.startIndex && range.upperBound > text.startIndex {
      return String(text[range])
    }
    return String(text.prefix(1))
  }

  static func screen(for rect: NSRect) -> NSScreen? {
    let screens = NSScreen.screens
    #if HAS_FLOATING_LAYOUT_COORDINATOR
    if let matched = VerifiedCaretAnchor.screenFrame(containing: rect, screens: screens.map(\.frame)),
       let screen = screens.first(where: { VerifiedCaretAnchor.framesApproximatelyEqual($0.frame, matched) }) {
      return screen
    }
    #else
    if let match = screens.first(where: { $0.frame.contains(rect.origin) }) {
      return match
    }
    if rect.size.width > 0 && rect.size.height > 0,
       let match = screens.first(where: { $0.frame.intersects(rect) }) {
      return match
    }
    if let match = screens.first(where: { $0.frame.insetBy(dx: -2, dy: -2).contains(rect.origin) }) {
      return match
    }
    #endif
    return screens.first
  }
}
