"""matching.py — 갤러리 매칭 (I3, 운영 모듈).

한 검출 임베딩(probe)을 1회 복호된 갤러리({member_id: [임베딩...]})와 비교해
**per-detection** 최고 후보·2순위·마진을 산출한다(TD §7, P2 §6.2 [E1]·§7.1 [C1]).

설계 경계(중요):
  - 이 모듈은 *검출 1건* 단위의 후보·마진만 만든다. 프레임 집계(count/avg/max)와
    자동확정 종합판정(max ≥ MATCH_THRESHOLD AND count ≥ AUTO_MIN_COUNT, P4 동결)은
    I5(processing)의 책임이다. 여기서는 `margin_ok`(per-detection 마진게이트 통과
    여부)까지만 제공한다 — match_gallery 안에서 자동확정을 판정하지 않는다.
  - 유사도 원천은 **FaceEngine.compare**(높을수록 동일인)를 1:1로 사용한다. 코사인을
    이 모듈에서 직접 계산해 엔진 추상화를 깨지 않는다(절대원칙 6 — 엔진 교체 2일).
    facenet 등으로 엔진을 바꿔도 compare 의 방향성(높을수록 동일인)만 지키면 본
    모듈은 무수정으로 동작한다. (TD §7 line 298의 "compare 1:1 반복 → 행렬곱 일괄
    최적화"는 *향후* 최적화 여지로만 남긴다 — 행렬곱은 코사인을 가정해 엔진 비의존성을
    깨므로 지금은 채택하지 않는다. R3 실측에서 phase0 의 compare 1:1 방식이 2분 영상
    수백 명 갤러리로 실증됐다.)

결정성(N-5 멱등): 점수 동점 시 **member_id 오름차순** tie-break 을 best 선택과 전체
순위(ranked) 양쪽에 일관 적용해, 부동소수 비교 흔들림에 의한 비결정성을 제거한다.

로컬전용(절대원칙 1): 네트워크 호출 0. 순수 메모리 연산.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

import config
from app.engine.face_engine import FaceEngine


@dataclass(frozen=True)
class GalleryMatch:
    """한 검출 임베딩(probe)에 대한 갤러리 매칭 결과(per-detection, 불변).

    필드(동결 — 추가·타입변경은 계약 변경):
      member_id        : best(1순위) member_id. 갤러리가 비면 None.
      score            : best 코사인 점수. 갤러리가 비면 float('-inf')
                         (어떤 MATCH_THRESHOLD 와 비교해도 매칭 실패가 되도록 — 빈
                          갤러리를 0.0 으로 두면 임계가 음수일 때 거짓 매칭 위험).
      second_member_id : 2순위 member_id. 2순위가 없으면(갤러리 ≤ 1명) None.
      second_score     : 2순위 점수. 없으면 None.
      margin           : best_score − second_score. 2순위 부재 시 None(미산출).
      margin_ok        : [E1] 마진게이트 통과 여부 —
                           · 2순위 부재(갤러리 1명) → 미적용 = True(혼동 없음),
                           · margin ≥ margin_threshold → True,
                           · margin < margin_threshold(동점 margin==0 포함) → False,
                           · 갤러리 0명(매칭 자체 없음) → False.
      ranked           : 전체 후보 내림차순 ((member_id, score), ...). member 별 최고점
                         1행만(같은 member 중복 없음). [C1] 동점은 member_id 오름차순.
                         I6 검수 top-3 후보(§7.2 Candidate) 산출에 소비된다.
    """

    member_id: int | None
    score: float
    second_member_id: int | None
    second_score: float | None
    margin: float | None
    margin_ok: bool
    ranked: tuple[tuple[int, float], ...]


def match_gallery(
    probe: np.ndarray,
    gallery: dict[int, list[np.ndarray]],
    engine: FaceEngine,
    *,
    margin_threshold: float = config.MARGIN_THRESHOLD,
) -> GalleryMatch:
    """검출 임베딩 1건을 갤러리와 비교해 best·2순위·마진을 산출한다(TD §7).

    알고리즘(TD §7 line 214-225):
      1. 각 member 의 임베딩들과 probe 를 `engine.compare`(높을수록 동일인)로 비교해
         **member 별 최고점(max)** 을 집계한다(member 당 1개 점수로 환원).
      2. member 들을 점수 내림차순 정렬한다. [C1] 동점은 member_id 오름차순 tie-break.
      3. best = 1순위, second = 2순위(있으면).
      4. margin = best_score − second_score. [E1] margin < margin_threshold 면 모호
         후보(margin_ok=False). 갤러리가 1명뿐이면 2순위 부재 → 마진게이트 미적용
         (margin_ok=True, margin/second=None). 동점(margin==0)은 보류(margin_ok=False).
      5. 갤러리가 비었으면 member_id=None, score=-inf, margin_ok=False.

    Args:
        probe: 한 검출 얼굴의 임베딩(1D np.ndarray). engine.embed 의 산출물.
        gallery: 1회 복호된 메모리 갤러리 {member_id: [임베딩...]}. (매 비교 복호 금지는
                 호출자(I5)의 책임 — 본 함수는 이미 복호된 평문 임베딩을 받는다.)
        engine: FaceEngine(추상화 준수 — compare 를 유사도 원천으로 사용).
        margin_threshold: [E1] 마진게이트 하한. 기본값 config.MARGIN_THRESHOLD(주입,
                          하드코딩 0). best−2nd 가 이 값 미만이면 모호 후보로 본다.

    Returns:
        GalleryMatch(per-detection 후보·마진). 자동확정 판정은 하지 않는다(I5 책임).
    """
    # 1. member 별 최고점 집계 — engine.compare(높을수록 동일인)를 유사도 원천으로 사용.
    #    한 member 가 여러 임베딩(여러 등록 사진)을 가지므로 그 중 최고점으로 환원한다.
    scored: list[tuple[int, float]] = []
    for member_id, embeddings in gallery.items():
        best_for_member = None
        for emb in embeddings:
            s = engine.compare(probe, emb)
            if best_for_member is None or s > best_for_member:
                best_for_member = s
        if best_for_member is not None:  # 임베딩이 0개인 member 는 후보에서 제외.
            scored.append((member_id, best_for_member))

    # 5. 갤러리가 비었거나 유효 후보가 0명 — 매칭 없음.
    if not scored:
        return GalleryMatch(
            member_id=None,
            score=float("-inf"),
            second_member_id=None,
            second_score=None,
            margin=None,
            margin_ok=False,
            ranked=(),
        )

    # 2. 점수 내림차순 정렬 + [C1] 동점 tie-break = member_id 오름차순.
    #    key=(-score, member_id) 로 1차 점수 내림차순, 동점 시 member_id 오름차순.
    #    member 별 1행으로 이미 환원돼 있으므로 ranked 에 같은 member 중복은 없다.
    ranked_list = sorted(scored, key=lambda t: (-t[1], t[0]))
    ranked = tuple((mid, float(sc)) for mid, sc in ranked_list)

    best_member_id, best_score = ranked[0]
    best_score = float(best_score)

    # 3~4. 2순위·마진·마진게이트.
    if len(ranked) >= 2:
        second_member_id, second_score = ranked[1]
        second_score = float(second_score)
        margin = best_score - second_score
        # [E1] margin >= threshold 면 통과. 동점(margin==0)·근소차(< threshold)는 보류.
        margin_ok = margin >= margin_threshold
    else:
        # 갤러리 후보가 1명뿐 — 2순위 부재로 혼동 위험이 없으므로 마진게이트 미적용(통과).
        second_member_id = None
        second_score = None
        margin = None
        margin_ok = True

    return GalleryMatch(
        member_id=best_member_id,
        score=best_score,
        second_member_id=second_member_id,
        second_score=second_score,
        margin=margin,
        margin_ok=margin_ok,
        ranked=ranked,
    )
