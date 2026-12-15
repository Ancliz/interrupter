"""The interrupter, against a fake linux-voice-assistant and dispatcher. Each chunk of audio here is one byte
saying how likely it is to be speech, in tenths."""

import asyncio, base64, json

import pytest
from aiohttp import web

import interrupter
from interrupter import Interrupter, Settings, beginning

STUDY = "assist_satellite.study"


class Fakes:
    """linux-voice-assistant, which says `after` once it's stopped, then listens for `hears` chunks (None: it
    never listens), and the dispatcher."""

    def __init__(self, after=("tts_finished", "idle"), on=True, satellite=STUDY, hears=5):
        self.hears, self.said = hears, []
        self.after, self.talk = after, {"on": on, "satellite": satellite if on else None}
        self.commands, self.listens = [], 0

    async def lva(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.ws = ws
        await ws.send_json({"event": "snapshot", "data": {}})
        await ws.send_json({"event": "tts_speaking"})
        async for message in ws:
            sent = json.loads(message.data)
            if sent["command"] == "interrupter_audio":
                self.said.append((base64.b64decode(sent["data"]["audio"])[0], sent["data"]["speech"]))
                if len(self.said) == self.hears:
                    await ws.send_json({"event": "thinking"})
                continue
            self.commands.append(sent["command"])
            if sent["command"] == "stop_pipeline":
                for event in self.after:
                    await ws.send_json({"event": event})
        return ws

    async def talking(self, request):
        return web.json_response(self.talk)

    async def interrupted(self, request):
        self.listens += 1
        if self.hears is not None:
            await self.ws.send_json({"event": "listening"})
        return web.json_response({"listening": True})


def play(fakes, chunks, satellite=STUDY, finish=False):
    """Speak a reply over `chunks` of audio; returns the commands sent, and how often it was asked to listen."""
    async def main():
        app = web.Application()
        app.router.add_get("/v1", fakes.lva)
        app.router.add_get("/talk", fakes.talking)
        app.router.add_post("/talk/interrupted", fakes.interrupted)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        at = f"127.0.0.1:{runner.addresses[0][1]}"
        it = Interrupter(Settings(f"http://{at}", f"ws://{at}/v1", satellite), lambda chunk: chunk[0] / 10, lambda: None)
        async with interrupter.aiohttp.ClientSession() as it.session:
            following = asyncio.create_task(it.follow())
            while not it.speaking:
                await asyncio.sleep(0.01)
            for chunk in chunks:
                if it.heard(bytes([chunk])):
                    if finish:
                        it.event("listening")  # the reply ended as you spoke
                    it.words.put_nowait((bytes([1]), 0.1))
                    for _ in range(20):
                        it.heard(bytes([9]))
                    await it.interrupt()
            following.cancel()
            await asyncio.gather(following, return_exceptions=True)
        await runner.cleanup()
        return fakes.commands, fakes.listens
    return asyncio.run(main())


def test_talking_over_a_reply_stops_it_and_has_it_listen_once():
    assert play(Fakes(), [0] * 20 + [9] * 40) == (["stop_pipeline", "interrupter_done"], 1)


def test_a_reply_that_listens_by_itself_isn_t_asked_to_as_well():
    assert play(Fakes(after=("tts_finished", "listening")), [9] * 20) == (["stop_pipeline", "interrupter_done"], 0)


@pytest.mark.parametrize("chunks", [[0] * 60, [6] * 60, [9] * 7 + [0] * 60, [9, 0] * 40])
def test_echo_coughs_and_clicks_don_t_interrupt(chunks):
    assert play(Fakes(), chunks) == ([], 0)


def test_it_interrupts_only_in_conversation_mode_on_its_own_satellite():
    assert play(Fakes(on=False), [9] * 40) == ([], 0)
    assert play(Fakes(satellite="assist_satellite.den"), [9] * 40) == ([], 0)
    assert play(Fakes(satellite="assist_satellite.den"), [9] * 40, satellite="") == (["stop_pipeline", "interrupter_done"], 1)


def test_a_reply_that_has_just_ended_isn_t_stopped():
    assert play(Fakes(), [9] * 20, finish=True) == ([], 0)


def test_a_satellite_that_doesn_t_stop_isn_t_asked_to_listen(monkeypatch):
    monkeypatch.setattr(interrupter, "STOP_SECONDS", 0.05)
    assert play(Fakes(after=("volume_changed",)), [9] * 20) == (["stop_pipeline"], 0)


def test_speech_before_a_reply_doesn_t_count_towards_interrupting_it():
    async def main():
        it = Interrupter(Settings(), lambda chunk: chunk[0] / 10, lambda: None)
        before = [it.heard(bytes([9])) for _ in range(20)]  # nothing's being said
        it.event("tts_speaking")
        first = [it.heard(bytes([9])) for _ in range(8)]
        it.event("tts_speaking")  # the same reply still
        return before, first, it.heard(bytes([9]))
    assert asyncio.run(main()) == ([False] * 20, [False] * 7 + [True], False)


def test_what_you_say_is_sent_from_before_your_first_word():
    fakes = Fakes(hears=22)
    play(fakes, [0] * 30 + [3, 5] + [9] * 8)
    # 10 chunks of lead-in, the quiet start of the word, and the rest, in order
    assert fakes.said[:20] == [(0, False)] * 10 + [(3, True), (5, True)] + [(9, True)] * 8


def test_where_you_began():
    quiet, speech = [0.0] * 40, [0.9] * 8
    assert beginning(quiet + speech) == 30
    assert beginning(quiet + speech + [0.0] * 15 + speech) == 30  # a breath
    assert beginning(speech + quiet + speech) == 38  # an earlier cough isn't part of it
    assert beginning(speech) == 0


def test_it_s_given_up_on_if_the_satellite_never_listens_and_can_interrupt_again(monkeypatch):
    monkeypatch.setattr(interrupter, "LISTEN_SECONDS", 0.1)

    async def again():
        it = Interrupter(Settings(), lambda chunk: chunk[0] / 10, lambda: None)
        it.event("tts_speaking")
        first = [it.heard(bytes([9])) for _ in range(12)]
        it.words = None  # dealt with
        it.event("idle")
        it.event("tts_speaking")
        return first.count(True), [it.heard(bytes([9])) for _ in range(12)].count(True)

    assert play(Fakes(hears=None), [9] * 20) == (["stop_pipeline", "interrupter_done"], 1)
    assert asyncio.run(again()) == (1, 1)