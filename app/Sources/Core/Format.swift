// Small pure helpers used by the views: clock text, search highlights, name-fix ranges,
// the term chip, path display and the user's first name.

import Foundation

public enum Format {
    /// "07:05" for 425 s; "1:02:03" past an hour.
    public static func clock(_ seconds: Double) -> String {
        let s = max(0, Int(seconds.isFinite ? seconds : 0))
        let h = s / 3600, m = (s % 3600) / 60, x = s % 60
        if h > 0 { return String(format: "%d:%02d:%02d", h, m, x) }
        return String(format: "%02d:%02d", m, x)
    }

    /// Case- and diacritic-insensitive ranges of `query` in `text`.
    public static func ranges(of query: String, in text: String) -> [Range<String.Index>] {
        let q = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !q.isEmpty else { return [] }
        var out: [Range<String.Index>] = []
        var start = text.startIndex
        while start < text.endIndex,
              let r = text.range(of: q, options: [.caseInsensitive, .diacriticInsensitive], range: start..<text.endIndex) {
            out.append(r)
            start = r.upperBound
        }
        return out
    }

    public static func matches(_ line: Line, query: String) -> Bool {
        let q = query.trimmingCharacters(in: .whitespacesAndNewlines)
        if q.isEmpty { return true }
        if line.isMarker { return !ranges(of: q, in: line.text).isEmpty }
        return !ranges(of: q, in: line.text).isEmpty || !ranges(of: q, in: line.speaker).isEmpty
            || !ranges(of: q, in: line.tr ?? "").isEmpty
    }

    /// Ranges of corrected words (each fix's `to`) in the line text, whole words only.
    public static func fixRanges(_ line: Line) -> [(Range<String.Index>, Fix)] {
        var out: [(Range<String.Index>, Fix)] = []
        for f in line.fixes where !f.to.isEmpty {
            for r in ranges(of: f.to, in: line.text) where isWholeWord(r, in: line.text) {
                if !out.contains(where: { $0.0.overlaps(r) }) { out.append((r, f)) }
            }
        }
        return out.sorted { $0.0.lowerBound < $1.0.lowerBound }
    }

    static func isWholeWord(_ r: Range<String.Index>, in text: String) -> Bool {
        let before = r.lowerBound > text.startIndex ? text[text.index(before: r.lowerBound)] : " "
        let after = r.upperBound < text.endIndex ? text[r.upperBound] : " "
        return !(before.isLetter || before.isNumber) && !(after.isLetter || after.isNumber)
    }

    /// Tooltip for a line with name fixes.
    public static func fixHelp(_ fixes: [Fix]) -> String {
        fixes.map { "Heard \"\($0.from)\", corrected from your names list" }.joined(separator: "\n")
    }

    /// The term for the "What's X here?" chip: the most recent names-list entry that
    /// was said and looks like a term: one word with a digit or 2+ capitals ("E2E", "SSO",
    /// "GraphQL"), not a person's or product's name ("Jun", "Web App").
    public static func chipTerm(lines: [Line], names: [String]) -> String? {
        let terms = names.filter { n in
            let caps = n.filter { $0.isUppercase }.count
            return n.count <= 24 && !n.contains(where: { $0.isWhitespace })
                && (n.contains(where: { $0.isNumber }) || caps >= 2)
        }
        guard !terms.isEmpty else { return nil }
        for l in lines.reversed() {
            for t in terms where ranges(of: t, in: l.text).contains(where: { isWholeWord($0, in: l.text) }) {
                return t
            }
        }
        return nil
    }

    /// "~/Documents/shop" for a path in the home folder.
    public static func tildePath(_ path: String?, home: String = NSHomeDirectory()) -> String {
        guard let path, !path.isEmpty else { return "" }
        if path == home { return "~" }
        if path.hasPrefix(home + "/") { return "~" + path.dropFirst(home.count) }
        return path
    }

    /// First word of the account's full name ("Vikrant"), or nil.
    public static func firstName(fullName: String = NSFullUserName()) -> String? {
        let first = fullName.split(separator: " ").first.map(String.init) ?? ""
        return first.count >= 2 ? first : nil
    }

    /// True when a question from someone else names the user ("Vikrant, can you …").
    public static func isAskedOfMe(_ line: Line, firstName: String?) -> Bool {
        guard line.question, line.speaker != "You", !line.isMarker, let name = firstName, !name.isEmpty else { return false }
        return ranges(of: name, in: line.text).contains { isWholeWord($0, in: line.text) }
    }

    /// Talk-time shares in percent, rounded, in the order given.
    public static func talkShares(_ talk: [String: Double], order: [String]) -> [(String, Double)] {
        let talk = talk.filter { $0.key != "ears" }  // ears' own marker lines are not speech
        let total = talk.values.reduce(0, +)
        guard total > 0 else { return [] }
        var keys = order.filter { talk[$0] != nil }
        for k in talk.keys.sorted() where !keys.contains(k) { keys.append(k) }
        return keys.map { ($0, (talk[$0] ?? 0) / total * 100) }
    }

    /// "12 min left" for free minutes.
    public static func minutesLeft(_ f: FreeMinutes) -> String {
        "\(Int(f.left.rounded(.down))) min left"
    }
}
