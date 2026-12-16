// Which answer the Live tab shows, Pin, the "Also asked" queue and the rewrite
// (More detail / Shorter / EN / 日本語 / Hindi) being shown for it.

import Foundation

public struct LiveFocus: Equatable, Sendable {
    /// eid of the answer in the Live card.
    public private(set) var current: String?
    public private(set) var pinned = false
    /// Questions that arrived while pinned, oldest first.
    public private(set) var queue: [String] = []
    /// The rewrite shown for `current`: nil is the original answer.
    public var display: String?

    public init() {}

    /// A new meeting answer (question or wake word) arrived.
    public mutating func receive(_ a: Answer) {
        guard a.isMeetingAnswer, a.variantOf == nil, a.eid != current, !queue.contains(a.eid) else { return }
        if pinned && current != nil {
            queue.append(a.eid)
        } else {
            current = a.eid
            display = nil
        }
    }

    public mutating func togglePin() {
        guard current != nil else { return }
        pinned.toggle()
    }

    /// Show a queued question; this unpins.
    public mutating func pick(_ eid: String) {
        guard let i = queue.firstIndex(of: eid) else { return }
        queue.remove(at: i)
        pinned = false
        current = eid
        display = nil
    }

    /// An answer turned out to need no reply (small talk): it leaves the card and the
    /// queue, and the card goes back to `fallback` (the previous answer), if any.
    public mutating func skip(_ eid: String, fallback: String?) {
        queue.removeAll { $0 == eid }
        guard current == eid else { return }
        if let next = queue.first, pinned {
            queue.removeFirst()
            current = next
        } else {
            current = fallback
            pinned = false
        }
        display = nil
    }

    /// Another answer to the same question finished first: show it instead.
    public mutating func replace(_ old: String, with new: String) {
        if current == old { current = new; display = nil }
        queue = queue.map { $0 == old ? new : $0 }
        var seen = Set<String>()
        queue = queue.filter { seen.insert($0).inserted && $0 != current }
    }

    public mutating func reset() { self = LiveFocus() }
}

public enum AnswerLanguage {
    /// "en", "ja" or "hi" for an answer, from its question line, else from its text.
    public static func of(lineLang: String?, text: String) -> String {
        if let l = lineLang, ["en", "ja", "hi"].contains(l) { return l }
        if text.unicodeScalars.contains(where: { (0x3040...0x30FF).contains($0.value) || (0x4E00...0x9FFF).contains($0.value) }) {
            return "ja"
        }
        return "en"
    }
}

/// What "More detail" / "Shorter" does, given the setting the original was written with.
public enum LengthToggle {
    /// The rewrite the button asks for when the current display is `display`.
    /// Returns nil when the button should go back to the original.
    public static func target(answerLength: String, display: String?) -> String? {
        let longer = answerLength != "detailed"
        if longer { return display == "detail" ? nil : "detail" }
        return display == "shorter" ? nil : "shorter"
    }

    public static func label(answerLength: String, display: String?) -> String {
        switch target(answerLength: answerLength, display: display) {
        case "detail": return "More detail"
        case "shorter": return "Shorter"
        default: return answerLength == "detailed" ? "More detail" : "Shorter"
        }
    }
}
