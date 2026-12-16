// ears-capture: captures the microphone and/or the Mac's system audio and
// writes framed mono 16 kHz Int16 PCM to stdout (format in Frame.swift).
//
//   ears-capture --sources mic,system   capture until SIGINT, SIGTERM or stdin EOF
//   ears-capture --probe                print permission state as JSON, exit 0
//
// Stdout carries only frames (or the probe JSON); every log line goes to stderr.
// Exit codes: 0 normal stop, 2 microphone denied, 3 screen recording denied,
// 4 unsupported macOS, 5 other error.

import AVFoundation
import CoreGraphics
import Foundation

enum ExitCode: Int32 {
    case ok = 0
    case micDenied = 2
    case screenDenied = 3
    case unsupportedOS = 4
    case other = 5
}

let startTimeout: TimeInterval = 10

/// Writes one line to stderr. Never throws or crashes, even if stderr is closed.
func log(_ message: String) {
    writeStderr("ears-capture: \(message)\n")
}

func writeStderr(_ text: String) {
    var text = text
    text.withUTF8 { bytes in
        _ = Darwin.write(STDERR_FILENO, bytes.baseAddress, bytes.count)
    }
}

/// Monotonic seconds since an arbitrary fixed point.
func uptimeSeconds() -> Double {
    Double(DispatchTime.now().uptimeNanoseconds) / 1_000_000_000
}

func fail(_ code: ExitCode, _ message: String) -> Never {
    log(message)
    exit(code.rawValue)
}

/// The app macOS asks permission for: ears.app when the recording was started from it
/// (its launcher sets EARS_RESPONSIBLE_APP), otherwise the terminal that started the helper.
let permissionApp: String = {
    if let app = ProcessInfo.processInfo.environment["EARS_RESPONSIBLE_APP"], !app.isEmpty {
        return app
    }
    if let program = ProcessInfo.processInfo.environment["TERM_PROGRAM"], !program.isEmpty {
        return "your terminal app (\(program))"
    }
    return "the app that runs Claude Code (your terminal)"
}()

let usage = """
    usage: ears-capture --sources mic,system   (mic, system, or both)
           ears-capture --probe
    """

// MARK: - Output

/// Writes whole frames to stdout from one serial queue.
final class Writer: @unchecked Sendable {
    private let queue = DispatchQueue(label: "ears.writer")
    private var broken = false  // only touched on `queue`
    private let onBroken: @Sendable () -> Void

    init(onBroken: @escaping @Sendable () -> Void) {
        self.onBroken = onBroken
    }

    func write(_ frame: Data) {
        queue.async { [self] in
            guard !broken else { return }
            let ok = frame.withUnsafeBytes { raw -> Bool in
                guard var pointer = raw.baseAddress else { return true }
                var remaining = raw.count
                while remaining > 0 {
                    let written = Darwin.write(STDOUT_FILENO, pointer, remaining)
                    if written < 0 {
                        if errno == EINTR { continue }
                        return false
                    }
                    pointer += written
                    remaining -= written
                }
                return true
            }
            if !ok {
                broken = true
                onBroken()
            }
        }
    }

    /// Waits until every queued frame is written.
    func drain() {
        queue.sync {}
    }
}

/// One audio source: buffers in any format -> 16 kHz samples -> 20 ms frames -> writer.
/// Silence is padded in for gaps over 100 ms (see GapFill), so the sample position of
/// every source stays on wall-clock time since capture start.
final class Pipeline: @unchecked Sendable {
    let source: Source
    private let channelMode: ChannelMode
    private let writer: Writer
    private let startUptime: Double
    private let lock = NSLock()
    private var resampler: Resampler?
    private var chunker: FrameChunker
    private var finished = false
    private var errorCount = 0
    /// 16 kHz samples handed to the chunker so far, padding included.
    private var emitted = 0
    private var paddedTotal = 0
    private var lastPushUptime: Double

    init(source: Source, channelMode: ChannelMode, writer: Writer, startUptime: Double) {
        self.source = source
        self.channelMode = channelMode
        self.writer = writer
        self.startUptime = startUptime
        self.lastPushUptime = startUptime
        self.chunker = FrameChunker(source: source)
    }

    var name: String { source == .mic ? "microphone" : "system audio" }

    /// Seconds since the last buffer arrived (or since capture start, before the first one).
    var secondsSinceLastPush: Double {
        lock.withLock { uptimeSeconds() - lastPushUptime }
    }

    func push(_ buffer: AVAudioPCMBuffer) {
        let now = uptimeSeconds()
        lock.withLock {
            guard !finished else { return }
            lastPushUptime = now
            do {
                if let current = resampler, !current.inputFormat.isEqual(buffer.format) {
                    // Device or format changed: drain the old converter so no audio is lost.
                    emit(try current.flush())
                    resampler = nil
                }
                let incoming = Int((Double(buffer.frameLength) * Double(Frame.sampleRate)
                    / buffer.format.sampleRate).rounded())
                let padding = GapFill.padding(elapsed: now - startUptime, emitted: emitted, incoming: incoming)
                if padding > 0 {
                    // Audio before the gap comes first; the converter restarts after it.
                    if let current = resampler { emit(try current.flush()) }
                    pad(padding)
                }
                if resampler == nil {
                    resampler = try Resampler(inputFormat: buffer.format, channelMode: channelMode)
                }
                emit(try resampler!.process(buffer))
            } catch {
                noteError("\(error)")
            }
        }
    }

