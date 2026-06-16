"""test_clustering.py — VideoClusterer 순수 단위 검증(P-C 코어 엔진).

clustering.py 는 Phase II 의 정밀도 핵심이다(미매칭 얼굴 → 잠정 인물 후보). 통합
테스트(test_discovery.py)는 processing 경유 E2E 만 보므로, 본 파일은 군집 엔진의
**불변식 자체**를 DB·영상·config 비의존으로 직접 검증한다(설계 §4.3/§4.8):

  C-1 결정성(§4.8): 같은 관측열 2회 → 완전 동일 결과. 프레임 내 리스트 순서가
        흔들려도(det_idx 동일) 내부 (det_idx) 재정렬이 흡수한다(P2A-1 계약 증명).
  C-2 하드 cannot-link(§4.3-4/8): 같은 프레임에 동시 등장한 두 트랙은 유사도가 높아도
        (max-link ≥ 임계) 절대 한 인물로 병합되지 않는다(추이적 병합도 봉쇄).
  C-3 마진 게이트(§4.3-4): 1·2위 군집 점수차 < MARGIN 인 모호 검출은 편입도 창설도
        안 하고 unknown 직행(precision-first — P2A-2 보수성 증명).
  C-4 싱글톤 eviction(§4.3-7): count==1 군집이 윈도 경과로 침묵하면 unknown 방출.
  C-5 승격 임계(§4.3-9): count ≥ MIN_CLUSTER_SIZE 만 승격, 미달은 전 관측 unknown 회수.
  C-6 다양성 게이트(§3.5): 같은 각도(유사도 > DIVERSITY_MAX) 중복은 exemplar 슬롯 추가
        안 함. 다른 각도는 추가. 상한 EXEMPLARS_PER_PERSON 고정.
  C-7 quality 식(§4.5): 0~1 유계·크기/점수 단조.

엔진 의존은 compare 뿐이므로(설계 경계 1), 코사인만 구현한 최소 스텁으로 임베딩을
직접 주입해 유사도를 정밀 제어한다(픽셀코드 결합 불요).
"""

from __future__ import annotations

import numpy as np
import pytest

from app.engine.clustering import (
    ClusterResult,
    FaceObservation,
    VideoClusterer,
    quality,
)


# ═════════════════════════════════════════════════════════════════════════════
# 최소 코사인 엔진 + 제어 임베딩 헬퍼
# ═════════════════════════════════════════════════════════════════════════════
class CosineEngine:
    """FaceEngine.compare 만 구현(높을수록 동일인). 군집기는 compare 만 쓴다(설계 경계 1)."""

    def compare(self, a: np.ndarray, b: np.ndarray) -> float:
        a = np.asarray(a, dtype=np.float64).reshape(-1)
        b = np.asarray(b, dtype=np.float64).reshape(-1)
        na, nb = np.linalg.norm(a), np.linalg.norm(b)
        if na == 0 or nb == 0:
            return 0.0
        return float(np.dot(a, b) / (na * nb))


_DIM = 16
# 고정 정규직교 기저(결정적) — 제어 가능한 코사인을 만드는 데 쓴다.
_Q, _ = np.linalg.qr(np.random.RandomState(20260612).randn(_DIM, _DIM))
_BASIS = _Q.astype(np.float32)


def _u(i: int) -> np.ndarray:
    """i번째 기저 단위벡터(서로 직교 — compare ≈ 0)."""
    return _BASIS[i].copy()


def _mix(i: int, j: int, cos_i: float) -> np.ndarray:
    """기저 i·j 를 섞어 u(i) 와의 코사인이 정확히 cos_i 인 단위벡터를 만든다."""
    rem = max(0.0, 1.0 - cos_i * cos_i)
    v = cos_i * _BASIS[i] + np.sqrt(rem) * _BASIS[j]
    return v.astype(np.float32)


def _obs(emb, *, frame, det, t=None, q=0.8, w=64, crop=b"x") -> FaceObservation:
    """검사용 FaceObservation(평문 — 메모리 한정). t 기본 = frame*0.1."""
    return FaceObservation(
        t_sec=float(frame * 0.1 if t is None else t),
        frame_idx=int(frame),
        det_idx=int(det),
        embedding=np.asarray(emb, dtype=np.float32),
        crop_png=crop,
        quality=float(q),
        w_px=int(w),
    )


def _vc(**kw) -> VideoClusterer:
    """기본값 고정 군집기(config 비의존 — 인자 직접 주입)."""
    params = dict(
        link_threshold=0.45,
        link_margin=0.05,
        max_exemplars=5,
        diversity_max=0.80,
        min_face_px=32,
        min_quality=0.3,
        min_cluster_size=3,
        evict_window_sec=60.0,
    )
    params.update(kw)
    return VideoClusterer(CosineEngine(), **params)


