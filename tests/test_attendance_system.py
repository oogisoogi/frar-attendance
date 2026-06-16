"""test_attendance_system.py — R1/R2/R3 출석부 시스템(박사 요구 2026-06-13).

  R2-1 순 총원: 1·2부 동일인 중복 제외 distinct 출석(확정/잠정 분리). pending 별도 표기.
  R2-2 strict: manual_rejected 는 출석 아님(거짓 출석 0).
  R3-1 스키마 v4: members.person_class 존재·기본 'unclassified'.
  R3-2 분류: classify_person → person_class 갱신·audit person_classify·정식 거부.
  R3-3 출석부 반영: attendance_matrix.rows 가 person_class 운반.
"""

from __future__ import annotations

import pytest

from tests.conftest import enroll_synth_member, write_synthetic_video


def _svc(wired, tmp_path, codes, *, date, name):
    v = write_synthetic_video(tmp_path / name, codes, fps=10.0)
    return wired.repo.create_service(wired.conn, date, "주일1부", str(v), 0.1, "opencv_sface")


# ═════════════════════════════════════════════════════════════════════════════
# R2 — 순 총 출석(cross-service 중복 제외)
# ═════════════════════════════════════════════════════════════════════════════
def test_net_attendance_dedups_cross_service(wired, tmp_path, monkeypatch):
    """같은 정식 교인이 1·2부 둘 다 출석해도 순 총원 1명(중복 제외)."""
    from app.services import processing, report
    monkeypatch.setattr(wired.config, "COUNT_ESTIMATE_ENABLED", False, raising=False)
    conn, repo = wired.conn, wired.repo
    m1, _ = enroll_synth_member(wired, name="정식일", church_number="T-1", code=2)

    # 1부·2부 둘 다 코드2(정식일) 3프레임 → 양부 auto.
    for date, nm in [("2026-06-07", "s1.mp4"), ("2026-06-07", "s2.mp4")]:
        sid = _svc(wired, tmp_path, [2, 2, 2], date=date, name=nm)
        processing.process_service(sid, conn=conn, repo=repo, engine=wired.engine,
            crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=False)

    net = report.net_attendance("2026-06-07", "2026-06-07", conn=conn, repo=repo)
    # 정식일 1명이 양부 출석 → 확정 순총원 1(중복 제외).
    assert net.confirmed_total == 1, f"순 확정 총원 1이어야 한다(현재 {net.confirmed_total})."
    assert net.formal_confirmed == 1
    # 예배별 연인원은 각 1(2개 예배).
    assert sum(ps[3] for ps in net.per_service) == 2, "예배별 연인원 합 = 2(중복 포함)."


def test_net_attendance_pending_separated(wired, tmp_path, monkeypatch):
    """pending(미확정)은 확정 총원에 섞지 않고 별도 표기(보수적 분리).

    net_attendance 의 확정/pending 분리 로직 검증이 목적 → 창설-auto 로 '확정 보유 잠정'을
    만들기 위해 CCP-1 게이트를 끈다(레거시 모드 — 이 테스트는 게이트와 직교).
    """
    from app.services import processing, report
    monkeypatch.setattr(wired.config, "COUNT_ESTIMATE_ENABLED", False, raising=False)
    monkeypatch.setattr(wired.config, "CREATION_AUTO_GATE_ENABLED", False, raising=False)
    conn, repo = wired.conn, wired.repo
    # 코드5 미등록 5프레임 → 잠정 창설(자기영상 auto). 2부 재매칭 → pending.
    s1 = _svc(wired, tmp_path, [5, 5, 5, 5, 5], date="2026-06-07", name="w1.mp4")
    processing.process_service(s1, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True)
    s2 = _svc(wired, tmp_path, [5, 5, 5, 5], date="2026-06-07", name="w2.mp4")
    processing.process_service(s2, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True)

    net = report.net_attendance("2026-06-07", "2026-06-07", conn=conn, repo=repo)
    # 잠정 인물: 1부 auto(확정) + 2부 pending → 확정 보유라 provisional_confirmed=1.
    assert net.provisional_confirmed == 1
    assert net.confirmed_total == 1
    # 1·2부 중복 의심(2부 pending 재매칭) 1건 — 투명 표기, 자동 병합 안 함('누락>중복').
    assert net.cross_service_pending == 1, "cross-service pending 재매칭은 중복 의심으로 집계."
    # including_pending_total ≥ confirmed_total(별도 표기 — 섞이지 않음).
    assert net.including_pending_total >= net.confirmed_total


