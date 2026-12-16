// Finds the running API server, or starts `<plugin root>/bin/ears api` and waits for
// its api.json. The server exits by itself 60 s after this app's event stream is gone.

import Foundation

enum LaunchError: Error, CustomStringConvertible {
    case exited(String)
    case timedOut
    case notRunning

    var description: String {
        switch self {
        case .exited(let why):
            return why.isEmpty ? "ears could not start. Run /listen once in Claude Code, then try again." : "ears could not start: \(why)"
        case .timedOut: return "ears is taking too long to start. Run /listen once in Claude Code, then try again."
        case .notRunning: return "ears is not running."
        }
    }
}

actor ServerLauncher {
    let home: URL
    /// Set EARS_NO_LAUNCH=1 to only connect to a server that is already running (dev, mock).
    let mayLaunch: Bool
    private var process: Process?
    /// After a failed start, wait before trying again (a broken install would otherwise
    /// be started every few seconds).
    private var lastFailure: (at: Date, error: Error)?
    private let retryAfterFailure: TimeInterval = 30
    private var logURL: URL { home.appendingPathComponent("app-api.log") }
    private let progress: @Sendable (String) -> Void

    init(home: URL, environment: [String: String] = ProcessInfo.processInfo.environment,
         progress: @escaping @Sendable (String) -> Void) {
        self.home = home
        self.mayLaunch = environment["EARS_NO_LAUNCH"] != "1"
        self.progress = progress
    }

    func endpoint() async throws -> Endpoint {
        if let ep = Discovery.liveEndpoint(home: home) {
            // A pid can be reused after a crash or restart: also check the port answers.
            if Discovery.portOpen(ep.port) || !mayLaunch { return ep }
        }
        guard mayLaunch else { throw LaunchError.notRunning }
        if let f = lastFailure, Date().timeIntervalSince(f.at) < retryAfterFailure, process?.isRunning != true {
            throw f.error
        }
        do {
            return try await launchAndWait()
        } catch {
            lastFailure = (Date(), error)
            throw error
        }
    }

    private func launchAndWait() async throws -> Endpoint {
        if process?.isRunning != true { try launch() }
        progress("Starting ears… The first start after an update can take a minute.")
        let deadline = Date().addingTimeInterval(240)
        while Date() < deadline {
            if let ep = Discovery.liveEndpoint(home: home) { lastFailure = nil; return ep }
            if let p = process, !p.isRunning {
                process = nil
                throw LaunchError.exited(lastLogLine())
            }
            try await Task.sleep(nanoseconds: 250_000_000)
        }
        throw LaunchError.timedOut
    }

    private func launch() throws {
        guard let root = Discovery.pluginRoot() else { throw DiscoveryError.noPlugin }
        try? FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        let p = Process()
        p.executableURL = root.appendingPathComponent("bin/ears")
        p.arguments = ["api"]
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = Self.loginPath(current: env["PATH"])
        env["EARS_PLUGIN_ROOT"] = root.path
        p.environment = env
        p.currentDirectoryURL = home
        p.standardInput = FileHandle.nullDevice
        p.standardOutput = FileHandle.nullDevice
        FileManager.default.createFile(atPath: logURL.path, contents: nil, attributes: [.posixPermissions: 0o600])
        p.standardError = (try? FileHandle(forWritingTo: logURL)) ?? FileHandle.nullDevice
        try p.run()
        process = p
    }

    private func lastLogLine() -> String {
        guard let text = try? String(contentsOf: logURL, encoding: .utf8) else { return "" }
        let last = text.split(whereSeparator: \.isNewline).last.map(String.init) ?? ""
        return String(last.prefix(300))
    }

    /// Apps started from Finder get a minimal PATH; the server needs `uv` and `claude`.
    /// Ask the login shell once, and add the usual install folders.
    static func loginPath(current: String?) -> String {
        var parts: [String] = []
        let shell = ProcessInfo.processInfo.environment["SHELL"].flatMap { $0.hasPrefix("/") ? $0 : nil } ?? "/bin/zsh"
        let p = Process()
        p.executableURL = URL(fileURLWithPath: shell)
        p.arguments = ["-l", "-c", "printf '\\n__EARS_PATH__%s' \"$PATH\""]
        let out = Pipe()
        p.standardOutput = out
        p.standardError = FileHandle.nullDevice
        p.standardInput = FileHandle.nullDevice
        if (try? p.run()) != nil {
            let deadline = Date().addingTimeInterval(3)
            while p.isRunning && Date() < deadline { usleep(20_000) }
            if p.isRunning { p.terminate() }
            let data = out.fileHandleForReading.readDataToEndOfFile()
            // Profiles may print things; take only what follows the marker.
            let text = String(decoding: data, as: UTF8.self)
            if let r = text.range(of: "__EARS_PATH__", options: .backwards) {
                parts += text[r.upperBound...].trimmingCharacters(in: .whitespacesAndNewlines)
                    .split(separator: ":").map(String.init)
            }
        }
        let home = NSHomeDirectory()
        parts += (current ?? "").split(separator: ":").map(String.init)
        parts += ["\(home)/.local/bin", "\(home)/.claude/local", "/opt/homebrew/bin", "/usr/local/bin",
                  "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
        var seen = Set<String>()
        return parts.filter { !$0.isEmpty && seen.insert($0).inserted }.joined(separator: ":")
    }
}