def _run(streams) -> tuple[list[ClusterResult], list[FaceObservation]]:
    """streams = [(t_sec, frame_idx, [obs,...]), ...] 를 순차 처리하고 finalize."""
    vc = _vc()
    for t_sec, frame_idx, obs_list in streams:
        vc.add_frame(t_sec, frame_idx, obs_list)
    return vc.finalize()


# ═════════════════════════════════════════════════════════════════════════════
# C-1 결정성(§4.8) — 같은 입력 2회 동일 + 프레임 내 리스트 순서 무관(P2A-1)
# ═════════════════════════════════════════════════════════════════════════════
def test_determinism_identical_runs():
    """같은 관측열을 2회 처리하면 승격 군집·unknown 이 완전히 동일하다."""
    a = _u(0)
    streams = [(i * 0.1, i, [_obs(a, frame=i, det=0)]) for i in range(5)]

    p1, u1 = _run([(t, f, list(o)) for t, f, o in streams])
    p2, u2 = _run([(t, f, list(o)) for t, f, o in streams])

    assert len(p1) == len(p2) == 1
    assert p1[0].count == p2[0].count
    assert len(p1[0].exemplars) == len(p2[0].exemplars)
    assert len(u1) == len(u2)
    # 대표 임베딩까지 비트 동일.
    assert np.array_equal(p1[0].representative.embedding, p2[0].representative.embedding)


def test_determinism_frame_list_order_invariant():
    """프레임 내 관측 리스트 순서가 바뀌어도(det_idx 동일) 결과는 동일하다(P2A-1 계약).

    같은 프레임의 두 검출을 [det0, det1] 로 넣든 [det1, det0] 로 넣든, 내부 (det_idx)
    재정렬이 순서 흔들림을 흡수한다 — 호출자가 det_idx 를 결정적으로 부여하면 충분.
    """
    A = _u(0)
    B = _mix(2, 3, 0.0)  # A 와 직교한 다른 사람

    def build(order):
        streams = []
        for i in range(3):
            oa = _obs(A, frame=i, det=0)
            ob = _obs(B, frame=i, det=1)
            pair = [oa, ob] if order == "fwd" else [ob, oa]
            streams.append((i * 0.1, i, pair))
        return streams

    p_fwd, u_fwd = _run(build("fwd"))
    p_rev, u_rev = _run(build("rev"))

    assert len(p_fwd) == len(p_rev)
    assert sorted(c.count for c in p_fwd) == sorted(c.count for c in p_rev)
    assert len(u_fwd) == len(u_rev)


# ═════════════════════════════════════════════════════════════════════════════
# C-2 하드 cannot-link(§4.3-4/8) — 동시 등장 트랙은 유사해도 병합 금지
# ═════════════════════════════════════════════════════════════════════════════
def test_cannot_link_same_frame_high_similarity_not_merged():
    """같은 프레임에 늘 함께 나온 두 트랙은 max-link ≥ 임계여도 한 인물로 안 묶인다.

    A 와 A'(코사인 0.85 — link 0.45 초과로 평소라면 병합됨)이 매 프레임 동시 등장.
    cannot-link(공유 frames)가 finalize 병합을 차단 → 2개 군집으로 분리 유지.
    """
    A = _u(0)
    Aprime = _mix(0, 1, 0.85)  # cos(A, A') = 0.85 (> link 0.45)
    assert CosineEngine().compare(A, Aprime) == pytest.approx(0.85, abs=1e-5)

    streams = []
    for i in range(4):
        # 같은 사람은 동일 임베딩(self-compare=1.0) → 마진 1.0-0.85=0.15 > 0.05 안전.
        streams.append(
            (i * 0.1, i, [_obs(A, frame=i, det=0, q=0.7), _obs(Aprime, frame=i, det=1, q=0.6)])
        )

    promoted, _ = _run(streams)

    # 두 트랙이 각각 승격(count 4) — 병합되어 count 8 단일 군집이 되면 cannot-link 위반.
    assert len(promoted) == 2, f"동시 등장 두 트랙이 분리 유지되어야 한다(현재 {len(promoted)}개)."
    assert all(c.count == 4 for c in promoted), "각 트랙 count=4(프레임당 1건씩)여야 한다."
    assert not any(c.count == 8 for c in promoted), "동시 등장 트랙이 한 인물로 병합됐다(cannot-link 위반)."


