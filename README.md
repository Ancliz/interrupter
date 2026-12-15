# Interrupter

In conversation mode, talk over the satellite: it stops speaking and hears you out, from your first word. It
runs on the machine linux-voice-assistant runs on, in three parts:

- `interrupter-mic`, a user service: an echo-cancelled copy of the default microphone, made by PipeWire, with
  what the default speaker plays taken out. Nothing else's audio changes.
- `interrupter`, a user service: while a reply is being spoken, looks for speech in that copy. When it finds
  some, it asks the [dispatcher](../dispatcher) whether conversation mode is on, has linux-voice-assistant stop,
  and has the dispatcher reopen the microphone. It keeps what you say meanwhile, from just before your first word.
- `lva/sitecustomize.py`, an add-on loaded into linux-voice-assistant's container: holds those words until Home
  Assistant is listening, sends them in one go, and then the rest as you say it. Home Assistant works through
  them faster than they were said, so it catches up at once.

Audio is kept only in memory, for the few seconds it's needed, and goes only where the microphone's does anyway.

It needs PipeWire, linux-voice-assistant's peripheral API (on by default, port 6055; tested with 2.0.0), and a
dispatcher with `/talk`, later than 0.5.0.

```sh
./install.sh --lva ~/path/to/linux-voice-assistant   # its docker-compose.yml's folder; recreates its container
journalctl --user -u interrupter -f                  # what it's doing
./install.sh --remove                                # and delete docker-compose.override.yml there
```

Settings are in `~/.config/interrupter/env` (see [env.example](env.example)).

## What to expect

- The reply goes quiet 0.3 to 2 s after you begin, the longest when you're quieter than it. Keep talking: it's
  all heard.
- A pause of 0.7 s ends what you're saying, as it always does in Home Assistant, so "hang on a second", a pause
  and a question is two commands. The satellite's "Finished speaking detection" in Home Assistant can be set to
  Relaxed, for 1.25 s. A pause before the microphone has reopened doesn't count.
- Anyone's speech counts, the TV's too, and is then taken as a command. If that happens, raise
  `INTERRUPTER_THRESHOLD` or `INTERRUPTER_CHUNKS`. If it doesn't notice you, lower them.
- Only sound from this machine's default speaker is cancelled. A reply on another speaker in the room isn't.
- Saying "stop" works without any of this: linux-voice-assistant listens for it while it speaks.
- Without the add-on, or if an update to linux-voice-assistant breaks it (its log says so), interrupting still
  works, but what you say before the microphone reopens is lost.

## How it was tested

On 2026-12-15, with made-up speech in a PipeWire of its own and nothing played aloud:

- The echo canceller and the speech detector, with reverb, distortion and noise added to the reply. With 8
  chunks of 12 at 0.7, the reply alone never interrupted itself; at 0.5 it sometimes did.
- All three parts with a second, real linux-voice-assistant, a stand-in for Home Assistant that clears its queue
  and times pauses as Home Assistant 2026.10.4 does, and whisper-tiny. Someone said "Actually, forget the garden,
  tell me which bus goes to the museum on Sunday morning" over a reply. Home Assistant listened 2.4 s after they
  began, and all of it was heard. Without the add-on, it began at "the garden".

A real room and a real Home Assistant haven't been tried. The tests run with the dispatcher's environment:

```sh
../dispatcher/.venv/bin/python -m pytest
```