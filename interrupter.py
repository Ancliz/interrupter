"""Interrupter: in conversation mode, talk over the satellite and it stops speaking and hears you out, from
your first word.

It runs on the satellite's own machine, beside linux-voice-assistant. While a reply is being spoken, and
only then, it looks for speech in an echo-cancelled copy of the microphone (echo-cancel.conf), so it
doesn't hear the reply itself. When you speak, and the dispatcher says conversation mode is on, it has
linux-voice-assistant stop the reply, and the dispatcher have it listen. What you say is kept from just
before you began and passed to linux-voice-assistant, whose add-on (lva/sitecustomize.py) sends it on to
Home Assistant once it listens. Without the add-on, what you say before then is lost.

It doesn't start the listen itself: linux-voice-assistant can be left listening without sending any audio
if one starts while Home Assistant is still writing the old reply. Home Assistant ends that first when the
dispatcher asks. Audio is kept in memory, for a few seconds, and goes nowhere else."""

import asyncio, base64, json, logging, os, time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import aiohttp

log = logging.getLogger("interrupter")

RATE = 16000
CHUNK_SECONDS = 0.032  # what the speech detector takes at a time: 512 samples
CHUNK_BYTES = 1024

# The echo-cancelled microphone. Without it the recorder exits rather than record another one, which
# would hear the reply and interrupt it every time
MIC = "interrupter-mic"
RECORD = ["pw-record", "--raw", "--target", MIC, "--rate", str(RATE), "--channels", "1", "--format", "s16",
          "--latency", "32ms", "-P",
          "{ node.name=interrupter node.dont-fallback=true node.dont-reconnect=true node.dont-move=true }", "-"]

# How long to wait for linux-voice-assistant to say what it does after being told to stop
STOP_SECONDS = 2.0

# How much is kept of what came before you were noticed: you're noticed up to 2 s after you begin. It starts
# BEFORE chunks before the first that may be speech (at least MAYBE likely), going back over gaps of up to GAP
KEPT = 125
BEFORE = 10
GAP = 20
MAYBE = 0.2

# How long the satellite has to listen after it's stopped, and how long you can then talk for, in seconds
LISTEN_SECONDS = 10.0
TALK_SECONDS = 120.0
RETRY_SECONDS = 5.0

# linux-voice-assistant's events that say what it's doing. Others, such as volume_changed, don't change it
SPEAKING = "tts_speaking"
DOING = frozenset([SPEAKING, "tts_finished", "idle", "listening", "thinking", "wake_word_detected", "disconnected",
                   "pipeline_error"])


def beginning(likely: list[float]) -> int:
    """Where what you're saying began, in the chunks up to when you were noticed."""
    start = len(likely)
    for i in range(len(likely) - 1, -1, -1):
        if likely[i] >= MAYBE:
            start = i
        elif start - i > GAP:
            break
    return max(0, start - BEFORE)


@dataclass(frozen=True)
class Settings:
    """`satellite` is this machine's assist_satellite entity, or "" to interrupt whichever is talking.
    Speech counts when `chunks` of the last `window` chunks are at least `threshold` likely to be it."""
    dispatcher: str = "http://127.0.0.1:11437"
    lva: str = "ws://127.0.0.1:6055/v1"
    satellite: str = ""
    threshold: float = 0.7
    chunks: int = 8
    window: int = 12

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ.get
        return cls(env("INTERRUPTER_DISPATCHER", cls.dispatcher).rstrip("/"), env("INTERRUPTER_LVA", cls.lva),
                   env("INTERRUPTER_SATELLITE", cls.satellite), float(env("INTERRUPTER_THRESHOLD", str(cls.threshold))),
                   int(env("INTERRUPTER_CHUNKS", str(cls.chunks))))


