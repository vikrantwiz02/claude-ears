# Cloud speech-to-text providers: verified facts

Checked on 2026-12-16 from official ElevenLabs pages. Selection order was
ElevenLabs, then AssemblyAI, then Deepgram, stopping at the first service that
meets the criteria. ElevenLabs met them, so AssemblyAI and Deepgram were **not
checked** and have no entries here.

## ElevenLabs (chosen)

Module: `daemon/src/ears/providers/elevenlabs.py`, class `ElevenLabsLive`, `name = "elevenlabs"`.

| Item | Fact | Source |
|---|---|---|
| Live endpoint | `wss://api.elevenlabs.io/v1/speech-to-text/realtime` (regional: `api.us.`, `api.eu.residency.`, `api.in.residency.`, `api.sg.residency.`) | https://elevenlabs.io/docs/api-reference/speech-to-text/v-1-speech-to-text-realtime |
| Auth | `xi-api-key` header (or single-use `token` query param for client-side use) | same |
| Audio format | query `audio_format`: `pcm_8000` ... `pcm_48000`, `ulaw_8000`; default `pcm_16000`. Each chunk also carries `sample_rate`. We send `pcm_16000` | same |
| Models | `scribe_v2_realtime` (default), `scribe_v3_live`. We use `scribe_v3_live` | same |
| Client message | `{"message_type":"input_audio_chunk","audio_base_64":"...","commit":false,"sample_rate":16000}`; `commit:true` flushes the pending segment | same |
| Server messages | `session_started`, `partial_transcript`, `committed_transcript`, `committed_transcript_with_timestamps` (only with `include_timestamps=true` or `include_language_detection=true`; has `text`, `language_code`, `words[{text,start,end,type,logprob}]`), `diarized_transcript`, `speakers_merged`, plus error messages | same; https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/event-reference |
| Error messages | `{"message_type":"<type>","error":"..."}`; types: `error`, `auth_error`, `quota_exceeded`, `commit_throttled`, `unaccepted_terms`, `rate_limited`, `queue_overflow`, `resource_exhausted`, `session_time_limit_exceeded`, `input_error`, `invalid_request`, `chunk_size_exceeded`, `insufficient_audio_activity`, `transcriber_error`. Sent before the socket closes | same |
| Commit strategies | `manual` (default), `vad`, `turn_prediction` (v3 Live only). We use `vad` | https://elevenlabs.io/docs/developers/guides/cookbooks/speech-to-text/realtime/transcripts-and-commit-strategies |
| Language auto-detection | On by default: "the realtime API detects the language of the audio automatically" | https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/language-options |
| Language switching in one stream | `multilang_mode=true`, **Scribe v3 Live only**: "transcribes each language in its own script and follows language switches". Caveat from the docs: short phrases are more likely wrong, background speech in another language can be transcribed | same |
| Hindi and Japanese in streaming | Scribe v3 Live is advertised as "90+ languages with automatic language detection", with Hindi and Japanese shown in the language picker. The realtime-specific language list page is not in the public docs, so **an explicit per-language realtime list is unconfirmed**. The batch list names Hindi (`hin`) and Japanese (`jpn`) | https://elevenlabs.io/realtime-speech-to-text-api ; https://elevenlabs.io/docs/overview/capabilities/speech-to-text |
| Speaker labels in streaming | `diarize=true`, **Scribe v3 Live only**. Each committed segment is followed by a separate `diarized_transcript` (`segment_index`, `text`, `words[{text, speaker_id}]`); ids look like `speaker_0`, or `null` while unresolved; `speakers_merged` relabels earlier ids | https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/diarization |
| Free trial | Free plan: $0/month, 10,000 credits. The API pricing page lists **2.5 hours of realtime transcription** (and 4.5 hours batch Scribe) in the Free tier. It does not say whether a card is required | https://elevenlabs.io/pricing/api ; https://elevenlabs.io/pricing |
| Metering | Realtime is billed on every second of audio sent, silence included | https://elevenlabs.io/docs/overview/capabilities/speech-to-text |
| Idle connections | "the server closes the connection after 15 seconds without any client messages" and "This server limit is not configurable". `keepalive_interval_ms` (500-10000, off by default) only makes the server send empty `partial_transcript` messages during silence; "Keepalives are not a free-running ping: you must keep streaming audio (silence frames are fine)". So there is no keepalive that costs nothing: every audio frame is billed. Error `insufficient_audio_activity`: "You haven't sent enough audio activity to maintain the connection" | https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/transcripts-and-commit-strategies (read 2026-12-16); https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/event-reference ; https://elevenlabs.io/docs/api-reference/speech-to-text/v-1-speech-to-text-realtime |
| Billing of filtered audio | "Filtering doesn't change billing: all audio you stream is billed, including audio the filter ignores" | https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/transcripts-and-commit-strategies |
| Paid price (for reference) | Scribe v2 Realtime $0.22 per hour | https://elevenlabs.io/pricing/api ; https://elevenlabs.io/realtime-speech-to-text-api |

