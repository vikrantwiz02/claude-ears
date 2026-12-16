// Self-test for the pure parts of ears-capture (framing and resampling).
// Build and run:
//   swiftc capture/Frame.swift capture/Resample.swift capture/tests/main.swift -o /tmp/ears-selftest && /tmp/ears-selftest
// Prints OK and exits 0 when every check passes.

import AVFoundation
import Foundation

var failures = 0

func check(_ condition: Bool, _ message: String) {
    if !condition {
        failures += 1
        FileHandle.standardError.write(Data("FAIL: \(message)\n".utf8))
    }
}

func sine(count: Int, rate: Double, hz: Double, peak: Float) -> [Float] {
    (0..<count).map { peak * Float(sin(2 * Double.pi * hz * Double($0) / rate)) }
}

func peakOf(_ samples: [Int16]) -> Float {
    Float(samples.map { abs(Int32($0)) }.max() ?? 0) / 32767
}

func floatBuffer(_ channels: [[Float]], rate: Double) -> AVAudioPCMBuffer {
    let format = Resampler.planarFloatFormat(sampleRate: rate, channels: AVAudioChannelCount(channels.count))!
    let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(channels[0].count))!
    buffer.frameLength = AVAudioFrameCount(channels[0].count)
    for (c, samples) in channels.enumerated() {
        for (i, s) in samples.enumerated() { buffer.floatChannelData![c][i] = s }
    }
    return buffer
}

// MARK: Frame

let systemFrame = Frame.encode(source: .system, payload: Data(count: 640))
check(systemFrame.count == 645, "system frame of 640 bytes encodes to 645 bytes, got \(systemFrame.count)")
check(Array(systemFrame.prefix(5)) == [0x01, 0x80, 0x02, 0x00, 0x00],
      "system frame header is 01 80 02 00 00, got \(Array(systemFrame.prefix(5)))")

let micFrame = Frame.encode(source: .mic, payload: Data([1, 2, 3, 4]))
check(Array(micFrame) == [0x00, 0x04, 0x00, 0x00, 0x00, 1, 2, 3, 4], "mic frame encodes source 0 and length 4")

check(Frame.samplesPerFrame == 320 && Frame.bytesPerFrame == 640, "20 ms at 16 kHz is 320 samples / 640 bytes")

var chunker = FrameChunker(source: .mic)
let chunkSamples: [Int16] = (0..<700).map { Int16($0) }
let fullFrames = chunker.append(chunkSamples)
check(fullFrames.count == 2, "700 samples give 2 full frames, got \(fullFrames.count)")
check(fullFrames.allSatisfy { $0.count == 645 }, "full frames are 645 bytes")
// sample 1 = 0x0001 little endian -> bytes 01 00 after the 5-byte header and sample 0
check(Array(fullFrames[0][5..<9]) == [0x00, 0x00, 0x01, 0x00], "samples are Int16 little endian")
let partial = chunker.flush()
check(partial?.count == 5 + 60 * 2, "flush gives the 60-sample remainder, got \(partial?.count ?? -1)")
check(partial.map { Array($0.prefix(5)) } == [0x00, 0x78, 0x00, 0x00, 0x00], "partial frame header carries 120 bytes")
check(chunker.flush() == nil, "second flush gives nothing")

// MARK: Gap padding (keeps each source's sample count on wall-clock time)

check(GapFill.thresholdSamples == 1_600, "gap threshold is 100 ms = 1600 samples")
// First buffer of 1365 samples arrives 1 s after capture start: pad the 1 s before it.
check(GapFill.padding(elapsed: 1.0, emitted: 0, incoming: 1_365) == 16_000 - 1_365,
      "initial gap pads up to where the first buffer starts")
check(GapFill.padding(elapsed: 1.0, emitted: 14_635, incoming: 1_365) == 0, "on-time buffer needs no padding")
check(GapFill.padding(elapsed: 1.05, emitted: 14_635, incoming: 1_365) == 0, "50 ms of jitter is not padded")
check(GapFill.padding(elapsed: 1.0, emitted: 16_000 - 1_600, incoming: 0) == 0, "a gap of exactly 100 ms is not padded")
check(GapFill.padding(elapsed: 1.0, emitted: 16_000 - 1_601, incoming: 0) == 1_601, "a gap just over 100 ms is padded in full")
check(GapFill.padding(elapsed: 1.0, emitted: 20_000, incoming: 1_365) == 0, "a source ahead of the clock is never padded")
// A 2 s device restart: 10 s elapsed, 8 s written, a 1365-sample buffer arrives.
check(GapFill.padding(elapsed: 10.0, emitted: 128_000, incoming: 1_365) == 32_000 - 1_365,
      "a 2 s restart gap is padded")
