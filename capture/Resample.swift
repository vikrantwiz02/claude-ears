// Converts audio buffers of any PCM format, rate and channel count into
// mono 16 kHz Int16 samples, keeping converter state between calls so a live
// stream resamples without gaps.

import AVFoundation

enum ChannelMode: Sendable {
    /// Keep channel 0 only (voice-processed mic: the processed voice is on channel 0).
    case first
    /// Average all channels.
    case average
}

enum ResampleError: Error, CustomStringConvertible {
    case badFormat(String)
    case conversion(String)

    var description: String {
        switch self {
        case .badFormat(let detail): return "unsupported audio format: \(detail)"
        case .conversion(let detail): return "audio conversion failed: \(detail)"
        }
    }
}

final class Resampler {
    static let outputFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: Double(Frame.sampleRate),
                                            channels: 1, interleaved: true)!

    let inputFormat: AVAudioFormat
    private let channelMode: ChannelMode
    /// Float32 non-interleaved, same rate and channels as the input.
    private let floatFormat: AVAudioFormat
    /// Present when the input is not already Float32 non-interleaved.
    private let formatConverter: AVAudioConverter?
    /// Float32 mono at the input rate.
    private let monoFormat: AVAudioFormat
    /// Mono Float32 at the input rate -> mono Int16 at 16 kHz.
    private let rateConverter: AVAudioConverter

    init(inputFormat: AVAudioFormat, channelMode: ChannelMode) throws {
        let rate = inputFormat.sampleRate
        let channels = inputFormat.channelCount
        guard rate > 0, channels > 0 else {
            throw ResampleError.badFormat("\(rate) Hz, \(channels) channels")
        }
        guard let floatFormat = Resampler.planarFloatFormat(sampleRate: rate, channels: channels),
              let monoFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: rate,
                                             channels: 1, interleaved: false)
        else {
            throw ResampleError.badFormat("\(inputFormat)")
        }
        self.inputFormat = inputFormat
        self.channelMode = channelMode
        self.floatFormat = floatFormat
        self.monoFormat = monoFormat

        let isFloatPlanar = inputFormat.commonFormat == .pcmFormatFloat32
            && (!inputFormat.isInterleaved || channels == 1)
        if isFloatPlanar {
            formatConverter = nil
        } else {
            guard let converter = AVAudioConverter(from: inputFormat, to: floatFormat) else {
                throw ResampleError.badFormat("cannot convert \(inputFormat) to Float32")
            }
            formatConverter = converter
        }

        guard let converter = AVAudioConverter(from: monoFormat, to: Resampler.outputFormat) else {
            throw ResampleError.badFormat("cannot resample \(monoFormat) to 16 kHz Int16")
        }
        converter.sampleRateConverterQuality = AVAudioQuality.high.rawValue
        rateConverter = converter
    }

    /// Float32 non-interleaved. Formats with more than two channels need an explicit
    /// (discrete) channel layout, or AVAudioFormat returns nil.
    static func planarFloatFormat(sampleRate: Double, channels: AVAudioChannelCount) -> AVAudioFormat? {
        if channels <= 2 {
            return AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: sampleRate,
                                 channels: channels, interleaved: false)
        }
        guard let layout = AVAudioChannelLayout(layoutTag: kAudioChannelLayoutTag_DiscreteInOrder | channels) else {
            return nil
        }
        return AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: sampleRate,
                             interleaved: false, channelLayout: layout)
    }

    /// Converts one buffer in the input format. Returns whatever 16 kHz samples are ready.
    func process(_ buffer: AVAudioPCMBuffer) throws -> [Int16] {
        guard buffer.frameLength > 0 else { return [] }
        let mono = try mixToMono(try toFloat(buffer))
        return try run(input: mono)
    }

    /// Drains samples still held inside the converter (end of stream), then resets it for reuse.
    func flush() throws -> [Int16] {
        defer { rateConverter.reset() }
        return try run(input: nil)
    }

    private func toFloat(_ buffer: AVAudioPCMBuffer) throws -> AVAudioPCMBuffer {
        guard let converter = formatConverter else { return buffer }
        guard let out = AVAudioPCMBuffer(pcmFormat: floatFormat, frameCapacity: buffer.frameLength) else {
            throw ResampleError.conversion("cannot allocate Float32 buffer")
        }
        do {
            try converter.convert(to: out, from: buffer)
        } catch {
            throw ResampleError.conversion("format conversion: \(error.localizedDescription)")
        }
        return out
    }

    private func mixToMono(_ buffer: AVAudioPCMBuffer) throws -> AVAudioPCMBuffer {
        let frames = Int(buffer.frameLength)
        let channels = Int(buffer.format.channelCount)
        guard let source = buffer.floatChannelData,
              let mono = AVAudioPCMBuffer(pcmFormat: monoFormat, frameCapacity: buffer.frameLength),
              let target = mono.floatChannelData?[0]
        else {
            throw ResampleError.conversion("cannot read Float32 channels")
        }
        mono.frameLength = buffer.frameLength
        if channels == 1 || channelMode == .first {
            target.update(from: source[0], count: frames)
        } else {
            let scale = 1 / Float(channels)
            for i in 0..<frames {
                var sum: Float = 0
                for c in 0..<channels { sum += source[c][i] }
                target[i] = sum * scale
            }
        }
        return mono
    }

    /// Feeds `input` (or end-of-stream when nil) through the rate converter and collects all output.
    private func run(input: AVAudioPCMBuffer?) throws -> [Int16] {
        let inputFrames = Double(input?.frameLength ?? 0)
        let ratio = Double(Frame.sampleRate) / monoFormat.sampleRate
        let capacity = AVAudioFrameCount((inputFrames * ratio).rounded(.up)) + 1024
        let feeder = Feeder(buffer: input)
        var samples: [Int16] = []

        while true {
            guard let out = AVAudioPCMBuffer(pcmFormat: Resampler.outputFormat, frameCapacity: capacity) else {
                throw ResampleError.conversion("cannot allocate output buffer")
            }
            var error: NSError?
            let status = rateConverter.convert(to: out, error: &error) { _, outStatus in
                feeder.next(outStatus)
            }
            if status == .error {
                throw ResampleError.conversion(error?.localizedDescription ?? "unknown error")
            }
            if out.frameLength > 0, let data = out.int16ChannelData?[0] {
                samples.append(contentsOf: UnsafeBufferPointer(start: data, count: Int(out.frameLength)))
            }
            // .haveData means the output buffer filled up: call again for the rest.
            if status != .haveData || out.frameLength == 0 { break }
        }
        return samples
    }
}

/// Hands the converter one buffer, then reports "no data now" (live stream) or
/// "end of stream" (flush, when there is no buffer).
private final class Feeder: @unchecked Sendable {
    private var buffer: AVAudioPCMBuffer?
    private let endOfStream: Bool

    init(buffer: AVAudioPCMBuffer?) {
        self.buffer = buffer
        self.endOfStream = buffer == nil
    }

    func next(_ status: UnsafeMutablePointer<AVAudioConverterInputStatus>) -> AVAudioBuffer? {
        if let buffer {
            self.buffer = nil
            status.pointee = .haveData
            return buffer
        }
        status.pointee = endOfStream ? .endOfStream : .noDataNow
        return nil
    }
}
