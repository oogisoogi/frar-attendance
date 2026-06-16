"""report.py — 출석 집계·조회 데이터 레이어 + 기본 엑셀 export (I8, 운영 모듈).

이 모듈은 frar 의 "출석 기록·출력"(FR-5) 절반이다. 처리(I5)·검수(I6)가 채운
attendance/services/members 를 **읽기 전용으로 집계**해 ① 대시보드(I9)가 소비할
구조화된 조회결과(frozen dataclass)와 ② 합리적 기본 양식의 엑셀(xlsx) export 를
제공한다.

운영자 재설계 지침(I8 방향):
  · 출석부를 **대시보드 형태**로 격상(원 requirements 는 대시보드 v2 였으나 운영자
    지침이 상위 → v1). 따라서 I8 의 핵심은 *엑셀 최종양식을 잠그는 것*이 아니라,
    대시보드(I9)와 후일 export 가 공용으로 소비하는 **출석 집계·조회 함수 레이어**다.
  · 엑셀 export 는 **합리적 기본 양식**일 뿐 *최종 양식이 아니다* — 개발 완료 후
    운영자가 대시보드를 검토하여 최종 출석부 엑셀 양식을 지정한다(아래 export 함수
    docstring 의 "운영자 검토 후 정련 대상" 명기 참조). 그러니 양식을 경직되게 잠그지
    않고, 데이터 레이어가 어떤 양식이든 채울 수 있게 둔다.

설계 경계(중요 — 이 모듈이 *직접* 하지 않는 것):
  · DB 접근은 가능한 한 **repo**(app.db.repository 함수형)로 한다(SQL 단일 경계 — I4).
    예외: repository 에 **cross-service/날짜범위 조회 헬퍼가 없고**(repository 수정은
    금지) 대시보드는 기간 격자·통계를 필요로 하므로, report 내부에서 conn 으로 직접
    **읽기 전용 SELECT** 를 실행한다(processing/review 가 한 패턴과 동일 — 파라미터
    바인딩으로 인젝션 0, 부서/구역도 바인딩, 식별자 동적삽입 0). 쓰기는 하지 않는다.
  · 암복호를 하지 않는다 — 출석부는 **텍스트·표만** 다룬다(이름·교번·점수·상태).
  · **얼굴 이미지/crop 을 다루지 않는다(D-13 횡단·절대원칙 5).** 리포트 산출물에
    얼굴 이미지를 평문으로 담지 않는다 — imdecode/imencode/crop 취급 0. 출석부는
    실명·점수·상태 같은 텍스트 셀만 담는다(출석부 자체는 교회 내부 문서이므로 실명
    포함 — FR-5.3. audit 만 가명, 본 모듈은 audit 가 아니다).

member_id NULL(철회 익명화 — D-11/N-3) 처리:
  attendance.member_id 는 동의 철회 시 SET NULL 로 익명화된다(출석 통계는 보존, 신원만
  제거). 본 모듈은 이 행을 **버리지 않고 집계에는 포함**하되(예배 총 출석 수는 보존),
  교인별 명단/격자/이력에는 이름을 '(삭제된 교인)' 으로 표시한다. 즉 *집계 수치는
  보존, 신원은 익명* 이라는 D-11 의 의도를 그대로 따른다. 단 부서/구역 필터가 걸린
  경우 익명 행은 member 조인이 불가하므로 해당 필터 결과에서는 제외된다(부서 미상).

검수완료율(A-1) 정의:
  검수완료율 = (전체 출석행 − pending 출석행) / 전체 출석행. pending(검수대기)이 0 이
  되어야 100%(=검수완료)다. 이는 services.status 의 A-1 상태분리(processing/done)와
  결을 같이하는 *출석 단위* 진척률이다(FR-5.4 잠정 표시의 정량판). 전체 0 이면 1.0
  (검수할 것이 없으면 완료로 본다).

로컬 전용(절대원칙 1): 네트워크 호출 0. 출석·명단 외부 전송 0.
자유 라이선스만(절대원칙 2): pandas·numpy·openpyxl·표준만(전부 확정 스택 — 신규 0).
Mac+Win(절대원칙 3·4): pathlib·표준만, 경로 하드코딩 0, fcntl 0. 한글 경로·한글
  출력 안전 — xlsx 쓰기는 openpyxl(인코딩 무관). 콘솔 로그는 ASCII 마커만 사용해
  Windows 한글 콘솔(cp949) 크래시를 피한다(PB-3 — 파일 저장을 먼저, 콘솔은 ASCII).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

# ─────────────────────────────────────────────────────────────────────────────
# 상태 라벨(FR-5.2 4종) — 한국어 표시용 헬퍼.
# auto='자동확정' · pending='검수대기' · manual_confirmed='확정' · manual_rejected='제외'.
# 출석부/대시보드/엑셀 모두 이 라벨을 단일 출처로 쓴다(표기 일관 — 절대 기준 2).
# ─────────────────────────────────────────────────────────────────────────────
_STATUS_LABELS = {
    "auto": "자동확정",
    "pending": "검수대기",
    "manual_confirmed": "확정",
    "manual_rejected": "제외",
}

# 철회로 익명화된(member_id IS NULL) 출석 행의 표시 이름(D-11/N-3).
_ANON_NAME = "(삭제된 교인)"

# 출석으로 간주하는 상태(매트릭스 격자·출석률 계산용).
# manual_rejected(제외)는 "그 사람이 아니다"로 판명된 것이므로 출석에서 뺀다.
# pending(검수대기)은 잠정 출석으로 본다(FR-5.4 — 검수 전까지 잠정 표시).
_PRESENT_STATUSES = ("auto", "pending", "manual_confirmed")


def status_label(status: str) -> str:
    """출석 상태 코드(FR-5.2 4종)를 한국어 라벨로 변환한다(미지 코드는 원문 반환)."""
    return _STATUS_LABELS.get(status, status)


def is_provisional(status: str) -> bool:
    """검수 미완료(잠정) 여부 — pending 이면 True(FR-5.4 출석부 잠정 표시)."""
    return status == "pending"


def is_present(status: str) -> bool:
    """출석으로 집계할 상태인지(매트릭스·출석률용) — manual_rejected 만 제외."""
    return status in _PRESENT_STATUSES


# ═════════════════════════════════════════════════════════════════════════════
# 조회결과 자료구조 (frozen dataclass — 대시보드·export 양쪽이 소비)
# ═════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class AttendanceRow:
    """출석부 한 행 — 한 예배에 대한 1인 출석(불변).

    철회 익명화 행(member_id IS NULL)은 name='(삭제된 교인)', 교번·부서·구역=None 으로
    채운다(신원 제거·집계 보존 — D-11). is_provisional=True 면 검수대기(FR-5.4 잠정).
    """

    member_id: int | None
    name: str
    church_number: str | None
    department: str | None
    district: str | None
    status: str  # auto | pending | manual_confirmed | manual_rejected
    status_label: str  # 한국어 라벨(_STATUS_LABELS)
    is_provisional: bool  # pending=잠정(FR-5.4)
    detection_count: int
    avg_score: float | None
    max_score: float | None
    first_seen_sec: float | None
    last_seen_sec: float | None
    verified_by: str | None
    is_anonymized: bool  # 철회 익명화 행(member_id IS NULL — D-11)


@dataclass(frozen=True)
class AttendanceSummary:
    """한 예배 출석부 요약(대시보드 요약 카드 — FR-5.4 검수완료율 포함)."""

    total: int  # 출석부 행 수(필터 적용 후)
    auto: int
    pending: int
    manual_confirmed: int
    manual_rejected: int
    present: int  # 출석으로 집계되는 수(manual_rejected 제외)
    review_complete_ratio: float  # A-1: (total - pending) / total. total=0 → 1.0
    anonymized: int  # 철회 익명화(member_id NULL) 행 수
    unknown_count: int  # 미동의 제3자 unknown 검출 수(미해소 — D-13)


@dataclass(frozen=True)
class ServiceAttendance:
    """한 예배의 출석부(메타 + 행 + 요약) — 대시보드·export 공용 결과(불변)."""

    service_id: int
    date: str
    type: str
    status: str  # services.status (pending | processing | done — A-1)
    review_done: bool  # review_done_at IS NOT NULL(검수완료 시각 기록됨)
    department_filter: str | None
    district_filter: str | None
    rows: tuple[AttendanceRow, ...]
    summary: AttendanceSummary


@dataclass(frozen=True)
class MatrixCell:
    """출석 매트릭스 한 칸 — (교인 × 예배) 교차의 출석 상태(불변).

    present=True 면 그 예배에 출석(잠정 포함). status=None 이면 출석 기록 없음(결석).
    """

    status: str | None  # 출석 상태 코드(없으면 None=결석)
    status_label: str  # 한국어 라벨(결석은 '결석')
    present: bool
    is_provisional: bool


@dataclass(frozen=True)
class MatrixMemberRow:
    """매트릭스 한 행 — 한 교인의 기간 내 각 예배 출석 격자 + 출석률(불변).

    P-E(§7.2 사진 우선 출석부): 잠정 인물 행도 매트릭스에 실릴 수 있도록 2필드를
    **기본값 동반**으로 추가한다(하위호환 — 기존 정식 교인 행은 무변경 값으로 채워짐).
      · is_provisional: True 면 잠정 인물 행(name 자리에 라벨 "미확인-0017"). UI 가
        이름칸을 인라인 편집 가능으로 그리고 대표 crop 썸네일을 결합하는 판별 키.
      · member_id 는 이미 존재했으나, 본 dataclass 는 **텍스트만** 다룬다(D-13 횡단 —
        report 는 얼굴 이미지를 취급하지 않는다). 사진은 UI 가 표시 시점에 결합한다.
    """

    member_id: int
    name: str
    church_number: str | None
    department: str | None
    district: str | None
    cells: tuple[MatrixCell, ...]  # services 순서와 1:1 정렬
    present_count: int  # 출석한 예배 수
    attendance_ratio: float  # present_count / 예배 수(예배 0 → 0.0)
    is_provisional: bool = False  # P-E: 잠정 인물 행(name=라벨) — UI 사진 결합 판별
    person_class: str = "unclassified"  # R3: 잠정 인물 분류 배지(출석부 반영 — 행정 라벨)


@dataclass(frozen=True)
class MatrixServiceCol:
    """매트릭스 한 열 — 예배 식별(헤더용, 불변)."""

    service_id: int
    date: str
    type: str


@dataclass(frozen=True)
class AttendanceMatrix:
    """기간(날짜범위) 출석 매트릭스 — 교인 × 예배 격자(대시보드 격자, 불변).

    부서/구역 필터 적용 시 해당 교인만 행으로 포함한다. 철회 익명화(member_id NULL)
    출석은 교인 행으로 환원할 수 없어 매트릭스에서는 제외된다(개별 예배 요약에는 집계).
    """

    date_from: str
    date_to: str
    department_filter: str | None
    district_filter: str | None
    services: tuple[MatrixServiceCol, ...]
    rows: tuple[MatrixMemberRow, ...]
    overall_ratio: float  # 전체 출석률(present 칸 / 전체 칸)


@dataclass(frozen=True)
class MemberAttendanceEntry:
    """한 교인의 한 예배 출석 이력 항목(대시보드 개인 카드, 불변)."""

    service_id: int
    date: str
    type: str
    present: bool
    status: str  # 출석 기록 없으면 'absent'
    status_label: str
    is_provisional: bool
    detection_count: int
    max_score: float | None


@dataclass(frozen=True)
class AttendanceStats:
    """출석 통계(대시보드 요약 카드) — 한 예배 또는 기간(불변).

    auto_confirm_ratio = auto / total(전체 출석행 중 자동확정 비율). review_complete
    _ratio 는 A-1 검수완료율(서비스별 요약과 동일 정의). services_count 는 집계에 든
    예배 수.
    """

    scope: str  # 'service' | 'range'
    services_count: int
    total_attendance: int  # 출석부 행 합(필터 무관 — 전체 집계)
    present_total: int  # 출석으로 집계되는 행 합
    auto: int
    pending: int
    manual_confirmed: int
    manual_rejected: int
    anonymized: int
    auto_confirm_ratio: float  # auto / total(0 → 0.0)
    review_complete_ratio: float  # (total - pending) / total(0 → 1.0)
    unknown_count: int  # 미해소 unknown 수(D-13)


# ═════════════════════════════════════════════════════════════════════════════
# 내부 헬퍼 — 읽기 전용 직접 SQL(파라미터 바인딩·인젝션 0) + 집계
# ═════════════════════════════════════════════════════════════════════════════
def _member_index(
    conn: sqlite3.Connection,
    *,
    repo,
    department: str | None,
    district: str | None,
    include_provisional: bool = True,
) -> dict[int, "object"]:
    """부서/구역 필터에 맞는 교인을 {member_id: Member} 로 색인한다(repo 경유).

    필터가 걸리면 그 부서/구역의 교인만 포함된다 — 출석부/매트릭스에서 필터를
    구현하는 단일 지점이다(부서·구역은 repo.list_members 가 바인딩으로 처리).

    P-E(§7.2): repo.list_members 는 정식·잠정 인물을 모두 반환하므로, include_
    provisional=False 면 잠정 인물(is_provisional=1)을 색인에서 제외한다(기본 True 로
    하위호환 — 기존 호출은 잠정 인물 포함 그대로). 잠정 인물 판별은 Member.is_provisional
    (정식=0·잠정=1). 부서/구역 필터가 걸린 경우 잠정 인물은 부서 미상이라 자연 제외되지만,
    필터가 없을 때도 이 플래그로 명시 제외할 수 있다.
    """
    members = repo.list_members(conn, department=department, district=district)
    if not include_provisional:
        members = [m for m in members if not getattr(m, "is_provisional", 0)]
    return {m.id: m for m in members}


def _services_in_range(
    conn: sqlite3.Connection, date_from: str, date_to: str
) -> list[tuple]:
    """날짜범위 내 예배를 (id, date, type, status, review_done_at) 로 조회한다.

    repository 에 날짜범위 헬퍼가 없으므로 read-only SELECT 를 직접 실행한다(파라미터
    바인딩 — 인젝션 0). date 는 ISO 문자열이라 사전식 비교가 곧 시간순이다.
    """
    cur = conn.execute(
        "SELECT id, date, type, status, review_done_at FROM services "
        "WHERE date >= ? AND date <= ? ORDER BY date ASC, id ASC",
        (date_from, date_to),
    )
    return cur.fetchall()


def _attendance_for_services(
    conn: sqlite3.Connection, service_ids: list[int]
) -> list[tuple]:
    """여러 예배에 걸친 출석 행을 한 번에 조회한다(cross-service — 매트릭스용).

    service_id IN (...) 의 placeholder 는 **개수만큼 '?' 를 동적 생성**하고 값은
    전부 바인딩한다(식별자·리터럴 직접 삽입 0 — 인젝션 0). service_ids 가 비면
    빈 리스트를 반환한다(IN () 구문오류 회피).
    """
    if not service_ids:
        return []
    placeholders = ",".join("?" for _ in service_ids)
    cur = conn.execute(
        "SELECT service_id, member_id, status, detection_count, max_score "
        f"FROM attendance WHERE service_id IN ({placeholders}) "
        "ORDER BY service_id ASC, id ASC",
        service_ids,
    )
    return cur.fetchall()


def _unknown_unresolved_count(conn: sqlite3.Connection, service_id: int) -> int:
    """한 예배의 미해소(resolved=0) unknown 수(D-13 — 미동의 제3자 검출)."""
    row = conn.execute(
        "SELECT COUNT(*) FROM unknowns WHERE service_id = ? AND resolved = 0",
        (service_id,),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _review_complete_ratio(total: int, pending: int) -> float:
    """검수완료율(A-1) = (total - pending) / total. total=0 이면 1.0(완료로 본다)."""
    if total <= 0:
        return 1.0
    return (total - pending) / total


# ═════════════════════════════════════════════════════════════════════════════
# ① 출석 집계·조회 함수 (대시보드 소비 데이터 — 핵심)
# ═════════════════════════════════════════════════════════════════════════════
def service_attendance(
    service_id: int,
    *,
    conn: sqlite3.Connection,
    repo,
    department: str | None = None,
    district: str | None = None,
) -> ServiceAttendance:
    """한 예배의 출석부를 조회한다(검수 미완 잠정표시 FR-5.4 · 부서/구역 필터 FR-5.3).

    rows 는 출석부 표시 행(AttendanceRow), summary 는 상태별 수·검수완료율·unknown
    수를 담은 요약(AttendanceSummary)이다. 부서/구역 필터가 걸리면 그 소속 교인만
    rows 에 남는다 — 단 철회 익명화(member_id NULL) 행은 부서 정보가 없어 필터가 걸린
    경우 제외되고(부서 미상), 필터가 없으면 '(삭제된 교인)' 으로 표시·집계된다.

    Args:
        service_id: 대상 예배 id.
        conn: DB 연결(repo 함수형 — 첫 인자 conn 주입 일치).
        repo: app.db.repository 모듈(함수형 CRUD).
        department: 부서 필터(None=전체).
        district: 구역 필터(None=전체).

    Returns:
        ServiceAttendance(메타 + rows + summary).

    Raises:
        LookupError: service_id 예배가 없을 때(친절한 한국어).
    """
    service = repo.get_service(conn, service_id)
    if service is None:
        raise LookupError(
            f"출석부를 만들 예배를 찾을 수 없습니다(예배 번호 {service_id}) — "
            "먼저 영상 처리를 마친 예배인지 확인해 주세요."
        )

    filtering = department is not None or district is not None
    member_idx = _member_index(
        conn, repo=repo, department=department, district=district
    )

    rows: list[AttendanceRow] = []
    auto = pending = manual_confirmed = manual_rejected = anonymized = 0

    for att in repo.list_attendance(conn, service_id):
        if att.member_id is None:
            # 철회 익명화 행: 필터가 걸리면 부서 판별 불가 → 제외. 아니면 익명 표시.
            if filtering:
                continue
            name = _ANON_NAME
            church_number = department_v = district_v = None
            is_anon = True
        else:
            member = member_idx.get(att.member_id)
            if member is None:
                # 필터에 안 걸린 교인(다른 부서/구역) → 이 출석부에서 제외.
                if filtering:
                    continue
                # 필터가 없는데도 색인에 없으면(예: 조회 사이 삭제) 안전하게 표시.
                name = _ANON_NAME
                church_number = department_v = district_v = None
                is_anon = True
            else:
                name = member.name
                church_number = member.church_number
                department_v = member.department
                district_v = member.district
                is_anon = False

        prov = is_provisional(att.status)
        rows.append(
            AttendanceRow(
                member_id=att.member_id,
                name=name,
                church_number=church_number,
                department=department_v,
                district=district_v,
                status=att.status,
                status_label=status_label(att.status),
                is_provisional=prov,
                detection_count=att.detection_count,
                avg_score=att.avg_score,
                max_score=att.max_score,
                first_seen_sec=att.first_seen_sec,
                last_seen_sec=att.last_seen_sec,
                verified_by=att.verified_by,
                is_anonymized=is_anon,
            )
        )
        if att.status == "auto":
            auto += 1
        elif att.status == "pending":
            pending += 1
        elif att.status == "manual_confirmed":
            manual_confirmed += 1
        elif att.status == "manual_rejected":
            manual_rejected += 1
        if is_anon:
            anonymized += 1

    total = len(rows)
    present = sum(1 for r in rows if is_present(r.status))
    summary = AttendanceSummary(
        total=total,
        auto=auto,
        pending=pending,
        manual_confirmed=manual_confirmed,
        manual_rejected=manual_rejected,
        present=present,
        review_complete_ratio=_review_complete_ratio(total, pending),
        anonymized=anonymized,
        unknown_count=_unknown_unresolved_count(conn, service_id),
    )

    return ServiceAttendance(
        service_id=service.id,
        date=service.date,
        type=service.type,
        status=service.status,
        review_done=service.review_done_at is not None,
        department_filter=department,
        district_filter=district,
        rows=tuple(rows),
        summary=summary,
    )


def attendance_matrix(
    date_from: str,
    date_to: str,
    *,
    conn: sqlite3.Connection,
    repo,
    department: str | None = None,
    district: str | None = None,
    include_provisional: bool = True,
) -> AttendanceMatrix:
    """기간(날짜범위) 출석 매트릭스를 만든다(교인 × 예배 격자 — 대시보드 격자).

    services 를 날짜범위로 조회(직접 SELECT — repository 헬퍼 없음)하고, 그 예배들의
    출석을 cross-service 로 한 번에 읽어 교인별 격자를 채운다. 출석률은 (출석 칸 수 /
    예배 수)다(잠정 pending 도 출석으로 봄 — FR-5.4). 철회 익명화 출석은 교인 행으로
    환원 불가하여 매트릭스에서 제외된다(개별 예배 요약에는 집계됨).

    P-E(§7.2 사진 우선 출석부): include_provisional(기본 True — 하위호환)로 잠정 인물
    행 포함 여부를 정한다. 포함 시 잠정 인물 행은 name 자리에 라벨("미확인-0017")이
    들어오고 MatrixMemberRow.is_provisional=True 로 표식된다(UI 가 대표 crop 썸네일·
    이름칸 인라인 편집을 결합하는 판별 키 — 본 함수는 **텍스트만**, D-13). 정렬은
    정식 교인(이름순) → 잠정 인물(출석수 desc → 이름 라벨)로 둔다(§7.2 정렬 규칙).

    Args:
        date_from, date_to: ISO 날짜(YYYY-MM-DD 등). 사전식=시간순.
        department/district: 부서/구역 필터(None=전체).
        include_provisional: 잠정 인물 행 포함 여부(기본 True). False 면 정식 교인만.

    Returns:
        AttendanceMatrix(예배 열 + 교인 행 격자 + 전체 출석률).
    """
    svc_rows = _services_in_range(conn, date_from, date_to)
    service_cols = tuple(
        MatrixServiceCol(service_id=r[0], date=r[1], type=r[2]) for r in svc_rows
    )
    service_ids = [r[0] for r in svc_rows]
    # 예배 id → 열 인덱스(격자 정렬용).
    col_index = {sid: i for i, sid in enumerate(service_ids)}

    member_idx = _member_index(
        conn, repo=repo, department=department, district=district,
        include_provisional=include_provisional,
    )

    # {member_id: [status|None]*예배수} 격자 초기화(전부 결석 None 으로 시작).
    n_cols = len(service_ids)
    grid: dict[int, list[str | None]] = {
        mid: [None] * n_cols for mid in member_idx
    }

    for service_id, member_id, status, _dc, _ms in _attendance_for_services(
        conn, service_ids
    ):
        # 철회 익명화(member_id NULL) 또는 필터 밖 교인은 격자에 넣지 않는다.
        if member_id is None or member_id not in grid:
            continue
        grid[member_id][col_index[service_id]] = status

    rows: list[MatrixMemberRow] = []
    present_cells = 0
    for mid, statuses in grid.items():
        member = member_idx[mid]
        cells: list[MatrixCell] = []
        present_count = 0
        for st in statuses:
            present = st is not None and is_present(st)
            if present:
                present_count += 1
                present_cells += 1
            cells.append(
                MatrixCell(
                    status=st,
                    status_label=status_label(st) if st is not None else "결석",
                    present=present,
                    is_provisional=st == "pending",
                )
            )
        rows.append(
            MatrixMemberRow(
                member_id=mid,
                name=member.name,
                church_number=member.church_number,
                department=member.department,
                district=member.district,
                cells=tuple(cells),
                present_count=present_count,
                attendance_ratio=(present_count / n_cols) if n_cols > 0 else 0.0,
                is_provisional=bool(getattr(member, "is_provisional", 0)),
                person_class=getattr(member, "person_class", "unclassified") or "unclassified",
            )
        )

    total_cells = len(rows) * n_cols
    overall_ratio = (present_cells / total_cells) if total_cells > 0 else 0.0

    # 정렬(§7.2): 정식 교인(이름순) 먼저 → 잠정 인물(출석수 desc → 라벨순). 정식 교인
    #   끼리는 이름순이 보기 편하다(이름 동률은 member_id 로 결정적 tie-break). 잠정
    #   인물은 자주 오는 사람부터(출석수 desc — 회수 효율). 그룹 키(잠정 1, 정식 0)를
    #   1차 키로 두어 정식이 항상 위로 온다.
    def _sort_key(r: MatrixMemberRow):
        if r.is_provisional:
            # 잠정: 출석수 desc(음수화) → 라벨 → id(결정적).
            return (1, -r.present_count, r.name, r.member_id)
        # 정식: 이름순 → id(결정적).
        return (0, 0, r.name, r.member_id)

    rows.sort(key=_sort_key)

    return AttendanceMatrix(
        date_from=date_from,
        date_to=date_to,
        department_filter=department,
        district_filter=district,
        services=service_cols,
        rows=tuple(rows),
        overall_ratio=overall_ratio,
    )


# ═════════════════════════════════════════════════════════════════════════════
# R2 — 1/2부 대조 순 총 출석(cross-service 중복 제외) — 읽기 전용 집계
# ═════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class NetAttendance:
    """기간(날짜범위) 순 총 출석 — 1·2부 동일인 중복 제외(불변).

    설계(§R2 보수적 분리 병기): pending(미검수 동일인)을 확정 총원에 섞지 않고 별도
    표기한다 — 거짓 출석 금지(strict). attendance_matrix.rows 가 이미 member 별 1행
    이라 cross-service 중복은 자동 제거된다(같은 잠정 인물이 1·2부 둘 다면 1행).

    필드:
    **dedup 정책(운영자 확정 2026-06-13 — '누락 > 중복 치명')**: 확실한 1↔2부 동일인
    (strict 통과·같은 member_id)만 자동 dedup(명백한 중복만 제거 — 병합 오류로 실제
    출석자가 명단에서 사라지는 누락을 절대 회피). 미확정(pending) cross-service 재매칭은
    **자동 추정 병합 금지** — '중복 의심 N건'으로 투명 표기하고 교역자 검토 큐로 보낸다.
    총원은 항상 '확정 X명 (+ 중복 의심 N건 검토 대기)' 형식으로 제시(단일 숫자로
    과대/과소 은폐 금지). frar 거짓확정 0 정신과 정합(불확실하면 확정 안 함).

      confirmed_total       : **확정** 출석 순인원(auto + manual_confirmed). 거짓 출석 0.
      formal_confirmed      : 그중 정식 교인.
      provisional_confirmed : 그중 확정 잠정 인물(영상 군집 창설 = auto).
      pending_only          : 확정 없이 pending 만인 순인원(출석 자체가 미확정 — 별도).
      cross_service_pending : **1·2부 중복 의심 건수** — ≥2 예배에 등장한 인물의 pending
                              재매칭 행 수(같은 사람인지 교역자 확인 대기. 자동 병합 안 함).
      including_pending_total : confirmed_total + pending_only(검수 시 최대 도달 — 참고용).
      per_service           : [(service_id, date, type, present_count)] — 예배별 연인원.
      estimated_per_service : [(service_id, type, estimated_persons|None)] — 미식별 추정(병기).
    """

    date_from: str
    date_to: str
    confirmed_total: int
    formal_confirmed: int
    provisional_confirmed: int
    pending_only: int
    cross_service_pending: int
    including_pending_total: int
    per_service: tuple[tuple[int, str, str, int], ...]
    estimated_per_service: tuple[tuple[int, str, int | None], ...]


def net_attendance(
    date_from: str,
    date_to: str,
    *,
    conn: sqlite3.Connection,
    repo,
    department: str | None = None,
    district: str | None = None,
) -> NetAttendance:
    """기간 순 총 출석을 산출한다(1·2부 동일인 중복 제외 — R2).

    attendance_matrix 를 재사용(member 별 1행 → cross-service 중복 자동 제거)하고,
    각 행의 상태 집합으로 **확정/잠정** 분리 집계한다. 추정 총원은 services 스칼라를
    병기한다(출석 아님 — 카운트 표기 전용, 거짓 출석 금지).
    """
    mx = attendance_matrix(
        date_from, date_to, conn=conn, repo=repo,
        department=department, district=district, include_provisional=True,
    )
    confirmed_states = {"auto", "manual_confirmed"}
    formal_conf = prov_conf = pending_only = cross_service_pending = 0
    for r in mx.rows:
        present_cells = [c for c in r.cells if c.present]
        if not present_cells:
            continue  # 기간 내 결석
        present_states = {c.status for c in present_cells}
        if present_states & confirmed_states:
            if r.is_provisional:
                prov_conf += 1
            else:
                formal_conf += 1
        else:
            pending_only += 1  # present 지만 확정 없음(pending 만) — 출석 자체 미확정
        # 1·2부 중복 의심: ≥2 예배 등장 인물의 pending 행(같은 사람 확인 대기 — 자동
        #   병합 금지). 명백한 중복(같은 member_id 자동 dedup)은 이미 1행으로 합쳐졌고,
        #   여기서는 그 cross-service 링크가 *미확정(pending)*인 건수만 투명 집계한다.
        if len(present_cells) >= 2:
            cross_service_pending += sum(1 for c in present_cells if c.status == "pending")
    confirmed_total = formal_conf + prov_conf

    # 예배별 연인원(present 칸 수) — 열 인덱스별 합.
    n_cols = len(mx.services)
    col_present = [0] * n_cols
    for r in mx.rows:
        for i, c in enumerate(r.cells):
            if c.present:
                col_present[i] += 1
    per_service = tuple(
        (col.service_id, col.date, col.type, col_present[i])
        for i, col in enumerate(mx.services)
    )
    est = tuple(
        (col.service_id, col.type,
         (lambda e: e[0] if e else None)(repo.get_service_estimate(conn, col.service_id)))
        for col in mx.services
    )
    return NetAttendance(
        date_from=date_from, date_to=date_to,
        confirmed_total=confirmed_total,
        formal_confirmed=formal_conf,
        provisional_confirmed=prov_conf,
        pending_only=pending_only,
        cross_service_pending=cross_service_pending,
        including_pending_total=confirmed_total + pending_only,
        per_service=per_service,
        estimated_per_service=est,
    )


def member_attendance_history(
    member_id: int,
    *,
    conn: sqlite3.Connection,
    repo,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[MemberAttendanceEntry]:
    """한 교인의 예배별 출석 이력을 시간순으로 조회한다(대시보드 개인 카드).

    기간(date_from/date_to)이 주어지면 그 범위의 예배만, 없으면 전체 예배를 대상으로
    한다. 각 예배에 출석 기록이 없으면 status='absent'(결석)로 채운다(개인 카드가
    출석/결석을 모두 보여줄 수 있게). 직접 SELECT(파라미터 바인딩)로 예배 목록과 해당
    교인 출석을 조인 없이 조회한다(repository 헬퍼 부재).

    Args:
        member_id: 대상 교인 id.
        date_from/date_to: 기간 필터(둘 다 None=전체 기간).

    Returns:
        시간순 MemberAttendanceEntry 리스트.
    """
    # 예배 목록(기간 필터 — 둘 다 None 이면 전체).
    clauses: list[str] = []
    params: list = []
    if date_from is not None:
        clauses.append("date >= ?")
        params.append(date_from)
    if date_to is not None:
        clauses.append("date <= ?")
        params.append(date_to)
    sql = "SELECT id, date, type FROM services"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY date ASC, id ASC"
    svc_rows = conn.execute(sql, params).fetchall()

    # 이 교인의 출석을 {service_id: (status, detection_count, max_score)} 로 색인.
    att_rows = conn.execute(
        "SELECT service_id, status, detection_count, max_score "
        "FROM attendance WHERE member_id = ?",
        (member_id,),
    ).fetchall()
    att_idx = {r[0]: (r[1], r[2], r[3]) for r in att_rows}

    entries: list[MemberAttendanceEntry] = []
    for sid, date, type_ in svc_rows:
        rec = att_idx.get(sid)
        if rec is None:
            entries.append(
                MemberAttendanceEntry(
                    service_id=sid,
                    date=date,
                    type=type_,
                    present=False,
                    status="absent",
                    status_label="결석",
                    is_provisional=False,
                    detection_count=0,
                    max_score=None,
                )
            )
        else:
            status, dc, ms = rec
            entries.append(
                MemberAttendanceEntry(
                    service_id=sid,
                    date=date,
                    type=type_,
                    present=is_present(status),
                    status=status,
                    status_label=status_label(status),
                    is_provisional=is_provisional(status),
                    detection_count=int(dc) if dc is not None else 0,
                    max_score=ms,
                )
            )
    return entries


def attendance_stats(
    *,
    conn: sqlite3.Connection,
    repo,
    service_id: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> AttendanceStats:
    """출석 통계를 집계한다(대시보드 요약 카드 — 한 예배 또는 기간).

    service_id 가 주어지면 그 예배 1건(scope='service'), 아니면 date_from~date_to
    범위(scope='range')를 대상으로 한다(둘 다 없으면 전체 기간). 자동확정률·검수완료율
    (A-1)·상태별 수·미해소 unknown 수를 담는다. 통계는 *전체 집계*이므로 부서/구역
    필터는 적용하지 않는다(필터별 집계는 service_attendance/attendance_matrix 가 담당).

    Args:
        service_id: 단일 예배 통계(우선). None 이면 기간 모드.
        date_from/date_to: 기간 모드 범위(둘 다 None=전체).

    Returns:
        AttendanceStats.
    """
    if service_id is not None:
        scope = "service"
        target_ids = [service_id]
    else:
        scope = "range"
        if date_from is None and date_to is None:
            rows = conn.execute(
                "SELECT id FROM services ORDER BY id ASC"
            ).fetchall()
        else:
            clauses: list[str] = []
            params: list = []
            if date_from is not None:
                clauses.append("date >= ?")
                params.append(date_from)
            if date_to is not None:
                clauses.append("date <= ?")
                params.append(date_to)
            rows = conn.execute(
                "SELECT id FROM services WHERE " + " AND ".join(clauses)
                + " ORDER BY id ASC",
                params,
            ).fetchall()
        target_ids = [r[0] for r in rows]

    att = _attendance_for_services(conn, target_ids)
    total = len(att)
    auto = pending = manual_confirmed = manual_rejected = anonymized = present = 0
    for _sid, member_id, status, _dc, _ms in att:
        if status == "auto":
            auto += 1
        elif status == "pending":
            pending += 1
        elif status == "manual_confirmed":
            manual_confirmed += 1
        elif status == "manual_rejected":
            manual_rejected += 1
        if member_id is None:
            anonymized += 1
        if is_present(status):
            present += 1

    unknown_count = 0
    for sid in target_ids:
        unknown_count += _unknown_unresolved_count(conn, sid)

    return AttendanceStats(
        scope=scope,
        services_count=len(target_ids),
        total_attendance=total,
        present_total=present,
        auto=auto,
        pending=pending,
        manual_confirmed=manual_confirmed,
        manual_rejected=manual_rejected,
        anonymized=anonymized,
        auto_confirm_ratio=(auto / total) if total > 0 else 0.0,
        review_complete_ratio=_review_complete_ratio(total, pending),
        unknown_count=unknown_count,
    )


# ═════════════════════════════════════════════════════════════════════════════
# ② 엑셀 export (기본 양식 — 최종 아님·유연. openpyxl)
# ═════════════════════════════════════════════════════════════════════════════
# 양식 디자인 상수(헤더 스타일). openpyxl 은 인코딩 무관이라 한글 셀이 안전하다.
_HEADER_FILL = PatternFill("solid", fgColor="DDEBF7")
_HEADER_FONT = Font(bold=True)
_PROVISIONAL_FILL = PatternFill("solid", fgColor="FFF2CC")  # pending=잠정 강조(FR-5.4)
_CENTER = Alignment(horizontal="center", vertical="center")


def _autosize_columns(ws, max_width: int = 40) -> None:
    """셀 길이에 맞춰 열 너비를 대략 조정한다(한글은 2배 폭으로 가산 — 가독성)."""
    widths: dict[int, int] = {}
    for row in ws.iter_rows():
        for cell in row:
            if cell.value is None:
                continue
            text = str(cell.value)
            # 한글/전각은 폭을 2로 근사(ASCII 1) — 대략적 자동너비.
            w = sum(2 if ord(ch) > 0x2E7F else 1 for ch in text)
            col = cell.column
            if w > widths.get(col, 0):
                widths[col] = w
    for col, w in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = min(w + 2, max_width)


def export_service_attendance_xlsx(
    service_id: int,
    out_path: Path,
    *,
    conn: sqlite3.Connection,
    repo,
    department: str | None = None,
    district: str | None = None,
) -> Path:
    """한 예배 출석부를 xlsx 로 저장한다(합리적 기본 양식 — **최종 양식 아님**).

    ★ 운영자 검토 후 정련 대상 ★ — 이 양식(열 구성·요약 배치·강조색)은 개발 검증용
    합리적 기본값일 뿐, 최종 출석부 엑셀 양식은 운영자가 대시보드(I9)를 검토한 뒤
    지정한다. 따라서 데이터 레이어(service_attendance)가 산출한 행을 그대로 펼치되
    양식을 경직되게 잠그지 않는다(열 추가/재배치가 자유롭도록 평탄한 표).

    양식(기본): 상단 메타(예배·날짜·필터·검수완료율) → 헤더 행 → 출석 행
    (이름·교번·부서·구역·상태·검출횟수·평균/최고유사도·검수자). pending(검수대기) 행은
    노란 배경으로 잠정 강조(FR-5.4). **출석부는 교회 내부 문서이므로 실명 포함**
    (FR-5.3 — 가명 아님. audit 만 가명). 얼굴 이미지/crop 은 담지 않는다(텍스트·표만 — D-13).

    cp949 안전(PB-3): xlsx 쓰기는 openpyxl 로 인코딩 무관. 콘솔 로그는 만들지 않는다
    (호출자 UI 가 한국어 표시 — 본 함수는 파일 저장만). out_path 는 호출자 지정
    (.gitignore 가 *.xlsx 차단 — PB-2).

    Args:
        out_path: 저장 경로(.xlsx). 상위 디렉터리는 자동 생성.

    Returns:
        실제 저장된 경로(out_path).
    """
    sa = service_attendance(
        service_id, conn=conn, repo=repo, department=department, district=district
    )

    wb = Workbook()
    ws = wb.active
    ws.title = "출석부"

    # ── 상단 메타(예배 정보 + 필터 + 검수완료율) ──────────────────────────────
    filt = "전체"
    if sa.department_filter or sa.district_filter:
        parts = []
        if sa.department_filter:
            parts.append(f"부서={sa.department_filter}")
        if sa.district_filter:
            parts.append(f"구역={sa.district_filter}")
        filt = " / ".join(parts)

    s = sa.summary
    meta = [
        ("예배", f"{sa.date} {sa.type}"),
        ("필터", filt),
        ("처리상태", sa.status),
        (
            "검수완료율",
            f"{s.review_complete_ratio * 100:.1f}% "
            f"(대기 {s.pending} / 전체 {s.total})",
        ),
        (
            "상태 요약",
            f"자동확정 {s.auto} · 검수대기 {s.pending} · 확정 {s.manual_confirmed} "
            f"· 제외 {s.manual_rejected} · 출석 {s.present}",
        ),
        ("미동의 검출(unknown)", str(s.unknown_count)),
    ]
    for label, value in meta:
        ws.append([label, value])
    ws.append([])  # 빈 줄(메타와 표 분리)

    # ── 헤더 행 ───────────────────────────────────────────────────────────────
    headers = [
        "이름", "교번", "부서", "구역", "상태", "검출횟수",
        "평균유사도", "최고유사도", "검수자",
    ]
    header_row_idx = ws.max_row + 1
    ws.append(headers)
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row=header_row_idx, column=col)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = _CENTER

    # ── 출석 행 ───────────────────────────────────────────────────────────────
    for r in sa.rows:
        row_values = [
            r.name,
            r.church_number or "",
            r.department or "",
            r.district or "",
            r.status_label,
            r.detection_count,
            round(r.avg_score, 4) if r.avg_score is not None else "",
            round(r.max_score, 4) if r.max_score is not None else "",
            r.verified_by or "",
        ]
        ws.append(row_values)
        if r.is_provisional:
            # 검수대기(잠정) 행 강조(FR-5.4) — 상태 셀에 노란 배경.
            ws.cell(row=ws.max_row, column=5).fill = _PROVISIONAL_FILL

    _autosize_columns(ws)

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(out))
    return out


def export_attendance_matrix_xlsx(
    date_from: str,
    date_to: str,
    out_path: Path,
    *,
    conn: sqlite3.Connection,
    repo,
    department: str | None = None,
    district: str | None = None,
) -> Path:
    """기간 출석 매트릭스를 xlsx 로 저장한다(합리적 기본 양식 — **최종 양식 아님**).

    ★ 운영자 검토 후 정련 대상 ★ — service export 와 동일하게 양식은 검증용 기본값이다.
    교인(행) × 예배(열) 격자에 출석 상태(한국어 라벨)를 채우고, 마지막 열에 개인
    출석률을 둔다. 출석 칸은 '출석'(또는 잠정/확정/제외 라벨), 결석은 빈칸으로 둔다.
    pending(잠정) 칸은 노란 배경으로 강조한다(FR-5.4). 실명 포함(FR-5.3), 얼굴 이미지
    비취급(D-13).

    Returns:
        실제 저장된 경로(out_path).
    """
    mx = attendance_matrix(
        date_from, date_to, conn=conn, repo=repo,
        department=department, district=district,
    )

    wb = Workbook()
    ws = wb.active
    ws.title = "출석매트릭스"

    filt = "전체"
    if mx.department_filter or mx.district_filter:
        parts = []
        if mx.department_filter:
            parts.append(f"부서={mx.department_filter}")
        if mx.district_filter:
            parts.append(f"구역={mx.district_filter}")
        filt = " / ".join(parts)
    ws.append(["기간", f"{mx.date_from} ~ {mx.date_to}"])
    ws.append(["필터", filt])
    ws.append(["전체 출석률", f"{mx.overall_ratio * 100:.1f}%"])
    ws.append([])

    # ── 헤더: 이름·교번·부서·구역 + 예배별 열 + 출석률 ────────────────────────
    headers = ["이름", "교번", "부서", "구역"]
    for col in mx.services:
        headers.append(f"{col.date}\n{col.type}")
    headers.append("출석률")
    header_row_idx = ws.max_row + 1
    ws.append(headers)
    for c in range(1, len(headers) + 1):
        cell = ws.cell(row=header_row_idx, column=c)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(
            horizontal="center", vertical="center", wrap_text=True
        )

    n_fixed = 4  # 이름·교번·부서·구역
    for mr in mx.rows:
        row_values = [
            mr.name,
            mr.church_number or "",
            mr.department or "",
            mr.district or "",
        ]
        for cell in mr.cells:
            # 출석이면 라벨, 결석이면 빈칸(보기 깔끔).
            row_values.append(cell.status_label if cell.present else "")
        row_values.append(f"{mr.attendance_ratio * 100:.0f}%")
        ws.append(row_values)
        # 잠정(pending) 칸 강조.
        for i, cell in enumerate(mr.cells):
            if cell.is_provisional:
                ws.cell(row=ws.max_row, column=n_fixed + 1 + i).fill = _PROVISIONAL_FILL

    _autosize_columns(ws, max_width=18)

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(out))
    return out