check(GapFill.padding(elapsed: -1, emitted: 0, incoming: 0) == 0, "negative elapsed time pads nothing")

// MARK: Resample

do {
    // 48,000 samples of a 1 kHz sine at 48 kHz -> 16,000 +- 32 samples, peak within 5%.
    let peak: Float = 0.5
    let input = sine(count: 48_000, rate: 48_000, hz: 1_000, peak: peak)
    let resampler = try Resampler(inputFormat: AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!,
                                  channelMode: .average)
    var out = try resampler.process(floatBuffer([input], rate: 48_000))
    out += try resampler.flush()
    check(abs(out.count - 16_000) <= 32, "48k samples at 48 kHz give 16000 +- 32 samples, got \(out.count)")
    check(abs(peakOf(out) - peak) / peak <= 0.05, "peak within 5% of \(peak), got \(peakOf(out))")

    // Same signal fed in 10 ms pieces, as a live tap would, gives the same count.
    let streaming = try Resampler(inputFormat: AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!,
                                  channelMode: .average)
    var streamed: [Int16] = []
    for start in stride(from: 0, to: input.count, by: 480) {
        streamed += try streaming.process(floatBuffer([Array(input[start..<start + 480])], rate: 48_000))
    }
    streamed += try streaming.flush()
    check(abs(streamed.count - 16_000) <= 32, "streamed 10 ms pieces give 16000 +- 32 samples, got \(streamed.count)")
    check(abs(peakOf(streamed) - peak) / peak <= 0.05, "streamed peak within 5%, got \(peakOf(streamed))")

    // Voice processing can output several channels: first-channel mode keeps channel 0 at full level.
    let silent = [Float](repeating: 0, count: 48_000)
    let multi = try Resampler(inputFormat: Resampler.planarFloatFormat(sampleRate: 48_000, channels: 3)!,
                              channelMode: .first)
    var multiOut = try multi.process(floatBuffer([input, silent, silent], rate: 48_000))
    multiOut += try multi.flush()
    check(abs(multiOut.count - 16_000) <= 32, "3-channel input gives 16000 +- 32 samples, got \(multiOut.count)")
    check(abs(peakOf(multiOut) - peak) / peak <= 0.05, "first-channel peak within 5%, got \(peakOf(multiOut))")

    // Average mode mixes stereo down to one channel.
    let stereo = try Resampler(inputFormat: AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 2)!,
                               channelMode: .average)
    var stereoOut = try stereo.process(floatBuffer([input, silent], rate: 48_000))
    stereoOut += try stereo.flush()
    check(abs(peakOf(stereoOut) - peak / 2) / (peak / 2) <= 0.05, "average of sine and silence halves the peak, got \(peakOf(stereoOut))")

    // 44.1 kHz input also lands on 16 kHz.
    let cd = try Resampler(inputFormat: AVAudioFormat(standardFormatWithSampleRate: 44_100, channels: 1)!,
                           channelMode: .average)
    var cdOut = try cd.process(floatBuffer([sine(count: 44_100, rate: 44_100, hz: 1_000, peak: peak)], rate: 44_100))
    cdOut += try cd.flush()
    check(abs(cdOut.count - 16_000) <= 32, "1 s at 44.1 kHz gives 16000 +- 32 samples, got \(cdOut.count)")

    // Interleaved Int16 input goes through the format pre-conversion.
    let int16Format = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 48_000, channels: 2, interleaved: true)!
    let int16Buffer = AVAudioPCMBuffer(pcmFormat: int16Format, frameCapacity: 48_000)!
    int16Buffer.frameLength = 48_000
    for i in 0..<48_000 {
        let v = Int16(input[i] * 32767)
        int16Buffer.int16ChannelData![0][2 * i] = v
        int16Buffer.int16ChannelData![0][2 * i + 1] = v
    }
    let fromInt = try Resampler(inputFormat: int16Format, channelMode: .average)
    var intOut = try fromInt.process(int16Buffer)
    intOut += try fromInt.flush()
    check(abs(intOut.count - 16_000) <= 32, "Int16 interleaved input gives 16000 +- 32 samples, got \(intOut.count)")
    check(abs(peakOf(intOut) - peak) / peak <= 0.05, "Int16 interleaved peak within 5%, got \(peakOf(intOut))")
} catch {
    check(false, "resampler threw \(error)")
}

if failures == 0 {
    print("OK")
} else {
    FileHandle.standardError.write(Data("\(failures) check(s) failed\n".utf8))
    exit(1)
}
