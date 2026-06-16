"""test_discovery.py — P-D discovery(군집 자동등록) 분기 통합 검증.

process_service 의 discovery=True 경로(P6 §5.2)를 결정적 스텁 엔진·합성 영상으로
검증한다. 로컬 전용·레포 무오염(tmp_path)·결정적(픽셀코드 임베딩).

  D-1 회귀(discovery=False): 잠정 갤러리/창설 분기가 일절 발화하지 않고 현행 I5 와
        동일 동작(미매칭 → unknown 직행, person_faces 0, new_persons 빈).
  D-2 창설: 미등록 새 얼굴(≥MIN_CLUSTER_SIZE 프레임) → 잠정 인물 창설(members
        is_provisional=1·person_faces·창설 출석 auto).
  D-3 cross-week pending 강제: 1주차 창설된 잠정 인물이 2주차 영상에서 매칭되면 그
        출석은 pending(auto 아님). 같은 영상의 정식 교인은 auto.
  D-4 창설 출석 = auto(자기 영상 군집 — 타인 오확정 위험 0).
  D-5 멱등 재처리(discovery 가드): status='done' 이면 신규 창설 0(우발적 재호출).
  D-6 평문 비영속(D-13): ProcessResult 에 평문 crop/임베딩 미노출. person_faces·
        unknowns 의 BLOB 은 암호문(평문 PNG 매직넘버 부재).
"""

from __future__ import annotations

import pytest

from tests.conftest import (
    enroll_synth_member,
    write_synthetic_video,
)


def _make_service(wired, tmp_path, codes, *, date="2026-06-07", interval=0.1, name="svc.mp4"):
    video = write_synthetic_video(tmp_path / name, codes, fps=10.0)
    return wired.repo.create_service(
        wired.conn, date, "주일1부", str(video), interval, "opencv_sface"
    )


# ═════════════════════════════════════════════════════════════════════════════
# D-1 — discovery=False 회귀(현행 I5 동일 — 군집 분기 0)
# ═════════════════════════════════════════════════════════════════════════════
def test_discovery_off_regression(wired, tmp_path):
    """discovery=False: 미등록 얼굴은 unknown 직행, 잠정 인물 창설 0(회귀 보존)."""
    from app.services import processing

    conn, repo = wired.conn, wired.repo
    m1, _ = enroll_synth_member(wired, name="정식일", church_number="T-0001", code=2)
    # 코드6(미등록) 다수 프레임 — discovery=False 면 군집 안 하고 전부 unknown.
    sid = _make_service(wired, tmp_path, [2, 2, 2, 6, 6, 6, 6], name="off.mp4")

    result = processing.process_service(
        sid, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config,
        discovery=False,
    )

    assert result.provisional_created == 0, "discovery=False 인데 잠정 인물이 창설됨."
    assert result.new_persons == (), "discovery=False 인데 new_persons 비어있지 않음."
    # 잠정 인물(members.is_provisional=1) 0행.
    assert repo.list_provisional_members(conn) == [], "discovery=False 인데 잠정 인물 행 존재."
    # 미등록 코드6 검출이 unknown 으로 분기.
    assert len(result.unknowns) >= 1, "미등록 얼굴이 unknown 으로 분기되어야 한다."
    # person_faces 0행.
    n = conn.execute("SELECT COUNT(*) FROM person_faces").fetchone()[0]
    assert n == 0, "discovery=False 인데 person_faces 가 생성됨."


