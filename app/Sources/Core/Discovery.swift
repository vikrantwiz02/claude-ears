// Finding the local API: `api.json` in the ears home folder, and the plugin that can
// start the server (`<plugin root>/bin/ears api`).

import Foundation

public struct Endpoint: Codable, Equatable, Sendable {
    public var port: Int
    public var token: String
    public var pid: Int32
    public var version: String

    public init(port: Int, token: String, pid: Int32, version: String = "") {
        self.port = port; self.token = token; self.pid = pid; self.version = version
    }

    enum CodingKeys: String, CodingKey { case port, token, pid, version }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        port = try c.decode(Int.self, forKey: .port)
        token = try c.decode(String.self, forKey: .token)
        pid = try c.decode(Int32.self, forKey: .pid)
        version = c.value(.version, "")
    }

    public var baseURL: URL { URL(string: "http://127.0.0.1:\(port)")! }
}

public enum DiscoveryError: Error, Equatable, CustomStringConvertible {
    case missing
    case unreadable(String)
    case notOwned
    case serverGone
    case noPlugin

    public var description: String {
        switch self {
        case .missing: return "ears is not running yet."
        case .unreadable(let why): return "The ears connection file could not be read (\(why))."
        case .notOwned: return "The ears connection file belongs to another user, so it was ignored."
        case .serverGone: return "ears stopped."
        case .noPlugin: return "The ears plugin was not found. Install it in Claude Code and run /listen once."
        }
    }
}

