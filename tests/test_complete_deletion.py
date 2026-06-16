"""test_complete_deletion.py — 완전삭제 회귀(SP-2 심화 — P1 I10 행).

각 삭제·파기 경로 후 -wal 0바이트 + 잔존0을 박제한다. 누군가 wal_checkpoint
(TRUNCATE) 게이트를 약화하면 이 스위트가 즉시 실패한다(물리 완전삭제 회귀).

  withdraw_member            — 철회 완전삭제 후 WAL 0바이트·잔존0.
  purge_expired_unknowns     — 만료 unknown 자동파기 후 WAL 0바이트·잔존0.
  resolve_unknown_as_member  — 회수 후 crop 즉시파기·WAL 0바이트.
  ignore_unknown             — 무시 후 crop 즉시파기·WAL 0바이트.
  키회전 reencrypt 수렴       — 구 kid 잔존0(전 테이블 재암호화 → retire).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from tests.conftest import (
    enroll_synth_member,
    grant_consent,
    write_synthetic_video,
)


def _wal_size(db_path: Path) -> int:
    wal = Path(str(db_path) + "-wal")
    return wal.stat().st_size if wal.exists() else 0


def _process_with_unknowns(wired, tmp_path, name="del.mp4"):
    """미등록 인물(코드6·8)을 포함한 영상을 처리해 unknown 을 생성한다."""
    from app.services import processing

    conn, repo = wired.conn, wired.repo
    m1, _ = enroll_synth_member(wired, name="테스트일", church_number="T-0001", code=2)
    video = write_synthetic_video(tmp_path / name, [2, 2, 2, 6, 8], fps=10.0)
    sid = repo.create_service(conn, "2026-06-07", "주일1부", str(video), 0.1, "opencv_sface")
    processing.process_service(
        sid, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config,
    )
    return sid, m1


# ═════════════════════════════════════════════════════════════════════════════
# withdraw_member — 철회 완전삭제 후 WAL 0바이트·잔존0
# ═════════════════════════════════════════════════════════════════════════════
def test_withdraw_member_wal_zero_and_residual_zero(wired, tmp_path):
    """withdraw_member 후 -wal 0바이트 + photos·embeddings 잔존0."""
    conn, repo = wired.conn, wired.repo
    sid, m1 = _process_with_unknowns(wired, tmp_path)

    repo.withdraw_member(conn, m1, audit_user="운영자", audit=wired.audit)

    assert _wal_size(wired.db_path) == 0, "withdraw 후 -wal 이 0바이트가 아닙니다(물리 잔존)."
    assert repo.list_embeddings_for_member(conn, m1) == []
    assert repo.list_photos_for_member(conn, m1) == []
    # photos·embeddings 테이블 전체에 m1 행 0.
    assert conn.execute("SELECT COUNT(*) FROM embeddings WHERE member_id=?", (m1,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM photos WHERE member_id=?", (m1,)).fetchone()[0] == 0


# ═════════════════════════════════════════════════════════════════════════════
# purge_expired_unknowns — 만료 unknown 자동파기 후 WAL 0바이트·잔존0
# ═════════════════════════════════════════════════════════════════════════════
def test_purge_expired_unknowns_wal_zero(wired, tmp_path):
    """만료 unknown purge 후 -wal 0바이트 + 만료행 0(D-13 자동파기)."""
    conn, repo = wired.conn, wired.repo
    sid, m1 = _process_with_unknowns(wired, tmp_path, name="purge.mp4")

    before = repo.list_unknowns(conn, sid)
    assert before, "unknown 이 생성되어야 한다(픽스처 전제)."

    # 미래 시각으로 purge → 모든 unknown 만료(expires_at <= as_of).
    future = (datetime.now() + timedelta(days=365)).isoformat()
    deleted = repo.purge_expired_unknowns(conn, future)
    assert deleted == len(before), "만료 unknown 전수 파기 수가 불일치."
    assert repo.list_unknowns(conn, sid) == [], "purge 후 unknown 잔존."
    assert _wal_size(wired.db_path) == 0, "purge 후 -wal 이 0바이트가 아닙니다(crop 평문 잔존 위험)."


def test_purge_no_op_when_nothing_expired(wired, tmp_path):
    """만료 0건이면 purge 는 0 반환(no-op·멱등) — WAL 재성장 없음."""
    conn, repo = wired.conn, wired.repo
    sid, m1 = _process_with_unknowns(wired, tmp_path, name="noop.mp4")
    # 과거 시각으로 purge → 만료 0건(expires_at 는 미래 상한).
    past = "2000-01-01T00:00:00"
    assert repo.purge_expired_unknowns(conn, past) == 0
    assert repo.list_unknowns(conn, sid), "만료 안 된 unknown 은 보존되어야 한다."


# ═════════════════════════════════════════════════════════════════════════════
# resolve_unknown_as_member / ignore_unknown — crop 즉시파기·WAL 0바이트
# ═════════════════════════════════════════════════════════════════════════════
def test_resolve_unknown_crop_immediate_purge(wired, tmp_path):
    """resolve_unknown_as_member 후 해당 unknown 행 즉시삭제 + WAL 0바이트(D3)."""
    from app.services import review

    conn, repo = wired.conn, wired.repo
    sid, m1 = _process_with_unknowns(wired, tmp_path, name="resolve.mp4")
    u = repo.list_unknowns(conn, sid)[0]

    review.resolve_unknown_as_member(
        u.id, m1, conn=conn, repo=repo, audit=wired.audit, verified_by="검수자"
    )
    # unknown 행 즉시삭제(crop 평문 잔존 제거).
    assert conn.execute("SELECT COUNT(*) FROM unknowns WHERE id=?", (u.id,)).fetchone()[0] == 0
    assert _wal_size(wired.db_path) == 0, "resolve 후 -wal 이 0바이트가 아닙니다(crop 잔존 위험)."
    # 회수 = 기존 교인 출석으로 귀속(manual_confirmed).
    assert repo.get_attendance(conn, sid, m1).status == "manual_confirmed"


def test_ignore_unknown_crop_immediate_purge(wired, tmp_path):
    """ignore_unknown 후 unknown 즉시삭제 + WAL 0바이트(방문자 crop 비영속)."""
    from app.services import review

    conn, repo = wired.conn, wired.repo
    sid, m1 = _process_with_unknowns(wired, tmp_path, name="ignore.mp4")
    u = repo.list_unknowns(conn, sid)[0]

    review.ignore_unknown(u.id, conn=conn, repo=repo, audit=wired.audit, verified_by="검수자")
    assert conn.execute("SELECT COUNT(*) FROM unknowns WHERE id=?", (u.id,)).fetchone()[0] == 0
    assert _wal_size(wired.db_path) == 0, "ignore 후 -wal 이 0바이트가 아닙니다."

    # 멱등: 이미 삭제된 unknown 재호출 무해(no-op).
    review.ignore_unknown(u.id, conn=conn, repo=repo, audit=wired.audit, verified_by="검수자")


# ═════════════════════════════════════════════════════════════════════════════
# 키회전 reencrypt 수렴 — 구 kid 잔존0(전 테이블 재암호화 → retire)
# ═════════════════════════════════════════════════════════════════════════════
def test_key_rotation_reencrypt_converges_old_kid_zero(wired, tmp_path):
    """rotate → reencrypt_all_stale 수렴 후 구 kid BLOB 잔존0(ADV-4, D-12).

    embeddings·photos·unknowns(crop·emb) 전부 신 kid 로 재암호화되고, 구 kid 키는
    retire 되어야 한다(count_blobs_with_kid==0).
    """
    conn, repo, km, crypto = wired.conn, wired.repo, wired.km, wired.crypto
    # 등록(photos·embeddings) + 처리(unknowns crop/emb) — 전 암호화 테이블 채우기.
    sid, m1 = _process_with_unknowns(wired, tmp_path, name="rot.mp4")

    old_kid, _ = km.load_active()
    # 회전 전: 구 kid 로 암호화된 BLOB 가 존재(embeddings·photos·unknowns).
    assert km.count_blobs_with_kid(old_kid, conn=conn) > 0, "회전 전 구 kid BLOB 가 있어야 한다."

    new_kid = km.generate()
    km._write_secret(km._active_path(), str(new_kid).encode("ascii"))
    assert km.load_active()[0] == new_kid

    reenc = km.reencrypt_all_stale(old_kid, conn=conn)
    assert reenc > 0, "재암호화된 BLOB 가 1건 이상이어야 한다."

    # 수렴: 구 kid 잔존 0.
    assert km.count_blobs_with_kid(old_kid, conn=conn) == 0, "회전 후 구 kid BLOB 잔존(ADV-4 위배)."
    # 구 kid 키 retire(파일 폐기) — load_by_kid 가 FileNotFoundError.
    with pytest.raises(FileNotFoundError):
        km.load_by_kid(old_kid)

    # 재암호화된 데이터는 정상 복호 가능(무손실).
    embs = repo.list_embeddings_for_member(conn, m1)
    assert embs and crypto.decrypt_embedding(embs[0].vector_enc).shape[0] > 0
