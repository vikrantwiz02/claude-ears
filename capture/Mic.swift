// Microphone capture: AVAudioEngine with Apple voice processing (echo
// cancellation), other-audio ducking turned down to the minimum so the
// meeting audio is not made quieter.
//
// The engine is kept alive: it restarts when the audio hardware changes
// (headphones connect, default input changes), when it is found stopped
// after a start, and when no microphone audio has arrived for 3 s.

import AVFoundation

enum MicError: Error, CustomStringConvertible {
    case noInputDevice
    case notRunning

    var description: String {
        switch self {
        case .noInputDevice: return "no microphone input device is available"
        case .notRunning: return "the audio engine stopped right after starting"
        }
    }
}

final class MicCapture: @unchecked Sendable {
    static let maxRestartAttempts = 10
    /// No buffer for this long while capturing means the engine is dead: restart it.
    static let silenceTimeout: Double = 3
    /// Wait after a trigger so a burst of hardware notifications causes one restart.
    static let restartDelay: Double = 0.5

    private let engine = AVAudioEngine()
    private let pipeline: Pipeline
    private let onFatal: @Sendable (String) -> Void
    /// Serialises start, restart, liveness checks and stop. Every `var` below is only touched on it.
    private let queue = DispatchQueue(label: "ears.mic")
    private var observer: NSObjectProtocol?
    private var liveness: DispatchSourceTimer?
    private var stopped = false
    /// Restarts in a row that did not bring audio back. Reset when a buffer arrives after a restart.
    private var failedAttempts = 0
    /// Bumped for every restart chain; a scheduled attempt with an older value is a no-op.
    private var generation = 0
    private var restartInProgress = false
    private var lastStartUptime = 0.0

    init(pipeline: Pipeline, onFatal: @escaping @Sendable (String) -> Void) {
        self.pipeline = pipeline
        self.onFatal = onFatal
    }

    func start() throws {
        // Observe before the first start: voice processing often reconfigures (and stops)
        // the engine right after it starts, and that notification must not be missed.
        observer = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange, object: engine, queue: nil
        ) { [weak self] _ in
            self?.handleConfigurationChange()
        }
        try queue.sync {
            startLivenessTimer()
            do {
                try startEngine()
            } catch MicError.notRunning {
                scheduleRestart(reason: "audio engine stopped right after starting")
            }
        }
    }

    func stop() {
        if let observer { NotificationCenter.default.removeObserver(observer) }
        queue.sync {
            stopped = true
            generation += 1
            liveness?.cancel()
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
        }
    }

    /// On `queue`.
    private func startEngine() throws {
        let input = engine.inputNode
        if !input.isVoiceProcessingEnabled {
            try input.setVoiceProcessingEnabled(true)
        }
        input.voiceProcessingOtherAudioDuckingConfiguration =
            AVAudioVoiceProcessingOtherAudioDuckingConfiguration(enableAdvancedDucking: false, duckingLevel: .min)

        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else { throw MicError.noInputDevice }

        input.removeTap(onBus: 0)
        let pipeline = self.pipeline
        input.installTap(onBus: 0, bufferSize: 4096, format: format) { buffer, _ in
            pipeline.push(buffer)
        }
        engine.prepare()
        try engine.start()
        guard engine.isRunning else { throw MicError.notRunning }
        lastStartUptime = uptimeSeconds()
        log("microphone: \(Int(format.sampleRate)) Hz, \(format.channelCount) channel(s), voice processing on")
    }

    /// On `queue`. Once a second: restart if the engine stopped or no audio arrived for 3 s.
    private func startLivenessTimer() {
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + 1, repeating: 1)
        timer.setEventHandler { [weak self] in self?.checkLiveness() }
        timer.resume()
        liveness = timer
    }

    /// On `queue`.
    private func checkLiveness() {
        guard !stopped, !restartInProgress else { return }
        let silentFor = pipeline.secondsSinceLastPush
        let sinceStart = uptimeSeconds() - lastStartUptime
        if silentFor < sinceStart {
            failedAttempts = 0  // audio arrived since the last (re)start
        }
        if !engine.isRunning {
            scheduleRestart(reason: "audio engine stopped")
        } else if silentFor >= MicCapture.silenceTimeout && sinceStart >= MicCapture.silenceTimeout {
            scheduleRestart(reason: "no microphone audio for \(Int(MicCapture.silenceTimeout)) s")
        }
    }

    /// From any thread. The engine stops itself on a hardware change and then posts this;
    /// a notification that leaves the engine running (for example one caused by our own
    /// restart) needs nothing, and the liveness check still covers it.
    private func handleConfigurationChange() {
        queue.async { [self] in
            guard !engine.isRunning else { return }
            scheduleRestart(reason: "audio device changed")
        }
    }

    /// On `queue`. Starts one restart chain unless one is already running.
    private func scheduleRestart(reason: String) {
        guard !stopped, !restartInProgress else { return }
        restartInProgress = true
        generation += 1
        let chain = generation
        log("microphone: \(reason), restarting")
        queue.asyncAfter(deadline: .now() + MicCapture.restartDelay) { [self] in attemptRestart(chain: chain) }
    }

    /// On `queue`.
    private func attemptRestart(chain: Int) {
        guard !stopped, chain == generation else { return }
        failedAttempts += 1
        if failedAttempts > MicCapture.maxRestartAttempts {
            restartInProgress = false
            onFatal("microphone did not recover after \(MicCapture.maxRestartAttempts) restarts")
            return
        }
        engine.stop()
        engine.inputNode.removeTap(onBus: 0)
        do {
            try startEngine()
            restartInProgress = false  // the liveness check confirms audio actually flows
        } catch {
            log("microphone: restart attempt \(failedAttempts) failed: \(error)")
            queue.asyncAfter(deadline: .now() + 1) { [self] in attemptRestart(chain: chain) }
        }
    }
}