public enum Discovery {
    /// `EARS_HOME`, or `~/.claude-ears`.
    public static func home(environment: [String: String] = ProcessInfo.processInfo.environment) -> URL {
        if let h = environment["EARS_HOME"], !h.isEmpty {
            return URL(fileURLWithPath: (h as NSString).expandingTildeInPath, isDirectory: true)
        }
        return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".claude-ears", isDirectory: true)
    }

    public static func apiFile(home: URL) -> URL { home.appendingPathComponent("api.json") }

    /// Reads and validates `api.json`. A file owned by someone else is refused.
    public static func readEndpoint(home: URL) throws -> Endpoint {
        let url = apiFile(home: home)
        let fm = FileManager.default
        guard fm.fileExists(atPath: url.path) else { throw DiscoveryError.missing }
        if let owner = (try? fm.attributesOfItem(atPath: url.path))?[.ownerAccountID] as? NSNumber,
           owner.uint32Value != getuid() {
            throw DiscoveryError.notOwned
        }
        do {
            let data = try Data(contentsOf: url)
            let ep = try JSONDecoder().decode(Endpoint.self, from: data)
            guard (1...65535).contains(ep.port), !ep.token.isEmpty else {
                throw DiscoveryError.unreadable("bad port or token")
            }
            return ep
        } catch let e as DiscoveryError {
            throw e
        } catch {
            throw DiscoveryError.unreadable("not valid JSON")
        }
    }

    /// True when a process with this pid exists (ours or not ours).
    public static func pidAlive(_ pid: Int32) -> Bool {
        guard pid > 0 else { return false }
        if kill(pid, 0) == 0 { return true }
        return errno == EPERM
    }

    /// True when something accepts TCP connections on 127.0.0.1:`port` (within `timeout`).
    /// Catches an api.json whose pid now belongs to an unrelated process.
    public static func portOpen(_ port: Int, timeout: Double = 0.5) -> Bool {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        _ = fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK)
        var addr = sockaddr_in()
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = in_port_t(UInt16(truncatingIfNeeded: port).bigEndian)
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        let r = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) }
        }
        if r == 0 { return true }
        guard errno == EINPROGRESS else { return false }
        var pfd = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
        guard poll(&pfd, 1, Int32(timeout * 1000)) == 1 else { return false }
        var err: Int32 = 0
        var len = socklen_t(MemoryLayout<Int32>.size)
        getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &len)
        return err == 0
    }

    /// `api.json` that points at a live `ears api` server, or nil. A pid that now belongs
    /// to another process (after a crash or restart) makes the file stale.
    public static func liveEndpoint(home: URL) -> Endpoint? {
        guard let ep = try? readEndpoint(home: home), pidAlive(ep.pid),
              let cmd = processCommand(ep.pid), isEarsAPI(command: cmd) else { return nil }
        return ep
    }

    /// The command line of a process (`ps -o command= -p <pid>`), or nil if there is none.
    public static func processCommand(_ pid: Int32) -> String? {
        guard pid > 0 else { return nil }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/ps")
        p.arguments = ["-o", "command=", "-p", String(pid)]
        let out = Pipe()
        p.standardOutput = out
        p.standardError = FileHandle.nullDevice
        p.standardInput = FileHandle.nullDevice
        do { try p.run() } catch { return nil }
        let data = out.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        guard p.terminationStatus == 0 else { return nil }
        let cmd = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        return cmd.isEmpty ? nil : cmd
    }

    /// True for the API server: `python … -m ears.cli api`, `bin/ears api` (before its exec),
    /// or the dev mock (`app/dev/mock_api.py`).
    public static func isEarsAPI(command: String) -> Bool {
        let words = command.split(separator: " ").map(String.init)
        guard let i = words.firstIndex(where: { $0 == "ears.cli" || $0.hasSuffix("/bin/ears") || $0 == "ears" }),
              i + 1 < words.count else {
            return words.contains { $0.hasSuffix("/mock_api.py") || $0 == "mock_api.py" }
        }
        return words[i + 1] == "api"
    }

    /// The plugin root: `EARS_PLUGIN_ROOT`, else the newest version folder in the
    /// Claude Code plugin cache. Must contain an executable `bin/ears`.
    public static func pluginRoot(environment: [String: String] = ProcessInfo.processInfo.environment,
                                  cacheDir: URL? = nil) -> URL? {
        let fm = FileManager.default
        func valid(_ u: URL) -> Bool { fm.isExecutableFile(atPath: u.appendingPathComponent("bin/ears").path) }
        if let r = environment["EARS_PLUGIN_ROOT"], !r.isEmpty {
            let u = URL(fileURLWithPath: (r as NSString).expandingTildeInPath, isDirectory: true)
            if valid(u) { return u }
        }
        let cache = cacheDir ?? fm.homeDirectoryForCurrentUser
            .appendingPathComponent(".claude/plugins/cache/ears/ears", isDirectory: true)
        guard let names = try? fm.contentsOfDirectory(atPath: cache.path) else { return nil }
        for name in sortedVersions(names).reversed() {
            let u = cache.appendingPathComponent(name, isDirectory: true)
            if valid(u) { return u }
        }
        return nil
    }

    /// Version-like folder names, oldest first ("0.10.0" after "0.9.1"); others dropped.
    public static func sortedVersions(_ names: [String]) -> [String] {
        func parts(_ s: String) -> [Int]? {
            let p = s.split(separator: ".").map { Int($0) }
            guard !p.isEmpty, p.allSatisfy({ $0 != nil }) else { return nil }
            return p.map { $0! }
        }
        return names.compactMap { n in parts(n).map { (n, $0) } }
            .sorted { a, b in a.1.lexicographicallyPrecedes(b.1) }
            .map { $0.0 }
    }

    /// The plugin version from `<root>/.claude-plugin/plugin.json`.
    public static func pluginVersion(root: URL) -> String? {
        let url = root.appendingPathComponent(".claude-plugin/plugin.json")
        guard let data = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        return obj["version"] as? String
    }
}

/// Exponential backoff for reconnects: 0.5 s, 1, 2, 4, then 5 s.
public struct Backoff: Sendable {
    public var base: Double
    public var cap: Double
    private var attempt = 0
    public init(base: Double = 0.5, cap: Double = 5) { self.base = base; self.cap = cap }
    public mutating func next() -> Double {
        let d = min(cap, base * pow(2, Double(attempt)))
        attempt += 1
        return d
    }
    public mutating func reset() { attempt = 0 }
}
