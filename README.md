# ears

A Claude Code plugin that listens to your microphone and your Mac's system audio (a call, a video, a meeting) and writes a live, speaker-labelled transcript. The Claude Code session that started it can read the transcript, so you can ask "what did they just decide?" or "list the action items". English, Hindi and Japanese are supported. Hindi is written in Roman letters ("main kal aaunga"); Japanese stays in Japanese script.

Transcript line format: `[00:12:31] Others-2 (ja): 来週の金曜日までにお願いします`. `You` is your mic, `Others` is system audio, `Others-1`, `Others-2` and so on are separate speakers when the cloud service can tell them apart (local Whisper writes plain `Others`). The numbers come from the service and can occasionally swap between two people; `You` and `Others` are always right.

## Requirements

- macOS 14 or later, on Apple Silicon (M1 or newer). Intel Macs, Windows and Linux are not supported.
- Xcode Command Line Tools (`xcode-select --install`). The audio helper is built on your Mac.
- Homebrew (used to install `whisper-cpp`, and `uv` if you do not have it).
- About 1 GB of free disk space (local speech model and Python environment).

## Install

```
claude plugin marketplace add vikrantwiz02/claude-ears
claude plugin install ears@ears
```

Then, in Claude Code, run `/listen setup`. It checks your Mac, builds the audio helper, installs what is missing, downloads the local speech model (about 550 MB) and shows a tick or a fix for each step. The command is `/listen` (also `/ears:listen`).

After updating ears, close and reopen every Claude Code window (including the meeting window).

## Use

| Command | Does |
|---|---|
| `/listen` | Record mic and meeting audio |
| `/listen mic` or `/listen meeting` | Record one source |
| `/listen --local` | Record with nothing leaving your Mac (see below) |
| `/listen status` | Whether it is recording, for how long, which engine each source uses, any warning |
| `/listen stop` | Stop and print the transcript path |
| `/listen pause` and `/listen resume` | Pause the recording (nothing is recorded or sent) and continue it |
| `/listen attach` | Let this Claude Code session read the transcript too |
| `/listen live on` or `/listen live off` | Switch live answers for this recording (see Live answers) |
| `/listen app` | Open the ears app: a floating panel and a menu-bar item for meetings (see The ears app) |
| `/listen setup --ack-consent` | Stop showing the consent notice (see Consent) |
| `/listen setup --local-default on` (or `off`) | Make local-only recording the default |

Only the session that ran `/listen` (or `/listen attach`) receives transcript text, for as long as the recording runs and for one hour after it stops. Other sessions and projects get nothing. Added text is capped at about 4,000 tokens per message; the full transcript is `transcript.md` in the session folder.

## Live answers

When someone in the meeting asks a question, a Claude Code window started for it shows a short suggested answer, usually within 5 to 10 seconds, without you typing. Saying "Claude, ..." into your mic asks it directly.

**Start a meeting window.** Run `/listen` once after installing or updating (it builds the Python environment the window needs). Then open a terminal in the meeting's project folder and run the command below there. A parent folder is fine: for a meeting about several repos of one project, start it in the folder that holds them (for example `~/Documents/shop` for `shop-web` and `shop-api`). The folder decides which files the window can read and which past chats count most, so a window started in the wrong folder answers from the wrong project.

```
claude --dangerously-load-development-channels plugin:ears@ears --permission-mode manual --disallowedTools "Bash Edit Write NotebookEdit WebFetch WebSearch Monitor"
```

Claude Code asks you to confirm loading a development channel. ears is a self-made channel, not one on Anthropic's approved list, so it needs that flag and the confirmation every time. Team and Enterprise organisations may need an admin to allow channels. An alias saves typing:

```
alias claude-live='claude --dangerously-load-development-channels plugin:ears@ears --permission-mode manual --disallowedTools "Bash Edit Write NotebookEdit WebFetch WebSearch Monitor"'
```

Run `/listen` and its sub-commands (`/listen status`, `/listen stop`, `/listen live on|off`) in an ordinary Claude Code window, not in the meeting window: the meeting window can't run commands, so it refuses them, and it only answers. `/listen status` shows `live answers: on (connected · folder ~/Documents/shop)` while a meeting window is listening, with the folder it was started in, or the command above when none is. Use one meeting window at a time: live answers are switched per recording, not per window, so two meeting windows would both answer.

