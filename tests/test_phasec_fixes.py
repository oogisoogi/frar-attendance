"""Phase C 코드 성찰 결함 수정 회귀 — C1-1·C1-2·C1-5·C2-1·C3-4.

각 테스트는 *수정 전이라면 실패할* 시나리오를 박제한다(통과해도 남던 버그 차단).
"""

import numpy as np
import pytest

from app.db import repository as repo
from app.security.crypto import Crypto, DTYPE_CROP, DTYPE_IMAGE
from app.services import review


# ─────────────────────────────────────────────────────────────────────────────
# C1-1 — reencrypt_all_stale 가 호출자 트랜잭션에 합류(중첩 BEGIN 회피)
# ─────────────────────────────────────────────────────────────────────────────
def test_c1_1_reencrypt_joins_caller_transaction(wired):
    """호출자가 BEGIN IMMEDIATE 안에서 reencrypt_all_stale 를 불러도 깨지지 않는다."""
    conn, crypto, km = wired.conn, wired.crypto, wired.km
    # member + consent + 암호화 임베딩 1건(구 kid).
    mid = repo.create_member(conn, "갑")
    repo.create_consent(conn, mid, "biometric_longterm", "출석", "얼굴", "2026-01-01", None)
    vec = np.random.RandomState(1).rand(128).astype(np.float32)
    repo.add_embedding(conn, mid, crypto.encrypt_embedding(vec), "opencv_sface", 0.9, "p")
    old_kid, _new = km.rotate()

    # 호출자가 트랜잭션을 소유한 채 합류 호출 — 수정 전이라면 "cannot start a
    # transaction within a transaction" 으로 실패했다.
    conn.execute("BEGIN IMMEDIATE")
    n = km.reencrypt_all_stale(old_kid, conn=conn)
    conn.execute("COMMIT")
    assert n >= 1
    # 합류 모드에서도 수렴·재암호화가 정확해야 한다.
    assert km.count_blobs_with_kid(old_kid, conn=conn) == 0
    row = conn.execute(
        "SELECT vector_enc FROM embeddings WHERE member_id=?", (mid,)
    ).fetchone()[0]
    assert np.allclose(crypto.decrypt_embedding(row), vec)


# ─────────────────────────────────────────────────────────────────────────────
# C1-5 — retire_kid 가 손상(파싱불가) BLOB 존재 시 폐기 거부
# ─────────────────────────────────────────────────────────────────────────────
def test_c1_5_retire_refuses_on_unparseable_blob(wired):
    """손상 BLOB 이 있으면 count==0 이어도 retire 가 거부되어야 한다(구키 보호)."""
    conn, crypto, km = wired.conn, wired.crypto, wired.km
    mid = repo.create_member(conn, "을")
    repo.create_consent(conn, mid, "biometric_longterm", "출석", "얼굴", "2026-01-01", None)
    # 정상 임베딩(활성 kid)로 회전 후 전부 재암호화 → 구 kid 잔존 0 상태를 만든다.
    vec = np.random.RandomState(2).rand(128).astype(np.float32)
    eid = repo.add_embedding(conn, mid, crypto.encrypt_embedding(vec), "opencv_sface", 0.9, "p")
    old_kid, _new = km.rotate()
    km.reencrypt_all_stale(old_kid, conn=conn)  # 수렴 시 자동 retire(정상 경로)
    # 이제 손상 BLOB 을 심고 *새* 구 kid 를 만들어 retire 시도 → 거부돼야 한다.
    conn.execute("UPDATE embeddings SET vector_enc=? WHERE id=?", (b"GARBAGE_NOT_FRA1", eid))
    old_kid2, _new2 = km.rotate()
    assert km.count_unparseable_blobs(conn=conn) >= 1
    with pytest.raises(ValueError):
        km.retire_kid(old_kid2, conn=conn)


# ─────────────────────────────────────────────────────────────────────────────
# C1-2 — purge 가 deleted==0 이어도 WAL 절단을 시도(재시도 no-op 차단)
# ─────────────────────────────────────────────────────────────────────────────
def test_c1_2_purge_truncates_even_when_zero_deleted(wired, tmp_path):
    """만료 0건 호출도 wal_checkpoint_truncate 를 거쳐 WAL 잔존을 정리한다."""
    conn, crypto = wired.conn, wired.crypto
    # 만료된 unknown 1건 생성 후 1차 purge(삭제 발생).
    sid = repo.create_service(conn, "2026-06-07", "주일1부", "v.mp4", 0.5, "opencv_sface")
    repo.add_unknown(conn, sid, crypto.encrypt_image(b"x" * 100, DTYPE_CROP),
                     crypto.encrypt_embedding(np.zeros(128, np.float32)),
                     None, 0.2, 1.0, "2026-01-01")
    assert repo.purge_expired_unknowns(conn, "2026-06-30") == 1
    # 2차 호출: 만료 0건이지만 예외 없이 정상 반환(절단 항상 시도 — 멱등).
    assert repo.purge_expired_unknowns(conn, "2026-06-30") == 0
    # WAL 0바이트(절단 확인) — 잔존 평문 0.
    from pathlib import Path
    walf = Path(str(conn.execute("PRAGMA database_list").fetchone()[2]) + "-wal")
    assert (not walf.exists()) or walf.stat().st_size == 0


