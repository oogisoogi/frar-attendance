"""test_estimate_repupdate.py — 박사 결정 2026-06-12 ①(iii)+③ 검증.

  M-1 스키마 v3: 신규 DB user_version=3 + services 추정 컬럼 존재(마이그레이션 멱등).
  E-1 추정 총원: process_service(discovery) 끝에 estimated_persons 가 services 에
        기록되고, 스텁 영상의 '구별 인물 수'와 일치한다. 인물·생체 테이블 무오염.
  E-2 비활성: COUNT_ESTIMATE_ENABLED=False 면 추정 미산정(스칼라 NULL).
  R-1 대표 사진 개선(D-19): 1주차 흐릿(저품질) 창설 → 2주차 같은 인물 선명(고품질)
        매칭 → 대표 행의 crop_enc·quality 만 교체, vector_enc·행 수 불변,
        audit 'person_rep_update' 1행.
  R-2 히스테리시스: 품질 이득 < REP_UPDATE_MIN_GAIN 이면 교체 0(왕복 차단).
"""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from tests.conftest import person_frame, write_synthetic_video


def _make_service(wired, tmp_path, codes, *, date="2026-06-07", name="svc.mp4", fps=10.0):
    video = write_synthetic_video(tmp_path / name, codes, fps=fps)
    return wired.repo.create_service(
        wired.conn, date, "주일1부", str(video), 0.1, "opencv_sface"
    )


def _write_noisy_video(path, codes, *, fps=10.0, size=160, noise_amp=60):
    """선명(고주파 노이즈 = Laplacian 분산 큼) 합성 영상 — 인물코드는 blue median 보존.

    노이즈는 0 평균 대칭이라 중앙값(median)이 거의 불변 → _frame_person_code 안전.
    """
    rng = np.random.RandomState(42)
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    vw = cv2.VideoWriter(str(path), fourcc, fps, (size, size))
    assert vw.isOpened()
    for code in codes:
        frame = person_frame(code, size).astype(np.int16)
        noise = rng.randint(-noise_amp, noise_amp + 1, frame.shape, dtype=np.int16)
        noisy = np.clip(frame + noise, 0, 255).astype(np.uint8)
        vw.write(noisy)
    vw.release()
    return path


# ═════════════════════════════════════════════════════════════════════════════
# M-1 — 스키마 v3
# ═════════════════════════════════════════════════════════════════════════════
def test_schema_v3_columns(wired):
    """신규 DB 는 v3 — services 추정 컬럼 2건 존재."""
    ver = wired.conn.execute("PRAGMA user_version").fetchone()[0]
    assert ver >= 3, f"user_version 이 3 이상이어야 한다(현재 {ver})."  # v4(R3) 이후 상향
    cols = {r[1] for r in wired.conn.execute("PRAGMA table_info(services)")}
    assert {"estimated_persons", "estimated_at"} <= cols


# ═════════════════════════════════════════════════════════════════════════════
# E-1 — 추정 총원 기록(카운트 전용·DB 오염 0)
# ═════════════════════════════════════════════════════════════════════════════
def test_estimate_recorded_and_clean(wired, tmp_path, monkeypatch):
    """추정 총원이 services 에 기록되고 스텁 '구별 인물 수'와 일치·생체 무오염."""
    from app.services import processing

    conn, repo = wired.conn, wired.repo
    monkeypatch.setattr(wired.config, "COUNT_ESTIMATE_ENABLED", True, raising=False)
    monkeypatch.setattr(wired.config, "ESTIMATE_INTERVAL_SEC", 0.1, raising=False)
    # 스텁 영상: 코드 2(5f)·3(4f)·4(2f) — 구별 인물 3(추정은 싱글톤도 센다).
    #   주의: 코드는 ≤8 만 사용(blue=code*25 가 255 클리핑되면 인물코드가 뭉개진다).
    sid = _make_service(wired, tmp_path, [2] * 5 + [3] * 4 + [4] * 2, name="est.mp4")

    result = processing.process_service(
        sid, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )

    est = repo.get_service_estimate(conn, sid)
    assert est is not None, "추정 총원이 services 에 기록되어야 한다."
    assert est[0] == 3, f"구별 인물 3명이어야 한다(현재 {est[0]})."
    assert result.estimated_persons == 3
    # 카운트 전용 — 추정이 인물·생체를 만들지 않는다(창설은 strict 게이트 산물뿐:
    # 코드 2·3 만 MIN_CLUSTER_SIZE=3 충족, 4(2프레임)는 인물 아님).
    assert result.provisional_created == 2, "strict 창설은 코드 2·3 두 명뿐이어야 한다(4는 2프레임 미달)."


