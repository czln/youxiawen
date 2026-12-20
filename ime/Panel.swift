import AppKit
import OSLog

enum SquirrelTheme {
  enum RimeColorSpace { case displayP3, sRGB }
}

struct CandidateRow {
  let page: Int
  let words: [String]
}

func candidateRows(api: RimeApi_stdbool, session: RimeSessionId, page: Int, size: Int,
                   current: [String], expanded: Bool, last: Bool) -> [CandidateRow] {
  guard !current.isEmpty, size > 0 else { return [] }
  let center = CandidateRow(page: page, words: current)
  guard expanded else { return [center] }
  return (max(0, page - 1)...(last ? page : page + 1)).compactMap { neighbor in
    if neighbor == page { return center }
    var cursor = RimeCandidateListIterator()
    guard api.candidate_list_from_index(session, &cursor, Int32(neighbor * size)) else { return nil }
    defer { api.candidate_list_end(&cursor) }
    var words: [String] = []
    while words.count < size && api.candidate_list_next(&cursor) {
      words.append(cursor.candidate.text.map { String(cString: $0) } ?? "")
    }
    return words.isEmpty ? nil : CandidateRow(page: neighbor, words: words)
  }
}

private class CandidateButton: NSButton {
  override var acceptsFirstResponder: Bool { false }
  override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

private final class WordButton: CandidateButton {
  private static let markerFont = NSFont.monospacedDigitSystemFont(ofSize: 14, weight: .medium)
  private static let wordFont = NSFont.systemFont(ofSize: 16)
  private static let selectedFont = NSFont.systemFont(ofSize: 16, weight: .semibold)
  private static let chipColor = NSColor(srgbRed: 18/255, green: 79/255, blue: 172/255, alpha: 1)
  private static let previewColor = NSColor(srgbRed: 72/255, green: 105/255, blue: 158/255, alpha: 1)
  private static let inset: CGFloat = 6
  private static let gap: CGFloat = 4
  private static let gutter: CGFloat = 2
  private let marker: NSAttributedString
  private let word: NSAttributedString
  private let active: Bool
  private let selected: Bool
  let desiredWidth: CGFloat

  init(word: String, marker: String, active: Bool, selected: Bool, blue: NSColor) {
    self.active = active
    self.selected = selected
    let ink: NSColor = selected ? .white : (active ? blue : Self.previewColor)
    self.marker = NSAttributedString(string: marker, attributes: [.font: Self.markerFont, .foregroundColor: ink])
    let paragraph = NSMutableParagraphStyle()
    paragraph.lineBreakMode = .byTruncatingTail
    self.word = NSAttributedString(string: word, attributes: [
      .font: selected ? Self.selectedFont : Self.wordFont, .foregroundColor: ink, .paragraphStyle: paragraph
    ])
    let wordWidth = (word as NSString).size(withAttributes: [.font: Self.selectedFont]).width
    desiredWidth = ceil(2 * Self.gutter + 2 * Self.inset + self.marker.size().width + Self.gap + wordWidth)
    super.init(frame: .zero)
    isBordered = false
    focusRingType = .none
    setButtonType(.momentaryChange)
    toolTip = word
    setAccessibilityLabel(active ? "\(marker) \(word)" : word)
    setAccessibilitySelected(selected)
  }

  required init?(coder: NSCoder) { nil }

