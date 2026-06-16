"""blind audit(CCP-2) 회귀 — auto 무작위 재검수(REVIEW C-2 조용한 오확정 포착).

- verification.sample_auto_for_blind_audit: **결정적** 표본(같은 seed→같은 표본·재현).
- review.record_blind_audit: pass=audit만(상태 무변경) / fail=manual_rejected+audit(기존 reject 재사용).
로컬 전용·읽기/원자 트랜잭션. wired 결정적.
"""

from __future__ import annotations

import pytest

from app.services import verification as V
from app.services import review


def _seed_auto(wired, *, n=20):
    """정식 멤버 1 + service 1 + n건 auto 출석 시드(blind audit 모집단)."""
    conn, repo = wired.conn, wired.repo
    mids = []
    for i in range(n):
        mid = repo.create_member(conn, f"교인{i}", church_number=f"A{i:03d}")
        repo.create_consent(conn, mid, "biometric_longterm", "p", "i",
                            "2026-01-01T00:00:00", None)
        mids.append(mid)
    sid = repo.create_service(conn, "2026-06-07", "주일1부", None, 1.0, "opencv_sface")
    for mid in mids:
        repo.upsert_attendance(conn, sid, mid, "auto", 5, 0.5, 0.6, 1.0, 9.0)
    return sid, mids


def test_blind_audit_sample_deterministic(wired):
    """같은 seed → 같은 표본(재현). 다른 seed → 일반적으로 다른 표본."""
    _seed_auto(wired, n=20)
    s1 = V.sample_auto_for_blind_audit(wired.conn, n=5, seed=42)
    s2 = V.sample_auto_for_blind_audit(wired.conn, n=5, seed=42)
    s3 = V.sample_auto_for_blind_audit(wired.conn, n=5, seed=99)
    assert len(s1) == 5
    assert [x.member_id for x in s1] == [x.member_id for x in s2], "같은 seed=같은 표본(재현)."
    assert [x.member_id for x in s1] != [x.member_id for x in s3], "다른 seed=다른 표본(일반)."
    # auto 만 표본 — 전부 auto 모집단이므로 OK. 정렬 안정성.
    assert all(isinstance(x.member_id, int) for x in s1)


def test_blind_audit_sample_only_auto(wired):
    """pending/manual 은 표본에서 제외(blind audit 대상=검수 생략된 auto)."""
    conn, repo = wired.conn, wired.repo
    sid, mids = _seed_auto(wired, n=5)
    # 1건을 pending 으로 바꿔 모집단서 빠지는지 확인.
    repo.set_attendance_verified(conn, sid, mids[0], "manual_rejected", "t", "2026-06-07T00:00:00")
    samp = V.sample_auto_for_blind_audit(conn, n=10, seed=1)
    ids = {x.member_id for x in samp}
    assert mids[0] not in ids, "manual_rejected 는 blind audit 표본서 제외되어야 한다."
    assert len(samp) == 4, "auto 4건만 표본 모집단."


def test_record_blind_audit_pass(wired):
    """pass: 상태 무변경 + audit 'blind_audit' detail=pass 1행."""
    conn = wired.conn
    sid, mids = _seed_auto(wired, n=3)
    review.record_blind_audit(sid, mids[0], verdict="pass", conn=conn, repo=wired.repo,
                              audit=wired.audit, verified_by="교역자")
    att = wired.repo.get_attendance(conn, sid, mids[0])
    assert att.status == "auto", "pass 는 상태를 바꾸지 않는다."
    rows = conn.execute(
        "SELECT detail FROM audit_log WHERE action='blind_audit'").fetchall()
    assert len(rows) == 1 and rows[0][0].startswith("pass")
    assert wired.audit.verify_chain(conn).ok, "audit 체인 무결성."


def test_record_blind_audit_fail_rejects(wired):
    """fail: status→manual_rejected(기존 reject 재사용) + audit detail=fail."""
    conn = wired.conn
    sid, mids = _seed_auto(wired, n=3)
    review.record_blind_audit(sid, mids[0], verdict="fail", conn=conn, repo=wired.repo,
                              audit=wired.audit, verified_by="교역자")
    att = wired.repo.get_attendance(conn, sid, mids[0])
    assert att.status == "manual_rejected", "fail 은 오확정을 manual_rejected 로 제거."
    rows = conn.execute(
        "SELECT detail FROM audit_log WHERE action='blind_audit'").fetchall()
    assert len(rows) == 1 and rows[0][0].startswith("fail")


def test_record_blind_audit_bad_verdict(wired):
    sid, mids = _seed_auto(wired, n=2)
    with pytest.raises(ValueError):
        review.record_blind_audit(sid, mids[0], verdict="maybe", conn=wired.conn,
                                  repo=wired.repo, audit=wired.audit, verified_by="t")


def test_blind_audit_results_aggregate(wired):
    """blind_audit_results: pass/fail 집계 + 표본 거짓양성률."""
    conn = wired.conn
    sid, mids = _seed_auto(wired, n=4)
    review.record_blind_audit(sid, mids[0], verdict="pass", conn=conn, repo=wired.repo,
                              audit=wired.audit, verified_by="t")
    review.record_blind_audit(sid, mids[1], verdict="pass", conn=conn, repo=wired.repo,
                              audit=wired.audit, verified_by="t")
    review.record_blind_audit(sid, mids[2], verdict="fail", conn=conn, repo=wired.repo,
                              audit=wired.audit, verified_by="t")
    r = V.blind_audit_results(conn)
    assert r["sampled"] == 3 and r["pass"] == 2 and r["fail"] == 1
    assert abs(r["false_positive_rate"] - 1/3) < 1e-9
