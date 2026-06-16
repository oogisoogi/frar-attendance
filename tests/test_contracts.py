"""test_contracts.py — CT 계약 테스트(P3 §4.1 TS-2 — 계약 위반 시 반드시 실패).

인터페이스당 핵심 계약을 박제한다. 엔진 교체(facenet)·repository 재구현에도 이
스위트가 계약 불변을 보증한다.

  CT-crypto : BLOB 8B 헤더 포맷·kid 라우팅·round-trip.
  CT-audit  : ACTIONS 열거.
  CT-repo   : upsert N-5 멱등·manual 보존.
  CT-engine : match_gallery tie-break([C1])·마진게이트([E1])·compare 방향성.
  CT-classify: classify_member 종합판정 경계(§6.2 P4 동결).
"""

from __future__ import annotations

import struct

import numpy as np
import pytest

from tests.conftest import StubEngine, grant_consent


# ═════════════════════════════════════════════════════════════════════════════
# CT-crypto — BLOB 8B 헤더 · kid 라우팅 · round-trip (P2 §3)
# ═════════════════════════════════════════════════════════════════════════════
def test_ct_crypto_embedding_roundtrip(wired):
    """embedding round-trip — float32 벡터 암호화→복호 시 dtype·shape·값 동일."""
    from app.security import crypto as cmod

    vec = np.arange(128, dtype=np.float32) * 0.01
    blob = wired.crypto.encrypt_embedding(vec)
    back = wired.crypto.decrypt_embedding(blob)
    assert back.dtype == np.float32
    assert np.array_equal(back, vec), "임베딩 round-trip 값 불일치(계약 위반)."


def test_ct_crypto_blob_header_format(wired):
    """BLOB 8B 헤더 — magic=FRA1·ver=0x01·dtype 정확(P2 §3.1 동결 포맷)."""
    from app.security import crypto as cmod

    blob = wired.crypto.encrypt_embedding(np.ones(4, dtype=np.float32))
    assert len(blob) > cmod.HEADER_LEN
    magic, ver, kid, dtype, reserved = struct.unpack(
        cmod.HEADER_FMT, blob[: cmod.HEADER_LEN]
    )
    assert magic == cmod.MAGIC == b"FRA1"
    assert ver == cmod.VERSION == 0x01
    assert dtype == cmod.DTYPE_EMBEDDING == 0x01
    assert reserved == 0x00


def test_ct_crypto_image_dtype_tag(wired):
    """image/crop round-trip — dtype 태그(0x02/0x03)별 round-trip 동일."""
    from app.security import crypto as cmod

    data = b"\x89PNG\r\n\x1a\n" + bytes(range(50))
    for dtype in (cmod.DTYPE_IMAGE, cmod.DTYPE_CROP):
        blob = wired.crypto.encrypt_image(data, dtype)
        assert wired.crypto.blob_kid(blob) >= 0
        assert wired.crypto.decrypt_image(blob) == data


def test_ct_crypto_kid_routing_after_rotation(wired):
    """kid 회전 후에도 구 kid blob 을 헤더 kid 라우팅으로 복호(D-12 무손실)."""
    km, crypto, conn = wired.km, wired.crypto, wired.conn
    vec = np.linspace(-1, 1, 64).astype(np.float32)
    old_blob = crypto.encrypt_embedding(vec)  # 활성(구) kid 로 암호화.
    old_kid = crypto.blob_kid(old_blob)

    new_kid = km.generate()  # 새 키 생성.
    # 활성 전환(rotate 와 동등) — 새 kid 로 활성 포인터 이동.
    km._write_secret(km._active_path(), str(new_kid).encode("ascii"))
    assert km.load_active()[0] == new_kid

    # 구 blob 은 여전히 복호 가능(헤더 kid 라우팅 — 혼재 복호).
    assert np.array_equal(crypto.decrypt_embedding(old_blob), vec)
    # 신규 암호화는 신 kid 사용.
    new_blob = crypto.encrypt_embedding(vec)
    assert crypto.blob_kid(new_blob) == new_kid


def test_ct_crypto_bad_magic_rejected(wired):
    """손상 blob(magic 변조) 복호 시 친절한 예외(ValueError)."""
    blob = bytearray(wired.crypto.encrypt_embedding(np.ones(4, dtype=np.float32)))
    blob[0:4] = b"XXXX"  # magic 변조.
    with pytest.raises(ValueError):
        wired.crypto.decrypt_embedding(bytes(blob))


