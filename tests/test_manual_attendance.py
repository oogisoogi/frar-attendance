"""test_manual_attendance.py — 출석 source + 수동출석/취소 + 마이그레이션 v6 회귀(2단계).

게이트(master 지정): v6 도달 · source NULL0(일원화·백필) · audit 2종 ACTIONS 등록
(미등록=롤백) · 거짓확정0(수동=manual_confirmed·영상 검출행 무손). 생체 무접촉.
"""

from __future__ import annotations

import sqlite3

import pytest

from app.db import init_db, repository
from app.security.audit import ACTIONS
from app.services import review


def _mk_service(conn, date="2026-06-07", type_="주일1부") -> int:
    cur = conn.execute(
        "INSERT INTO services(date, type, status) VALUES (?, ?, 'done')", (date, type_)
    )
    return int(cur.lastrowid)


# ═════════════════════════════════════════════════════════════════════════════
# 마이그레이션 v6 — attendance.source(additive + 백필)
# ═════════════════════════════════════════════════════════════════════════════
def test_v6_schema_fresh(tmp_db):
    assert tmp_db.execute("PRAGMA user_version").fetchone()[0] == 6
    cols = {r[1] for r in tmp_db.execute("PRAGMA table_info(attendance)")}
    assert "source" in cols


def test_migrate_v5_to_v6_backfill(tmp_path):
    """v5(source 없음) DB → _migrate_to_v6 → source 컬럼 추가 + 기존행 'video' 백필(NULL0)."""
    db = tmp_path / "v5.db"
    conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        conn.execute("CREATE TABLE services(id INTEGER PRIMARY KEY, date TEXT, type TEXT, status TEXT)")
        conn.execute("CREATE TABLE members(id INTEGER PRIMARY KEY, name TEXT, is_provisional INTEGER DEFAULT 0)")
        conn.execute(
            "CREATE TABLE attendance(id INTEGER PRIMARY KEY, service_id INTEGER, member_id INTEGER, "
            "status TEXT, detection_count INTEGER, avg_score REAL, max_score REAL, first_seen_sec REAL, "
            "last_seen_sec REAL, verified_by TEXT, verified_at TEXT, created_at TEXT, "
            "UNIQUE(service_id, member_id))"
        )
        conn.execute("INSERT INTO services VALUES(1,'2026-06-07','주일1부','done')")
        conn.execute("INSERT INTO members(id,name) VALUES(1,'갑')")
        conn.execute("INSERT INTO attendance(service_id,member_id,status) VALUES(1,1,'auto')")
        conn.execute("PRAGMA user_version=5")

        init_db._migrate_to_v6(conn)

        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
        assert "source" in {r[1] for r in conn.execute("PRAGMA table_info(attendance)")}
        # 백필: 기존 영상 출석행 = 'video' · NULL 0건(source 일원화)
        assert conn.execute("SELECT source FROM attendance WHERE service_id=1").fetchone()[0] == "video"
        assert conn.execute("SELECT COUNT(*) FROM attendance WHERE source IS NULL").fetchone()[0] == 0
        # 멱등 재실행
        init_db._migrate_to_v6(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
    finally:
        conn.close()


def test_upsert_attendance_writes_source_video(tmp_db):
    """upsert_attendance(영상 경로)는 source='video' 명시(신규 영상행 NULL 방지·A팀 C-2)."""
    sid = _mk_service(tmp_db)
    mid = repository.create_member(tmp_db, "갑")
    repository.upsert_attendance(tmp_db, sid, mid, "auto", 3, 0.5, 0.7, 1.0, 9.0)
    row = repository.get_attendance(tmp_db, sid, mid)
    assert row.source == "video"
    assert tmp_db.execute("SELECT COUNT(*) FROM attendance WHERE source IS NULL").fetchone()[0] == 0


# ═════════════════════════════════════════════════════════════════════════════
# audit ACTIONS 등록(미등록=롤백, A팀 M-1)
# ═════════════════════════════════════════════════════════════════════════════
def test_audit_actions_registered():
    assert "attendance_add_manual" in ACTIONS
    assert "attendance_remove_manual" in ACTIONS


# ═════════════════════════════════════════════════════════════════════════════
# 수동 출석 추가/취소 (review 서비스)
# ═════════════════════════════════════════════════════════════════════════════
def test_add_manual_attendance(wired):
    sid = _mk_service(wired.conn)
    mid = repository.create_member(wired.conn, "방송실교인")
    review.add_manual_attendance(
        sid, mid, "broadcast_room", conn=wired.conn, repo=wired.repo,
        audit=wired.audit, added_by="교역자",
    )
    row = repository.get_attendance(wired.conn, sid, mid)
    assert row.status == "manual_confirmed" and row.source == "broadcast_room"
    assert row.verified_by == "교역자"
    # audit attendance_add_manual 1건(detail=source)
    n = wired.conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='attendance_add_manual' AND target=? AND detail='broadcast_room'",
        (mid,)).fetchone()[0]
    assert n == 1
    # 멱등: 재추가해도 행 1개
    review.add_manual_attendance(sid, mid, "broadcast_room", conn=wired.conn, repo=wired.repo,
                                 audit=wired.audit, added_by="교역자")
    assert wired.conn.execute("SELECT COUNT(*) FROM attendance WHERE service_id=? AND member_id=?",
                              (sid, mid)).fetchone()[0] == 1


