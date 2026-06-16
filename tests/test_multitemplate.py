"""test_multitemplate.py — C안 다지점 다중 템플릿 누적(박사 결정 2026-06-13).

핵심 불변식:
  U-1 선별(다양성): 새 각도(유사도 < diversity_max)만 추가·중복 각도는 배제.
  U-2 품질 하한: quality_floor 미만 후보는 추가 안 함.
  U-3 회차/총 상한: per_service_cap·total_cap 준수(기존 포함 총량).
  U-4 ADD-only(통합): 잠정 인물 재매칭 시 person_faces **행만 증가**, 기존 vector_enc
        한 건도 변경되지 않음(불변·drift 0).
  U-5 R3 GT 격리: 정식 교인에는 템플릿이 추가되지 않는다(add_person_face 구조적 거부).

U-1~U-3 은 순수 함수 _select_templates_to_add 단위 검증(제어 임베딩),
U-4~U-5 는 processing 통합(제어 코사인 스텁 엔진)으로 검증한다.
"""

from __future__ import annotations

import numpy as np
import pytest

from app.services.processing import _select_templates_to_add


# ── 제어 코사인 엔진 + 직교 기저(test_clustering 와 동일 패턴) ────────────────
class CosineEngine:
    engine_id = "opencv_sface"

    def compare(self, a, b):
        a = np.asarray(a, dtype=np.float64).reshape(-1)
        b = np.asarray(b, dtype=np.float64).reshape(-1)
        na, nb = np.linalg.norm(a), np.linalg.norm(b)
        return 0.0 if na == 0 or nb == 0 else float(np.dot(a, b) / (na * nb))


_DIM = 128  # 스텁 임베딩(_EMB_DIM)과 동일 차원 — 통합 검증에서 기존(스텁)·신규 비교 가능
_Q, _ = np.linalg.qr(np.random.RandomState(613).randn(_DIM, _DIM))
_B = _Q.astype(np.float32)


def _u(i):
    return _B[i].copy()


def _mix(i, j, c):
    return (c * _B[i] + np.sqrt(max(0.0, 1 - c * c)) * _B[j]).astype(np.float32)


# ═════════════════════════════════════════════════════════════════════════════
# U-1 — 다양성 선별
# ═════════════════════════════════════════════════════════════════════════════
def test_select_diversity_only_new_angles():
    """기존 템플릿과 충분히 다른 각도만 추가(닮은 후보는 배제)."""
    eng = CosineEngine()
    existing = [_u(0)]                      # 기존 템플릿 1개(축0)
    cands = [
        (0.9, _mix(0, 1, 0.95), b"a"),     # 축0 과 0.95 — 너무 닮음(배제)
        (0.8, _u(2), b"b"),                # 직교(0.0) — 새 각도(추가)
        (0.7, _u(3), b"c"),                # 직교 — 새 각도(추가)
    ]
    out = _select_templates_to_add(
        existing, cands, engine=eng, diversity_max=0.80,
        quality_floor=0.4, per_service_cap=3, total_cap=12,
    )
    crops = {c for _, _, c in out}
    assert crops == {b"b", b"c"}, f"새 각도 2건만 추가돼야 한다(현재 {crops})."


def test_select_blocks_mutually_similar_candidates():
    """후보끼리도 다양성 적용 — 첫 채택분과 닮은 후속 후보는 배제."""
    eng = CosineEngine()
    cands = [
        (0.9, _u(5), b"x"),
        (0.85, _mix(5, 6, 0.95), b"y"),    # x 와 0.95 — 배제
        (0.7, _u(7), b"z"),                # 직교 — 추가
    ]
    out = _select_templates_to_add(
        [], cands, engine=eng, diversity_max=0.80,
        quality_floor=0.4, per_service_cap=5, total_cap=12,
    )
    assert {c for _, _, c in out} == {b"x", b"z"}


# ═════════════════════════════════════════════════════════════════════════════
# U-2 — 품질 하한
# ═════════════════════════════════════════════════════════════════════════════
def test_select_quality_floor():
    """품질 하한 미만 후보는 추가 안 함."""
    eng = CosineEngine()
    cands = [(0.35, _u(0), b"low"), (0.9, _u(4), b"hi")]
    out = _select_templates_to_add(
        [], cands, engine=eng, diversity_max=0.80,
        quality_floor=0.4, per_service_cap=5, total_cap=12,
    )
    assert {c for _, _, c in out} == {b"hi"}, "저품질은 배제·고품질만 추가."


# ═════════════════════════════════════════════════════════════════════════════
# U-3 — 상한(회차·총)
# ═════════════════════════════════════════════════════════════════════════════
def test_select_per_service_cap():
    eng = CosineEngine()
    cands = [(0.9, _u(i), f"c{i}".encode()) for i in range(6)]  # 전부 직교
    out = _select_templates_to_add(
        [], cands, engine=eng, diversity_max=0.80,
        quality_floor=0.4, per_service_cap=2, total_cap=12,
    )
    assert len(out) == 2, "회차 상한 2 를 넘지 않는다."


def test_select_total_cap_counts_existing():
    """총 상한은 기존 템플릿 수를 포함한다 — 이미 가득이면 0건."""
    eng = CosineEngine()
    existing = [_u(0), _u(1), _u(2)]
    cands = [(0.9, _u(8), b"new")]
    out = _select_templates_to_add(
        existing, cands, engine=eng, diversity_max=0.80,
        quality_floor=0.4, per_service_cap=3, total_cap=3,
    )
    assert out == [], "기존 3 + 상한 3 → 추가 0."


