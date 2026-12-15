"""The add-on for linux-voice-assistant, patched on to stand-ins for the two modules it changes."""

import asyncio, base64, importlib.util, json, sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ADD_ON = Path(__file__).parent.parent / "lva" / "sitecustomize.py"


@pytest.fixture
def lva(monkeypatch):
    """A satellite that's streaming, with what it sent in `sent`, and the API to give it commands."""
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    spec = importlib.util.spec_from_file_location("interrupter_lva", ADD_ON)
    add_on = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(add_on)

    class Satellite:
        def __init__(self):
            self.state, self.sent, self.others, self._is_streaming_audio = NS(muted=False), [], [], True

        def send_messages(self, messages):
            self.sent += [m.data for m in messages]

        def handle_audio(self, chunk, chunk_2=None):
            self.sent.append(b"mic")

        def handle_voice_event(self, event_type, data):
            pass

    class Api:
        async def _dispatch_command(self, raw):
            self._state.satellite.others.append(raw)

    events = NS(**{f"VOICE_ASSISTANT_{n}": n for n in ("STT_START", "STT_VAD_END", "STT_END", "RUN_END", "ERROR")})
    add_on.patch_satellite(NS(VoiceSatelliteProtocol=Satellite, VoiceAssistantEventType=events,
                              VoiceAssistantAudio=lambda data: NS(data=data)))
    add_on.patch_api(NS(PeripheralApiV1=Api))
    satellite, api = Satellite(), Api()
    api._state = NS(satellite=satellite)

    def give(*chunks):
        for audio, speech in chunks:
            asyncio.run(api._dispatch_command(json.dumps({"command": "interrupter_audio", "data": {
                "audio": base64.b64encode(audio).decode(), "speech": speech}})))
    return NS(add_on=add_on, satellite=satellite, give=give, api=api,
              command=lambda name: asyncio.run(api._dispatch_command(json.dumps({"command": name}))))


def test_words_are_held_until_home_assistant_listens_then_sent_in_order_instead_of_the_microphone(lva):
    s = lva.satellite
    s.handle_audio(b"x")
    lva.give((b"1", True), (b"2", True))
    s.handle_audio(b"x")
    s.handle_voice_event("RUN_END", {})  # the reply that was talked over
    early = list(s.sent)
    s.handle_voice_event("STT_START", {})
    lva.give((b"3", True))
    s.handle_audio(b"x")
    s.handle_voice_event("STT_VAD_END", {})
    lva.give((b"late", True))  # sent before the interrupter knew
    s.handle_audio(b"x")
    s.handle_voice_event("STT_START", {})
    assert early == [b"mic"] and s.sent == [b"mic", b"1", b"2", b"3", b"mic"]
    lva.command("interrupter_done")
    lva.give((b"4", True))  # the next interruption
    s.handle_voice_event("STT_START", {})
    assert s.sent[-1] == b"4"


def test_a_pause_before_it_listened_is_cut_short_but_not_the_silence_at_the_end(lva):
    lva.give((b"a", True), *[(b".", False)] * 40, (b"b", True), *[(b"-", False)] * 40)
    lva.satellite.handle_voice_event("STT_START", {})
    assert b"".join(lva.satellite.sent) == b"a" + b"." * 10 + b"b" + b"-" * 40


def test_the_microphone_is_used_again_if_the_words_stop_coming_or_nothing_listens(lva, monkeypatch):
    monkeypatch.setattr(lva.add_on, "QUIET_SECONDS", -1)
    lva.give((b"1", True))
    lva.satellite.handle_audio(b"x")
    monkeypatch.setattr(lva.add_on, "QUIET_SECONDS", 9)
    monkeypatch.setattr(lva.add_on, "OPEN_SECONDS", -1)
    lva.give((b"1", True))
    lva.satellite.handle_audio(b"x")
    lva.satellite.handle_voice_event("STT_START", {})
    assert lva.satellite.sent == [b"mic", b"mic"]


def test_nothing_is_sent_while_muted_and_other_commands_go_through(lva):
    lva.satellite.state.muted = True
    lva.give((b"1", True))
    lva.satellite.handle_voice_event("STT_START", {})
    lva.command("stop_pipeline")
    assert lva.satellite.sent == [] and lva.satellite.others == ['{"command": "stop_pipeline"}']


def test_a_linux_voice_assistant_it_doesn_t_know_is_left_alone(lva, tmp_path, monkeypatch, caplog):
    package = tmp_path / "linux_voice_assistant"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "satellite.py").write_text("class Renamed: pass")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "meta_path", [lva.add_on.Patcher(), *sys.meta_path])
    import linux_voice_assistant.satellite as module
    assert module.Renamed and "isn't one the interrupter knows" in caplog.text