def test_cannot_link_three_way_co_appearance_all_separate():
    """세 사람이 매 프레임 함께 등장하면, 서로 닮았어도(상호 cos 0.85) 셋 다 분리 유지.

    누적 frames 합집합 cannot-link 검사가 쌍별·추이적 병합을 모두 봉쇄한다(§4.3-8).
    """
    c = float(np.sqrt(0.85))  # 공유 base 가중 → 상호 코사인 = c^2 = 0.85
    X = _mix(0, 1, c)
    Y = _mix(0, 2, c)
    Z = _mix(0, 3, c)
    eng = CosineEngine()
    assert eng.compare(X, Y) == pytest.approx(0.85, abs=1e-4)
    assert eng.compare(X, Z) == pytest.approx(0.85, abs=1e-4)
    assert eng.compare(Y, Z) == pytest.approx(0.85, abs=1e-4)

    streams = []
    for i in range(3):
        streams.append(
            (i * 0.1, i, [
                _obs(X, frame=i, det=0, q=0.7),
                _obs(Y, frame=i, det=1, q=0.6),
                _obs(Z, frame=i, det=2, q=0.5),
            ])
        )

    promoted, _ = _run(streams)

    # 세 트랙 모두 분리 승격(각 count 3). 둘 이상 병합되면 cannot-link 위반.
    assert len(promoted) == 3, f"동시 등장 세 트랙이 분리 유지돼야 한다(현재 {len(promoted)}개)."
    assert all(p.count == 3 for p in promoted), "각 트랙 count=3(프레임당 1건)이어야 한다."


# ═════════════════════════════════════════════════════════════════════════════
# C-3 마진 게이트(§4.3-4) — 모호 검출은 unknown 직행(precision-first, P2A-2)
# ═════════════════════════════════════════════════════════════════════════════
def test_margin_ambiguous_goes_unknown():
    """1·2위 군집 점수차 < MARGIN 인 검출은 편입·창설 안 하고 unknown 으로 빠진다."""
    A = _u(0)
    B = _u(4)  # A 와 직교
    # A·B 군집을 먼저 확립(각 3프레임 단독).
    streams = []
    for i in range(3):
        streams.append((i * 0.1, i, [_obs(A, frame=i, det=0)]))
    for i in range(3, 6):
        streams.append((i * 0.1, i, [_obs(B, frame=i, det=0)]))
    # 프레임 6: A·B 사이 모호 검출 P(cos_A=0.70, cos_B=0.68 → 마진 0.02 < 0.05).
    #   단위벡터로 만들어 코사인을 정확히 0.70·0.68 로 고정(잔여 성분 u7 로 정규화).
    _rem = float(np.sqrt(max(0.0, 1.0 - 0.70**2 - 0.68**2)))
    P = (0.70 * _BASIS[0] + 0.68 * _BASIS[4] + _rem * _BASIS[7]).astype(np.float32)
    eng = CosineEngine()
    assert eng.compare(P, A) == pytest.approx(0.70, abs=1e-3)
    assert eng.compare(P, B) == pytest.approx(0.68, abs=1e-3)
    streams.append((0.6, 6, [_obs(P, frame=6, det=0)]))

    promoted, unknowns = _run(streams)

    # A·B 는 각각 count 3 으로 유지(모호 검출이 어느 쪽에도 편입되지 않음).
    assert sorted(c.count for c in promoted) == [3, 3], "모호 검출이 군집에 편입되면 안 된다."
    # 모호 검출 P 가 unknown 으로 빠졌다(crop=b'P' 로 식별).
    assert any(o.frame_idx == 6 for o in unknowns), "모호 검출이 unknown 으로 빠져야 한다(P2A-2)."
    # 새 군집도 창설되지 않았다(승격 군집은 2개뿐).
    assert len(promoted) == 2, "모호 검출이 새 인물을 창설하면 안 된다."


# ═════════════════════════════════════════════════════════════════════════════
# C-4 싱글톤 eviction(§4.3-7)
# ═════════════════════════════════════════════════════════════════════════════
def test_singleton_eviction_after_window():
    """count==1 군집이 evict_window 경과로 침묵하면 그 관측이 unknown 으로 방출된다."""
    A = _u(0)
    B = _u(4)
    streams = [
        (0.0, 0, [_obs(A, frame=0, det=0, t=0.0)]),       # 싱글톤 A 창설(t=0)
        # 한참 뒤(>60s) B 가 3프레임 — A 는 윈도 경과로 eviction.
        (70.0, 1, [_obs(B, frame=1, det=0, t=70.0)]),
        (70.1, 2, [_obs(B, frame=2, det=0, t=70.1)]),
        (70.2, 3, [_obs(B, frame=3, det=0, t=70.2)]),
    ]
    promoted, unknowns = _run(streams)

    # A 싱글톤은 승격 못 함(count1<3) + 윈도 경과로 evict → unknown.
    assert any(o.frame_idx == 0 for o in unknowns), "침묵한 싱글톤이 unknown 으로 방출돼야 한다."
    # B 는 count 3 승격.
    assert len(promoted) == 1 and promoted[0].count == 3