# ═════════════════════════════════════════════════════════════════════════════
# D-2/D-4 — discovery=True 창설(잠정 인물 + person_faces + 창설 출석 auto)
# ═════════════════════════════════════════════════════════════════════════════
def test_discovery_creates_provisional_person(wired, tmp_path, monkeypatch):
    """미등록 새 얼굴(≥3프레임) → 잠정 인물 창설 + person_faces + 창설 출석 auto.

    **레거시 모드 고정**(CREATION_AUTO_GATE_ENABLED=False): 창설 메커니즘(인물·exemplar·
    대표·창설 출석 auto)의 byte-identical 회귀. 보수모드(기본 True)는 아래 별도 테스트.
    """
    from app.services import processing

    # CCP-1 게이트를 끈다 — 이 테스트는 레거시 창설-auto 경로의 회귀.
    monkeypatch.setattr(wired.config, "CREATION_AUTO_GATE_ENABLED", False)

    conn, repo = wired.conn, wired.repo
    m1, _ = enroll_synth_member(wired, name="정식일", church_number="T-0001", code=2)
    # 코드7(미등록) 5프레임 → 군집 승격(MIN_CLUSTER_SIZE=3 충족). 코드2 정식 3프레임.
    sid = _make_service(wired, tmp_path, [2, 2, 2, 7, 7, 7, 7, 7], name="create.mp4")

    result = processing.process_service(
        sid, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config,
        discovery=True,
    )

    # 잠정 인물 1명 창설.
    assert result.provisional_created == 1, f"잠정 인물 창설 수 이상: {result.provisional_created}"
    np_summary = result.new_persons[0]
    assert np_summary.detection_count >= 3, "창설 군집은 MIN_CLUSTER_SIZE 이상이어야 한다."
    assert np_summary.label.startswith("미확인-"), "자동 라벨 형식 위배."

    new_id = np_summary.member_id
    member = repo.get_member(conn, new_id)
    assert member is not None and member.is_provisional == 1, "창설 인물이 잠정(is_provisional=1) 이어야 한다."
    assert member.name == np_summary.label, "members.name 이 자동 라벨과 일치해야 한다."

    # person_faces 저장 + 대표 1건.
    faces = repo.list_person_faces(conn, new_id)
    assert len(faces) >= 1, "exemplar(person_faces) 가 저장되어야 한다."
    rep = repo.get_representative_face(conn, new_id)
    assert rep is not None, "대표 얼굴(is_representative=1)이 지정되어야 한다."
    n_rep = conn.execute(
        "SELECT COUNT(*) FROM person_faces WHERE member_id=? AND is_representative=1", (new_id,)
    ).fetchone()[0]
    assert n_rep == 1, "대표는 인물당 정확히 1건이어야 한다."

    # 창설 출석 = auto(자기 영상 군집).
    att = repo.get_attendance(conn, sid, new_id)
    assert att is not None and att.status == "auto", "창설 출석은 auto 여야 한다(자기 영상 군집)."

    # 정식 교인 m1 은 정상 auto(count>=3·동일인 ≈1.0).
    att_m1 = repo.get_attendance(conn, sid, m1)
    assert att_m1 is not None and att_m1.status == "auto", "정식 교인은 auto 여야 한다."

    # audit person_create 1행(target=None).
    vr = wired.audit.verify_chain(conn)
    assert vr.ok, f"audit 체인 무결성 실패: {vr.message}"
    rows = conn.execute(
        "SELECT action, target FROM audit_log WHERE action='person_create'"
    ).fetchall()
    assert len(rows) == 1 and rows[0][1] is None, "person_create 회차 요약 1행(target=None) 이어야 한다."


def test_creation_auto_gate_conservative(wired, tmp_path, monkeypatch):
    """CCP-1 보수모드(기본 True): 창설 출석 = **pending**(auto 아님). 정식은 auto 불변.

    무게이트 창설-auto(REVIEW C-1)를 제거 → 교역자 1회 확인으로 회수. 생체·벡터는
    무변경(ADD-only) — person_faces 는 그대로 저장되고 status 만 pending.
    """
    from app.services import processing

    monkeypatch.setattr(wired.config, "CREATION_AUTO_GATE_ENABLED", True)
    conn, repo = wired.conn, wired.repo
    m1, _ = enroll_synth_member(wired, name="정식일", church_number="T-0001", code=2)
    sid = _make_service(wired, tmp_path, [2, 2, 2, 7, 7, 7, 7, 7], name="gate.mp4")

    result = processing.process_service(
        sid, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config,
        discovery=True,
    )

    assert result.provisional_created == 1, "보수모드에서도 창설 자체는 일어난다."
    new_id = result.new_persons[0].member_id
    # 생체(person_faces)는 무변경 — 저장됨.
    assert len(repo.list_person_faces(conn, new_id)) >= 1, "보수모드도 exemplar 저장(ADD-only)."
    # 창설 출석 = pending(보수모드 게이트).
    att = repo.get_attendance(conn, sid, new_id)
    assert att is not None and att.status == "pending", "보수모드 창설 출석은 pending 이어야 한다."
    # 정식 교인은 여전히 auto(게이트는 잠정 창설 전용 — 정식 무접촉).
    att_m1 = repo.get_attendance(conn, sid, m1)
    assert att_m1 is not None and att_m1.status == "auto", "정식 교인은 게이트와 무관하게 auto."


