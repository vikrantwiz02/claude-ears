// Frame format written to stdout by ears-capture:
//   1 byte   source (0 = mic, 1 = system)
//   4 bytes  payload length, little endian
//   payload  Int16 little-endian mono 16 kHz PCM, 20 ms (640 bytes) per frame,
//            except possibly the last frame of a source.

import Foundation

enum Source: UInt8, Sendable {
    case mic = 0
    case system = 1
}

enum Frame {
    static let sampleRate = 16_000
    static let samplesPerFrame = sampleRate / 50  // 20 ms
    static let bytesPerFrame = samplesPerFrame * 2
    static let headerSize = 5

    static func encode(source: Source, payload: Data) -> Data {
        var frame = Data(capacity: headerSize + payload.count)
        frame.append(source.rawValue)
        let length = UInt32(payload.count).littleEndian
        withUnsafeBytes(of: length) { frame.append(contentsOf: $0) }
        frame.append(payload)
        return frame
    }

    static func encode(source: Source, samples: ArraySlice<Int16>) -> Data {
        var payload = Data(capacity: samples.count * 2)
        for sample in samples {
            withUnsafeBytes(of: sample.littleEndian) { payload.append(contentsOf: $0) }
        }
        return encode(source: source, payload: payload)
    }
}

/// Cuts a stream of 16 kHz samples into whole 20 ms frames.
struct FrameChunker {
    let source: Source
    private var pending: [Int16] = []

    init(source: Source) {
        self.source = source
    }

    /// Adds samples and returns every complete frame, encoded.
    mutating func append(_ samples: [Int16]) -> [Data] {
        pending.append(contentsOf: samples)
        var frames: [Data] = []
        var start = 0
        while pending.count - start >= Frame.samplesPerFrame {
            frames.append(Frame.encode(source: source, samples: pending[start..<start + Frame.samplesPerFrame]))
            start += Frame.samplesPerFrame
        }
        pending.removeFirst(start)
        return frames
    }

    /// Returns the remaining partial frame, if any, and empties the chunker.
    mutating func flush() -> Data? {
        guard !pending.isEmpty else { return nil }
        let frame = Frame.encode(source: source, samples: pending[...])
        pending.removeAll()
        return frame
    }
}

/// Frames carry no timestamps: the daemon times each source by its sample count.
/// So when audio stops arriving (start-up, a device restart), the gap is filled
/// with silence to keep sample position = wall-clock time since capture start.
enum GapFill {
    /// Gaps up to 100 ms are delivery jitter and are not padded.
    static let thresholdSamples = Frame.sampleRate / 10

    /// Zero samples to write before a buffer of `incoming` samples that ends `elapsed`
    /// seconds after capture start, when `emitted` samples have been written so far.
    static func padding(elapsed: Double, emitted: Int, incoming: Int) -> Int {
        guard elapsed > 0 else { return 0 }
        let expectedStart = Int((elapsed * Double(Frame.sampleRate)).rounded()) - incoming
        let gap = expectedStart - emitted
        return gap > thresholdSamples ? gap : 0
    }
}
