import json

import pytest

from app import llm


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(llm, "configured", lambda: True)
    calls = []

    def install(reply):
        def chat(system, user):
            calls.append(user)
            return reply(system, user)
        monkeypatch.setattr(llm, "_chat", chat)
        return calls
    return install


def _lines(user):
    return json.loads(user[user.index("["):])


def test_batch_ok(fake):
    fake(lambda s, u: json.dumps([f"T:{x}" for x in _lines(u)]))
    assert llm.translate_lines(["a", "b"], "Turkish") == ["T:a", "T:b"]


def test_broken_batch_falls_back_to_small_pieces(fake):
    calls = fake(lambda s, u: "oops" if len(_lines(u)) > 5 else json.dumps([f"T:{x}" for x in _lines(u)]))
    out = llm.translate_lines([str(i) for i in range(12)], "Turkish")
    assert out == [f"T:{i}" for i in range(12)] and len(calls) == 1 + 3


def test_one_bad_line_stays_original_not_whole_track(fake):
    def reply(system, user):
        if "Reply with the translation only" in system:
            return "" if user == "bad" else f"P:{user}"
        lines = _lines(user)
        return "nope" if "bad" in lines or len(lines) > 1 else json.dumps([f"T:{x}" for x in lines])
    fake(reply)
    missed = []
    out = llm.translate_lines(["one", "bad", "three"], "Norwegian", missed=missed)
    assert out == ["T:one", "bad", "T:three"] and missed == [1]


def test_plain_text_fallback(fake):
    fake(lambda s, u: "Merhaba dünya" if "Reply with the translation only" in s else "not json")
    assert llm.translate_lines(["Hello world"], "Turkish") == ["Merhaba dünya"]


def test_nothing_translated_is_an_error(fake):
    fake(lambda s, u: "")
    with pytest.raises(RuntimeError, match="usable Turkish"):
        llm.translate_lines(["a", "b"], "Turkish", missed=[])


def test_timeout_falls_back_instead_of_failing(fake, monkeypatch):
    import httpx

    def reply(system, user):
        if "[" in user and len(_lines(user)) > 5:
            raise httpx.ReadTimeout("slow")
        return json.dumps([f"T:{x}" for x in _lines(user)])
    fake(reply)
    assert llm.translate_lines([str(i) for i in range(8)], "Albanian") == [f"T:{i}" for i in range(8)]
