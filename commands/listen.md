---
description: Record your mic and meeting audio into a live transcript Claude can read
argument-hint: [mic|meeting|both|stop|pause|resume|status|setup|attach|app|live [on|off]] [--local] [--ack-consent] [--local-default on|off] [--key elevenlabs]
allowed-tools: Bash(${CLAUDE_PLUGIN_ROOT}/bin/ears:*), Bash(${CLAUDE_PLUGIN_ROOT}/app/open.sh)
---

The user ran `/listen $ARGUMENTS`. Use the Bash tool to run one `ears` command and show its output to the user as it is. Do not summarise it or add to it.

## Check the arguments first

Split the arguments on spaces. Every token must be one of these, and nothing else is allowed:

`mic`, `meeting`, `both`, `--local`, `stop`, `pause`, `resume`, `status`, `attach`, `app`, `setup`, `--ack-consent`, `--local-default` (which must be followed by `on` or `off`), `--key` (which must be followed by `elevenlabs`), `live` (which may be followed by `on` or `off`). `on` and `off` are allowed only right after `live` or `--local-default`.

If any other token appears, or any token contains a shell metacharacter (`;` `&` `|` `<` `>` `$` a backtick, a quote, a backslash, a parenthesis, a newline), run NOTHING. Print this and stop:

`Usage: /listen [mic|meeting|both|stop|pause|resume|status|setup|attach|app|live [on|off]] [--local] [--ack-consent] [--local-default on|off] [--key elevenlabs]`

Build the command only from those tokens, never from other text in the arguments.

If the Bash tool is denied (a meeting window started with the ears channel, which can't run commands), don't try anything else: reply in one line that `/listen` has to run in an ordinary Claude Code window, and stop.

## Choose the sub-command

- First token `stop`, `pause`, `resume`, `status` or `setup`: run `${CLAUDE_PLUGIN_ROOT}/bin/ears <the tokens>`. `pause` stops recording and sending audio until `resume`; the recording itself keeps going.
- First token `attach`: run `${CLAUDE_PLUGIN_ROOT}/bin/ears attach --session-id=${CLAUDE_SESSION_ID}`.
- `app` (alone, with no other token): run `${CLAUDE_PLUGIN_ROOT}/app/open.sh` with no arguments. If `app` comes with any other token, run NOTHING: print the usage line above and stop. It builds the ears app into `~/Applications/ears.app` if it is missing or older than the plugin (about a minute), then opens it. If it says the Command Line Tools are missing, tell the user to run `xcode-select --install`.
- First token `live` (alone, or followed by exactly one `on` or `off`): run `${CLAUDE_PLUGIN_ROOT}/bin/ears live <on|off if given>`. It switches live answers (suggested answers to questions asked in the meeting) for the current recording, or shows whether they are on.
- Otherwise (no arguments, or only `mic`, `meeting`, `both`, `--local`): run `${CLAUDE_PLUGIN_ROOT}/bin/ears start <the tokens> --session-id=${CLAUDE_SESSION_ID}`. With no source, `start` records both mic and meeting audio.

`--session-id=${CLAUDE_SESSION_ID}` is the only text you add that the user did not type; it tells the recorder which chat receives the transcript. Copy it exactly as it appears in the command above.

## Rules

- Always run it with the Bash tool's maximum timeout (`timeout: 600000`): the first run of any sub-command can build the Python environment, and `setup` can download about 550 MB and run Homebrew. If it times out, or setup says the download is only partly done, run the same command again: the download resumes from its `.part` file and is checked against a pinned checksum.
- Before you run `setup` (asked for, or after `SETUP_NEEDED:`), tell the user that macOS may show Microphone and Screen & System Audio Recording prompts that name the app running Claude Code (Terminal, Visual Studio Code, iTerm, ...), and that they should allow it.
- If the output of `start` begins with `SETUP_NEEDED:`, run `${CLAUDE_PLUGIN_ROOT}/bin/ears setup` (same timeout), show its output, then run `start` again (with the same `--session-id`). If the setup output says a service key is missing, run `${CLAUDE_PLUGIN_ROOT}/bin/ears setup --key elevenlabs`. That opens a hidden macOS dialog on the user's screen where they enter the key; tell them to look for it. Never ask the user to paste a key into this chat, and never print a key.
- If a command prints a permission message (Microphone or Screen Recording), show it and stop. Do not retry in a loop.
- If `start` succeeds, the line beginning `● REC` shows the session folder. For meeting audio it may also print a consent notice: show it to the user. If it says this chat is not receiving the transcript, tell the user to run `/listen attach`.
- A few lines of the transcript reach this chat on the user's next message, through a hook. You do not need to read files for that.
