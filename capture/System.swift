// System audio capture: ScreenCaptureKit audio-only stream of the first
// display, leaving out this process's own sound. Video is set to a 2x2
// picture at a very long frame interval and has no output attached.

import AVFoundation
import CoreGraphics
import ScreenCaptureKit

enum SystemCaptureError: Error, CustomStringConvertible {
    case noDisplay

    var description: String {
        switch self {
        case .noDisplay: return "no display found to capture system audio from"
        }
    }
}

final class SystemCapture: NSObject, SCStreamOutput, SCStreamDelegate, @unchecked Sendable {
    private let pipeline: Pipeline
    private let onStopped: @Sendable (Error) -> Void
    private let queue = DispatchQueue(label: "ears.system")
    private let lock = NSLock()
    private var stream: SCStream?
    private var stopping = false

    init(pipeline: Pipeline, onStopped: @escaping @Sendable (Error) -> Void) {
        self.pipeline = pipeline
        self.onStopped = onStopped
    }

    func start() async throws {
        // Opens the window-server connection a command-line tool may not have yet.
        _ = CGMainDisplayID()
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let display = content.displays.first else { throw SystemCaptureError.noDisplay }

        let filter = SCContentFilter(display: display, excludingWindows: [])
        let config = SCStreamConfiguration()
        config.capturesAudio = true
        config.excludesCurrentProcessAudio = true
        config.sampleRate = 48_000
        config.channelCount = 1
        config.width = 2
        config.height = 2
        config.minimumFrameInterval = CMTime(value: 3600, timescale: 1)
        config.showsCursor = false

        let stream = SCStream(filter: filter, configuration: config, delegate: self)
        try stream.addStreamOutput(self, type: .audio, sampleHandlerQueue: queue)
        try await stream.startCapture()
        lock.withLock { self.stream = stream }
        log("system audio: 48000 Hz requested, 1 channel")
    }

    func stop() async {
        let stream: SCStream? = lock.withLock {
            stopping = true
            return self.stream
        }
        try? await stream?.stopCapture()
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .audio, sampleBuffer.isValid,
              let description = sampleBuffer.formatDescription
        else { return }
        let format = AVAudioFormat(cmAudioFormatDescription: description)
        do {
            try sampleBuffer.withAudioBufferList { list, _ in
                guard let buffer = AVAudioPCMBuffer(pcmFormat: format, bufferListNoCopy: list.unsafePointer) else {
                    return
                }
                pipeline.push(buffer)
            }
        } catch {
            pipeline.reportError("cannot read system audio buffer: \(error)")
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        let expected = lock.withLock { stopping }
        if !expected { onStopped(error) }
    }

    /// True when a ScreenCaptureKit error means Screen Recording permission is missing.
    static func isPermissionError(_ error: Error) -> Bool {
        let nsError = error as NSError
        if nsError.domain == SCStreamErrorDomain && nsError.code == SCStreamError.Code.userDeclined.rawValue {
            return true
        }
        return !CGPreflightScreenCaptureAccess()
    }
}