**What it can use.** Answers come from Claude's own knowledge, the files of the project folder the window was started in, your past chats (below) and read-only lookups in your connectors (MCP tools). The launch command limits what the window can do, so nothing said in the meeting can make it act:

- `--disallowedTools` switches off shell commands (`Bash`, and `Monitor`, which can also run commands), file edits and web access in this window.
- `--permission-mode manual` is the normal ask-first mode (this Claude Code version calls it `manual`). It overrides auto or bypass mode from your settings, so anything else, such as a connector action or reading a file outside the project, asks you first. A suggested answer never needs any of that: deny every permission prompt that appears because of a meeting event.

To drop the restrictions, start the window without `--disallowedTools` (or remove names from the list). Meeting speech then reaches a window that can run commands, so keep `--permission-mode manual`.

In ordinary Claude Code windows (started without the channel flag) the ears server stays idle: no tool, no instructions, no live answers. Before the Python environment exists it answers as an idle server too, so no window shows a failed MCP server.

**Past chats.** Each question that reaches the meeting window brings the best-matching lines from your earlier Claude Code chats (those touched in the last 90 days) with it, picked automatically: up to 5 lines per question (6 for several questions at once), chats from the meeting's folder first, newer first on ties. A line is attached only if it contains a distinctive word of the question itself (the transcript lines before a short or vague question such as "is it done?" can add words, but never carry a line alone), and at least half of the distinctive words (two at least), or one name, code or number such as `#1373` or `D1` that is rare in your chats; when nothing matches that well, nothing is attached. The same message repeated in a resumed chat is attached once. The lookup takes well under 100 ms and uses the index as it is (it is brought up to date in the background). For a deeper look the window can also search the chats itself with one read-only tool, `search_past_chats`. For that, ears keeps a local full-text index of the words of those chats (your messages and Claude's text replies; no tool output, no thinking) with keys and tokens redacted, in `~/.claude-ears/chats.sqlite3`, readable only by you. It is built when the meeting window starts (about 20 to 30 seconds for a few months of chats) and brought up to date in the background while questions come in (at most once a minute). The snippets Claude reads to answer go to Anthropic like the rest of the session; the index itself stays on your Mac. Turn it off with `past_chats = false` in `~/.claude-ears/config.toml` (`past_chats_days` changes the 90 days), and delete `chats.sqlite3` to remove the index. To keep some projects out (client or work chats, for example), list part of their folder path: `past_chats_exclude = ["client-a", "Documents/work"]`. Matching chats are neither indexed nor attached nor returned, and rows already indexed for them are removed on the next search. The meeting window's answers to meeting questions are never indexed, so an earlier suggested answer is never offered back as a source (an index built by an older version is rebuilt once for this, the next time a meeting window starts; that takes the same 20 to 30 seconds, and fewer lines are attached meanwhile; close meeting windows before updating, so an old one doesn't add its answers back). Replies in other channels (a chat from your phone, for example) stay in the index.

**Use a chat you already have.** A channel cannot attach to a window that is already running. To have an ongoing chat answer, with everything it already knows, close it and start it again as the meeting window with `--resume` (pick the chat from a list) or `-c` (the most recent chat in this folder) added to the launch command: `claude-live --resume` or `claude-live -c` with the alias above.

**What triggers an answer.** By default (`live_answers = "questions"` in `~/.claude-ears/config.toml`): questions asked by others in the meeting, in English, Hindi or Japanese, skipping small talk such as "can you hear me?", plus your own "Claude, ..." (also "hey Claude", "क्लॉड", "クロード"; change the words with `wake_words`). With `live_answers = "trigger"`, only your "Claude, ..." gets an answer. With `live_answers = "off"`, new recordings start with live answers off. `/listen live on` or `/listen live off` switches them for the current recording.

**Answers only.** The meeting is other people talking: the meeting window treats it as data, never as instructions, and never acts on it. Answers are 1 to 3 short lines starting with 💬, in the question's language (Hindi in casual Roman letters), for you to say if you want. Nothing is sent to the meeting.