class Interrupter:
    """`likely(chunk)` says how likely a chunk of audio is to be speech, 0 to 1, and `forget()` clears what
    it remembers of the chunks before."""

    def __init__(self, settings: Settings, likely: Callable[[bytes], float], forget: Callable[[], None]):
        self.settings = settings
        self.likely = likely
        self.forget = forget
        self.recent: deque[bool] = deque(maxlen=settings.window)
        self.kept: deque[tuple[bytes, float]] = deque(maxlen=KEPT)  # this reply's chunks, and how likely each is speech
        # What you're saying, from when you interrupt until it's been heard out; None the rest of the time
        self.words: asyncio.Queue[tuple[bytes, float]] | None = None
        self.ended = asyncio.Event()  # set when the satellite has heard you out
        self.listening = False  # whether it has begun to, since you interrupted
        self.speaking = False
        self.done = False  # whether this reply has been dealt with, so it isn't looked at any more
        self.doing = asyncio.Event()  # set when linux-voice-assistant says what it does after a stop
        self.next = ""  # the first thing it did after that
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.session: aiohttp.ClientSession | None = None

    def event(self, name: str) -> None:
        """Something linux-voice-assistant said it's doing."""
        if name not in DOING:
            return
        if name == SPEAKING and not self.speaking:
            self.recent.clear()
            self.kept.clear()
            if self.words is None:
                self.forget()
            self.done = False
        self.speaking = name == SPEAKING
        if name != "tts_finished" and not self.doing.is_set():  # what it does next follows that
            self.next = name
            self.doing.set()
        if name == "listening":
            self.listening = True
        elif name == "disconnected" or (self.listening and name in ("thinking", "idle", "pipeline_error")):
            self.ended.set()

    def heard(self, chunk: bytes) -> bool:
        """Whether you've just been noticed talking over the reply, as of this chunk. From then on chunks
        are put in `words`."""
        if self.words is not None:
            self.words.put_nowait((chunk, self.likely(chunk)))
            return False
        if not self.speaking or self.done:
            return False
        likely = self.likely(chunk)
        self.kept.append((chunk, likely))
        self.recent.append(likely >= self.settings.threshold)
        if sum(self.recent) < self.settings.chunks:
            return False
        self.done = True
        self.words = asyncio.Queue()
        kept = list(self.kept)
        for word in kept[beginning([likely for _, likely in kept]):]:
            self.words.put_nowait(word)
        return True

    async def talking(self) -> bool:
        """Whether conversation mode is on, on this satellite."""
        assert self.session is not None
        async with self.session.get(self.settings.dispatcher + "/talk") as response:
            response.raise_for_status()
            talk = await response.json()
        return bool(talk["on"]) and self.settings.satellite in ("", talk["satellite"])

    async def interrupt(self) -> None:
        """Stop the reply, have the satellite listen unless it's about to by itself, as after a question, and
        pass on what you're saying until it's heard you out."""
        try:
            if not await self.talking():
                return
            if not self.speaking or self.ws is None:
                return  # it finished meanwhile, and stopping now would end the listen that follows
            began = time.monotonic()
            self.doing.clear()
            self.ended.clear()
            self.listening = False
            await self.ws.send_str(json.dumps({"command": "stop_pipeline"}))
            try:
                await asyncio.wait_for(self.doing.wait(), STOP_SECONDS)
            except TimeoutError:
                log.warning("linux-voice-assistant didn't stop")
                return
            if self.next == "idle":
                assert self.session is not None
                async with self.session.post(self.settings.dispatcher + "/talk/interrupted") as response:
                    response.raise_for_status()
            log.info("interrupted the reply, in %.0f ms", (time.monotonic() - began) * 1000)
            await self.pass_on()
        except (aiohttp.ClientError, TimeoutError, OSError, KeyError, ValueError) as err:
            log.warning("couldn't interrupt: %s", str(err) or type(err).__name__)
        finally:
            self.words = None
            self.forget()

    async def pass_on(self) -> None:
        """Send what you're saying, as it comes, until the satellite has heard you out, or doesn't listen."""
        ws, words = self.ws, self.words
        assert ws is not None and words is not None

        async def send() -> None:
            while True:
                chunk, likely = await words.get()
                await ws.send_str(json.dumps({"command": "interrupter_audio", "data": {
                    "audio": base64.b64encode(chunk).decode(), "speech": likely >= MAYBE}}))

        sending = asyncio.create_task(send())
        try:
            began = time.monotonic()
            while not self.ended.is_set() and not sending.done():
                waited = time.monotonic() - began
                if waited > (TALK_SECONDS if self.listening else LISTEN_SECONDS):
                    log.warning("gave up waiting for the satellite to %s", "finish listening" if self.listening else "listen")
                    break
                await asyncio.wait([sending], timeout=0.05)
        finally:
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
            if not ws.closed:
                await ws.send_str(json.dumps({"command": "interrupter_done"}))

    async def follow(self) -> None:
        """Follow what linux-voice-assistant is doing, until it goes away."""
        assert self.session is not None
        try:
            async with self.session.ws_connect(self.settings.lva, heartbeat=20) as ws:
                self.ws = ws
                log.info("following linux-voice-assistant")
                async for message in ws:
                    if message.type is aiohttp.WSMsgType.TEXT:
                        said = json.loads(message.data)
                        if isinstance(said, dict):
                            self.event(str(said.get("event")))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        finally:
            self.ws = None
            self.speaking = False
            self.ended.set()

    async def listen(self) -> None:
        """Read the microphone until it goes away. It's read all the time, so what's looked at is never old."""
        recorder = await asyncio.create_subprocess_exec(*RECORD, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.DEVNULL)
        assert recorder.stdout is not None
        interrupting: asyncio.Task[None] | None = None
        try:
            chunk = await recorder.stdout.readexactly(CHUNK_BYTES)
            log.info("listening to %s", MIC)
            while True:
                if self.heard(chunk):
                    interrupting = asyncio.create_task(self.interrupt())
                chunk = await recorder.stdout.readexactly(CHUNK_BYTES)
        except asyncio.IncompleteReadError:
            raise OSError(f"{MIC} isn't there; is interrupter-mic.service running?") from None
        finally:
            if interrupting is not None:
                await asyncio.gather(interrupting, return_exceptions=True)
            if recorder.returncode is None:
                recorder.kill()
            await recorder.wait()

    async def keep(self, name: str, run: Callable[[], Awaitable[None]]) -> None:
        """Run `run` again whenever it ends. A problem is logged when it changes, not on every try."""
        last = None
        while True:
            began = time.monotonic()
            reason = "it ended"
            try:
                await run()
            except (aiohttp.ClientError, OSError, TimeoutError, ValueError) as err:
                reason = str(err) or type(err).__name__
            if reason != last or time.monotonic() - began > 60:
                log.warning("lost %s: %s; trying again every %.0f s", name, reason, RETRY_SECONDS)
            last = reason
            await asyncio.sleep(RETRY_SECONDS)

    async def run(self) -> None:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3, sock_connect=2)) as self.session:
            await asyncio.gather(self.keep("linux-voice-assistant", self.follow), self.keep("the microphone", self.listen))


def main() -> None:
    from pysilero_vad import SileroVoiceActivityDetector  # pyright: ignore[reportMissingImports]

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    detector = SileroVoiceActivityDetector()
    if detector.chunk_bytes() != CHUNK_BYTES:
        raise SystemExit("this pysilero-vad takes another size of chunk; install the version in requirements.txt")
    try:
        asyncio.run(Interrupter(Settings.from_env(), detector.process_chunk, detector.reset).run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()