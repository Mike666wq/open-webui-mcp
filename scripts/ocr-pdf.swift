// Usage: swift ocr-pdf.swift < input.pdf > result.json (macOS, offline)
import Foundation
import Vision
import PDFKit
import CryptoKit

let data = FileHandle.standardInput.readDataToEndOfFile()
guard let doc = PDFDocument(data: data), !doc.isLocked, doc.pageCount > 0 else { fatalError("Unreadable PDF") }
let sha = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
var pages = [String]()
for i in 0..<doc.pageCount {
    let text = try autoreleasepool { () throws -> String in
        guard let page = doc.page(at: i) else { fatalError("Missing page") }
        let bounds = page.bounds(for: .cropBox)
        let scale = 2200 / max(bounds.width, bounds.height)
        let size = CGSize(width: bounds.width * scale, height: bounds.height * scale)
        let thumb = page.thumbnail(of: size, for: .cropBox)
        guard let image = thumb.cgImage(forProposedRect: nil, context: nil, hints: nil) else { fatalError("Render failed") }
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["zh-Hans", "en-US"]
        request.usesLanguageCorrection = true
        try VNImageRequestHandler(cgImage: image).perform([request])
        return (request.results ?? []).compactMap { item -> String? in
            guard let line = item.topCandidates(1).first?.string else { return nil }
            let compact = line.lowercased().replacingOccurrences(of: " ", with: "")
            if ["手机端题库", "pc端题库", "ruankaodaren.com", "软考专业备考平台", "免费提供6w+"].contains(where: compact.contains) { return nil }
            return line
        }.joined(separator: "\n")
    }
    pages.append(text)
    if (i+1) % 25 == 0 { FileHandle.standardError.write(Data("Page \(i+1)/\(doc.pageCount)\n".utf8)) }
}
let output = try JSONSerialization.data(withJSONObject: ["sha256":sha,"pages":pages,"format":1],options:[.sortedKeys])
FileHandle.standardOutput.write(output)