# ═════════════════════════════════════════════════════════════════════════════
# CT-audit — ACTIONS 열거 (P2 §4.2)
# ═════════════════════════════════════════════════════════════════════════════
def test_ct_audit_actions_enumeration():
    """audit ACTIONS 열거가 계약 동결 집합과 일치(신규 추가는 계약 변경)."""
    from app.security.audit import ACTIONS

    expected = {
        "enroll", "withdraw", "delete", "reaffirm",
        "verify", "verify_reject",
        "export", "photo_export",
        "key_generated", "key_backed_up", "key_rotated", "key_recovered",
        "unknown_purge", "video_purge",
        # Phase II 재동결(P6 §5.6 — 잠정 인물 라이프사이클 8종).
        "person_create", "person_name", "person_consent", "person_merge",
        "person_split", "person_optout", "person_purge", "person_promote",
        # D-19 재동결(박사 결정 2026-06-12): 대표 사진 자동 개선(crop만 — 벡터 불변).
        "person_rep_update",
        # C안 재동결(박사 결정 2026-06-13): 다지점 템플릿 추가(ADD-only 신규 vector).
        "person_template_add",
        # R3 재동결(박사 결정 2026-06-13): 잠정 인물 분류(기신자/새신자/방문자).
        "person_classify",
        # CCP-2 재동결(박사 승인 2026-06-14): blind audit(auto 무작위 재검수).
        "blind_audit",
        # CCP-1 소급 재동결(박사 승인 2026-06-14): 창설-auto→pending 정책 재분류.
        "reclassify",
        # v6 재동결(출석부 정책 대개편 2026-06-15): 수동 출석 추가·취소(④⑤⑥⑦·D3·D4).
        "attendance_add_manual", "attendance_remove_manual",
    }
    assert ACTIONS == expected, "audit ACTIONS 동결 집합이 변경되었습니다(계약 위반)."


# ═════════════════════════════════════════════════════════════════════════════
# CT-repo — upsert N-5 멱등 · manual 보존 (P2 §2.5)
# ═════════════════════════════════════════════════════════════════════════════
def test_ct_repo_upsert_idempotent_no_unique_violation(wired):
    """upsert_attendance 동일 (service,member) 2회 — UNIQUE 위반 0·행 1개·최신 집계."""
    conn, repo = wired.conn, wired.repo
    mid = repo.create_member(conn, "테스트", church_number="T-9")
    sid = repo.create_service(conn, "2026-06-07", "주일1부", None, 1.0, "opencv_sface")

    repo.upsert_attendance(conn, sid, mid, "auto", 3, 0.5, 0.7, 1.0, 9.0)
    repo.upsert_attendance(conn, sid, mid, "auto", 5, 0.6, 0.8, 1.0, 12.0)  # 재처리.

    rows = repo.list_attendance(conn, sid)
    assert len(rows) == 1, "멱등 upsert 인데 행이 2개 생겼습니다(UNIQUE 위반/중복)."
    assert rows[0].detection_count == 5 and rows[0].max_score == 0.8, "최신 집계로 갱신 안 됨."


def test_ct_repo_upsert_preserves_manual(wired):
    """manual_confirmed 행에 재처리 upsert — status 불변, 점수만 갱신(검수 결과 보존)."""
    conn, repo = wired.conn, wired.repo
    mid = repo.create_member(conn, "테스트", church_number="T-10")
    sid = repo.create_service(conn, "2026-06-07", "주일1부", None, 1.0, "opencv_sface")

    repo.upsert_attendance(conn, sid, mid, "pending", 1, 0.3, 0.35, 1.0, 1.0)
    repo.set_attendance_verified(conn, sid, mid, "manual_confirmed", "검수자", "2026-06-07T10:00:00")
    # 재처리(auto 로 덮으려 시도) — manual_confirmed 가 보존되어야 한다.
    repo.upsert_attendance(conn, sid, mid, "auto", 9, 0.9, 0.95, 1.0, 20.0)

    att = repo.get_attendance(conn, sid, mid)
    assert att.status == "manual_confirmed", "재처리가 검수 확정을 덮었습니다(N-5 보존 위배)."
    assert att.detection_count == 9, "점수·카운트는 최신으로 갱신되어야 한다."


# ═════════════════════════════════════════════════════════════════════════════
# CT-engine — match_gallery tie-break([C1]) · 마진게이트([E1]) · compare 방향성
# ═════════════════════════════════════════════════════════════════════════════
def test_ct_engine_compare_direction():
    """FaceEngine compare — 동일 임베딩 높음(≈1), 무관 임베딩 낮음(높을수록 동일인)."""
    from tests.conftest import _emb_for_code

    e = StubEngine()
    a = _emb_for_code(2)
    a2 = _emb_for_code(2)
    b = _emb_for_code(99)
    assert e.compare(a, a2) > 0.9, "동일인 compare 가 높아야 한다(방향성 계약)."
    assert e.compare(a, b) < e.compare(a, a2), "타인 compare 가 동일인보다 낮아야 한다."