### Key terms from the names list (0.4)

| Item | Fact | Source |
|---|---|---|
| Parameter | Query parameter `keyterms`, "array of strings": "List of keyterms the model is biased towards." The page lists it for the realtime endpoint without limiting it to one model, and gives no numeric limits (the `update_keyterms` message can be rejected with `too_many_terms`, `too_many_characters`, `invalid_keyterm`, so limits exist) | https://elevenlabs.io/docs/api-reference/speech-to-text/v-1-speech-to-text-realtime (read 2026-12-16) |
| What ears sends | The config `names` list as repeated `keyterms=` query parameters (how an array is encoded is not stated on the page; repeated parameters are the usual form), at most 50 terms of at most 50 characters each | `daemon/src/ears/providers/elevenlabs.py` |
| If refused | An HTTP 4xx on connect while key terms are set reconnects once without them (for that engine's later sockets too), so a rejected list never costs the cloud engine | same |
| Not verified live | Whether the server accepts the repeated form and how much the bias helps on names like "Qin"; ears still post-corrects every final from the names list (`ears.names`) | — |

### Speech-only sending (0.2.1)

Because every second sent is billed, the daemon sends a cloud engine only what a
local speech gate passes (`ears.vad.SpeechGate`, Silero VAD in 32 ms windows):
speech, 0.5 s of pre-roll before it and a 2.0 s hangover after it (longer than the
1.5 s of silence after which the `vad` commit strategy commits, so each utterance
is committed while audio still flows). Config `cloud_speech_only` (default true).

- Time base: word times count only audio received on the connection. The client
  records, per connection, where each run of sent audio starts in session time
  (`TimeMap`) and maps every word's start and end through it. A final's end at
  most 0.3 s into a later run than its start (a last word the gate cut) stays at
  the end of the earlier run, so a line does not stretch across a gated gap.
- Idle sockets, as seen live on 2026-12-16: after the client stopped sending,
  the server sent no message (no `insufficient_audio_activity`, no warning) and
  closed cleanly with code 1000 and an empty reason about 15.7 s after the last
  client message.
- Word times, checked live on 2026-12-16 on one socket: sentence A plus 2 s of
  silence (4.02 s sent), 8 s with nothing sent, then sentence B. B's first word
  started at 4.12 s: word times count audio sent, not wall-clock time.
- The client hangs up a socket itself (clean close, not an error) once it has
  been quiet for 12 s with no uncommitted partial text, so new speech never lands
  on a socket the server is about to close; the next audio opens a new socket
  with the same options. At stop it skips the final commit on such a socket.
- If the server closes first, only the live shape counts as normal: the receive
  loop ends with code 1000, at least 12 s after the client last sent audio, with
  no uncommitted partial text. Any other end (1006 with no close frame, 1011 or
  1001, a keepalive ping timeout, `insufficient_audio_activity`, or a 1000 sooner
  or with speech open) may have swallowed speech, so it is an error and the
  daemon replays that audio, as in 0.2.0.
- Speaker ids of later connections get a suffix (`speaker_0@2`), so the daemon
  numbers them as new speakers.
- A word time past the audio sent on its socket is logged once per connection
  (it would mean the time map is wrong); nothing else changes.

### Free trial in minutes (for Task 9's credit defaults)

2.5 hours of realtime x 60 = **150 minutes of streamed audio**. Because silence is
billed, 150 minutes means 150 minutes of audio sent, not 150 minutes of speech. The
page describes this as part of the Free tier (a monthly allowance), not a one-off
trial; treat 150 as the budget and let the owner's account page override it. The
ledger must stay at or below this so the owner is never charged (Free plan has no
overage billing page, but the daemon must stop at 100% regardless).

### Data retention and training (API audio)

- Privacy policy: ElevenLabs may use inputs (text, voice, other content) and outputs to "research, build, train and improve our AI models". Opt-out is in the account under "Data use" (Terms and Privacy), and applies only to training after opting out. The policy does not distinguish free from paid plans, and does not mention speech-to-text specifically. Voice-related data is kept at most 3 years after last interaction. Source: https://elevenlabs.io/privacy-policy (read 2026-12-16).
- Zero Retention Mode: Enterprise-only, API only, covers `/v1/speech-to-text/` via `enable_logging=false`; most request and response data are deleted when the request completes. Not available on the Free plan. Source: https://elevenlabs.io/docs/developers/resources/zero-retention-mode (summary via search 2026-12-16; page itself not fetched).
- Secondary sources say self-serve plans (including Free) are trained on unless the user opts out. Not official; the README should link the privacy policy rather than repeat this.
- README implication: with this provider selected, meeting audio goes to ElevenLabs, may be used for training unless the account opts out, and the Free plan has no zero-retention option. `/listen --local` sends nothing.

### Unconfirmed items (no official sample or statement found)

These are assumptions in `elevenlabs.py`; the live test (`EARS_TEST_ELEVENLABS_KEY`) should confirm them, and `tests/fixtures/elevenlabs_messages.json` is hand-built from field names, not captured:

1. Word `start`/`end` are seconds from the start of the connection's audio (the docs say they match batch fields; they do not say the origin).
2. `language_code` format in realtime messages (ISO 639-3 like `eng`, or ISO 639-1). The adapter maps 3-letter codes to 2-letter and passes others through.
3. Whether both `committed_transcript` and `committed_transcript_with_timestamps` arrive for one segment. The adapter uses only the timestamped one, so a service that sent only the plain one would yield no finals.
4. WebSocket close codes for auth failure are not documented; the adapter maps HTTP 401/403 on connect and the `auth_error` message to `auth`, and any other unexpected drop to `network`.
5. Hindi and Japanese in the realtime model: see the table row above.
6. Speaker labels (`diarize=true`, system audio only; the mic is always "You"). Checked live on 2026-12-16: the service accepts `diarize=true` together with `multilang_mode` and timestamps; one committed segment can hold several speakers (its VAD commits after 1.5 s of silence); message order was `committed_transcript` (with `segment_index`), `diarized_transcript`, then `committed_transcript_with_timestamps` (no `segment_index`, `speaker_id` null on every word). The adapter splits each final into one line per contiguous speaker run, with its own text and word times: speaker from the timestamped word if set, else from the diarized word at the same position (or nearest in time); unlabelled words join the neighbouring run. A final waits up to 3 s for its diarized message, then goes out unlabelled. `speakers_merged` applies to later segments only. If the service refuses diarization before the first line (HTTP 4xx at connect, or `invalid_request`), the daemon retries that source once without it. Captured messages: `daemon/tests/fixtures/elevenlabs_diarized_two_speakers.json`. Source: https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/diarization.
7. The adapter never sends an empty commit chunk (the API does not document one). It holds back the last 100 ms (or shorter) chunk and sends it with `commit: true`, or 100 ms of zero samples if nothing is buffered. Whether the service commits on such a chunk and answers with `committed_transcript_with_timestamps` is unconfirmed.
8. The docs do not say the server closes the socket after a commit. `close()` therefore waits for a committed transcript after the commit, or 3 s of silence from the service (cap 10 s), then hangs up. Any end of the stream the adapter did not ask for, including a clean close, is reported as a `network` error.