  override func draw(_ dirtyRect: NSRect) {
    let chip = NSRect(x: Self.gutter, y: 3, width: max(0, min(desiredWidth, bounds.width) - 2 * Self.gutter),
                      height: max(0, bounds.height - 6))
    if selected || cell?.isHighlighted == true {
      (selected ? Self.chipColor : Self.chipColor.withAlphaComponent(0.12)).setFill()
      NSBezierPath(roundedRect: chip, xRadius: 5, yRadius: 5).fill()
    }
    let markerWidth = ceil(marker.size().width)
    let compact = bounds.width < 60
    let padding: CGFloat = compact ? 2 : Self.inset
    let leading = chip.minX + padding
    let wordX = leading + markerWidth + (compact ? 2 : Self.gap)
    if active {
      marker.draw(at: NSPoint(x: leading, y: round(bounds.midY - marker.size().height / 2)))
    }
    let height = ceil(word.size().height)
    word.draw(in: NSRect(x: wordX, y: round(bounds.midY - height / 2),
                         width: max(0, bounds.maxX - Self.gutter - padding - wordX), height: height))
  }
}

protocol CandidateActions: AnyObject {
  func selectCandidate(_ index: Int) -> Bool
  func page(up: Bool) -> Bool
}

final class BluePanel: NSPanel {
  private let log = Logger(subsystem: "local.inputmethod.BlueRows", category: "CandidateWindow")
  weak var inputController: CandidateActions?
  weak var embeddedHost: NSView?
  var position = NSRect.zero
  var compositionEndRect = NSRect.zero
  private(set) var resolvedAnchor = NSRect.zero
  private(set) var isProvisionalAnchor = true
  private(set) var provisionalDisplayAnchor = NSRect.zero
  private(set) var lastProtectedLineRect = NSRect.zero
  private(set) var lastVisibleFrame = NSRect.zero
  private(set) var lastFlippedAbove = false
  /// Invoked synchronously whenever the candidate window frame changes so visible `GhostPanel` can re-avoid it.
  var onFrameUpdated: ((BluePanel) -> Void)?
  var effectiveAnchor: NSRect {
    if !isProvisionalAnchor && VerifiedCaretAnchor.isValidOnScreen(position) {
      return position
    }
    if VerifiedCaretAnchor.isValidOnScreen(position) {
      return position
    }
    return resolvedAnchor
  }
  let linear = true, vertical = false, inlinePreedit = true, inlineCandidate = false
  override var canBecomeKey: Bool { false }
  override var canBecomeMain: Bool { false }
  private let blue = NSColor(srgbRed: 25/255, green: 103/255, blue: 210/255, alpha: 1)

  init() {
    super.init(contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: true)
    isOpaque = false
    backgroundColor = .clear
    hasShadow = true
    hidesOnDeactivate = false
    level = NSWindow.Level(rawValue: Int(CGShieldingWindowLevel()))
    collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient, .ignoresCycle]
  }

  func clearProvisionalState() {
    isProvisionalAnchor = true
    provisionalDisplayAnchor = .zero
    resolvedAnchor = .zero
    lastProtectedLineRect = .zero
    lastVisibleFrame = .zero
    lastFlippedAbove = false
  }

  func hide() {
    if isVisible { log.debug("Closing candidate window") }
    orderOut(nil)
    embeddedHost?.subviews.forEach { $0.removeFromSuperview() }
    compositionEndRect = .zero
    clearProvisionalState()
  }

  @objc private func pick(_ sender: NSButton) { _ = inputController?.selectCandidate(sender.tag) }
  @objc private func turn(_ sender: NSButton) { _ = inputController?.page(up: sender.tag < 0) }

  private func button(_ title: String, color: NSColor, size: CGFloat, bold: Bool, action: Selector) -> NSButton {
    let button = CandidateButton(title: "", target: self, action: action)
    button.isBordered = false
    button.focusRingType = .none
    button.setButtonType(.momentaryChange)
    button.alignment = .left
    button.lineBreakMode = .byTruncatingTail
    button.attributedTitle = NSAttributedString(string: title, attributes: [
      .font: NSFont.systemFont(ofSize: size, weight: bold ? .semibold : .regular), .foregroundColor: color
    ])
    button.setAccessibilityLabel(title)
    return button
  }