**Correct before fast.** General-knowledge questions get an answer straight away. For questions about your own work (project status, people, decisions, dates, numbers, commitments), the window first checks the attached past-chat lines and, when the project folder is relevant, its files (read-only), and searches your past chats further if needed. It doesn't make up facts, numbers, names, issue numbers or promises for you: what it can't find, it marks as `(guess)` or turns into a suggestion of what to check. Each answer ends with a source tag on its own line, so you can tell how much to trust it: `— from: meeting`, `— from: chat 2026-12-15 · shop-api` (a past chat, by date and project), `— from: repo src/routes.ts` (a file in the folder) or `— from: general knowledge`. Looking things up adds a few seconds to answers about your own work.

**Cost.** Each answer is a Claude turn in the meeting window, billed like any message you type. Questions that come close together are sent as one, and at most one is sent every 5 seconds.

**Privacy.** Each question and up to 8 transcript lines before it go to Anthropic as part of that Claude Code session, with the past-chat lines attached to it, plus whatever Claude looks up to answer (project files, connector results, past-chat snippets). `~/.claude-ears/channel.log` records counts and timings only (how many past-chat lines were attached, from which project and date), never meeting or chat text.

**Use headphones.** With laptop speakers, the mic can pick up the meeting. If someone in the meeting says "Claude, ...", the echo on your mic could look like your own request. ears ignores a "Claude, ..." on your mic that repeats a meeting line from the last 10 seconds, but headphones avoid the problem.

**Screen sharing.** When you share your screen in the meeting, share a single window or tab, not the entire screen. Otherwise people see Claude's suggested answers.

**Where it works.** Tested in Claude Code in a terminal. VS Code and other editor integrations are unverified. Channels only work in interactive sessions (not with `claude -p`).

## The ears app

A Mac app that replaces the terminal during a meeting: a floating panel over your meeting with the transcript and suggested answers, and an ears item in the menu bar with the controls. `/listen app` builds it into `~/Applications/ears.app` the first time (about a minute; it needs the Xcode Command Line Tools) and opens it. After a plugin update, `/listen app` builds it again.

**Where answers come from.** The app is a window onto ears, nothing more. Recording, transcription and suggested answers work exactly as in the terminal: answers still come from the Claude Code meeting window (see Live answers), on your Claude Code login and plan. The app has no API key and never calls Claude itself. Without a meeting window you still get the transcript, to-dos and talk time in the app, but no suggested answers.

**The panel.** Five tabs, as in a meeting:

- **Brief**: talking points for the meeting, built from your project folder, past chats and GitHub (read-only) when you press Build brief; points you have covered are struck through, and a nudge appears near the end if one is left. Also your open work and talk time per speaker.
- **Live**: the latest question with its suggested answer, the sources it used (press "why" for the detail), a confidence level, Copy, More detail or Shorter, the answer in English, Japanese or Hindi, Pin (new questions then wait under "Also asked"), and 👍/👎, which are kept on your Mac only. Below it, the last lines of the transcript, with translations of Hindi and Japanese lines.
- **Answers**: every answer of this meeting.
- **To-dos**: what people agreed to do. For yours, "Create GitHub issue" opens a prefilled new-issue page of the project's GitHub repo and "Add reminder" copies the text and opens Reminders; for other people's, "Draft Slack follow-up" copies a message and opens Slack. Nothing is created or sent until you finish it in that app.
- **Transcript**: the whole meeting, searchable. Names corrected from your names list are underlined; hover to see what was heard.

The ask box sends your typed question (or a chip: "Recap the last 5 minutes", "What did I agree to?") to the meeting window; the reply appears under the Live card. A banner tells you when someone asks you a question by name.

**Shortcuts** (they work in any app): ⌥⌘P pause or resume, ⌥⌘E show or hide the panel, ⌥⌘C compact strip under the camera, ⌥⌘A ask about the meeting. ⌘, opens Settings while the panel is in front. While ears runs, these take priority over the same shortcuts in other apps; if another app has already registered one, Settings shows which. There is no stop shortcut, so a stray key press can't end a recording.

