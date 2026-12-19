// Finder supplies the two draggable icons and their localized captions.
import AppKit

let args = CommandLine.arguments
let size = NSSize(width: 640, height: 400)
let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 1280, pixelsHigh: 800,
    bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
    colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
bitmap.size = size
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: bitmap)
func color(_ hex: Int) -> NSColor {
    NSColor(srgbRed: CGFloat(hex >> 16)/255, green: CGFloat((hex >> 8) & 255)/255,
            blue: CGFloat(hex & 255)/255, alpha: 1)
}
let all = NSRect(origin: .zero, size: size)
NSGradient(starting: color(0x112337), ending: color(0x091420))!.draw(in: all, angle: -90)
// Neutral backing keeps Finder labels readable in both appearances.
color(0x919ba6).setFill()
for x in [155,485] {
    NSBezierPath(roundedRect: NSRect(x:x-85, y:105, width:170, height:34), xRadius:10, yRadius:10).fill()
}
let title = NSAttributedString(string: args[1], attributes: [
    .font: NSFont.systemFont(ofSize: 28, weight: .semibold), .foregroundColor: NSColor.white])
let left = (640-title.size().width-56)/2
NSImage(contentsOfFile: args[2])!.draw(in: NSRect(x:left, y:319, width:48, height:48))
title.draw(at: NSPoint(x:left+56, y:343-title.size().height/2))
let blue = color(0x19b6ff)
let arrow = NSBezierPath()
arrow.move(to: NSPoint(x:265,y:197))
arrow.line(to: NSPoint(x:375,y:197))
arrow.move(to: NSPoint(x:355,y:217))
arrow.line(to: NSPoint(x:375,y:197))
arrow.line(to: NSPoint(x:355,y:177))
arrow.lineWidth = 7
arrow.lineCapStyle = .round
arrow.lineJoinStyle = .round
blue.setStroke()
arrow.stroke()

// Finder's 400 pt window includes the title bar, clipping the bottom of the bitmap.
let visibleBottom: CGFloat = 32
func oval(_ rx: CGFloat, _ ry: CGFloat) -> NSBezierPath {
    NSBezierPath(ovalIn: NSRect(x: size.width/2 - rx, y: visibleBottom - 29 - ry,
                               width: 2*rx, height: 2*ry))
}
let rim = oval(271, 88)
color(0x162b40).setFill()
rim.fill()
color(0x39546b).setStroke()
rim.stroke()
NSGradient(colors: [0x02101e, 0x11293b, 0x79aec3, 0x294c64, 0x0b1628, 0x3c6f88, 0x82abbe, 0x091324]
    .map { color($0).withAlphaComponent(0.59) },
    atLocations: [0, 0.18, 0.31, 0.39, 0.5, 0.7, 0.78, 1], colorSpace: .sRGB)!
    .draw(in: oval(268, 86), angle: -1)
for i in 0..<32 {
    let groove = oval(264 - CGFloat(i)*4.8, 85 - CGFloat(i)*1.22)
    let heavy = i % 7 == 1
    groove.lineWidth = heavy ? 1.7 : 0.64
    color(0x041221).withAlphaComponent(heavy ? 0.78 : 0.57).setStroke()
    groove.stroke()
}
let labelRim = oval(111, 51)
color(0x081321).setFill()
labelRim.fill()
color(0x304557).setStroke()
labelRim.stroke()
NSGradient(colors: [0xec7618, 0xffb742, 0xff8721].map(color))!.draw(in: oval(99, 48), angle: -3)
color(0x693708).withAlphaComponent(0.4).setStroke()
oval(92, 45).stroke()
try bitmap.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: args[3]))
