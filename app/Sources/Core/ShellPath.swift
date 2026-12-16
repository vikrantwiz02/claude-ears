// The PATH a login shell would give: apps opened from Finder get a minimal PATH, but the
// API server needs `uv` and `claude`. The probe is bounded: it never waits longer than
// its timeout, kills the shell when it overruns, and reads without blocking (a profile
// that leaves a background process holding stdout cannot hang it).

import Foundation

public enum ShellPath {
    static let marker = "__EARS_PATH__"

    /// The login shell's PATH, or nil when the shell fails or takes longer than `timeout`.
    public static func probe(shell: String, timeout: Double = 3) async -> String? {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: shell)
        p.arguments = ["-l", "-c", "printf '\\n\(marker)%s\\n' \"$PATH\""]
        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = FileHandle.nullDevice
        p.standardInput = FileHandle.nullDevice
        let buffer = LockedData()
        pipe.fileHandleForReading.readabilityHandler = { h in buffer.append(h.availableData) }
        do { try p.run() } catch {
            pipe.fileHandleForReading.readabilityHandler = nil
            return nil
        }
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if let path = parse(buffer.value) { finish(p, pipe); return path }
            if !p.isRunning && Date() > deadline - timeout + 0.05 {
                try? await Task.sleep(nanoseconds: 50_000_000)  // let the last bytes arrive
                finish(p, pipe)
                return parse(buffer.value)
            }
            try? await Task.sleep(nanoseconds: 20_000_000)
        }
        finish(p, pipe)
        return parse(buffer.value)
    }

    private static func finish(_ p: Process, _ pipe: Pipe) {
        pipe.fileHandleForReading.readabilityHandler = nil
        if p.isRunning {
            p.terminate()
            kill(p.processIdentifier, SIGKILL)
        }
        try? pipe.fileHandleForReading.close()
    }

    static func parse(_ data: Data) -> String? {
        let text = String(decoding: data, as: UTF8.self)
        guard let r = text.range(of: marker, options: .backwards) else { return nil }
        let rest = text[r.upperBound...]
        guard let end = rest.firstIndex(of: "\n") else { return nil }  // wait for the whole line
        let path = rest[..<end].trimmingCharacters(in: .whitespaces)
        return path.isEmpty ? nil : path
    }

    /// Used when the probe fails.
    public static func fallback(home: String = NSHomeDirectory()) -> String {
        "/opt/homebrew/bin:/usr/local/bin:\(home)/.local/bin:/usr/bin:/bin"
    }

    /// The probed PATH first, then the fixed folders, without repeats.
    public static func merge(probed: String?, home: String = NSHomeDirectory()) -> String {
        var seen = Set<String>()
        let parts = (probed ?? "").split(separator: ":").map(String.init)
            + fallback(home: home).split(separator: ":").map(String.init)
        return parts.filter { !$0.isEmpty && seen.insert($0).inserted }.joined(separator: ":")
    }
}

final class LockedData: @unchecked Sendable {
    private let lock = NSLock()
    private var data = Data()
    func append(_ d: Data) { lock.lock(); data.append(d); lock.unlock() }
    var value: Data { lock.lock(); defer { lock.unlock() }; return data }
}
