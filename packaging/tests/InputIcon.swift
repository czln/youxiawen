import CoreGraphics
import Foundation

// The input menu and the caret switcher can draw the same 16 pt template.
// Measure its visible strokes, including on Retina screens, not just the page.
let file = URL(fileURLWithPath: CommandLine.arguments[1])
guard let document = CGPDFDocument(file as CFURL), document.numberOfPages == 1,
      let page = document.page(at: 1),
      page.getBoxRect(.mediaBox) == CGRect(x: 0, y: 0, width: 16, height: 16) else {
  fatalError("Expected one 16 pt input source template")
}
for scale in [1, 2] {
  let side = 16 * scale
  guard let context = CGContext(data: nil, width: side, height: side,
          bitsPerComponent: 8, bytesPerRow: side * 4, space: CGColorSpaceCreateDeviceRGB(),
          bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue),
        let bytes = context.data?.assumingMemoryBound(to: UInt8.self) else {
    fatalError("Could not render the input source template")
  }
  context.scaleBy(x: CGFloat(scale), y: CGFloat(scale))
  context.drawPDFPage(page)
  var ink = CGRect.null
  for pixel in 0..<(side * side) where bytes[pixel * 4 + 3] >= 128 {
    ink = ink.union(CGRect(x: pixel % side, y: pixel / side, width: 1, height: 1))
  }
  print("Input source icon \(scale)x: \(Int(ink.width)) × \(Int(ink.height)) px")
  let factor = CGFloat(scale)
  guard (10...12).contains(ink.width / factor), (9...11).contains(ink.height / factor),
        abs(ink.midX - CGFloat(side) / 2) <= 0.5, abs(ink.midY - CGFloat(side) / 2) <= 0.5 else {
    fputs("Input source icon is oversized, too small or off center\n", stderr)
    exit(1)
  }
}
