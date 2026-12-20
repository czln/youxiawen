import CoreGraphics
import Foundation

// On the 2x Mac the caret draws a 20 pt wide image inside a 23 pt high
// selection. An odd page height avoids rounding the keycap down by one
// physical pixel. Keep half a point clear on both sides of the 16 pt keycap.
let canvas = CGRect(x: 0, y: 0, width: 22, height: 17)
let plate = canvas.insetBy(dx: 0, dy: 0.5)
let palette = CGRect(x: 0, y: 0, width: 16, height: 16)

func render(_ scale: Int, draw: (CGContext) -> Void) -> [Int] {
  let w = Int(canvas.width) * scale, h = Int(canvas.height) * scale
  guard let context = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8,
          bytesPerRow: w * 4, space: CGColorSpaceCreateDeviceRGB(),
          bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue),
        let bytes = context.data?.assumingMemoryBound(to: UInt8.self) else {
    fatalError("Could not render the input source template")
  }
  context.scaleBy(x: CGFloat(scale), y: CGFloat(scale))
  draw(context)
  return (0..<(w * h)).map { Int(bytes[$0 * 4 + 3]) }
}

func template(_ path: String, pageSize: CGRect, scale: Int) -> [Int] {
  let file = URL(fileURLWithPath: path)
  guard let document = CGPDFDocument(file as CFURL), document.numberOfPages == 1,
        let page = document.page(at: 1), page.getBoxRect(.mediaBox) == pageSize else {
    fatalError("Unexpected page size or count in \(file.lastPathComponent)")
  }
  return render(scale) { context in
    context.translateBy(x: canvas.midX - pageSize.midX, y: canvas.midY - pageSize.midY)
    context.drawPDFPage(page)
  }
}

func bounds(_ pixels: [Int], width: Int) -> CGRect {
  var ink = CGRect.null
  for i in pixels.indices where pixels[i] >= 128 {
    ink = ink.union(CGRect(x: i % width, y: i / width, width: 1, height: 1))
  }
  return ink
}

precondition(CommandLine.arguments.count == 3, "Expected menu and palette PDFs")
for scale in [1, 2] {
  let w = Int(canvas.width) * scale
  let menu = template(CommandLine.arguments[1], pageSize: canvas, scale: scale)
  let glyph = template(CommandLine.arguments[2], pageSize: palette, scale: scale)
  let keycap = render(scale) { context in
    context.addPath(CGPath(roundedRect: plate, cornerWidth: 5, cornerHeight: 5, transform: nil))
    context.fillPath()
  }
  // The glyph must be a transparent cutout. White ink would disappear when tinted.
  let error = menu.indices.reduce(0) { $0 + abs(menu[$1] + glyph[$1] - keycap[$1]) }
  precondition(error < menu.count * 3, "Keycap outline or transparent cutout has changed")
  let mark = bounds(glyph, width: w)
  let factor = CGFloat(scale)
  precondition((10...12).contains(mark.width / factor) && (9...11).contains(mark.height / factor)
    && abs(mark.midX / factor - canvas.midX) <= 0.5
    && abs(mark.midY / factor - canvas.midY) <= 0.75, "Unexpected glyph size or position")
  if scale == 2 {
    precondition(bounds(menu, width: w) == CGRect(x: 0, y: 1, width: 44, height: 32),
                 "Expected a centered Retina keycap with one clear row on each side")
  }
  print("Input source \(scale)x: keycap \(22 * scale) × \(16 * scale), glyph \(Int(mark.width)) × \(Int(mark.height)) px")
}
