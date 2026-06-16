"""test_roster_html.py — 교적 시스템 HTML(.xls) 어댑터 + 매핑A 회귀(v5).

**합성 픽스처(항상 실행·PII 0)**: tests/fixtures/roster_synthetic.xls 로 파서
함정 6종을 고정한다 — 내부공백 이름·복합직분 원문보존·빈괄호 직분 None·'성도'
보존·목회자(교구 fallback)·빈 선교회 None. + 멱등 재import(created→updated).

(실데이터 골든·거짓확정 0 게이트는 도입 교회의 로컬 환경에서 실 명단으로 수행한다.)
"""

from __future__ import annotations

from pathlib import Path

from app.db import repository
from app.services import enrollment

_ROOT = Path(__file__).resolve().parent.parent
_FIXTURE = _ROOT / "tests" / "fixtures" / "roster_synthetic.xls"


# ═════════════════════════════════════════════════════════════════════════════
# 1. 합성 픽스처 — 파서 함정 6종(항상 실행·PII 0)
# ═════════════════════════════════════════════════════════════════════════════
def _parse_fixture():
    return enrollment.parse_roster_html(
        _FIXTURE.read_text(encoding="utf-8"), dept_hint="테스트교구"
    )


def test_fixture_count_and_distinct_names():
    ms = _parse_fixture()
    assert len(ms) == 6
    names = [m.name for m in ms]
    assert len(set(names)) == 6  # 동명 0


def test_fixture_internal_space_name_preserved():
    """내부 공백 이름('사 아')이 태그분할로 파손되지 않는다(onclick span 추출)."""
    ms = _parse_fixture()
    by = {m.name: m for m in ms}
    assert "사 아" in by  # 공백 보존
    assert by["사 아"].title_raw == "집사"
    assert by["사 아"].gender == "남"


def test_fixture_title_raw_preserved_and_blank_rules():
    ms = {m.name: m for m in _parse_fixture()}
    assert ms["가나다"].title_raw == "안수집사"
    assert ms["라마바"].title_raw == "권사 시무권사"  # 복합 직분 원문 보존
    assert ms["목양자"].title_raw == "목사 부목사"
    assert ms["자차카"].title_raw is None  # 빈 괄호 () → None
    assert ms["타파하"].title_raw == "성도"  # '성도'는 저장은 원문(표시 생략은 상위)


def test_fixture_mission_group_blank_is_none():
    ms = {m.name: m for m in _parse_fixture()}
    assert ms["가나다"].mission_group == "1남선교회"
    assert ms["자차카"].mission_group == "3여전도회"
    assert ms["라마바"].mission_group is None  # 빈 선교회 → None
    assert ms["타파하"].mission_group is None


def test_fixture_department_pattern_and_fallback():
    ms = {m.name: m for m in _parse_fixture()}
    assert ms["가나다"].department == "가람교구"  # N교구(이름) 패턴
    assert ms["사 아"].department == "나래교구"
    assert ms["목양자"].department == "테스트교구"  # '장년 > 목회자' → dept_hint fallback


def test_fixture_district_last_segment():
    ms = {m.name: m for m in _parse_fixture()}
    assert ms["가나다"].district == "1-01"
    assert ms["라마바"].district == "1-02"
    assert ms["목양자"].district == "목회자"


def test_fixture_no_nbsp_anywhere():
    for m in _parse_fixture():
        for v in (m.name, m.title_raw, m.department, m.district, m.mission_group, m.raw_mokjang):
            if v is not None:
                assert "\xa0" not in v, f"NBSP 잔존: {v!r}"


def test_fixture_import_creates_then_idempotent(tmp_db):
    """fresh DB import = 6 created·church_number=교적id → 재import(교적id 매칭) = 0 created·6 updated."""
    r1 = enrollment.import_members_from_roster_html(
        _FIXTURE, conn=tmp_db, repo=repository, department_hint="테스트교구"
    )
    assert r1.created == 6 and r1.updated == 0
    members = repository.list_members(tmp_db)
    assert len(members) == 6
    # church_number = 교적 id(안정 키 101~106) — 번호 순번(1~6) 아님
    cns = {m.church_number for m in members}
    assert cns == {"101", "102", "103", "104", "105", "106"}
    # 메타 적재 확인
    by = {m.name: m for m in members}
    assert by["라마바"].mission_group is None and by["라마바"].title_raw == "권사 시무권사"
    assert by["가나다"].department == "가람교구" and by["가나다"].church_number == "101"

    # 재import = 멱등(교적id 매칭·신규 0·갱신 6·총원 불변·중복 0)
    r2 = enrollment.import_members_from_roster_html(
        _FIXTURE, conn=tmp_db, repo=repository, department_hint="테스트교구"
    )
    assert r2.created == 0 and r2.updated == 6
    assert len(repository.list_members(tmp_db)) == 6


def test_fixture_parses_jeokjeok_id_and_photo_url(tmp_db):
    """교적 id(onclick) + 사진 URL(DisplayImage 템플릿 + 교적id) 추출."""
    ms = {m.name: m for m in _parse_fixture()}
    assert ms["가나다"].jeokjeok_id == "101"
    assert ms["가나다"].photo_url == "https://example.invalid/Handler/DisplayImage.ashx?id=101"
    assert ms["목양자"].jeokjeok_id == "106"
    assert ms["사 아"].jeokjeok_id == "103"  # 내부공백 이름도 id 정확
    # 교적 id 고유
    ids = [m.jeokjeok_id for m in _parse_fixture()]
    assert len(set(ids)) == 6 and all(ids)


def test_fixture_dry_run_writes_nothing(tmp_db):
    r = enrollment.import_members_from_roster_html(
        _FIXTURE, conn=tmp_db, repo=repository, department_hint="테스트교구", dry_run=True
    )
    assert r.created == 6
    assert len(repository.list_members(tmp_db)) == 0  # 미리보기 — 쓰기 0


def test_number_cell_never_becomes_church_number(tmp_db):
    """교적 시스템 '번호'(비영속 순번)가 church_number 로 새지 않는다 — church_number=교적id 채택.

    번호 셀(1~6)이 아니라 교적 id(101~106)가 church_number 가 되어야 한다(레거시 트랩 차단).
    """
    enrollment.import_members_from_roster_html(
        _FIXTURE, conn=tmp_db, repo=repository, department_hint="테스트교구"
    )
    cns = {m.church_number for m in repository.list_members(tmp_db)}
    assert cns == {"101", "102", "103", "104", "105", "106"}  # 교적 id
    assert cns.isdisjoint({"1", "2", "3", "4", "5", "6"})  # 번호 순번 아님