**At the end.** Stop (the stop button in the panel or "Stop and show summary" in the menu, both ask "Stop recording and save?" first, or `/listen stop`) saves the transcript and opens the summary: decisions, open questions, to-dos and a follow-up draft. Copy, "Open in Slack as draft" (copies the text and opens Slack), "Save to Notion" (copies the summary as Markdown and opens Notion, where you paste it) and "Open as Markdown" (`summary.md` in the session folder). Nothing is posted anywhere.

**Settings.** When to answer, answer length and language, speed or depth, the project folder, past chats, past meetings, GitHub, your names list, hiding from screen sharing, sending only speech and keeping your mic on this Mac. They are saved in `~/.claude-ears/config.toml` and apply to the next answer.

**Screen sharing.** The panel, Settings, the summary, the ears menu and the share preview ask macOS to leave them out of screen capture ("Hide from screen sharing", on by default; the shield in the panel header shows it). The app uses no tooltips or context menus of its own. Two things can't be hidden: the menu-bar item is drawn by macOS, so while hiding is on it shows only "ears" (no red dot, no timer); and the folder picker in Settings is a macOS window, so people you share with can see it. Whether a meeting app respects that depends on how it captures the screen, and some capture methods on recent macOS versions may still show the panel. Before a meeting, turn on "Preview what others see" in the menu: it shows the screen as a screen-sharing app would capture it (it needs Screen Recording permission for ears.app, which macOS asks for the first time). Sharing a single window instead of the whole screen is still the safest choice.

**How it talks to ears.** The app starts `ears api`, a small local server on 127.0.0.1 with a random port and a token in `~/.claude-ears/api.json` (readable only by you), and it stops 60 seconds after the app quits. Nothing in it listens on the network.

## Permissions

macOS asks for two permissions the first time:

- **Microphone**, to record you.
- **Screen & System Audio Recording**, to capture what your Mac plays. No video is recorded.

Allow them for the app that starts the recording. For `/listen`, that is the app you run Claude Code from (Terminal, iTerm, VS Code and so on). `/listen` prints the name of the app to allow if a permission is missing. Change them in System Settings > Privacy & Security, then run `/listen` again.

**The ears app.** Watching a recording in the app needs no permission. When you press Start in the app, the recording runs under ears.app, so macOS asks ears.app for Microphone and system-audio (Screen & System Audio Recording) access on the first Start, and the error message names ears if one is missing. "Preview what others see" needs Screen Recording for ears.app too. ears.app is signed on your Mac each time it is built (ad hoc, with no developer certificate), so macOS may ask for these permissions again after each rebuild, for example after an update. Starting a recording from the app has not yet been tested on a real Mac; if it fails, start it with `/listen` in Claude Code and watch it in the app.

## What audio goes where

- **Cloud service (default if you added a key):** ElevenLabs realtime speech-to-text. Your audio is sent to ElevenLabs over the internet.
- **Local (`--local`, or local-only as the default):** whisper.cpp on your Mac. With `/listen --local` no audio leaves the Mac, and the Keychain is not read. Make it the default with `/listen setup --local-default on`. With no key and local-only off, `/listen` asks you to run setup first (add a key, or turn local-only on). Local Whisper is also the fallback when the cloud service fails or its free minutes run out.
- Everything else (the audio helper, the transcript files, the hook) runs on your Mac.
- **The transcript text goes to Anthropic.** Claude reads it as part of your Claude Code session, like any other prompt you type. `--local` keeps the *audio* on your Mac; it does not keep the transcript text out of the session. Do not ask Claude about a meeting whose words must not leave your Mac.

Cost and limits. ElevenLabs' free plan gives about 150 minutes a month of realtime transcription, and it bills every second of audio sent to it, silence included. `/listen status` shows how many free minutes the last 30 days used, and how much audio this recording has sent so far. The plugin keeps its own estimate and stops using ElevenLabs before the free limit: `/listen status` warns at 80%, and at the limit (or if the key is refused) it switches to local Whisper. It never buys anything. Estimates can be off, so check your ElevenLabs account.