# ─────────────────────────────────────────────────────────────────────────────
# C2-1 — 회수 시 기존 출석 집계 보존(count/score 미파괴)
# ─────────────────────────────────────────────────────────────────────────────
def test_c2_1_resolve_preserves_existing_attendance(wired):
    """이미 auto 출석(count=20)인 교인을 회수해도 count/max 가 1·저점수로 안 깎인다."""
    conn, crypto, audit = wired.conn, wired.crypto, wired.audit
    mid = repo.create_member(conn, "병")
    repo.create_consent(conn, mid, "biometric_longterm", "출석", "얼굴", "2026-01-01", None)
    sid = repo.create_service(conn, "2026-06-07", "주일1부", "v.mp4", 0.5, "opencv_sface")
    # 정상 검출 출석(count=20·max=0.74).
    repo.upsert_attendance(conn, sid, mid, "auto", 20, 0.55, 0.74, 1.0, 50.0)
    # 같은 예배의 unknown(측면 프레임 — best_score 낮음)을 그 교인으로 회수.
    uid = repo.add_unknown(conn, sid, crypto.encrypt_image(b"c" * 80, DTYPE_CROP),
                           crypto.encrypt_embedding(np.zeros(128, np.float32)),
                           mid, 0.22, 33.0, "2026-06-21")
    review.resolve_unknown_as_member(uid, mid, conn=conn, repo=repo, audit=audit,
                                     verified_by="교역자")
    att = repo.get_attendance(conn, sid, mid)
    assert att.status == "manual_confirmed"          # 검수 확정됨
    assert att.detection_count == 20                  # [C2-1] 집계 보존(1로 안 깎임)
    assert att.max_score == pytest.approx(0.74)       # 점수 보존(0.22로 안 떨어짐)
    assert att.verified_by == "교역자"


def test_c2_1_resolve_creates_when_no_existing(wired):
    """기존 출석이 없으면 회수가 count=1 신규 행을 만든다(기존 동작 보존)."""
    conn, crypto, audit = wired.conn, wired.crypto, wired.audit
    mid = repo.create_member(conn, "정")
    repo.create_consent(conn, mid, "biometric_longterm", "출석", "얼굴", "2026-01-01", None)
    sid = repo.create_service(conn, "2026-06-07", "주일1부", "v.mp4", 0.5, "opencv_sface")
    uid = repo.add_unknown(conn, sid, crypto.encrypt_image(b"c" * 80, DTYPE_CROP),
                           crypto.encrypt_embedding(np.zeros(128, np.float32)),
                           mid, 0.28, 12.0, "2026-06-21")
    review.resolve_unknown_as_member(uid, mid, conn=conn, repo=repo, audit=audit,
                                     verified_by="교역자")
    att = repo.get_attendance(conn, sid, mid)
    assert att is not None and att.status == "manual_confirmed" and att.detection_count == 1


# ─────────────────────────────────────────────────────────────────────────────
# C3-4 — 인증 게이트 *행동* 검증(소스 grep 아님)
# ─────────────────────────────────────────────────────────────────────────────
def test_c3_4_require_auth_blocks_when_unauthenticated():
    """미인증 시 require_auth 가 False 를 반환하고 로그인 화면만 렌더한다."""
    from app.ui import login
    import config

    class FakeSt:
        def __init__(self):
            self.session_state = {}
            self.rendered = []

        def title(self, *a, **k): self.rendered.append("title")
        def caption(self, *a, **k): pass
        def info(self, *a, **k): self.rendered.append("info")
        def text_input(self, *a, **k): return ""
        def error(self, *a, **k): pass
        def success(self, *a, **k): pass
        def rerun(self): pass

        class _Form:
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def form(self, *a, **k): return FakeSt._Form()
        def form_submit_button(self, *a, **k): return False

    st = FakeSt()
    # 미인증 → False + 로그인 화면 렌더.
    assert login.require_auth(st, config) is False
    assert "title" in st.rendered
    # 인증 플래그 후 → True.
    st.session_state[login._AUTH_FLAG] = True
    assert login.require_auth(st, config) is True
    # 로그아웃 → 다시 미인증.
    login.logout(st)
    assert login.is_authenticated(st) is False
