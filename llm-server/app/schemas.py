"""요청 스키마 (백엔드 -> 추론 서버).

근거: LLM/AI 파트 설계 v1.2 5.1절(후보 11개), 5.2절(light 요청), 5.3절(heavy 요청)
"""
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# 하이라이트 후보 11개의 평탄 키 (v1.2 5.1절 표 순서).
# 응답의 highlights[].stat 은 반드시 이 중 하나여야 한다.
CANDIDATE_KEYS = (
    "delta_opener",
    "delta_plonk",
    "delta_stride",
    "delta_inf_ds",
    "delta_app",
    "delta_weighted_app",
    "delta_vs_apm",
    "delta_cheese_index",
    "strength_split",
    "delta_comeback",
    "session_vs_slope",
)


class _Strict(BaseModel):
    # forbid: 정의되지 않은 필드가 오면 거절한다.
    #   (예: tr_trend_delta 는 light 후보에서 제외, Est.TR 계열은 입력 금지)
    # allow_inf_nan=False: NaN·Infinity 값을 거절한다.
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class FixedMetrics(_Strict):
    win_rate: float = Field(ge=0, le=1)
    tr_trend: list[float]


# 모든 후보는 float | None + 기본값 None.
# null 후보를 "필드 생략"으로 보낼지 "null 값"으로 보낼지 미정이므로
# (v1.2 5.1절 확인 필요) 두 형태를 모두 받아 똑같이 "후보 아님"으로 처리한다.
class PlaystyleRelative(_Strict):
    delta_opener: float | None = None
    delta_plonk: float | None = None
    delta_stride: float | None = None
    delta_inf_ds: float | None = None


class Attack(_Strict):
    delta_app: float | None = None
    delta_weighted_app: float | None = None


class Defense(_Strict):
    delta_vs_apm: float | None = None
    delta_cheese_index: float | None = None


class DeltaMetrics(_Strict):
    playstyle_relative: PlaystyleRelative = Field(default_factory=PlaystyleRelative)
    attack: Attack = Field(default_factory=Attack)
    defense: Defense = Field(default_factory=Defense)
    strength_split: float | None = None
    delta_comeback: float | None = None
    session_vs_slope: float | None = None


class LightRequest(_Strict):
    fixed_metrics: FixedMetrics
    delta_metrics: DeltaMetrics

    def available_stats(self) -> dict[str, float]:
        """값이 있는 후보만 {평탄 키: 값}으로 돌려준다.

        null 이거나 생략된 후보는 여기서 빠진다.
        LLM이 고를 수 있는 후보 = 이 dict의 키.
        """
        d = self.delta_metrics
        flat = {
            **d.playstyle_relative.model_dump(),
            **d.attack.model_dump(),
            **d.defense.model_dump(),
            "strength_split": d.strength_split,
            "delta_comeback": d.delta_comeback,
            "session_vs_slope": d.session_vs_slope,
        }
        return {k: flat[k] for k in CANDIDATE_KEYS if flat[k] is not None}


# heavy 챕터 8개 (v1.2 5.3절, 백엔드 CommentService.HEAVY_CHAPTER_IDS 와 같은 순서)
HEAVY_CHAPTER_IDS = (
    "tr_trend",
    "playstyle",
    "attack",
    "defense",
    "strength_split",
    "comeback_rate",
    "session_vs_slope",
    "rivals",
)

ChapterId = Literal[
    "tr_trend", "playstyle", "attack", "defense",
    "strength_split", "comeback_rate", "session_vs_slope", "rivals",
]


class HeavyRequest(_Strict):
    """heavy 챕터 1건 요청 {chapter_id, data} (v1.2 5.3절).

    data 의 챕터별 구성은 v1.2 에서 일부 미확정(7.3절 표)이라 형태를 고정하지 않고
    객체(dict)이기만 하면 받는다. 지금 백엔드가 보내는 구성은 backend 브랜치
    CommentService.buildChapterData 참고 (값이 없는 필드는 키째 생략).
    """

    chapter_id: ChapterId
    data: dict[str, Any]


# ---------------- 라이트 6회 호출 (34번 문서, light-6call) ----------------
# 백엔드는 SNAKE_CASE + null 생략으로 보낸다 → value 가 없으면 생략돼도 None 으로 받는다.
StatKey = Literal[
    "delta_opener", "delta_plonk", "delta_stride", "delta_inf_ds",
    "delta_app", "delta_weighted_app", "delta_vs_apm", "delta_cheese_index",
    "strength_split", "delta_comeback", "session_vs_slope",
]
Zone = Literal["높음", "보통", "낮음", "없음"]


class JudgeCandidate(_Strict):
    stat: StatKey
    value: float | None = None
    q1: float
    q3: float


class JudgeRequest(_Strict):
    """1단계 판정 요청 — 후보 11개 × {지표, 값, Q1, Q3} (34번 3절). 순서는 아무래도 되고, 서버가 고정 순서로 맞춘다."""
    candidates: list[JudgeCandidate] = Field(min_length=1, max_length=11)


class Judgment(_Strict):
    stat: StatKey
    zone: Zone
    deviation: float | None = None


class SelectRequest(_Strict):
    """2단계 선정 요청 — 1단계 응답의 judgments 를 그대로 넘긴다."""
    judgments: list[Judgment] = Field(min_length=1, max_length=11)


class CommentItem(_Strict):
    stat: StatKey
    value: float
    zone: Zone | None = None     # 34번 입력에 있으나 문장 프롬프트에는 넣지 않는다(판정 정보 노출 방지, C v1 실측)


class SentenceRequest(CommentItem):
    """3단계 개별 코멘트 요청 — 지표 1개."""


class SummaryRequest(_Strict):
    """3단계 기본 코멘트 요청 — 선정된 지표(최대 3개). 개별 코멘트 결과는 받지 않는다(34번 3절, 동시 호출)."""
    items: list[CommentItem] = Field(min_length=1, max_length=3)


# ---------------- 범용 생성 (MSA CommentEngine, 11/17 박덕현 지침서) ----------------
class GenerateMessage(_Strict):
    role: Literal["system", "user", "assistant"]
    content: str


class GenerateRequest(_Strict):
    """POST /v1/generate — 엔진이 만든 프롬프트(messages)를 그대로 생성기에 넣는다. 서버는 프롬프트를 고치지 않는다."""
    messages: list[GenerateMessage] = Field(min_length=1)
    max_tokens: int = Field(ge=1, le=512)
    temperature: float = Field(default=0.4, ge=0, le=2)   # 기본값은 기존 라이트와 같음 (v1.2 7.2절)
    top_p: float = Field(default=0.9, gt=0, le=1)
    # 측정용 생성 seed (MSA 논문, 12/16). 없으면 지금처럼 요청마다 무작위 → 운영 동작 그대로.
    # 범위는 llama.cpp seed(32비트)에 들어가는 0 이상 2^31 미만 (11월 논문용 /v1/paper/generate 와 같음)
    seed: int | None = Field(default=None, ge=0, lt=2**31, strict=True)   # "1"·true 같은 값은 바꾸지 않고 422
