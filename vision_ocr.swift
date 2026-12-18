import Foundation
import Vision
import CoreGraphics
import ImageIO

struct OCRBlock {
    let text: String
    let confidence: Double
    let cx: Int
    let cy: Int
    let x: Int
    let y: Int
    let w: Int
    let h: Int
}

func emitJSON(_ obj: [String: Any], exitCode: Int32 = 0) -> Never {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: []),
       let s = String(data: data, encoding: .utf8) {
        print(s)
    } else {
        print("{\"ok\":false,\"error\":\"json_serialization_failed\"}")
    }
    exit(exitCode)
}

let args = Array(CommandLine.arguments.dropFirst())
if args.isEmpty {
    emitJSON(["ok": false, "error": "Usage: fast-vision-ocr <image_path> [--fast] | fast-vision-ocr --list-windows"], exitCode: 1)
}

if args.contains("--list-windows") {
    let t0 = DispatchTime.now().uptimeNanoseconds
    let mainBounds = CGDisplayBounds(CGMainDisplayID())
    let screenW = Double(mainBounds.width)
    let screenH = Double(mainBounds.height)

    let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    let rawList = (CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]]) ?? []
    var windows: [[String: Any]] = []
    windows.reserveCapacity(rawList.count)

    for info in rawList {
        guard let wid = info[kCGWindowNumber as String] as? Int else { continue }
        let owner = (info[kCGWindowOwnerName as String] as? String) ?? ""
        let name = (info[kCGWindowName as String] as? String) ?? ""
        let pid = (info[kCGWindowOwnerPID as String] as? Int) ?? 0
        let layer = (info[kCGWindowLayer as String] as? Int) ?? 0

        var rect = CGRect.zero
        if let bDict = info[kCGWindowBounds as String] as? NSDictionary,
           let parsed = CGRect(dictionaryRepresentation: bDict as CFDictionary) {
            rect = parsed
        }
        if rect.width <= 1 || rect.height <= 1 { continue }

        windows.append([
            "window_id": wid,
            "owner_name": owner,
            "window_name": name,
            "owner_pid": pid,
            "layer": layer,
            "bounds": [
                "x": Double(rect.origin.x),
                "y": Double(rect.origin.y),
                "width": Double(rect.size.width),
                "height": Double(rect.size.height)
            ]
        ])
    }

    let elapsedMs = ((Double(DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000.0) * 100).rounded() / 100
    emitJSON([
        "ok": true,
        "query_ms": elapsedMs,
        "screen_width": screenW,
        "screen_height": screenH,
        "count": windows.count,
        "windows": windows
    ])
}

let isFast = args.contains("--fast")
guard let imagePath = args.first(where: { !$0.hasPrefix("-") }) else {
    emitJSON(["ok": false, "error": "missing_image_path"], exitCode: 1)
}

let fileURL = URL(fileURLWithPath: (imagePath as NSString).expandingTildeInPath)
guard let src = CGImageSourceCreateWithURL(fileURL as CFURL, nil),
      let cgImg = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
    emitJSON(["ok": false, "error": "failed_to_load_image: \(fileURL.path)"], exitCode: 1)
}

let imgW = cgImg.width
let imgH = cgImg.height

let t0 = DispatchTime.now().uptimeNanoseconds
let request = VNRecognizeTextRequest()
request.recognitionLevel = isFast ? .fast : .accurate
request.recognitionLanguages = ["zh-Hans", "zh-Hant", "en-US"]
request.usesLanguageCorrection = !isFast

let handler = VNImageRequestHandler(cgImage: cgImg, options: [:])
do {
    try handler.perform([request])
} catch {
    emitJSON(["ok": false, "error": "vision_failed: \(error.localizedDescription)"], exitCode: 1)
}
let ocrMs = ((Double(DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000.0) * 100).rounded() / 100

let observations = request.results ?? []
var items: [OCRBlock] = []
items.reserveCapacity(observations.count)

for obs in observations {
    guard let top = obs.topCandidates(1).first else { continue }
    let text = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
    if text.isEmpty { continue }
    let b = obs.boundingBox
    let x = Int((b.origin.x * Double(imgW)).rounded())
    let y = Int(((1.0 - b.origin.y - b.size.height) * Double(imgH)).rounded())
    let w = Int((b.size.width * Double(imgW)).rounded())
    let h = Int((b.size.height * Double(imgH)).rounded())
    let cx = Int(((b.origin.x + b.size.width * 0.5) * Double(imgW)).rounded())
    let cy = Int(((1.0 - (b.origin.y + b.size.height * 0.5)) * Double(imgH)).rounded())
    let conf = ((Double(top.confidence) * 1000).rounded()) / 1000
    items.append(OCRBlock(text: text, confidence: conf, cx: cx, cy: cy, x: x, y: y, w: w, h: h))
}

items.sort { abs($0.cy - $1.cy) > 8 ? $0.cy < $1.cy : $0.cx < $1.cx }

let serializedBlocks: [[String: Any]] = items.map { item in
    [
        "text": item.text,
        "confidence": item.confidence,
        "center_px": [item.cx, item.cy],
        "bbox_px": [item.x, item.y, item.w, item.h]
    ]
}

emitJSON([
    "ok": true,
    "ocr_ms": ocrMs,
    "mode": isFast ? "fast" : "accurate",
    "image_width": imgW,
    "image_height": imgH,
    "count": serializedBlocks.count,
    "blocks": serializedBlocks
])
