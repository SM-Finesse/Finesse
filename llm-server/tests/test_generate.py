"""범용 생성 입구 POST /v1/generate (MSA CommentEngine, 11/17 지침서) — Mock 생성기."""
import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.generator import (
    ContextOverflowError,
    GenerationResult,
    GeneratorBusyError,
    MockGenerator,
)
from app.main import app

client = TestClient(app)
BODY = {"messages": [{"role": "system", "content": "한국어로 답하세요."},
                     {"role": "user", "content": "안녕하세요를 한 문장으로 답하세요."}],
        "max_tokens": 40}


@pytest.fixture(autouse=True)
def _mock(monkeypatch):
    monkeypatch.setattr(main_module, "generator", MockGenerator())


def test_200_고정_문장():
    r = client.post("/v1/generate", json=BODY)
    assert r.status_code == 200
    j = r.json()
    assert j["text"] == "모의 응답입니다." and j["finish_reason"] == "stop"
    assert isinstance(j["elapsed_ms"], int) and j["elapsed_ms"] >= 0


def test_messages_와_디코딩을_그대로_넘김(monkeypatch):
    seen = {}

    class Spy(MockGenerator):
        def generate_text(self, label, messages, decoding, lock_timeout=None, stop_at=None):
            seen.update(label=label, messages=messages, decoding=decoding, lock_timeout=lock_timeout, stop_at=stop_at)
            return GenerationResult(text="ok", finish_reason="length")

    monkeypatch.setattr(main_module, "generator", Spy())
    r = client.post("/v1/generate", json={**BODY, "temperature": 0.7, "top_p": 0.8})
    assert r.json()["finish_reason"] == "length"
    assert seen["label"] == "generic"
    assert seen["messages"] == BODY["messages"]          # 프롬프트를 고치거나 덧붙이지 않음
    assert seen["decoding"] == {"temperature": 0.7, "top_p": 0.8, "max_tokens": 40}
    assert seen["lock_timeout"] == 1.0 and seen["stop_at"] is None   # 잠금은 기본 1초까지만 기다림


def test_기본값(monkeypatch):
    seen = {}

    class Spy(MockGenerator):
        def generate_text(self, label, messages, decoding, lock_timeout=None, stop_at=None):
            seen.update(decoding)
            return GenerationResult(text="ok", finish_reason="stop")

    monkeypatch.setattr(main_module, "generator", Spy())
    client.post("/v1/generate", json=BODY)
    assert seen == {"temperature": 0.4, "top_p": 0.9, "max_tokens": 40}


@pytest.mark.parametrize("body", [
    {**BODY, "messages": []},                                         # messages 비었음
    {"max_tokens": 40},                                               # messages 없음
    {**BODY, "max_tokens": 0},
    {**BODY, "max_tokens": 513},
    {k: v for k, v in BODY.items() if k != "max_tokens"},             # max_tokens 필수
    {**BODY, "messages": [{"role": "tool", "content": "x"}]},         # role 3종만
    {**BODY, "messages": [{"role": "user"}]},
    {**BODY, "extra": 1},                                             # 모르는 칸
])
def test_형식이_틀리면_422(body):
    assert client.post("/v1/generate", json=body).status_code == 422


@pytest.mark.parametrize("exc, code", [
    (ContextOverflowError("exceed context window"), 413),
    (GeneratorBusyError("busy"), 503),
    (RuntimeError("boom"), 502),
])
def test_에러_코드(monkeypatch, exc, code):
    class Fail(MockGenerator):
        def generate_text(self, *a, **k):
            raise exc

    monkeypatch.setattr(main_module, "generator", Fail())
    assert client.post("/v1/generate", json=BODY).status_code == code


def test_기존_입구는_그대로():
    r = client.post("/v1/light/sentence", json={"stat": "delta_app", "value": 0.08, "zone": "높음"})
    assert r.status_code == 200 and "fallback" in r.json()


# ── 잠금 대기 상한 (11/30, 조각 6 후속: LLM_GENERIC_LOCK_TIMEOUT) ──────────────────────────────

import threading

from app.generator import LlamaGenerator


class _FakeLlama:
    """llama_cpp.Llama 대역 — create_chat_completion 만 흉내 낸다."""

    def create_chat_completion(self, messages, **kwargs):
        return {"choices": [{"message": {"content": "실제 잠금 경로"}, "finish_reason": "stop"}],
                "usage": {"completion_tokens": 3}}


def _llama_with_real_lock() -> LlamaGenerator:
    """모델 없이 LlamaGenerator 를 만든다. 잠금·_complete 는 실제 코드 그대로."""
    g = LlamaGenerator.__new__(LlamaGenerator)
    g.json_mode = "off"
    g.repeat_penalty = None
    g._llm = _FakeLlama()
    g._lock = threading.Lock()
    return g


def test_잠금을_잡고_있으면_503_Retry_After(monkeypatch):
    g = _llama_with_real_lock()
    monkeypatch.setattr(main_module, "generator", g)
    monkeypatch.setenv("LLM_GENERIC_LOCK_TIMEOUT", "0.1")
    assert g._lock.acquire()          # 운영 모놀리식이 생성 중인 상황
    try:
        r = client.post("/v1/generate", json=BODY)
    finally:
        g._lock.release()
    assert r.status_code == 503
    assert r.headers["Retry-After"] == "2"
    assert r.json()["detail"] == "생성기 사용 중"


def test_잠금이_풀리면_200(monkeypatch):
    g = _llama_with_real_lock()
    monkeypatch.setattr(main_module, "generator", g)
    monkeypatch.setenv("LLM_GENERIC_LOCK_TIMEOUT", "0.1")
    assert g._lock.acquire()
    g._lock.release()
    r = client.post("/v1/generate", json=BODY)
    assert r.status_code == 200
    assert r.json()["text"] == "실제 잠금 경로"
    assert not g._lock.locked()       # 생성 뒤 잠금을 돌려놓음