# ═════════════════════════════════════════════════════════════════════════════
# U-4 — 통합: ADD-only(행 증가·기존 vector 불변), 제어 코사인 스텁
# ═════════════════════════════════════════════════════════════════════════════
def _wired_cosine(wired, monkeypatch):
    """wired 의 스텁 엔진을 제어 코사인 엔진으로 교체(임베딩 직접 주입 가능하게)."""
    # processing 은 engine.detect/embed/compare 만 사용. detect=프레임당 1얼굴,
    # embed=프레임 픽셀코드→고정벡터. 여기서는 통합 경로(다양성 차단/허용)를 직접
    # 만들기 어렵므로, U-4/U-5 는 _accumulate_templates 를 직접 호출해 검증한다.
    return None


def test_accumulate_add_only_grows_rows_existing_unchanged(wired, tmp_path, monkeypatch):
    """잠정 인물에 다지점 템플릿 추가 시 person_faces 행만 증가·기존 vector_enc 불변."""
    from app.services import processing
    from tests.conftest import write_synthetic_video

    conn, repo = wired.conn, wired.repo
    monkeypatch.setattr(wired.config, "COUNT_ESTIMATE_ENABLED", False, raising=False)
    monkeypatch.setattr(wired.config, "TEMPLATE_ACCUMULATE_ENABLED", True, raising=False)

    # 1주차: 코드5 5프레임 → 잠정 창설.
    v1 = write_synthetic_video(tmp_path / "w1.mp4", [5] * 5, fps=10.0)
    sid1 = repo.create_service(conn, "2026-06-07", "주일1부", str(v1), 0.1, "opencv_sface")
    r1 = processing.process_service(
        sid1, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )
    assert r1.provisional_created == 1
    mid = r1.new_persons[0].member_id
    before = repo.list_person_faces(conn, mid)
    before_vecs = [bytes(f.vector_enc) for f in before]

    # 직접 _accumulate_templates 호출 — **새 각도** 후보를 주입(스텁은 동일코드=동일벡터라
    #   통합 경로로는 다양성 차단되므로, 제어 임베딩으로 추가 동작을 직접 검증).
    import numpy as np
    crypto = wired.crypto
    # 기존 템플릿과 직교한 새 벡터(다양성 통과) 3건을 풀로 구성.
    pool = {mid: [(0.9, _u(0), b"n0"), (0.8, _u(1), b"n1"), (0.7, _u(2), b"n2")]}
    qual = {mid: 5}  # 자격 히트 충분
    added = processing._accumulate_templates(
        conn, repo=repo, crypto=crypto, audit=wired.audit, engine=CosineEngine(),
        service_id=sid1, template_pool=pool, rep_qualify_count=qual,
        provisional_ids={mid}, config=wired.config,
    )
    assert added == 3, f"새 각도 3건이 추가돼야 한다(현재 {added})."

    after = repo.list_person_faces(conn, mid)
    assert len(after) == len(before) + 3, "person_faces 행이 정확히 +3."
    # 기존 vector_enc 한 건도 변경되지 않음(ADD-only — 불변).
    after_vecs = [bytes(f.vector_enc) for f in after]
    for v in before_vecs:
        assert v in after_vecs, "기존 템플릿 vector_enc 가 보존돼야 한다(불변)."
    # audit person_template_add 1행 + 체인 무결.
    n = conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='person_template_add' AND target=?",
        (mid,),
    ).fetchone()[0]
    assert n == 1
    assert wired.audit.verify_chain(conn).ok


# ═════════════════════════════════════════════════════════════════════════════
# U-5 — R3 GT 격리: 정식 교인은 템플릿 추가 거부
# ═════════════════════════════════════════════════════════════════════════════
def test_accumulate_rejects_formal_member(wired, tmp_path, monkeypatch):
    """정식 교인 id 가 풀에 있어도 add_person_face 가 거부 → 추가 0·격리(R3 GT 안전)."""
    from app.services import processing
    from tests.conftest import enroll_synth_member

    conn, repo = wired.conn, wired.repo
    monkeypatch.setattr(wired.config, "TEMPLATE_ACCUMULATE_ENABLED", True, raising=False)
    m1, _ = enroll_synth_member(wired, name="정식일", church_number="T-1", code=2)

    pool = {m1: [(0.9, _u(0), b"x"), (0.8, _u(1), b"y")]}
    qual = {m1: 9}
    # 정식 교인이 provisional_ids 에 들어오는 일은 없지만(방어), 설령 강제 주입돼도
    #   add_person_face 가 PermissionError 로 막아 전체 tx 롤백된다.
    with pytest.raises(PermissionError):
        processing._accumulate_templates(
            conn, repo=repo, crypto=wired.crypto, audit=wired.audit, engine=CosineEngine(),
            service_id=1, template_pool=pool, rep_qualify_count=qual,
            provisional_ids={m1}, config=wired.config,
        )
    # 정식 교인에 person_faces 가 단 1건도 생기지 않았다.
    n = conn.execute("SELECT COUNT(*) FROM person_faces WHERE member_id=?", (m1,)).fetchone()[0]
    assert n == 0, "정식 교인에는 잠정 템플릿이 저장되면 안 된다(R3 GT 격리)."