def test_ct_engine_match_gallery_tiebreak_c1():
    """match_gallery [C1] — 점수 동점 시 member_id 오름차순 tie-break(결정론)."""
    from app.engine.matching import match_gallery
    from tests.conftest import _emb_for_code

    e = StubEngine()
    probe = _emb_for_code(2)
    # 두 member(7·3)에게 *동일* 임베딩(코드2 복제) 부여 → 점수 완전 동점.
    gallery = {7: [_emb_for_code(2)], 3: [_emb_for_code(2)]}
    gm = match_gallery(probe, gallery, e)
    # 동점 → 낮은 member_id(3)가 best(안정 tie-break). ranked 도 동점 member_id 오름차순.
    assert gm.member_id == 3, f"동점 tie-break 가 member_id 오름차순이 아님: best={gm.member_id}"
    assert [mid for mid, _ in gm.ranked] == [3, 7]
    # 마진 0(완전 동점) → margin_ok False(자동확정 보류 — H-3).
    assert gm.margin_ok is False, "동점(margin=0)은 마진게이트 미통과여야 한다([E1])."


def test_ct_engine_match_gallery_margin_gate_e1():
    """match_gallery [E1] — best−2nd 마진이 게이트 미만이면 margin_ok=False."""
    from app.engine.matching import match_gallery
    from tests.conftest import _emb_for_code

    e = StubEngine()
    probe = _emb_for_code(2)
    # member 5 는 코드2(거의 1.0), member 6 은 코드3(살짝 다름)·코드2 도 보유시키면
    # 마진이 작아진다 → margin_ok False. 큰 마진 케이스도 확인.
    gallery_big = {5: [_emb_for_code(2)], 6: [_emb_for_code(50)]}  # best≈1.0, 2nd≈0.x
    gm_big = match_gallery(probe, gallery_big, e)
    assert gm_big.member_id == 5
    assert gm_big.margin_ok is True, "충분한 마진은 margin_ok True 여야 한다."

    # 작은 마진: 두 member 가 모두 코드2 와 매우 가까운 임베딩(코드2·코드2 살짝 변형).
    near = _emb_for_code(2).copy()
    near2 = _emb_for_code(2).copy()
    near2[0] += 0.001  # 거의 동일 — 마진 미세.
    gallery_small = {8: [_emb_for_code(2)], 9: [near2]}
    gm_small = match_gallery(probe, gallery_small, e)
    assert gm_small.margin is not None
    assert gm_small.margin < wired_margin(), "근소 마진 케이스 전제."
    assert gm_small.margin_ok is False, "근소 마진은 margin_ok False 여야 한다([E1])."


def wired_margin():
    import config
    return config.MARGIN_THRESHOLD


def test_ct_engine_empty_gallery():
    """match_gallery 빈 갤러리 — member_id None·score -inf·margin_ok False."""
    from app.engine.matching import match_gallery
    from tests.conftest import _emb_for_code

    gm = match_gallery(_emb_for_code(2), {}, StubEngine())
    assert gm.member_id is None
    assert gm.score == float("-inf")
    assert gm.margin_ok is False


# ═════════════════════════════════════════════════════════════════════════════
# CT-classify — classify_member 종합판정 경계 (§6.2 P4 동결)
# ═════════════════════════════════════════════════════════════════════════════
def test_ct_classify_member_boundaries():
    """classify_member — max-rule(max>=0.363 AND count>=3 AND margin_ok)만 auto."""
    from app.services.processing import classify_member

    THR, MINC = 0.363, 3
    common = dict(match_threshold=THR, auto_min_count=MINC)

    # 자동확정: 셋 다 충족.
    assert classify_member(3, 0.50, max_margin_ok=True, **common) == "auto"
    # count 부족 → pending.
    assert classify_member(2, 0.90, max_margin_ok=True, **common) == "pending"
    # max 부족(검수밴드) → pending.
    assert classify_member(5, 0.35, max_margin_ok=True, **common) == "pending"
    # 마진 미통과 → pending(H-3 2차 방어).
    assert classify_member(5, 0.90, max_margin_ok=False, **common) == "pending"
    # 경계: max == THR 정확히, count == MINC, margin_ok → auto.
    assert classify_member(3, THR, max_margin_ok=True, **common) == "auto"
