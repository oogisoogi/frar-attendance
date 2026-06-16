"""promote(정식 전환) 회귀 — 분류→갤러리 편입 선순환(D-16 dev 해제, 박사 승인 2026-06-13).

절대 게이트 검증:
  ① 자동 promote 금지 — 분류(classify)만으로는 갤러리 편입 0(명시 호출만 induction).
  ② 벡터 ADD-only — 기존 임베딩 한 건도 수정·삭제되지 않음(byte-identical 불변).
  ③ audit person_promote — 가명 target·이관 건수 detail(교번/실명 0).
  ④ R3 GT 정식 판정 불변 — promote 가 다른 정식 멤버 갤러리를 건드리지 않음(거짓확정 0).
  ⑤ 전건 PASS — 회귀 스위트 합류.

로컬 전용·무전송. wired 결정적 StubEngine(모델·실영상 비의존).
"""

from __future__ import annotations

import numpy as np
import pytest

from app.services import persons

_BY = "교역자(테스트)"
_AS_OF = "2026-12-31T23:59:59"
_ENGINE = "opencv_sface"


def _emb(code: int) -> np.ndarray:
    """결정적 단위 임베딩 — code 차원만 1.0(서로 다른 code = 직교)."""
    v = np.zeros(128, dtype=np.float32)
    v[code % 128] = 1.0
    return v


def _make_provisional(wired, *, codes, first_seen="2026-06-07"):
    """잠정 인물 1명 창설 + person_faces(암호화 임베딩) 추가 → member_id."""
    conn, repo, crypto = wired.conn, wired.repo, wired.crypto
    mid = repo.create_provisional_person(
        conn, label="", created_from_service_id=None,
        first_seen_date=first_seen, provisional_expires_at=None,
    )
    for i, code in enumerate(codes):
        vec_enc = crypto.encrypt_embedding(_emb(code))
        repo.add_person_face(
            conn, mid, vec_enc, None, _ENGINE, 0.7 + 0.01 * i,
            None, float(i), is_representative=(1 if i == 0 else 0),
        )
    return mid


def _enroll_formal(wired, *, name, code, church_number):
    """정식 교인 1명 등록(명단+동의+얼굴 임베딩 1건) → member_id."""
    from app.services import enrollment

    conn, repo, crypto, audit = wired.conn, wired.repo, wired.crypto, wired.audit
    mid = repo.create_member(conn, name, church_number=church_number)
    repo.create_consent(
        conn, mid, "biometric_longterm", "출석(테스트)", "임베딩",
        "2026-01-01T00:00:00", None,
    )
    repo.add_embedding(conn, mid, crypto.encrypt_embedding(_emb(code)),
                       _ENGINE, 0.9, "enroll")
    return mid


def _emb_rows(wired, member_id):
    """member 의 임베딩 (id, vector_enc bytes, source) 스냅샷."""
    return [
        (e.id, bytes(e.vector_enc), e.source)
        for e in wired.repo.list_embeddings_for_member(wired.conn, member_id)
    ]


def _audit_rows(wired, action):
    return wired.conn.execute(
        "SELECT user, target, detail FROM audit_log WHERE action = ? ORDER BY id",
        (action,),
    ).fetchall()


def _active_biometric_consents(wired, member_id):
    return wired.conn.execute(
        "SELECT COUNT(*) FROM consents WHERE member_id = ? "
        "AND type = 'biometric_longterm' AND withdrawn_at IS NULL",
        (member_id,),
    ).fetchone()[0]