    func reportError(_ message: String) {
        lock.withLock { noteError(message) }
    }

    /// Writes everything still buffered, including a final partial frame. Later pushes are ignored.
    func finish() {
        lock.withLock {
            guard !finished else { return }
            finished = true
            if let resampler, let rest = try? resampler.flush() { emit(rest) }
            // A source that went quiet before the stop still covers the whole session.
            pad(GapFill.padding(elapsed: uptimeSeconds() - startUptime, emitted: emitted, incoming: 0))
            if let last = chunker.flush() { writer.write(last) }
            if paddedTotal > 0 {
                log("\(name): padded \(String(format: "%.2f", Double(paddedTotal) / Double(Frame.sampleRate))) s "
                    + "of silence in total for gaps")
            }
        }
    }

    /// Caller holds `lock`.
    private func emit(_ samples: [Int16]) {
        emitted += samples.count
        for frame in chunker.append(samples) { writer.write(frame) }
    }

    /// Caller holds `lock`. Writes `count` zero samples.
    private func pad(_ count: Int) {
        guard count > 0 else { return }
        paddedTotal += count
        emit([Int16](repeating: 0, count: count))
    }

    /// Caller holds `lock`. Logs the first error and then every 500th, so a bad stream cannot flood stderr.
    private func noteError(_ message: String) {
        errorCount += 1
        if errorCount == 1 || errorCount % 500 == 0 {
            log("\(name): \(message) (error \(errorCount))")
        }
    }
}

// MARK: - Permissions

func micPermission(requestIfUndetermined: Bool, wait: TimeInterval) -> String {
    switch AVCaptureDevice.authorizationStatus(for: .audio) {
    case .authorized:
        return "granted"
    case .denied, .restricted:
        return "denied"
    case .notDetermined:
        guard requestIfUndetermined else { return "undetermined" }
        let answered = DispatchSemaphore(value: 0)
        let result = LockedValue<Bool?>(nil)
        AVCaptureDevice.requestAccess(for: .audio) { granted in
            result.set(granted)
            answered.signal()
        }
        guard answered.wait(timeout: .now() + wait) == .success, let granted = result.get() else {
            return "undetermined"
        }
        return granted ? "granted" : "denied"
    @unknown default:
        return "undetermined"
    }
}

/// The answer always comes from CGPreflightScreenCaptureAccess(): the request only makes
/// macOS show its prompt (it returns at once, and its result is not a reliable answer).
func screenPermission(requestIfMissing: Bool) -> String {
    if CGPreflightScreenCaptureAccess() { return "granted" }
    if requestIfMissing { _ = CGRequestScreenCaptureAccess() }
    return CGPreflightScreenCaptureAccess() ? "granted" : "denied"
}

final class LockedValue<T>: @unchecked Sendable {
    private let lock = NSLock()
    private var value: T
    init(_ value: T) { self.value = value }
    func get() -> T { lock.withLock { value } }
    func set(_ newValue: T) { lock.withLock { value = newValue } }
}

func micDeniedMessage() -> String {
    "Microphone access is denied. Allow \(permissionApp) in System Settings → Privacy & Security → Microphone, then try again."
}

func screenDeniedMessage() -> String {
    "Screen Recording access is denied, which system audio capture needs. Allow \(permissionApp) in "
        + "System Settings → Privacy & Security → Screen & System Audio Recording, then quit and reopen it."
}

// MARK: - Probe

func runProbe() -> Never {
    // Ask for the microphone first (the prompt waits for an answer, up to the start timeout),
    // then for Screen Recording (macOS shows its prompt and returns at once).
    let mic = micPermission(requestIfUndetermined: true, wait: startTimeout)
    let screen = screenPermission(requestIfMissing: true)
    print("{\"mic\":\"\(mic)\",\"screen\":\"\(screen)\"}")
    exit(ExitCode.ok.rawValue)
}

// MARK: - Capture

final class Capture: @unchecked Sendable {
    let wantMic: Bool
    let wantSystem: Bool
    private let lock = NSLock()
    private var stopping = false
    private var startedSources = 0
    private var writer: Writer!
    private var micPipeline: Pipeline!
    private var systemPipeline: Pipeline!
    private var mic: MicCapture?
    private var system: SystemCapture?
    private var signalSources: [DispatchSourceSignal] = []

    init(wantMic: Bool, wantSystem: Bool) {
        self.wantMic = wantMic
        self.wantSystem = wantSystem
        writer = Writer { [weak self] in self?.stop(reason: "stdout closed") }
        let start = uptimeSeconds()
        micPipeline = Pipeline(source: .mic, channelMode: .first, writer: writer, startUptime: start)
        systemPipeline = Pipeline(source: .system, channelMode: .average, writer: writer, startUptime: start)
    }