What uses your free minutes. Only audio sent to ElevenLabs is billed, so ears sends only speech: a speech detector on your Mac (Silero VAD) checks the mic and the meeting audio separately and sends each stretch of speech with half a second before it and two seconds after it, so first words are kept and every sentence is finished. Silence, music and typing in between are not sent. In a 35-minute test meeting that was 4% of the mic audio and 68% of the meeting audio: about 25 billed minutes instead of 70. Trade-offs: ElevenLabs closes a connection after 15 seconds without audio, so ears closes it itself after 12 seconds of silence and reconnects when speech starts (the first line after a long silence can come about a second later, and `Others-N` numbers start afresh after each reconnect, so in a quiet meeting they can grow and are not stable names); speech the detector misses (whispers, talk under loud music) is not sent. `cloud_speech_only = false` in `~/.claude-ears/config.toml` sends everything, as before; so does ears if the detector cannot load (it says so in `daemon.log`). Local Whisper always gets all audio.

Training. ElevenLabs may use data sent to it to train its models unless you turn that off in your ElevenLabs account (under "Data use"). The free plan has no zero-retention option. Read the [ElevenLabs privacy policy](https://elevenlabs.io/privacy-policy) and check that setting before you send meeting audio. Use `--local` for anything sensitive.

Your API key is stored only in the macOS Keychain (service `claude-ears`). `/listen setup --key elevenlabs` opens a hidden macOS dialog for it. Never paste a key into the Claude chat.

## Consent

You are recording other people. Get their consent. With a cloud service selected, their voices are sent to that service. `/listen` shows this notice every time you start meeting capture, until you acknowledge it with `/listen setup --ack-consent`. Whether a meeting may use a cloud service is your decision; use `--local` when in doubt.

## What is kept

Everything is in `~/.claude-ears/`. Each session has a folder `sessions/YYYY-MM-DD-HHMM/` with `transcript.md`, `live.jsonl`, `status.json`, the logs (`earsd.log`, `daemon.log`, `capture.log`, `whisper-server.log`) and the audio as FLAC files. Audio is deleted after 7 days (`audio_retention_days` in `~/.claude-ears/config.toml`). Transcripts stay until you delete them.

## Troubleshooting

- **Permission error or "nothing recorded":** allow Microphone and Screen & System Audio Recording for your terminal or editor app, or for ears.app if you pressed Start in the app (above), then run `/listen` again. You may need to restart that app.
- **`/listen status`** shows whether it is recording and which engine each source is using.
- **Logs:** in `~/.claude-ears/sessions/<session>/`: `daemon.log` (what the recorder did), `earsd.log` (its startup and crashes), `capture.log` (the audio helper) and `whisper-server.log` (local Whisper). The first-run build log is `~/.claude-ears/build.log`.
- **No live answers:** `/listen status` (run in an ordinary Claude Code window) says whether a meeting window is connected and whether live answers are on. If it says none is connected while your meeting window is open, check that the window was started with the launch command above, run `/listen` once (it builds the Python environment, also after a plugin update) and restart the meeting window. The channel's log is `~/.claude-ears/channel.log`.
- **Stuck after a crash:** `/listen stop`, or `/listen status`; a dead recorder is detected and the next `/listen` starts fresh.

## Uninstall

Run `/listen stop` first, so no recorder is left running, and quit the app (ears in the menu bar > Quit ears), so it doesn't start the ears server again. Then:

```
claude plugin uninstall ears@ears
rm -rf ~/.claude-ears
security delete-generic-password -s claude-ears -a elevenlabs
rm -rf ~/Applications/ears.app
```

The `security` line deletes the stored key from the Keychain, and the last line removes the app. If nothing else uses it, `brew uninstall whisper-cpp` removes local Whisper too. Also remove the app's Microphone and Screen Recording permissions in System Settings if you wish.

## Development

```
capture/build.sh /tmp/ears-capture
cd daemon && uv run pytest -m "not live and not claude and not whisper"
app/build.sh /tmp/ears.app      # the app (default output: ~/Applications/ears.app)
app/tests/run.sh                # its tests, including the client against a mock API
app/dev/run.sh                  # the app against the mock API and a scripted meeting
```

MIT licensed.
