// Inkwell colour picker: the macOS colour panel (NSColorPanel), live.
// Usage: npr_colorpicker '#rrggbb' ['Title']
// Prints '#rrggbb' (sRGB) on stdout each time the colour changes; exits when the panel closes.
// Built once by the add-in with swiftc (Command Line Tools); osascript's `choose color` is the
// fallback, but its `activate` alone costs ~2 s.
import AppKit

func parse(_ s: String) -> NSColor {
    var h = s.trimmingCharacters(in: .whitespaces)
    if h.hasPrefix("#") { h.removeFirst() }
    guard h.count == 6, let v = UInt32(h, radix: 16) else { return .gray }
    return NSColor(srgbRed: CGFloat((v >> 16) & 255) / 255, green: CGFloat((v >> 8) & 255) / 255,
                   blue: CGFloat(v & 255) / 255, alpha: 1)
}

func hex(_ c: NSColor) -> String {
    guard let s = c.usingColorSpace(.sRGB) else { return "" }
    let f = { (x: CGFloat) in Int((max(0, min(1, x)) * 255).rounded()) }
    return String(format: "#%02x%02x%02x", f(s.redComponent), f(s.greenComponent), f(s.blueComponent))
}

final class Picker: NSObject, NSWindowDelegate {
    var last = ""
    @objc func changed(_ sender: NSColorPanel) {
        let h = hex(sender.color)
        if h != last && !h.isEmpty {
            last = h
            print(h); fflush(stdout)
        }
    }
    func windowWillClose(_ n: Notification) { exit(0) }
}

let args = CommandLine.arguments
let app = NSApplication.shared
app.setActivationPolicy(.accessory)          // no Dock icon, no menu bar
let picker = Picker()
let panel = NSColorPanel.shared
panel.showsAlpha = false
panel.isContinuous = true
panel.color = parse(args.count > 1 ? args[1] : "#808080")
picker.last = hex(panel.color)
panel.setTarget(picker)
panel.setAction(#selector(Picker.changed(_:)))
panel.delegate = picker
if args.count > 2 { panel.title = args[2] }
panel.level = .floating
app.activate(ignoringOtherApps: true)
panel.makeKeyAndOrderFront(nil)
// the add-in closes stdin (or kills us) when another swatch is clicked or the palette goes away
DispatchQueue.global().async {
    while readLine() != nil {}
    DispatchQueue.main.async { exit(0) }
}
app.run()