# ═════════════════════════════════════════════════════════════════════════════
# D-3 — cross-week 매칭 pending 강제(잠정 인물은 auto 아님 / 정식은 auto)
# ═════════════════════════════════════════════════════════════════════════════
def test_discovery_crossweek_pending_demote(wired, tmp_path):
    """1주차 창설 잠정 인물이 2주차에서 매칭되면 pending(auto 강등). 정식은 auto."""
    from app.services import processing

    conn, repo = wired.conn, wired.repo
    m1, _ = enroll_synth_member(wired, name="정식일", church_number="T-0001", code=2)

    # 1주차: 코드8(미등록) 5프레임 → 잠정 인물 창설.
    sid1 = _make_service(wired, tmp_path, [8, 8, 8, 8, 8], date="2026-06-07", name="w1.mp4")
    r1 = processing.process_service(
        sid1, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )
    assert r1.provisional_created == 1
    prov_id = r1.new_persons[0].member_id

    # 2주차: 코드8(잠정 인물 재출석) 4프레임 + 코드2(정식) 3프레임.
    sid2 = _make_service(wired, tmp_path, [8, 8, 8, 8, 2, 2, 2], date="2026-06-14", name="w2.mp4")
    r2 = processing.process_service(
        sid2, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )

    # 잠정 인물은 2주차에 매칭 → 출석 pending 강제(auto 아님).
    att_prov = repo.get_attendance(conn, sid2, prov_id)
    assert att_prov is not None, "잠정 인물의 2주차 출석이 기록되어야 한다."
    assert att_prov.status == "pending", (
        f"잠정 인물 cross-week 매칭은 pending 강제여야 한다(현재 {att_prov.status})."
    )
    # 정식 교인은 동일 영상에서 auto.
    att_m1 = repo.get_attendance(conn, sid2, m1)
    assert att_m1 is not None and att_m1.status == "auto", "정식 교인은 auto 여야 한다."
    # 2주차에 같은 인물(코드8)이 재창설되지 않았다(매칭으로 흡수).
    assert r2.provisional_created == 0, "재출석 인물은 매칭으로 흡수되어 재창설 0 이어야 한다."

    # cross-week 매칭은 생체/대표 불변 — person_faces 행수가 1주차 exemplar 수와 동일.
    n_faces = conn.execute(
        "SELECT COUNT(*) FROM person_faces WHERE member_id=?", (prov_id,)
    ).fetchone()[0]
    assert n_faces == r1.new_persons[0].exemplar_count, (
        "cross-week 매칭이 person_faces 를 변경하면 안 된다(생체 불변)."
    )


# ═════════════════════════════════════════════════════════════════════════════
# D-5 — 멱등 재처리(discovery 가드 — status=done 이면 신규 창설 0)
# ═════════════════════════════════════════════════════════════════════════════
def test_discovery_guard_idempotent_reprocess(wired, tmp_path):
    """같은 service 재처리(status=done): discovery 가드로 신규 창설 0(멱등 N-5)."""
    from app.services import processing

    conn, repo = wired.conn, wired.repo
    sid = _make_service(wired, tmp_path, [9, 9, 9, 9, 9], name="idem.mp4")

    r1 = processing.process_service(
        sid, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )
    assert r1.provisional_created == 1, "1차에 잠정 인물 1명 창설."
    prov_count_1 = len(repo.list_provisional_members(conn))

    # 2차 재처리(status 리셋 없이 — done 유지). 가드 발동 → 신규 창설 0.
    assert repo.get_service(conn, sid).status == "done"
    r2 = processing.process_service(
        sid, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )
    assert r2.provisional_created == 0, "discovery 가드로 재처리 신규 창설은 0 이어야 한다."
    prov_count_2 = len(repo.list_provisional_members(conn))
    assert prov_count_2 == prov_count_1, "재처리로 잠정 인물이 증가하면 안 된다(N-5 위배)."


