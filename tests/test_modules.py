"""test_modules.py — 핵심 단위 불변식 요약(회귀 고정 — P3 §1).

각 모듈 1~2 핵심 불변식을 pytest 로 박제한다(이미 master 가 검증한 것을 회귀로 고정).
계약·E2E 가 통합을 보증하므로 여기서는 *모듈 단위 불변식*만 압축해 둔다.

  I1 config  : P4 동결 상수 계약 일치(상수 드리프트 차단).
  I1 paths   : 한글경로 imread/imwrite 왕복(P-4·LC-4).
  I2 crypto  : round-trip(CT 와 별개로 핵심 1건).
  I2 audit   : 가명 강제(SP-4 와 별개로 핵심 1건).
  I4 repo    : 완전삭제 잔존0(논리) + active consent 게이트([D1]).
  I5 process : 집계 멱등(N-5) — E2E 와 별개로 단위.
  I7 enroll  : [D1] 동의 게이트(동의 없으면 거부).
  I8 report  : 검수완료율(A-1) 정의.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from tests.conftest import enroll_synth_member, grant_consent, person_photo_png


# ─── I1 config — P4 동결 상수 계약 ──────────────────────────────────────────
def test_i1_config_frozen_constants():
    """config 상수가 P4 동결값과 정확히 일치(드리프트 차단 — UT-I1-6/7)."""
    import config

    assert config.MIN_FACE_PX == 24
    assert config.MATCH_THRESHOLD == 0.363
    assert config.AUTO_MIN_COUNT == 3
    assert config.PENDING_MIN_SCORE == 0.30
    assert config.DET_SCORE_THRESHOLD == 0.6
    assert config.DET_NMS_THRESHOLD == 0.3
    assert config.DET_TOP_K == 5000
    # AUTO_AVG_THRESHOLD 폐기(P4 동결) — 상수에서 제거되었어야 한다.
    assert not hasattr(config, "AUTO_AVG_THRESHOLD"), "AUTO_AVG_THRESHOLD 가 폐기되지 않았습니다(P4 동결 위배)."


# ─── I1 paths — 한글경로 imread/imwrite 왕복(P-4·LC-4) ──────────────────────
def test_i1_paths_korean_roundtrip(tmp_path):
    """한글 디렉터리에 imwrite_kr → imread_kr 왕복 픽셀 동일(P-4 쓰기 대칭)."""
    from app.util.paths import imread_kr, imwrite_kr

    kr_dir = tmp_path / "교회" / "사진"
    kr_path = kr_dir / "테스트.png"
    img = (np.arange(48 * 48 * 3, dtype=np.uint8) % 255).reshape(48, 48, 3)
    imwrite_kr(kr_path, img)
    assert kr_path.exists()
    back = imread_kr(kr_path)
    assert back is not None and back.shape == img.shape
    assert np.array_equal(back, img), "한글경로 imread/imwrite 왕복 픽셀 불일치(P-4)."


def test_i1_paths_imwrite_raises_on_bad_ext(tmp_path):
    """imwrite_kr 확장자 없으면 예외(조용한 None/False 반환 금지 — LC-4)."""
    from app.util.paths import imwrite_kr

    with pytest.raises(ValueError):
        imwrite_kr(tmp_path / "확장자없음", np.zeros((4, 4, 3), np.uint8))


# ─── I2 crypto — round-trip 핵심 ────────────────────────────────────────────
def test_i2_crypto_roundtrip_core(wired):
    """crypto round-trip — 임베딩 암호화→복호 동일(평문 비영속 전제의 정상 경로)."""
    vec = np.random.RandomState(0).randn(128).astype(np.float32)
    assert np.array_equal(wired.crypto.decrypt_embedding(wired.crypto.encrypt_embedding(vec)), vec)


# ─── I2 audit — 가명 강제 핵심 ──────────────────────────────────────────────
def test_i2_audit_pseudonym_core(wired):
    """audit 가명 강제 — int target 허용, str(실명) 거부(D-15)."""
    wired.audit.log("enroll", 5, detail="가명 ok", user="운영자", conn=wired.conn)
    with pytest.raises(ValueError):
        wired.audit.log("enroll", "실명", detail="거부", user="운영자", conn=wired.conn)


# ─── I4 repo — 완전삭제 잔존0(논리) + [D1] 게이트 ──────────────────────────
def test_i4_repo_complete_deletion_logical(wired):
    """withdraw_member 후 photos·embeddings 0행·attendance 익명화(논리 잔존0 — UT-I4-5)."""
    conn, repo = wired.conn, wired.repo
    mid, _ = enroll_synth_member(wired, name="테스트", church_number="T-1", code=2)
    sid = repo.create_service(conn, "2026-06-07", "주일1부", None, 1.0, "opencv_sface")
    repo.upsert_attendance(conn, sid, mid, "auto", 5, 0.5, 0.9, 1.0, 5.0)

    assert repo.list_embeddings_for_member(conn, mid)
    repo.withdraw_member(conn, mid, audit_user="운영자", audit=wired.audit)
    assert repo.list_embeddings_for_member(conn, mid) == []
    assert repo.list_photos_for_member(conn, mid) == []
    # attendance 익명화(member_id NULL — 행 보존).
    assert repo.get_attendance(conn, sid, mid) is None  # member_id 로는 조회 안 됨(NULL).
    total = conn.execute("SELECT COUNT(*) FROM attendance WHERE service_id=?", (sid,)).fetchone()[0]
    assert total == 1, "출석 행은 익명화되어 보존되어야 한다(이력)."


def test_i4_repo_d1_consent_gate(wired):
    """add_embedding [D1] 게이트 — 동의 없는 member 의 임베딩 저장 거부(D-11)."""
    conn, repo = wired.conn, wired.repo
    mid = repo.create_member(conn, "무동의", church_number="T-2")  # 동의 미생성.
    blob = wired.crypto.encrypt_embedding(np.ones(4, dtype=np.float32))
    with pytest.raises(PermissionError):
        repo.add_embedding(conn, mid, blob, "opencv_sface", 0.9, None)
    # 동의 부여 후엔 허용.
    grant_consent(conn, repo, mid)
    eid = repo.add_embedding(conn, mid, blob, "opencv_sface", 0.9, None)
    assert eid > 0


# ─── I5 process — 집계 멱등(단위) ──────────────────────────────────────────
def test_i5_process_aggregate_idempotent(wired, tmp_path):
    """process_service 단위 — 동일 영상 2회 처리 시 attendance 행 수 불변(멱등)."""
    from app.services import processing
    from tests.conftest import write_synthetic_video

    conn, repo = wired.conn, wired.repo
    mid, _ = enroll_synth_member(wired, name="테스트", church_number="T-3", code=2)
    video = write_synthetic_video(tmp_path / "m.mp4", [2, 2, 2, 2], fps=10.0)
    sid = repo.create_service(conn, "2026-06-07", "주일1부", str(video), 0.1, "opencv_sface")

    for _ in range(2):
        processing.process_service(
            sid, conn=conn, repo=repo, engine=wired.engine,
            crypto=wired.crypto, audit=wired.audit, config=wired.config,
        )
    rows = repo.list_attendance(conn, sid)
    assert len(rows) == 1 and rows[0].member_id == mid and rows[0].status == "auto"


# ─── I7 enroll — [D1] 동의 게이트(서비스 레벨) ─────────────────────────────
def test_i7_enroll_requires_consent(wired):
    """enroll_member_face — 동의 없는 교인 등록 시 PermissionError(D-11)."""
    from app.services import enrollment

    conn, repo = wired.conn, wired.repo
    mid = repo.create_member(conn, "무동의", church_number="T-4")  # 동의 미생성.
    with pytest.raises(PermissionError):
        enrollment.enroll_member_face(
            mid, person_photo_png(2), conn=conn, repo=repo,
            engine=wired.engine, crypto=wired.crypto, audit=wired.audit, config=wired.config,
        )
    # 저장이 일어나지 않았어야 한다(거부 시 photos·embeddings 0).
    assert repo.list_embeddings_for_member(conn, mid) == []
    assert repo.list_photos_for_member(conn, mid) == []


# ─── I8 report — 검수완료율(A-1) 정의 ──────────────────────────────────────
def test_i8_report_review_complete_ratio(wired):
    """검수완료율 = (total - pending)/total. pending 0 → 100%, 일부 pending → <100%."""
    from app.services import report

    conn, repo = wired.conn, wired.repo
    sid = repo.create_service(conn, "2026-06-07", "주일1부", None, 1.0, "opencv_sface")
    m_auto = repo.create_member(conn, "확정", church_number="T-5")
    m_pend = repo.create_member(conn, "대기", church_number="T-6")
    repo.upsert_attendance(conn, sid, m_auto, "auto", 5, 0.5, 0.9, 1.0, 5.0)
    repo.upsert_attendance(conn, sid, m_pend, "pending", 1, 0.3, 0.35, 1.0, 1.0)

    sa = report.service_attendance(sid, conn=conn, repo=repo)
    # total 2, pending 1 → 50%.
    assert sa.summary.total == 2 and sa.summary.pending == 1
    assert abs(sa.summary.review_complete_ratio - 0.5) < 1e-9

    # 대기를 확정 처리 → 100%.
    repo.set_attendance_verified(conn, sid, m_pend, "manual_confirmed", "검수자", "2026-06-07T10:00:00")
    sa2 = report.service_attendance(sid, conn=conn, repo=repo)
    assert sa2.summary.review_complete_ratio == 1.0
