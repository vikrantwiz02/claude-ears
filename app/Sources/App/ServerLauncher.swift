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
        // liveEndpoint already refuses a pid that is not an `ears api` process (a reused pid
        // after a crash or reboot); the port must answer too.
        if let ep = Discovery.liveEndpoint(home: home), Discovery.portOpen(ep.port) || !mayLaunch { return ep }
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
        let started = Date()
        let deadline = started.addingTimeInterval(240)
        var relaunches = 0
        if process?.isRunning != true {
            progress("Starting ears…")
            try await launch()
        }
        while Date() < deadline {
            let waited = Int(Date().timeIntervalSince(started))
            if waited >= 3 {
                progress("Starting ears (\(waited) s)… The first start after an update can take a minute.")
            }
            // Accept only the server just started (bin/ears execs, so the pid is kept)
            // or one whose port answers; never the stale file it is about to replace.
            if let ep = Discovery.liveEndpoint(home: home),
               ep.pid == process?.processIdentifier || Discovery.portOpen(ep.port) {
                lastFailure = nil
                return ep
            }
            if let p = process, !p.isRunning {
                process = nil
                let line = lastLogLine()
                // Exit 0 with "already running": another server holds the lock (often one
                // that is shutting down). Not a failure: read api.json again, then retry.
                if p.terminationStatus == 0, line.lowercased().contains("already running"), relaunches < 10 {
                    relaunches += 1
                    progress("Another ears server is running; connecting to it…")
                    try await Task.sleep(nanoseconds: 1_000_000_000)
                    if let ep = Discovery.liveEndpoint(home: home), Discovery.portOpen(ep.port) {
                        lastFailure = nil
                        return ep
                    }
                    try await launch()
                    continue
                }
                throw LaunchError.exited(line)
            }
            try await Task.sleep(nanoseconds: 250_000_000)
        }
        throw LaunchError.timedOut
    }

    private func launch() async throws {
        guard let root = Discovery.pluginRoot() else { throw DiscoveryError.noPlugin }
        try? FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        let path = await serverPath()
        let p = Process()
        p.executableURL = root.appendingPathComponent("bin/ears")
        p.arguments = ["api"]
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = path
        env["EARS_PLUGIN_ROOT"] = root.path
        // A recording started from here runs under ears.app, so macOS asks ears.app for
        // Microphone and system-audio access: name it in permission messages.
        env["EARS_RESPONSIBLE_APP"] = "ears"
        env["TERM_PROGRAM"] = "ears.app"
        p.environment = env
        p.currentDirectoryURL = home
        p.standardInput = FileHandle.nullDevice
        FileManager.default.createFile(atPath: logURL.path, contents: nil, attributes: [.posixPermissions: 0o600])
        // stdout too: "ears api is already running." is printed there.
        let log = (try? FileHandle(forWritingTo: logURL)) ?? FileHandle.nullDevice
        p.standardOutput = log
        p.standardError = log
        try p.run()
        process = p
    }

    private func lastLogLine() -> String {
        guard let text = try? String(contentsOf: logURL, encoding: .utf8) else { return "" }
        let last = text.split(whereSeparator: \.isNewline).last.map(String.init) ?? ""
        return String(last.prefix(300))
    }

    private var cachedPath: String?

    /// Apps started from Finder get a minimal PATH; the server needs `uv` and `claude`.
    /// Ask the login shell once per app run (bounded to 3 s, see ShellPath), then add the
    /// usual install folders. Falls back to a fixed PATH when the probe fails.
    private func serverPath() async -> String {
        if let cachedPath { return cachedPath }
        let shell = ProcessInfo.processInfo.environment["SHELL"].flatMap { $0.hasPrefix("/") ? $0 : nil } ?? "/bin/zsh"
        let probed = await Task.detached { await ShellPath.probe(shell: shell, timeout: 3) }.value
        let home = NSHomeDirectory()
        let extra = (ProcessInfo.processInfo.environment["PATH"] ?? "") + ":\(home)/.claude/local:/usr/sbin:/sbin"
        let path = ShellPath.merge(probed: [probed, extra].compactMap { $0 }.joined(separator: ":"), home: home)
        cachedPath = path
        return path
    }
}