  func update(rows: [CandidateRow], labels: [String], highlighted: Int, page: Int, last: Bool, size: Int) {
    guard !rows.isEmpty else { hide(); return }
    let screens = NSScreen.screens
    let pointer = NSEvent.mouseLocation
    let validPosition = VerifiedCaretAnchor.isFiniteNonZero(position)
    let matchedFrame = validPosition
      ? VerifiedCaretAnchor.screenFrame(containing: position, screens: screens.map(\.frame))
      : nil
    let caretScreen = matchedFrame.flatMap { frame in
      screens.first(where: { VerifiedCaretAnchor.framesApproximatelyEqual($0.frame, frame) })
    }
    guard let screen = caretScreen ?? screens.first(where: { $0.frame.contains(pointer) }) ?? screens.first
    else { hide(); return }
    let usingProvisional = (caretScreen == nil)
    let anchor = usingProvisional ? NSRect(origin: pointer, size: .zero) : position
    let bounds = screen.visibleFrame
    let rowHeight: CGFloat = 30, inset: CGFloat = 7, rail: CGFloat = 25
    // D2: Compact multi-row panel to the active page row when full height fits neither below nor above the line.
    var effectiveRows = rows
    if embeddedHost == nil && !usingProvisional && rows.count > 1 {
      let fullHeight = CGFloat(rows.count) * rowHeight + 4
      let lineEndProbe = VerifiedCaretAnchor.isFiniteNonZero(compositionEndRect) ? compositionEndRect : anchor
      let wrapped = FloatingLayoutCoordinator.isWrappedMultiLine(start: anchor, end: lineEndProbe)
      let lineProbe = wrapped
        ? FloatingLayoutCoordinator.protectedLineRect(start: anchor, end: anchor)
        : FloatingLayoutCoordinator.protectedLineRect(start: anchor, end: lineEndProbe)
      let availBelow = min(lineProbe.minY, anchor.minY) - FloatingLayoutCoordinator.defaultPanelLineGap - bounds.minY
      let availAbove = bounds.maxY - (max(lineProbe.maxY, anchor.maxY) + FloatingLayoutCoordinator.defaultPanelLineGap)
      if availBelow < fullHeight && availAbove < fullHeight {
        let singleHeight = rowHeight + 4
        if availBelow >= singleHeight || availAbove >= singleHeight {
          let activeRows = rows.filter { $0.page == page }
          effectiveRows = activeRows.isEmpty ? [rows[0]] : [activeRows[0]]
        }
      }
    }
    let container = NSView()
    container.wantsLayer = true
    container.layer?.backgroundColor = NSColor.white.cgColor
    container.layer?.cornerRadius = 7
    container.layer?.borderWidth = 1
    container.layer?.borderColor = NSColor(white: 0.86, alpha: 1).cgColor
    let count = effectiveRows.map { $0.words.count }.max() ?? 1
    var widths = [CGFloat](repeating: 1, count: count)
    var cells = [(NSButton, Int, Int)]()
    let height = CGFloat(effectiveRows.count) * rowHeight + 4
    for (rowIndex, row) in effectiveRows.enumerated() {
      let active = row.page == page
      for (column, word) in row.words.enumerated() {
        let marker = column < labels.count ? labels[column] : String(column + 1)
        let cell = WordButton(word: word, marker: marker, active: active,
                              selected: active && column == highlighted, blue: blue)
        cell.target = self
        cell.action = #selector(pick)
        cell.tag = row.page * size + column
        widths[column] = max(widths[column], min(230, cell.desiredWidth))
        cells.append((cell, column, rowIndex))
      }
    }
    let maxCells = max(1, (embeddedHost?.bounds.width ?? bounds.width) - rail - 2 * inset - 8)
    var remaining = maxCells
    for (offset, column) in widths.indices.sorted(by: { widths[$0] < widths[$1] }).enumerated() {
      widths[column] = min(widths[column], floor(remaining / CGFloat(count - offset)))
      remaining -= widths[column]
    }
    let edges = widths.reduce([inset]) { $0 + [$0.last! + $1] }
    let width = edges.last! + rail + inset
    func rowY(_ index: Int) -> CGFloat { height - 2 - CGFloat(index + 1) * rowHeight }
    if effectiveRows.count > 1, let active = effectiveRows.firstIndex(where: { $0.page == page }) {
      let band = NSView(frame: NSRect(x: 3, y: rowY(active), width: width - rail - 5, height: rowHeight))
      band.wantsLayer = true
      band.layer?.backgroundColor = blue.withAlphaComponent(0.07).cgColor
      band.layer?.cornerRadius = 4
      container.addSubview(band)
    }
    for (cell, column, rowIndex) in cells {
      cell.frame = NSRect(x: edges[column], y: rowY(rowIndex), width: widths[column], height: rowHeight)
      container.addSubview(cell)
    }
    for up in [true, false] {
      let enabled = up ? page > 0 : !last
      let arrow = button("", color: blue, size: 11, bold: true, action: #selector(turn))
      let title = up ? "上一页" : "下一页"
      arrow.image = NSImage(systemSymbolName: up ? "chevron.up" : "chevron.down", accessibilityDescription: title)
      arrow.imagePosition = .imageOnly
      arrow.contentTintColor = enabled ? blue : .lightGray
      arrow.setAccessibilityLabel(title)
      arrow.toolTip = title
      arrow.tag = up ? -1 : 1
      arrow.isEnabled = enabled
      arrow.frame = NSRect(x: width - rail - 2, y: up ? height / 2 : 1, width: rail, height: height / 2 - 1)
      container.addSubview(arrow)
    }
    if let host = embeddedHost {
      host.subviews.forEach { $0.removeFromSuperview() }
      container.frame = NSRect(x: 0, y: host.bounds.height - height, width: width, height: height)
      host.addSubview(container)
      return
    }
    let lineEnd = (!usingProvisional && VerifiedCaretAnchor.isFiniteNonZero(compositionEndRect)) ? compositionEndRect : anchor
    let protectedLine = FloatingLayoutCoordinator.protectedLineRect(start: anchor, end: lineEnd)
    let placed = FloatingLayoutCoordinator.computePanelFrame(
      visibleFrame: bounds,
      compositionStartRect: anchor,
      lineRect: usingProvisional ? nil : protectedLine,
      panelSize: NSSize(width: width, height: height),
      panelLineGap: FloatingLayoutCoordinator.defaultPanelLineGap
    )
    let target = placed.frame
    isProvisionalAnchor = usingProvisional
    lastVisibleFrame = bounds
    lastFlippedAbove = placed.flippedAbove
    if usingProvisional {
      // Display-only fallback anchor: NEVER written back to VerifiedCaretAnchor.
      let displayAnchor = NSRect(x: target.minX, y: target.maxY + FloatingLayoutCoordinator.defaultPanelLineGap, width: 0, height: FloatingLayoutCoordinator.defaultLineHeight)
      provisionalDisplayAnchor = displayAnchor
      resolvedAnchor = displayAnchor
      lastProtectedLineRect = FloatingLayoutCoordinator.protectedLineRect(start: displayAnchor, end: displayAnchor)
    } else {
      provisionalDisplayAnchor = .zero
      resolvedAnchor = position
      lastProtectedLineRect = protectedLine
    }
    container.frame = NSRect(origin: .zero, size: target.size)
    contentView = container
    if frame != target { setFrame(target, display: false) }
    if NSApp.isHidden { NSApp.unhideWithoutActivation() }
    if !isVisible { orderFrontRegardless() }
    displayIfNeeded()
    onFrameUpdated?(self)
    log.debug("Candidate window visible=\(self.isVisible) rows=\(rows.count) provisional=\(usingProvisional) flipped=\(placed.flippedAbove) onScreen=\(bounds.contains(self.frame))")
  }
}