    func run() -> Never {
        installStopTriggers()
        DispatchQueue.global().asyncAfter(deadline: .now() + startTimeout) { [self] in
            let ready = lock.withLock { stopping || startedSources == (wantMic ? 1 : 0) + (wantSystem ? 1 : 0) }
            if !ready {
                fail(.other, "capture did not start within \(Int(startTimeout)) s "
                    + "(a permission prompt may be waiting for an answer)")
            }
        }
        if wantSystem {
            let pipeline = systemPipeline!
            let system = SystemCapture(pipeline: pipeline) { error in
                if SystemCapture.isPermissionError(error) { fail(.screenDenied, screenDeniedMessage()) }
                fail(.other, "system audio stopped: \(error.localizedDescription)")
            }
            self.system = system
            Task {
                do {
                    try await system.start()
                    self.markStarted()
                } catch {
                    if SystemCapture.isPermissionError(error) { fail(.screenDenied, screenDeniedMessage()) }
                    fail(.other, "cannot start system audio: \(error.localizedDescription)")
                }
            }
        }
        if wantMic {
            DispatchQueue.global().async { [self] in startMic() }
        }
        dispatchMain()
    }

    private func startMic() {
        switch micPermission(requestIfUndetermined: true, wait: startTimeout) {
        case "granted": break
        case "denied": fail(.micDenied, micDeniedMessage())
        default: return  // no answer yet: the start timeout reports it
        }
        let mic = MicCapture(pipeline: micPipeline) { message in fail(.other, message) }
        do {
            try mic.start()
        } catch {
            fail(.other, "cannot start microphone: \(error)")
        }
        self.mic = mic
        markStarted()
    }

    private func markStarted() {
        lock.withLock { startedSources += 1 }
    }

    private func installStopTriggers() {
        for signalNumber in [SIGINT, SIGTERM] {
            signal(signalNumber, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: signalNumber, queue: .global())
            let name = signalNumber == SIGINT ? "SIGINT" : "SIGTERM"
            source.setEventHandler { [weak self] in self?.stop(reason: name) }
            source.resume()
            signalSources.append(source)
        }
        // stdin EOF means the parent went away (or closed the pipe on purpose).
        let reader = Thread { [weak self] in
            var buffer = [UInt8](repeating: 0, count: 4096)
            while true {
                let count = read(STDIN_FILENO, &buffer, buffer.count)
                if count > 0 { continue }
                if count < 0 && errno == EINTR { continue }
                break
            }
            self?.stop(reason: "stdin closed")
        }
        reader.start()
    }

    /// Stops both sources, writes every buffered sample (with a final partial frame), exits 0.
    func stop(reason: String) {
        let first = lock.withLock { () -> Bool in
            if stopping { return false }
            stopping = true
            return true
        }
        guard first else { return }
        log("stopping: \(reason)")
        DispatchQueue.global().async { [self] in
            mic?.stop()
            if let system {
                let done = DispatchSemaphore(value: 0)
                Task {
                    await system.stop()
                    done.signal()
                }
                _ = done.wait(timeout: .now() + 2)
            }
            // Only requested sources: finishing pads to the stop time, which would
            // otherwise write silence frames for a source nobody asked for.
            if wantMic { micPipeline.finish() }
            if wantSystem { systemPipeline.finish() }
            writer.drain()
            exit(ExitCode.ok.rawValue)
        }
    }
}

// MARK: - Entry point

func parseSources(_ value: String) -> (mic: Bool, system: Bool)? {
    let parts = value.split(separator: ",", omittingEmptySubsequences: false).map {
        $0.trimmingCharacters(in: .whitespaces)
    }
    guard !parts.isEmpty, parts.allSatisfy({ $0 == "mic" || $0 == "system" }) else { return nil }
    return (parts.contains("mic"), parts.contains("system"))
}

func main() -> Never {
    // A closed stdout or stderr must give a write error, never a SIGPIPE crash.
    signal(SIGPIPE, SIG_IGN)
    #if !arch(arm64)
    fail(.unsupportedOS, "ears needs a Mac with Apple Silicon.")
    #else
    let version = ProcessInfo.processInfo.operatingSystemVersion
    guard version.majorVersion >= 14 else {
        fail(.unsupportedOS, "ears needs macOS 14 or later; this Mac runs "
            + "\(version.majorVersion).\(version.minorVersion).\(version.patchVersion).")
    }

    let args = Array(CommandLine.arguments.dropFirst())
    switch args.first {
    case "--probe" where args.count == 1:
        runProbe()
    case "--sources" where args.count == 2:
        guard let sources = parseSources(args[1]) else {
            fail(.other, "bad --sources value \"\(args[1])\": use mic, system or mic,system\n\(usage)")
        }
        Capture(wantMic: sources.mic, wantSystem: sources.system).run()
    case "--help", "-h":
        writeStderr(usage + "\n")
        exit(ExitCode.ok.rawValue)
    default:
        fail(.other, "bad arguments: \(args.joined(separator: " "))\n\(usage)")
    }
    #endif
}

main()
