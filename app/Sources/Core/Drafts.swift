// Follow-up drafts. Nothing here sends anything: each builder returns a URL that opens
// a prefilled draft in the target app or site, or text for the clipboard. The user
// reviews and sends it there.

import Foundation

public enum Drafts {
    /// "owner/repo" from a git config's `origin` remote on github.com, or nil.
    public static func githubRepo(gitConfig: String) -> String? {
        var inOrigin = false
        for raw in gitConfig.split(whereSeparator: \.isNewline) {
            let line = raw.trimmingCharacters(in: .whitespaces)
            if line.hasPrefix("[") {
                inOrigin = line.replacingOccurrences(of: " ", with: "") == "[remote\"origin\"]"
                continue
            }
            guard inOrigin, line.hasPrefix("url") else { continue }
            guard let eq = line.firstIndex(of: "=") else { continue }
            let url = line[line.index(after: eq)...].trimmingCharacters(in: .whitespaces)
            return repo(fromRemote: url)
        }
        return nil
    }

    static func repo(fromRemote url: String) -> String? {
        var rest: Substring
        if let r = url.range(of: "github.com:") { rest = url[r.upperBound...] }
        else if let r = url.range(of: "github.com/") { rest = url[r.upperBound...] }
        else { return nil }
        if rest.hasSuffix(".git") { rest = rest.dropLast(4) }
        if rest.hasSuffix("/") { rest = rest.dropLast() }
        let parts = rest.split(separator: "/")
        guard parts.count == 2 else { return nil }
        let ok = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_."))
        guard parts.allSatisfy({ !$0.isEmpty && $0.unicodeScalars.allSatisfy { ok.contains($0) } }) else { return nil }
        return "\(parts[0])/\(parts[1])"
    }

    /// The GitHub repo of a folder (its own .git/config, or the main repo's config for a
    /// git worktree, where .git is a file naming the gitdir), or nil.
    public static func githubRepo(folder: String?) -> String? {
        guard let folder, !folder.isEmpty else { return nil }
        let dotGit = URL(fileURLWithPath: folder).appendingPathComponent(".git")
        var gitDir = dotGit
        var isDir: ObjCBool = false
        guard FileManager.default.fileExists(atPath: dotGit.path, isDirectory: &isDir) else { return nil }
        if !isDir.boolValue {
            guard let text = try? String(contentsOf: dotGit, encoding: .utf8),
                  let line = text.split(whereSeparator: \.isNewline).first(where: { $0.hasPrefix("gitdir:") }) else { return nil }
            let path = line.dropFirst("gitdir:".count).trimmingCharacters(in: .whitespaces)
            gitDir = URL(fileURLWithPath: path, relativeTo: URL(fileURLWithPath: folder, isDirectory: true)).standardizedFileURL
            if let common = try? String(contentsOf: gitDir.appendingPathComponent("commondir"), encoding: .utf8) {
                let c = common.trimmingCharacters(in: .whitespacesAndNewlines)
                gitDir = URL(fileURLWithPath: c, relativeTo: gitDir.appendingPathComponent("x")).standardizedFileURL
            }
        }
        guard let text = try? String(contentsOf: gitDir.appendingPathComponent("config"), encoding: .utf8) else { return nil }
        return githubRepo(gitConfig: text)
    }

    /// New-issue page with title and body filled in (like `gh issue create --web`).
    /// Nothing is created until the user presses Submit there.
    public static func githubIssueURL(repo: String, title: String, body: String) -> URL? {
        var c = URLComponents()
        c.scheme = "https"
        c.host = "github.com"
        c.path = "/\(repo)/issues/new"
        c.queryItems = [URLQueryItem(name: "title", value: String(title.prefix(200))),
                        URLQueryItem(name: "body", value: String(body.prefix(4000)))]
        return c.url
    }

    public static func issueBody(_ todo: Todo, meeting: String?) -> String {
        var s = "From \(meeting ?? "a meeting")"
        s += " (heard at \(Format.clock(todo.t)))."
        if let due = todo.due { s += "\n\nDue: \(due)" }
        return s
    }

    /// Text for a Slack follow-up about someone else's to-do.
    public static func slackFollowUp(_ todo: Todo) -> String {
        let due = todo.due.map { " (\($0))" } ?? ""
        return "Hi \(todo.owner), quick follow-up from the meeting: \(lowerFirst(todo.text))\(due). Thanks!"
    }

    /// Text for a reminder about one of my to-dos.
    public static func reminderText(_ todo: Todo) -> String {
        todo.due.map { "\(todo.text) (due \($0))" } ?? todo.text
    }

    /// Opens Slack without sending anything (the draft text goes to the clipboard).
    public static let slackOpenURL = URL(string: "slack://open")!
    /// Opens Notion without creating a page (the summary goes to the clipboard).
    public static let notionOpenURL = URL(string: "notion://")!

    static func lowerFirst(_ s: String) -> String {
        guard let f = s.first else { return s }
        let second = s.dropFirst().first
        if let second, second.isUppercase { return s }  // keep "PR #12", "API"
        return f.lowercased() + s.dropFirst()
    }

    /// The summary as Markdown, for the clipboard (Notion pastes Markdown as blocks).
    public static func summaryMarkdown(_ s: Summary, title: String) -> String {
        var out = "# \(title)\n\n"
        if !s.decided.isEmpty { out += "## Decided\n" + s.decided.map { "- \($0)" }.joined(separator: "\n") + "\n\n" }
        if !s.openQuestions.isEmpty {
            out += "## Open questions\n" + s.openQuestions.map { "- \($0)" }.joined(separator: "\n") + "\n\n"
        }
        if !s.todos.isEmpty {
            out += "## To-dos\n" + s.todos.map { t in
                "- [\(t.done ? "x" : " ")] \(t.text) (\(t.owner)\(t.due.map { ", due \($0)" } ?? ""))"
            }.joined(separator: "\n") + "\n\n"
        }
        if let f = s.followUp { out += "## Follow-up draft\n\(f.text)\n" }
        return out
    }
}
