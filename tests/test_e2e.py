"""test_e2e.py — 전구간 E2E(등록→처리→검수→출석부) + 멱등 + 철회 후 출석부.

P3 §4.2 TS-1 골든셋. 합성/소형 영상 + 소수 합성 교인으로 결정적 전구간을 검증한다
(실데이터 아님 — 재현성·로컬전용). 각 단계 상태 전이·DB 일관성·audit 무결성을 본다.

  E2E-1 전구간 — 명단/등록→동의→얼굴등록→예배+영상→처리(auto/pending/unknown)→
        검수큐→confirm/ignore→검수완료→출석부/매트릭스/엑셀. verify_chain True.
  E2E-2 멱등 재처리 — process_service 2회: unknowns 중복0·attendance 멱등·manual 보존.
  E2E-3 철회 후 출석부 — 철회 → 출석부 익명화 표시·집계 보존.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import (
    enroll_synth_member,
    grant_consent,
    write_synthetic_video,
)


def _make_service_with_video(wired, tmp_path, codes, *, interval=0.1, name="svc.mp4"):
    """합성 영상 + service 행을 만든다(코드 시퀀스대로 프레임)."""
    video = write_synthetic_video(tmp_path / name, codes, fps=10.0)
    sid = wired.repo.create_service(
        wired.conn, "2026-06-07", "주일1부", str(video), interval, "opencv_sface"
    )
    return sid


# ═════════════════════════════════════════════════════════════════════════════
# E2E-1 — 전구간 동작
# ═════════════════════════════════════════════════════════════════════════════
def test_e2e1_full_pipeline(wired, tmp_path):
    """등록→처리→검수→출석부 전구간이 한 흐름으로 성공하고 일관성·무결성을 유지한다."""
    from app.services import processing, report, review

    conn, repo = wired.conn, wired.repo

    # ── 등록(2명: 코드 2·4) + 동의 + 얼굴 ────────────────────────────────────
    m1, _ = enroll_synth_member(wired, name="테스트일", church_number="T-0001", code=2, department="1교구")
    m2, _ = enroll_synth_member(wired, name="테스트이", church_number="T-0002", code=4, department="1교구")

    # 등록 후 갤러리(active 동의)에 2명 임베딩이 로드되어야 한다.
    gallery = repo.load_gallery_enc(conn, "opencv_sface", as_of="2026-06-07T09:00:00")
    assert set(gallery.keys()) == {m1, m2}, "등록한 2명이 갤러리에 있어야 한다."

    # ── 예배 + 합성 영상(인물1 다수프레임=자동확정, 인물2 1프레임=검수대기, 코드6=unknown) ──
    sid = _make_service_with_video(wired, tmp_path, [2, 2, 2, 2, 2, 4, 6, 6])

    # 처리 전: service status='pending'.
    assert repo.get_service(conn, sid).status == "pending"

    result = processing.process_service(
        sid, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config,
    )

    # 처리 후: status='done'(A-1 상태전이).
    assert repo.get_service(conn, sid).status == "done"

    # 종합판정 분기 검증(P4 동결규칙 max>=0.363 AND count>=3):
    #   m1(코드2): 5프레임 매칭(self-compare ≈1.0) → auto.
    #   m2(코드4): 1프레임 → count<3 → pending(검수밴드).
    by_member = {c.member_id: c for c in result.summary}
    assert by_member[m1].status == "auto", f"m1 은 자동확정이어야 한다(count={by_member[m1].count})."
    assert by_member[m2].status == "pending", "m2 는 count<3 이라 검수대기여야 한다."
    # 코드6(미등록 인물) → unknown 생성.
    assert len(result.unknowns) >= 1, "미등록 인물(코드6) 검출이 unknown 으로 분기되어야 한다."

    # DB attendance 일관성(upsert 멱등 기록).
    att_m1 = repo.get_attendance(conn, sid, m1)
    assert att_m1 is not None and att_m1.status == "auto"
    att_m2 = repo.get_attendance(conn, sid, m2)
    assert att_m2 is not None and att_m2.status == "pending"

    # ── 검수 큐 구성 ─────────────────────────────────────────────────────────
    q = review.build_review_queue(
        sid, conn=conn, repo=repo, crypto=wired.crypto, engine=wired.engine, config=wired.config,
    )
    assert any(item.member_id == m2 for item in q.pending), "m2 가 검수대기 큐에 있어야 한다."
    assert len(q.unknowns) >= 1, "unknown 이 검수 큐에 있어야 한다."
    # unknown top_candidates 재계산(R-3) — 후보가 산출되었는지(갤러리 비교).
    for u in q.unknowns:
        # crop_png 는 복호 평문(표시 시점) — bytes 여야 한다(D-13: 표시 후 폐기 대상).
        assert u.crop_png is None or isinstance(u.crop_png, bytes)

    # ── 검수 액션: m2 확정(confirm) + unknown 무시(ignore) ────────────────────
    review.confirm_attendance(sid, m2, conn=conn, repo=repo, audit=wired.audit, verified_by="검수자")
    for u in q.unknowns:
        review.ignore_unknown(u.unknown_id, conn=conn, repo=repo, audit=wired.audit, verified_by="검수자")

    # m2 가 manual_confirmed 로 전이.
    assert repo.get_attendance(conn, sid, m2).status == "manual_confirmed"

    # 검수완료 술어 충족 → review_done_at 기록(pending 0 AND resolved=0 unknown 0).
    svc = repo.get_service(conn, sid)
    assert svc.review_done_at is not None, "검수 완료 후 review_done_at 이 기록되어야 한다(ADV-3/RV-3)."

    # ── 출석부/매트릭스/엑셀 산출 ─────────────────────────────────────────────
    sa = report.service_attendance(sid, conn=conn, repo=repo)
    assert sa.summary.total == 2, "출석부 행은 등록 2명(auto+manual_confirmed)."
    assert sa.summary.review_complete_ratio == 1.0, "pending 0 → 검수완료율 100%."

    mx = report.attendance_matrix("2026-06-01", "2026-06-30", conn=conn, repo=repo)
    assert len(mx.services) == 1 and len(mx.rows) == 2

    out_xlsx = tmp_path / "out" / "출석부.xlsx"
    saved = report.export_service_attendance_xlsx(sid, out_xlsx, conn=conn, repo=repo)
    assert saved.exists() and saved.stat().st_size > 0, "엑셀 출석부가 생성되어야 한다."

    # ── 전구간 후 audit 무결성 체인 True ─────────────────────────────────────
    vr = wired.audit.verify_chain(conn)
    assert vr.ok, f"전구간 후 audit 체인 무결성 실패: {vr.message}"


# ═════════════════════════════════════════════════════════════════════════════
# E2E-2 — 멱등 재처리
# ═════════════════════════════════════════════════════════════════════════════
def test_e2e2_idempotent_reprocess(wired, tmp_path):
    """process_service 2회 — unknowns 중복0·attendance 멱등·manual_* 보존(N-5)."""
    from app.services import processing, review

    conn, repo = wired.conn, wired.repo
    m1, _ = enroll_synth_member(wired, name="테스트일", church_number="T-0001", code=2)
    m2, _ = enroll_synth_member(wired, name="테스트이", church_number="T-0002", code=4)
    sid = _make_service_with_video(wired, tmp_path, [2, 2, 2, 4, 6, 6], name="idem.mp4")

    # 1차 처리.
    processing.process_service(
        sid, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config,
    )
    unknowns_1 = repo.list_unknowns(conn, sid)
    att_count_1 = len(repo.list_attendance(conn, sid))

    # m2 를 사람이 manual_confirmed 로 확정(검수 결과) — 재처리가 덮으면 안 됨.
    review.confirm_attendance(sid, m2, conn=conn, repo=repo, audit=wired.audit, verified_by="검수자")
    assert repo.get_attendance(conn, sid, m2).status == "manual_confirmed"

    # 2차 처리(동일 영상).
    processing.process_service(
        sid, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config,
    )
    unknowns_2 = repo.list_unknowns(conn, sid)
    att_count_2 = len(repo.list_attendance(conn, sid))

    # unknowns 중복 누적 0(선삭제→재삽입 — 건수 동일).
    assert len(unknowns_2) == len(unknowns_1), "재처리로 unknowns 가 중복 누적되었습니다(N-5 위배)."
    # attendance 멱등(행 수 불변 — UNIQUE 위반 0).
    assert att_count_2 == att_count_1, "재처리로 attendance 행이 중복 생성되었습니다(N-5 위배)."
    # manual_confirmed 보존(재처리가 검수 결과를 auto/pending 으로 덮지 않음).
    assert repo.get_attendance(conn, sid, m2).status == "manual_confirmed", (
        "재처리가 검수 확정(manual_confirmed)을 덮어썼습니다(N-5 보존 위배)."
    )


# ═════════════════════════════════════════════════════════════════════════════
# E2E-3 — 철회 후 출석부(익명화 표시·집계 보존)
# ═════════════════════════════════════════════════════════════════════════════
def test_e2e3_withdraw_then_attendance(wired, tmp_path):
    """철회 → 출석부에 익명화 표시('(삭제된 교인)') + 예배 총 출석 집계 보존(D-11/N-3)."""
    from app.services import processing, report

    conn, repo = wired.conn, wired.repo
    m1, _ = enroll_synth_member(wired, name="테스트일", church_number="T-0001", code=2)
    m2, _ = enroll_synth_member(wired, name="테스트이", church_number="T-0002", code=4)
    sid = _make_service_with_video(wired, tmp_path, [2, 2, 2, 4, 4, 4], name="wd.mp4")

    processing.process_service(
        sid, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config,
    )
    sa_before = report.service_attendance(sid, conn=conn, repo=repo)
    total_before = sa_before.summary.total
    assert total_before == 2

    # m1 철회 → attendance.member_id SET NULL(익명화).
    repo.withdraw_member(conn, m1, audit_user="운영자", audit=wired.audit)

    sa_after = report.service_attendance(sid, conn=conn, repo=repo)
    # 집계(총 출석 행 수)는 보존(익명 행도 행으로 남음).
    assert sa_after.summary.total == total_before, "철회 후 출석 집계가 줄었습니다(이력 보존 위배)."
    # 익명화 행이 '(삭제된 교인)' 으로 표시되고 anonymized 카운트 1 이상.
    assert sa_after.summary.anonymized >= 1, "철회 후 익명화(member_id NULL) 행이 집계되어야 한다."
    anon_rows = [r for r in sa_after.rows if r.is_anonymized]
    assert anon_rows and anon_rows[0].name == "(삭제된 교인)", "익명화 행 표시 이름이 달라요."
    # m1 의 신원(실명·교번)은 출석부에서 사라져야 한다.
    assert all(r.church_number != "T-0001" for r in sa_after.rows), "철회 교인 교번이 출석부에 잔존."