def test_기다리는_시간은_상한을_넘지_않음(monkeypatch):
    import time as _time
    g = _llama_with_real_lock()
    monkeypatch.setattr(main_module, "generator", g)
    monkeypatch.setenv("LLM_GENERIC_LOCK_TIMEOUT", "0.3")
    g._lock.acquire()
    try:
        t = _time.monotonic()
        r = client.post("/v1/generate", json=BODY)
        waited = _time.monotonic() - t
    finally:
        g._lock.release()
    assert r.status_code == 503
    assert 0.25 <= waited < 2.0       # 무한 대기가 아니라 설정한 만큼만 기다림


@pytest.mark.parametrize("env, expected", [(None, 1.0), ("0", 0.0), ("2.5", 2.5), ("-1", 0.0)])
def test_환경변수_LLM_GENERIC_LOCK_TIMEOUT(monkeypatch, env, expected):
    if env is None:
        monkeypatch.delenv("LLM_GENERIC_LOCK_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("LLM_GENERIC_LOCK_TIMEOUT", env)
    seen = {}

    class Spy(MockGenerator):
        def generate_text(self, label, messages, decoding, lock_timeout=None, stop_at=None):
            seen["lock_timeout"] = lock_timeout
            return GenerationResult(text="ok", finish_reason="stop")

    monkeypatch.setattr(main_module, "generator", Spy())
    assert client.post("/v1/generate", json=BODY).status_code == 200
    assert seen["lock_timeout"] == expected


def test_기존_입구의_잠금_동작은_그대로(monkeypatch):
    """light 문장 입구는 이번 수정과 무관하게 예전 lock_timeout 을 그대로 넘긴다 (환경변수 영향 없음)."""
    monkeypatch.setenv("LLM_GENERIC_LOCK_TIMEOUT", "0")
    seen = []

    class Spy(MockGenerator):
        def generate_text(self, label, messages, decoding, lock_timeout=None, stop_at=None):
            seen.append((label, lock_timeout))
            return super().generate_text(label, messages, decoding, lock_timeout, stop_at)

    monkeypatch.setattr(main_module, "generator", Spy())
    client.post("/v1/light/sentence", json={"stat": "delta_app", "value": 0.08, "zone": "높음"})
    assert seen                                            # 실제로 생성기를 불렀는지
    assert all(label != "generic" for label, _ in seen)
    assert all(lt != 0.0 for _, lt in seen)                # 환경변수 0 이 기존 입구에 새지 않음


# ---- 측정용 seed (MSA 논문 12/16) ----

def _spy(monkeypatch):
    seen = {}

    class Spy(MockGenerator):
        def generate_text(self, label, messages, decoding, lock_timeout=None, stop_at=None):
            seen.update(decoding)
            return GenerationResult(text="ok", finish_reason="stop")

    monkeypatch.setattr(main_module, "generator", Spy())
    return seen


def test_seed_를_주면_디코딩에_그대로_넘김(monkeypatch):
    seen = _spy(monkeypatch)
    r = client.post("/v1/generate", json={**BODY, "seed": 20261216})
    assert r.status_code == 200
    assert seen == {"temperature": 0.4, "top_p": 0.9, "max_tokens": 40, "seed": 20261216}


def test_seed_가_없으면_디코딩에_넣지_않음(monkeypatch):
    seen = _spy(monkeypatch)
    client.post("/v1/generate", json=BODY)
    assert "seed" not in seen                          # 생성기가 지금처럼 요청마다 무작위로 고름


def test_seed_0_과_상한_바로_아래는_받음(monkeypatch):
    for s in (0, 2**31 - 1):
        seen = _spy(monkeypatch)
        assert client.post("/v1/generate", json={**BODY, "seed": s}).status_code == 200
        assert seen["seed"] == s


@pytest.mark.parametrize("seed", [-1, 2**31, 1.5, "1", True])
def test_seed_범위나_형식이_틀리면_422(seed):
    assert client.post("/v1/generate", json={**BODY, "seed": seed}).status_code == 422


def test_seed_가_있어도_응답_형식은_그대로():
    j = client.post("/v1/generate", json={**BODY, "seed": 7}).json()
    assert set(j) == {"text", "finish_reason", "elapsed_ms"}


class _SeedRecordingLlama:
    """llama 호출 kwargs 를 기록만 한다 (seed 가 그대로 들어가는지 보기)."""

    def __init__(self):
        self.kwargs = []

    def create_chat_completion(self, messages, **kwargs):
        self.kwargs.append(kwargs)
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"completion_tokens": 1}}


def _llama_gen():
    g = _llama_with_real_lock()          # 위의 모델 없는 LlamaGenerator 그대로
    g._llm = _SeedRecordingLlama()
    return g


def test_생성기는_주어진_seed_를_llama_에_그대로_씀():
    g = _llama_gen()
    g.generate_text("generic", BODY["messages"], {"temperature": 0.4, "top_p": 0.9, "max_tokens": 40, "seed": 123})
    g.generate_text("generic", BODY["messages"], {"temperature": 0.4, "top_p": 0.9, "max_tokens": 40, "seed": 123})
    assert [k["seed"] for k in g._llm.kwargs] == [123, 123]


def test_생성기는_seed_가_없으면_지금처럼_무작위():
    g = _llama_gen()
    for _ in range(5):
        g.generate_text("generic", BODY["messages"], {"temperature": 0.4, "top_p": 0.9, "max_tokens": 40})
    seeds = [k["seed"] for k in g._llm.kwargs]
    assert all(0 <= s < 2**31 for s in seeds) and len(set(seeds)) > 1
