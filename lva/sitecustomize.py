"""Lets linux-voice-assistant take what you said from the interrupter, so talking over a reply loses no words.

Python imports this file by itself at start when its folder is on PYTHONPATH (see compose.override.yaml),
so linux-voice-assistant's own files aren't changed. It adds one command to the peripheral API, sent for
each chunk of what you're saying from your first word on:

    {"command": "interrupter_audio", "data": {"audio": <base64, 16 kHz 16-bit mono>, "speech": true}}

and {"command": "interrupter_done"} if you turn out not to need it. Home Assistant clears what it has been
sent when it starts listening, so the chunks are held until it says it's ready, then sent at once, and the
ones after that as they come. The microphone's own audio isn't sent meanwhile: it's the same words again.

If linux-voice-assistant has changed so this doesn't fit, it says so in the log and leaves it as it was."""

import base64, importlib.util, logging, sys, time

log = logging.getLogger("interrupter")

SATELLITE = "linux_voice_assistant.satellite"
API = "linux_voice_assistant.peripheral_api.v1.api"
AUDIO, DONE = "interrupter_audio", "interrupter_done"

# Home Assistant has this long to start listening, and the chunks this long to keep coming, in seconds, or
# the microphone's own audio is used again
OPEN_SECONDS = 10.0
QUIET_SECONDS = 1.0

# A pause in what was held is cut to this many chunks, if you spoke again after it. Home Assistant takes a
# pause of 0.7 s as the end, and you may well have paused when the reply went quiet
PAUSE_CHUNKS = 10


def shorten(held):
    """The held (audio, speech) chunks' audio, with the pauses between speech cut short. What comes after
    the last speech is kept whole, so Home Assistant can tell you've finished."""
    last = max((i for i, (_, speech) in enumerate(held) if speech), default=-1)
    out, pause = [], 0
    for i, (audio, speech) in enumerate(held):
        pause = 0 if speech else pause + 1
        if i > last or pause <= PAUSE_CHUNKS:
            out.append(audio)
    return out


class Words:
    """What the interrupter is sending, for the one satellite this process has."""

    def __init__(self):
        self.held = []  # (audio, speech) chunks, until Home Assistant listens
        self.active = False  # the interrupter is sending, so the microphone isn't
        self.open = False  # Home Assistant is listening
        self.heard = False  # it has heard enough, so what still comes isn't wanted
        self.began = self.latest = 0.0

    def add(self, audio, speech, send):
        if self.heard:
            return
        now = time.monotonic()
        if not self.active:
            self.held, self.active, self.open, self.began = [], True, False, now
        self.latest = now
        if self.open:
            send([audio])
        else:
            self.held.append((audio, speech))

    def listening(self, send):
        """Home Assistant is ready for what you said."""
        if self.current() and not self.open:
            self.open = True
            held, self.held = self.held, []
            log.info("sending %.1f s of what was said over the reply", sum(len(a) for a, _ in held) / 32000)
            send(shorten(held))

    def current(self):
        """Whether the chunks stand in for the microphone. Not once they've stopped coming, or if Home
        Assistant never listened."""
        now = time.monotonic()
        if self.active and (now - self.latest > QUIET_SECONDS or (not self.open and now - self.began > OPEN_SECONDS)):
            self.finish()
        return self.active

    def finish(self, heard=False):
        self.held, self.active, self.open, self.heard = [], False, False, heard


WORDS = Words()


def patch_satellite(module):
    cls, events, audio_message = module.VoiceSatelliteProtocol, module.VoiceAssistantEventType, module.VoiceAssistantAudio
    handle_audio, handle_voice_event = cls.handle_audio, cls.handle_voice_event
    started = events.VOICE_ASSISTANT_STT_START
    ended = (events.VOICE_ASSISTANT_STT_VAD_END, events.VOICE_ASSISTANT_STT_END, events.VOICE_ASSISTANT_RUN_END,
             events.VOICE_ASSISTANT_ERROR)

    def send(self, chunks):
        if self._is_streaming_audio and not self.state.muted:
            self.send_messages([audio_message(data=chunk) for chunk in chunks])

    def audio(self, *args, **kwargs):
        if not WORDS.current():
            handle_audio(self, *args, **kwargs)

    def voice_event(self, event_type, data):
        handle_voice_event(self, event_type, data)
        if event_type == started:
            WORDS.listening(lambda chunks: send(self, chunks))
        elif event_type in ended and WORDS.open:  # not the end of the reply you talked over
            WORDS.finish(heard=True)

    cls.handle_audio, cls.handle_voice_event, cls.interrupter_send = audio, voice_event, send


def patch_api(module):
    import json

    cls = module.PeripheralApiV1
    dispatch = cls._dispatch_command

    async def dispatch_command(self, raw):
        if "interrupter_" not in raw[:40]:
            return await dispatch(self, raw)
        said = json.loads(raw)
        satellite = self._state.satellite if self._state is not None else None
        if said["command"] == DONE:
            WORDS.finish()
        elif said["command"] == AUDIO and satellite is not None:
            data = said["data"]
            WORDS.add(base64.b64decode(data["audio"]), bool(data["speech"]), satellite.interrupter_send)

    cls._dispatch_command = dispatch_command


class Patcher:
    """Patches each module once it's been imported."""
    patches = {SATELLITE: patch_satellite, API: patch_api}

    def find_spec(self, name, path=None, target=None):
        patch = self.patches.get(name)
        if patch is None:
            return None
        self.patches = {n: p for n, p in self.patches.items() if n != name}
        spec = importlib.util.find_spec(name)
        if spec is None or spec.loader is None:
            return spec
        run = spec.loader.exec_module

        def exec_module(module):
            run(module)
            try:
                patch(module)
            except Exception as err:
                log.error("this linux-voice-assistant isn't one the interrupter knows, so words said over a reply "
                          "are lost: %s: %s", type(err).__name__, err)

        spec.loader.exec_module = exec_module
        return spec


sys.meta_path.insert(0, Patcher())