def test_estimate_disabled_no_write(wired, tmp_path, monkeypatch):
    """COUNT_ESTIMATE_ENABLED=False — 추정 미산정(NULL)."""
    from app.services import processing

    monkeypatch.setattr(wired.config, "COUNT_ESTIMATE_ENABLED", False, raising=False)
    sid = _make_service(wired, tmp_path, [7] * 4, name="noest.mp4")
    result = processing.process_service(
        sid, conn=wired.conn, repo=wired.repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )
    assert result.estimated_persons is None
    assert wired.repo.get_service_estimate(wired.conn, sid) is None


# ═════════════════════════════════════════════════════════════════════════════
# R-1 — 대표 사진 개선(D-19): 선명 캡쳐로 crop 만 교체·벡터/행수 불변·audit
# ═════════════════════════════════════════════════════════════════════════════
def test_rep_photo_upgrade_on_sharper_capture(wired, tmp_path, monkeypatch):
    from app.services import processing

    conn, repo = wired.conn, wired.repo
    monkeypatch.setattr(wired.config, "COUNT_ESTIMATE_ENABLED", False, raising=False)

    # 1주차: 흐릿(무노이즈 — Laplacian≈0) 코드5 5프레임 → 잠정 창설(저품질 대표).
    sid1 = _make_service(wired, tmp_path, [5] * 5, date="2026-06-07", name="w1.mp4")
    r1 = processing.process_service(
        sid1, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )
    assert r1.provisional_created == 1
    mid = r1.new_persons[0].member_id
    rep_before = repo.get_representative_face(conn, mid)
    faces_before = conn.execute(
        "SELECT COUNT(*) FROM person_faces WHERE member_id=?", (mid,)
    ).fetchone()[0]
    crop_before = bytes(rep_before.crop_enc)
    vec_before = bytes(rep_before.vector_enc)
    q_before = float(rep_before.quality)

    # 2주차: 같은 인물(코드5) **선명**(노이즈 — Laplacian 큼) 4프레임 → 확실 매칭.
    video2 = _write_noisy_video(tmp_path / "w2.mp4", [5] * 4)
    sid2 = repo.create_service(conn, "2026-06-14", "주일1부", str(video2), 0.1, "opencv_sface")
    r2 = processing.process_service(
        sid2, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )
    assert r2.provisional_created == 0, "재출석은 매칭 흡수(재창설 0)."
    assert r2.rep_photo_updates == 1, "선명 캡쳐로 대표 사진 1건이 개선되어야 한다(D-19)."

    rep_after = repo.get_representative_face(conn, mid)
    faces_after = conn.execute(
        "SELECT COUNT(*) FROM person_faces WHERE member_id=?", (mid,)
    ).fetchone()[0]
    assert rep_after.id == rep_before.id, "대표 행 자체는 동일(제자리 교체)."
    assert bytes(rep_after.crop_enc) != crop_before, "crop_enc 가 교체되어야 한다."
    assert bytes(rep_after.vector_enc) == vec_before, "vector_enc 는 불변(매칭 갤러리 drift 0)."
    assert float(rep_after.quality) > q_before + 0.04, "quality 가 히스테리시스 이상 상승."
    assert faces_after == faces_before, "행 수 불변(exemplar 성장 0 — §3.5)."

    # audit 'person_rep_update' 1행(가명 target) + 체인 무결.
    rows = conn.execute(
        "SELECT target FROM audit_log WHERE action='person_rep_update'"
    ).fetchall()
    assert len(rows) == 1 and int(rows[0][0]) == mid
    assert wired.audit.verify_chain(conn).ok


def test_rep_photo_no_update_without_gain(wired, tmp_path, monkeypatch):
    """R-2 — 같은 품질(흐릿→흐릿) 재출석은 교체 0(히스테리시스)."""
    from app.services import processing

    conn, repo = wired.conn, wired.repo
    monkeypatch.setattr(wired.config, "COUNT_ESTIMATE_ENABLED", False, raising=False)

    sid1 = _make_service(wired, tmp_path, [6] * 5, date="2026-06-07", name="g1.mp4")
    r1 = processing.process_service(
        sid1, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )
    mid = r1.new_persons[0].member_id
    crop_before = bytes(repo.get_representative_face(conn, mid).crop_enc)

    sid2 = _make_service(wired, tmp_path, [6] * 4, date="2026-06-14", name="g2.mp4")
    r2 = processing.process_service(
        sid2, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )
    assert r2.rep_photo_updates == 0, "품질 이득 없으면 교체하지 않는다(왕복 차단)."
    assert bytes(repo.get_representative_face(conn, mid).crop_enc) == crop_before
    n = conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='person_rep_update'"
    ).fetchone()[0]
    assert n == 0