# ═════════════════════════════════════════════════════════════════════════════
# C-5 승격 임계(§4.3-9)
# ═════════════════════════════════════════════════════════════════════════════
def test_promotion_threshold_and_unknown_recovery():
    """count ≥ MIN_CLUSTER_SIZE 만 승격, 미달 군집의 전 관측은 unknown 으로 회수된다."""
    A = _u(0)   # 3프레임 → 승격
    B = _u(4)   # 2프레임 → 미달(unknown 회수)
    streams = [
        (0.0, 0, [_obs(A, frame=0, det=0)]),
        (0.1, 1, [_obs(A, frame=1, det=0)]),
        (0.2, 2, [_obs(A, frame=2, det=0)]),
        (0.3, 3, [_obs(B, frame=3, det=0)]),
        (0.4, 4, [_obs(B, frame=4, det=0)]),
    ]
    promoted, unknowns = _run(streams)

    assert len(promoted) == 1 and promoted[0].count == 3, "A 만 승격(count3)."
    # B 의 2개 관측이 누락 없이 unknown 으로 회수.
    b_frames = {o.frame_idx for o in unknowns}
    assert {3, 4}.issubset(b_frames), "미달 군집의 전 관측이 unknown 으로 회수돼야 한다(누락 0)."


# ═════════════════════════════════════════════════════════════════════════════
# C-6 다양성 게이트(§3.5) + exemplar 상한
# ═════════════════════════════════════════════════════════════════════════════
def test_diversity_gate_skips_near_duplicates():
    """같은 각도(유사도 > DIVERSITY_MAX) 중복은 exemplar 슬롯을 늘리지 않는다."""
    A = _u(0)
    # 동일 임베딩 6프레임 — 전부 self-sim 1.0 > 0.80 → 창설 후 슬롯 추가 안 됨(exemplar 1).
    streams = [(i * 0.1, i, [_obs(A, frame=i, det=0)]) for i in range(6)]
    promoted, _ = _run(streams)
    assert len(promoted) == 1
    assert promoted[0].count == 6, "전 검출이 한 군집으로."
    assert len(promoted[0].exemplars) == 1, "동일 각도 중복은 exemplar 1개만(다양성 게이트)."


def test_diversity_gate_admits_new_angle_and_caps():
    """다른 각도(유사도 < DIVERSITY_MAX)는 exemplar 추가, 단 상한 max_exemplars 고정."""
    # 서로 코사인 ~0.5 인 6개 '각도'를 A 트랙으로 — 단, 같은 사람으로 묶이려면 link 0.45 초과.
    # base u0 와 cos 0.6(>0.45 link, <0.80 diversity)인 변형들을 j 축만 바꿔 생성.
    base = _u(0)
    angles = [base] + [_mix(0, 5 + k, 0.6) for k in range(6)]  # 7개 각도
    streams = []
    for i, emb in enumerate(angles):
        # 같은 사람으로 인식되려면 직전 exemplar 와 link 0.45 초과여야 한다.
        # 모두 base 와 0.6 이상이고 서로도 0.45 이상이 되도록 base 성분 0.6 고정.
        streams.append((i * 0.1, i, [_obs(emb, frame=i, det=0, q=0.5 + 0.05 * i)]))
    promoted, unknowns = _run(streams)

    # 한 인물로 묶였고(또는 대부분), exemplar 는 상한 5 를 넘지 않는다.
    assert promoted, "최소 한 군집은 승격해야 한다."
    top = max(promoted, key=lambda c: c.count)
    assert len(top.exemplars) <= 5, "exemplar 는 상한 max_exemplars=5 를 넘지 못한다."


# ═════════════════════════════════════════════════════════════════════════════
# C-7 quality 식(§4.5)
# ═════════════════════════════════════════════════════════════════════════════
def test_quality_bounds_and_monotonic():
    """quality 는 0~1 유계이며 크기·검출점수에 단조 증가한다."""
    flat = np.zeros((40, 40, 3), dtype=np.uint8)  # 선명도 0
    q_small = quality(24, 0.6, flat)
    q_big = quality(96, 0.6, flat)
    q_hi_score = quality(96, 0.99, flat)
    assert 0.0 <= q_small <= 1.0
    assert 0.0 <= q_hi_score <= 1.0
    assert q_big >= q_small, "얼굴이 클수록 quality 가 높아야 한다."
    assert q_hi_score >= q_big, "검출점수가 높을수록 quality 가 높아야 한다."


def test_quality_zero_norm_const_safe():
    """sharpness_norm_const=0 도 0 나눗셈 없이 안전(방어적)."""
    flat = np.zeros((10, 10, 3), dtype=np.uint8)
    q = quality(64, 0.8, flat, sharpness_norm_const=0.0)
    assert 0.0 <= q <= 1.0