# ═════════════════════════════════════════════════════════════════════════════
# D-6 — 평문 비영속(D-13): 결과·DB BLOB 평문 미노출
# ═════════════════════════════════════════════════════════════════════════════
def test_discovery_no_plaintext_persistence(wired, tmp_path):
    """ProcessResult·person_faces·unknowns 에 평문 crop/임베딩이 노출되지 않는다(D-13)."""
    from app.services import processing

    conn, repo = wired.conn, wired.repo
    sid = _make_service(wired, tmp_path, [5, 5, 5, 5, 5, 6, 6], name="np.mp4")

    result = processing.process_service(
        sid, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )

    # ProcessResult 자료구조에 평문 crop/embedding 필드가 없다(비식별 요약만).
    for npn in result.new_persons:
        assert not hasattr(npn, "crop_png") and not hasattr(npn, "embedding"), (
            "new_persons 에 평문 생체가 노출되면 안 된다(D-13)."
        )

    # person_faces·unknowns 의 BLOB 은 암호문(FRA1 헤더) — 평문 PNG 매직넘버(\x89PNG) 부재.
    PNG_MAGIC = b"\x89PNG"
    for (blob,) in conn.execute("SELECT crop_enc FROM person_faces WHERE crop_enc IS NOT NULL"):
        b = bytes(blob)
        assert not b.startswith(PNG_MAGIC), "person_faces.crop_enc 가 평문 PNG 다(D-13 위배)."
        assert b[:4] == b"FRA1", "person_faces.crop_enc 가 암호문(FRA1) 이 아니다."
    for (blob,) in conn.execute("SELECT crop_enc FROM unknowns WHERE crop_enc IS NOT NULL"):
        b = bytes(blob)
        assert not b.startswith(PNG_MAGIC), "unknowns.crop_enc 가 평문 PNG 다(D-13 위배)."
    for (blob,) in conn.execute("SELECT vector_enc FROM person_faces"):
        assert bytes(blob)[:4] == b"FRA1", "person_faces.vector_enc 가 암호문(FRA1) 이 아니다."


# ═════════════════════════════════════════════════════════════════════════════
# D-7 — prod 모드(CONSENT_ENFORCEMENT=True): 창설 시 보존상한 설정(게이트 충족)
# ═════════════════════════════════════════════════════════════════════════════
def test_discovery_prod_sets_expiry(wired, tmp_path, monkeypatch):
    """prod 모드: 창설 잠정 인물에 provisional_expires_at 이 설정된다(상한 없는 prod
    생체 창설 차단 게이트 충족 — §6.2). cross-week 매칭은 상한을 rolling 연장한다."""
    from app.services import processing

    conn, repo = wired.conn, wired.repo
    monkeypatch.setattr(wired.config, "CONSENT_ENFORCEMENT", True, raising=False)

    sid1 = _make_service(wired, tmp_path, [3, 3, 3, 3, 3], date="2026-06-07", name="prod1.mp4")
    r1 = processing.process_service(
        sid1, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )
    assert r1.provisional_created == 1, "prod 모드에서도 창설은 정상 동작해야 한다."
    prov_id = r1.new_persons[0].member_id
    member = repo.get_member(conn, prov_id)
    assert member.provisional_expires_at is not None, (
        "prod 모드 창설 인물은 보존상한(provisional_expires_at)이 설정되어야 한다(D-13 게이트)."
    )
    exp1 = member.provisional_expires_at

    # cross-week 재출석 → touch_person_seen 으로 상한 rolling 연장(나중 날짜).
    sid2 = _make_service(wired, tmp_path, [3, 3, 3, 3], date="2026-06-14", name="prod2.mp4")
    processing.process_service(
        sid2, conn=conn, repo=repo, engine=wired.engine,
        crypto=wired.crypto, audit=wired.audit, config=wired.config, discovery=True,
    )
    member2 = repo.get_member(conn, prov_id)
    # 처리시각 기준 상한이므로 2주차 처리 시각이 1주차보다 늦으면 연장됨(>=).
    assert member2.provisional_expires_at >= exp1, "cross-week 매칭이 보존상한을 연장해야 한다(rolling)."
