"""test_review_compare.py — ② 비교 검수(영상↔교적) 회귀(생체경계·거짓확정0).

게이트(master ⑤): 교적사진 표시 헬퍼는 **로컬 복호 bytes**(화면 표시용)만 반환·외부 전송/
디스크 쓰기 0. 귀속(promote)은 교역자 명시 동작에서만 — 자동확정 0. naming_suggest 생체0은
test_naming_suggest 가 커버. 여기선 교적사진 헬퍼 + 귀속 후 출석 확정 결과를 검증.
"""

from __future__ import annotations

import types

import cv2
import numpy as np

from app.db import repository
from app.services import persons
from tests.conftest import enroll_synth_member, person_frame


def _ctx(wired):
    return types.SimpleNamespace(conn=wired.conn, repo=wired.repo, crypto=wired.crypto,
                                 audit=wired.audit, engine=wired.engine, config=wired.config)


def test_formal_photo_png_local_bytes(wired):
    """_formal_photo_png = 정식 교인 교적사진 로컬 복호 PNG bytes(화면용)·전송/쓰기 0."""
    from app.ui import review
    mid, _ = enroll_synth_member(wired, name="갑돌", church_number="A1", code=2)
    ctx = _ctx(wired)
    png = review._formal_photo_png(ctx, mid)
    assert isinstance(png, (bytes, bytearray)) and len(png) > 0
    # 실제 디코드 가능한 이미지(평문은 메모리에서만 — 반환 후 호출부가 st.image 로 폐기)
    img = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
    assert img is not None and img.size > 0
    # 사진 없는 member → None(graceful)
    other = repository.create_member(wired.conn, "사진없음")
    assert review._formal_photo_png(ctx, other) is None


def _mk_provisional_with_pending(wired, name, code, service_id):
    cur = wired.conn.execute("INSERT INTO members(name, is_provisional) VALUES (?, 1)", (name,))
    pid = int(cur.lastrowid)
    frame = person_frame(code)
    face = wired.engine.detect(frame)[0]
    emb = wired.engine.embed(frame, face)
    repository.add_person_face(
        wired.conn, pid, wired.crypto.encrypt_embedding(emb), None,
        wired.engine.engine_id, 0.7, service_id, 1.0, is_representative=1)
    wired.conn.execute(
        "INSERT INTO attendance(service_id, member_id, status, detection_count, created_at, source) "
        "VALUES (?, ?, 'pending', 3, 't', 'video')", (service_id, pid))
    return pid


def test_compare_promote_confirms_attendance(wired):
    """교역자 1클릭 귀속(promote_returning) + 출석 → manual_confirmed(O). 거짓확정0=명시만."""
    wired.conn.execute("INSERT INTO services(id,date,type,status) VALUES (1,'2026-06-07','주일1부','done')")
    x_id, _ = enroll_synth_member(wired, name="갑돌", church_number="A1", code=2)
    pid = _mk_provisional_with_pending(wired, "미확인-P", 2, 1)

    # 비교 검수의 귀속 로직(_do_compare_promote 핵심 — st 제외): promote + 출석 확정.
    res = persons.promote_person_returning(
        pid, x_id, conn=wired.conn, repo=wired.repo, crypto=wired.crypto,
        audit=wired.audit, by="교역자")
    wired.conn.execute(
        "UPDATE attendance SET status='manual_confirmed', verified_by='교역자', verified_at='t' "
        "WHERE member_id=? AND status='pending'", (x_id,))

    # 잠정 흡수(삭제)·출석은 X(정식)에 manual_confirmed(O)
    assert wired.repo.get_member(wired.conn, pid) is None  # 잠정 흡수
    row = wired.conn.execute(
        "SELECT status FROM attendance WHERE service_id=1 AND member_id=?", (x_id,)).fetchone()
    assert row is not None and row[0] == "manual_confirmed"  # O(교역자 확정)
    assert res["promoted"] == "returning"
    # audit person_promote 기록(가명)
    n = wired.conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='person_promote' AND target=?", (x_id,)).fetchone()[0]
    assert n == 1


def test_naming_suggest_candidates_no_biometric_in_compare(wired):
    """비교 검수가 쓰는 naming_suggest 후보 = member_id/이름/점수만(생체0·재확인)."""
    from app.services import naming_suggest
    wired.conn.execute("INSERT INTO services(id,date,type,status) VALUES (1,'2026-06-07','주일1부','done')")
    enroll_synth_member(wired, name="갑돌", church_number="A1", code=2)
    pid = _mk_provisional_with_pending(wired, "미확인-P", 2, 1)
    sugg = naming_suggest.suggest_names_for_provisionals(
        conn=wired.conn, repo=wired.repo, crypto=wired.crypto, engine=wired.engine,
        config=wired.config, only_member_ids=[pid], top_k=3)
    assert sugg and sugg[0].top_candidates
    cand = sugg[0].top_candidates[0]
    for attr in ("vector_enc", "crop_enc", "embedding", "image_enc"):
        assert not hasattr(cand, attr)