def test_add_manual_rejects_video_source(wired):
    sid = _mk_service(wired.conn)
    mid = repository.create_member(wired.conn, "갑")
    with pytest.raises(ValueError):
        review.add_manual_attendance(sid, mid, "video", conn=wired.conn, repo=wired.repo,
                                     audit=wired.audit, added_by="교역자")


def test_remove_manual_attendance_idempotent(wired):
    sid = _mk_service(wired.conn)
    mid = repository.create_member(wired.conn, "자모실교인")
    review.add_manual_attendance(sid, mid, "nursery", conn=wired.conn, repo=wired.repo,
                                 audit=wired.audit, added_by="교역자")
    n1 = review.remove_manual_attendance(sid, mid, conn=wired.conn, repo=wired.repo,
                                         audit=wired.audit, removed_by="교역자")
    assert n1 == 1
    assert repository.get_attendance(wired.conn, sid, mid) is None
    # 멱등: 다시 취소해도 0건·에러 없음
    n2 = review.remove_manual_attendance(sid, mid, conn=wired.conn, repo=wired.repo,
                                         audit=wired.audit, removed_by="교역자")
    assert n2 == 0
    # audit attendance_remove_manual 는 실제 삭제 1건일 때만 기록
    n = wired.conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='attendance_remove_manual' AND target=?",
        (mid,)).fetchone()[0]
    assert n == 1


def test_remove_manual_does_not_touch_video(wired):
    """★거짓확정0/경계: 수동 취소는 영상 검출 출석행을 지우지 않는다(source!=video만 삭제)."""
    sid = _mk_service(wired.conn)
    mid = repository.create_member(wired.conn, "영상검출교인")
    repository.upsert_attendance(wired.conn, sid, mid, "auto", 5, 0.6, 0.8, 1.0, 12.0)  # 영상행
    n = review.remove_manual_attendance(sid, mid, conn=wired.conn, repo=wired.repo,
                                        audit=wired.audit, removed_by="교역자")
    assert n == 0  # 영상행 미삭제
    row = repository.get_attendance(wired.conn, sid, mid)
    assert row is not None and row.status == "auto" and row.source == "video"


def test_count_same_name_attendance(wired):
    """D3 중복경고 — 같은 이름 출석행 카운트(자모실 등 수동 추가 시 경고용)."""
    sid = _mk_service(wired.conn)
    m1 = repository.create_member(wired.conn, "동명")
    repository.create_member(wired.conn, "동명")  # 동명 2번째(출석 없음)
    review.add_manual_attendance(sid, m1, "nursery", conn=wired.conn, repo=wired.repo,
                                 audit=wired.audit, added_by="교역자")
    assert repository.count_same_name_attendance(wired.conn, sid, "동명") == 1
    assert repository.count_same_name_attendance(wired.conn, sid, "없는이름") == 0