# ═════════════════════════════════════════════════════════════════════════════
# 새신자 promote (잠정 → 신규 정식)
# ═════════════════════════════════════════════════════════════════════════════
def test_newcomer_promote_induces_into_formal_gallery(wired):
    """새신자 승격: is_provisional 1→0 · dev 동의 생성 · 임베딩 정식 갤러리 편입."""
    repo, conn = wired.repo, wired.conn
    pid = _make_provisional(wired, codes=[5, 5])

    # 사전: 잠정 갤러리엔 있고 정식 갤러리엔 없다.
    assert pid in repo.load_provisional_gallery_enc(conn, _ENGINE, as_of=_AS_OF)
    assert pid not in repo.load_gallery_enc(conn, _ENGINE, as_of=_AS_OF)

    res = persons.promote_person_newcomer(
        pid, "새신자홍", conn=conn, repo=repo, audit=wired.audit, by=_BY,
    )

    assert res["promoted"] == "newcomer"
    assert res["faces_copied"] == 2
    m = repo.get_member(conn, pid)
    assert m is not None and int(m.is_provisional) == 0, "정식 전환되어야 한다."
    assert m.name == "새신자홍", "교역자 부여 이름이 반영되어야 한다."
    # dev 동의 1건 생성(embeddings 갤러리 로드 조건).
    assert _active_biometric_consents(wired, pid) == 1
    # 임베딩이 embeddings(정식)로 ADD-only 복사(source 태깅).
    rows = _emb_rows(wired, pid)
    assert len(rows) == 2 and all(r[2] == "promote_newcomer" for r in rows)
    # 이제 정식 갤러리에 편입 + 잠정 갤러리서 제외.
    assert pid in repo.load_gallery_enc(conn, _ENGINE, as_of=_AS_OF)
    assert pid not in repo.load_provisional_gallery_enc(conn, _ENGINE, as_of=_AS_OF)
    # person_faces 는 대표 crop 표시용으로 유지된다.
    assert len(repo.list_person_faces(conn, pid)) == 2
    # audit person_promote 가명 기록(교번/실명 0).
    arows = _audit_rows(wired, "person_promote")
    assert len(arows) == 1
    assert arows[0][1] == str(pid) and "newcomer" in arows[0][2]
    assert "consent=" in arows[0][2] and "faces=2" in arows[0][2]


def test_newcomer_promote_rejects_formal(wired):
    """이미 정식인 멤버는 새신자 승격 대상이 아니다(이중 promote 방지)."""
    fid = _enroll_formal(wired, name="기존정식", code=1, church_number="C1")
    with pytest.raises(PermissionError):
        persons.promote_person_newcomer(
            fid, "x", conn=wired.conn, repo=wired.repo, audit=wired.audit, by=_BY,
        )


# ═════════════════════════════════════════════════════════════════════════════
# 기신자 promote (잠정 → 기존 정식 X 편입) — ADD-only·벡터 불변 핵심
# ═════════════════════════════════════════════════════════════════════════════
def test_returning_promote_is_add_only(wired):
    """기신자 편입: X 기존 임베딩 byte-identical 불변 + 잠정 템플릿만 추가(ADD-only)."""
    repo, conn = wired.repo, wired.conn
    x = _enroll_formal(wired, name="오랜만김", code=3, church_number="C3")
    before = _emb_rows(wired, x)
    assert len(before) == 1

    pid = _make_provisional(wired, codes=[3, 3])
    # 잠정 출석 1건(편입 후 X 로 귀속되는지 확인용).
    s1 = repo.create_service(conn, "2026-06-07", "주일1부", None, 0.1, _ENGINE)
    repo.upsert_attendance(conn, s1, pid, "pending", 4, 0.4, 0.45, 1.0, 9.0)

    res = persons.promote_person_returning(
        pid, x, conn=conn, repo=repo, crypto=wired.crypto, audit=wired.audit, by=_BY,
    )

    assert res["promoted"] == "returning" and res["faces_copied"] == 2
    after = _emb_rows(wired, x)
    # ② ADD-only: 기존 행(id·암호문) 그대로 존재 + 2건 추가.
    before_ids = {r[0] for r in before}
    after_ids = {r[0] for r in after}
    assert before_ids <= after_ids, "기존 임베딩 id 가 모두 보존되어야 한다(ADD-only)."
    preserved = [r for r in after if r[0] in before_ids]
    assert preserved == before, "기존 임베딩 암호문이 byte-identical 불변이어야 한다."
    assert len(after) == 3
    added = [r for r in after if r[0] not in before_ids]
    assert all(r[2] == "promote_returning" for r in added)

    # ③ 잠정 출석이 X 로 귀속, 잠정 측은 사라짐.
    assert repo.get_attendance(conn, s1, x) is not None
    assert repo.get_attendance(conn, s1, pid) is None
    # 잠정 인물·person_faces 흡수(삭제).
    assert repo.get_member(conn, pid) is None
    assert repo.list_person_faces(conn, pid) == []
    assert pid not in repo.load_provisional_gallery_enc(conn, _ENGINE, as_of=_AS_OF)
    # audit person_promote target=X 가명.
    arows = _audit_rows(wired, "person_promote")
    assert len(arows) == 1 and arows[0][1] == str(x)
    assert "returning" in arows[0][2] and f"from={pid}" in arows[0][2]


