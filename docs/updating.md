# Updating ears while Claude Code windows are open

Claude Code keeps running the plugin version a window was started with. After an update,
a window started before it still uses the old copy of ears until you restart it.

## What 0.4 does about it
- The shared Python environment (`~/.claude-ears/venv`) records the ears version installed
  in it. From 0.4 on, `bin/ears` never installs an older ears over a newer one: an older
  window's command runs the newer ears and prints a line asking you to restart Claude Code.
- When the environment holds an older ears than the plugin (for example, a 0.2.2 window
  reinstalled 0.2.2 after the update), the next 0.4 command (any `/listen`, or the ears
  app starting its local server) reinstalls 0.4 before it runs.
- A recording keeps its pause switch even if an older ears rewrites `state.json`: the 0.4
  recorder writes its own switch back instead of resuming.

## What cannot be prevented from the old side
A window started with 0.2.2 runs 0.2.2's `bin/ears`, which does not know these rules:
- Its `/listen` (for example `live on|off`, `attach` or `setup`) reinstalls 0.2.2 into the
  shared environment. Meeting windows started after that load the 0.2.2 channel (no answer
  cards, no typed asks) until a 0.4 command puts 0.4 back and the meeting window is
  restarted.
- Its `/listen setup` saves the settings file without the 0.4 settings (names list, answer
  length and language, effort, project folder and the others), which then go back to their
  defaults.
- Its `/listen pause` and `/listen resume` do not exist; the ears app and a 0.4 window
  answer "This recording was started by an older ears ..." for a recording 0.2.2 started.

So after updating, restart every Claude Code window, the meeting window too, before you use
`/listen` or the ears app.
