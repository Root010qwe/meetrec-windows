// Копирует свежий лог TrueConf (только чтение) в папку meetrec. Больше ничего не делает.
import Foundation
let fm = FileManager.default
let home = fm.homeDirectoryForCurrentUser.path
let src = home + "/Library/Containers/org.trueconf.client/Data/Library/Application Support/TrueConf/Logs"
let dst = home + "/Library/Application Support/Meetrec macOS/tclog"
try? fm.createDirectory(atPath: dst, withIntermediateDirectories: true)
var offsets: [String: UInt64] = [:]
while true {
    if let names = try? fm.contentsOfDirectory(atPath: src) {
        let logs = names.filter { $0.hasSuffix(".log") }.sorted()   // имена = дата_время → сортировка по времени
        for name in logs.suffix(2) {
            let s = src + "/" + name, d = dst + "/" + name
            guard let inH = FileHandle(forReadingAtPath: s) else { continue }
            if !fm.fileExists(atPath: d) { fm.createFile(atPath: d, contents: nil); offsets[name] = 0 }
            if offsets[name] == nil { offsets[name] = (try? fm.attributesOfItem(atPath: d)[.size] as? UInt64) ?? 0 }
            try? inH.seek(toOffset: offsets[name]!)
            let data = inH.readDataToEndOfFile(); inH.closeFile()
            if !data.isEmpty, let outH = FileHandle(forWritingAtPath: d) {
                outH.seekToEndOfFile(); outH.write(data); outH.closeFile()
                offsets[name]! += UInt64(data.count)
            }
        }
        if let old = try? fm.contentsOfDirectory(atPath: dst) {   // храним только 3 последних лога
            for n in old.filter({ $0.hasSuffix(".log") }).sorted().dropLast(3) { try? fm.removeItem(atPath: dst + "/" + n) }
        }
    }
    Thread.sleep(forTimeInterval: 2)
}