def test_returning_promote_leaves_other_members_untouched(wired):
    """R3 GT 불변 proxy: 편입은 대상 X 만 키운다 — 다른 정식 멤버 갤러리 불변."""
    repo, conn = wired.repo, wired.conn
    x = _enroll_formal(wired, name="대상X", code=3, church_number="C3")
    y = _enroll_formal(wired, name="무관Y", code=4, church_number="C4")
    y_before = _emb_rows(wired, y)

    pid = _make_provisional(wired, codes=[3])
    persons.promote_person_returning(
        pid, x, conn=conn, repo=repo, crypto=wired.crypto, audit=wired.audit, by=_BY,
    )
    # Y(무관 정식)의 임베딩은 한 건도 변하지 않는다(거짓확정 0 — 타 멤버 격리).
    assert _emb_rows(wired, y) == y_before


def test_returning_promote_rejects_provisional_target(wired):
    """편입 대상이 잠정이면 거부(잠정끼리는 merge 사용 — PermissionError)."""
    p1 = _make_provisional(wired, codes=[7])
    p2 = _make_provisional(wired, codes=[8])
    with pytest.raises(PermissionError):
        persons.promote_person_returning(
            p1, p2, conn=wired.conn, repo=wired.repo, crypto=wired.crypto,
            audit=wired.audit, by=_BY,
        )


def test_returning_promote_rejects_same_id(wired):
    p1 = _make_provisional(wired, codes=[7])
    with pytest.raises(ValueError):
        persons.promote_person_returning(
            p1, p1, conn=wired.conn, repo=wired.repo, crypto=wired.crypto,
            audit=wired.audit, by=_BY,
        )


def test_returning_promote_rejects_formal_source(wired):
    """member(흡수 대상)가 정식이면 거부 — 잠정 인물만 promote 대상(ValueError)."""
    f1 = _enroll_formal(wired, name="정식소스", code=1, church_number="C1")
    x = _enroll_formal(wired, name="대상X", code=3, church_number="C3")
    with pytest.raises(ValueError):
        persons.promote_person_returning(
            f1, x, conn=wired.conn, repo=wired.repo, crypto=wired.crypto,
            audit=wired.audit, by=_BY,
        )


# ═════════════════════════════════════════════════════════════════════════════
# ① 자동 promote 금지 — 분류만으로는 갤러리 편입 0
# ═════════════════════════════════════════════════════════════════════════════
def test_classify_alone_never_induces(wired):
    """classify_person('returning')만으로는 정식 전환·갤러리 편입이 0이어야 한다."""
    repo, conn = wired.repo, wired.conn
    pid = _make_provisional(wired, codes=[5])
    persons.classify_person(
        pid, "returning", conn=conn, repo=repo, audit=wired.audit, by=_BY,
    )
    m = repo.get_member(conn, pid)
    assert int(m.is_provisional) == 1, "분류만으로 정식 전환되면 안 된다(자동 promote 금지)."
    assert repo.list_embeddings_for_member(conn, pid) == [], "분류는 임베딩 편입 0."
    assert pid not in repo.load_gallery_enc(conn, _ENGINE, as_of=_AS_OF)
    assert _active_biometric_consents(wired, pid) == 0
    # promote 가 명시 호출되지 않았으므로 audit person_promote 도 0.
    assert _audit_rows(wired, "person_promote") == []