# ═════════════════════════════════════════════════════════════════════════════
# R3 — 분류
# ═════════════════════════════════════════════════════════════════════════════
def test_schema_v4_person_class(wired):
    # v6(2026-06-15) 이후 현행 스키마 버전은 6(attendance.source 추가).
    ver = wired.conn.execute("PRAGMA user_version").fetchone()[0]
    assert ver == 6, f"user_version 6 이어야 한다(현재 {ver})."
    cols = {r[1] for r in wired.conn.execute("PRAGMA table_info(members)")}
    assert "person_class" in cols  # v4 컬럼 보존
    assert "mission_group" in cols and "title_raw" in cols  # v5 추가 컬럼
    acols = {r[1] for r in wired.conn.execute("PRAGMA table_info(attendance)")}
    assert "source" in acols  # v6 추가 컬럼


def test_classify_person_updates_and_audits(wired, tmp_path, monkeypatch):
    """classify_person → person_class 갱신 + audit person_classify + 정식 교인 거부."""
    from app.services import processing, persons
    monkeypatch.setattr(wired.config, "COUNT_ESTIMATE_ENABLED", False, raising=False)
    conn, repo = wired.conn, wired.repo
    s1 = _svc(wired, tmp_path, [6, 6, 6, 6, 6], date="2026-06-07", name="c1.mp4")
    r = processing.process_service(s1, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True)
    mid = r.new_persons[0].member_id
    assert repo.get_member(conn, mid).person_class == "unclassified"

    persons.classify_person(mid, "newcomer", conn=conn, repo=repo, audit=wired.audit, by="검증")
    assert repo.get_member(conn, mid).person_class == "newcomer"
    n = conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='person_classify' AND target=? AND detail='newcomer'",
        (mid,)).fetchone()[0]
    assert n == 1
    assert wired.audit.verify_chain(conn).ok

    # 정식 교인 분류 거부.
    m1, _ = enroll_synth_member(wired, name="정식", church_number="T-9", code=2)
    with pytest.raises(PermissionError):
        persons.classify_person(m1, "returning", conn=conn, repo=repo, audit=wired.audit, by="검증")
    # 불법 분류값 거부.
    with pytest.raises(ValueError):
        persons.classify_person(mid, "garbage", conn=conn, repo=repo, audit=wired.audit, by="검증")


def test_attendance_matrix_carries_person_class(wired, tmp_path, monkeypatch):
    """attendance_matrix.rows 가 person_class 를 운반(출석부 반영)."""
    from app.services import processing, persons, report
    monkeypatch.setattr(wired.config, "COUNT_ESTIMATE_ENABLED", False, raising=False)
    conn, repo = wired.conn, wired.repo
    s1 = _svc(wired, tmp_path, [7, 7, 7, 7, 7], date="2026-06-07", name="m1.mp4")
    r = processing.process_service(s1, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True)
    mid = r.new_persons[0].member_id
    persons.classify_person(mid, "returning", conn=conn, repo=repo, audit=wired.audit, by="검증")

    mx = report.attendance_matrix("2026-06-07", "2026-06-07", conn=conn, repo=repo, include_provisional=True)
    row = next(rr for rr in mx.rows if rr.member_id == mid)
    assert row.person_class == "returning", "출석부 행이 분류를 반영해야 한다."
