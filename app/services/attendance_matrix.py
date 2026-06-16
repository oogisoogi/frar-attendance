"""attendance_matrix.py — 출석 매트릭스 로컬 산출물 (1차·Notion 시드 전용·읽기전용).

목적(운영자 2026-06-15): 영상 확보 2주치(Day1 2026-06-07·Day2 2026-06-14) 출석을
**전교인 명단 × 주차 O/검수대기** 매트릭스로 만들어 csv·md 로컬 파일로 낸다(이후 Notion
시드). frar 는 로컬 인식·검수 엔진이고, 출석 *결과만* 외부로 나간다.

★절대경계(타협불가 — D-13 로컬전용):
  · 이 모듈은 **읽기 전용**이다. attendance/members/services 를 SELECT 만 한다.
  · 산출물에는 **이름·교구·목장·직분·O/검수대기** 만 담는다. 임베딩·사진·crop·점수·
    생체·unknown 평문은 **절대 담지 않는다**(이 모듈은 그 테이블을 읽지도 않는다).
  · **네트워크 전송 0**. 로컬 파일 쓰기만(호출 스크립트가 수행). 이 모듈은 문자열만 만든다.

★거짓확정 0(불변):
  · 'O'(확정 출석)는 attendance.status ∈ {auto, manual_confirmed} 에만 부여한다.
  · pending 은 'O' 가 아니라 **'검수대기'** 로 정직 표기한다(추정 출석 금지).
  · 이름 미확정 잠정 인물(미확인-{id})은 명단행에 얹을 수 없으므로 service(주차)별
    **"검수대기 N명" 집계**로 투명 노출한다(검출 총원 은폐 0).
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field

# 확정으로 인정하는 출석 상태(거짓확정 0 — auto=자동확정, manual_confirmed=교역자 확정).
CONFIRMED_STATUSES = ("auto", "manual_confirmed")


def iso_to_label(date_iso: str) -> str:
    """예배 날짜(ISO 'YYYY-MM-DD') → 주차 라벨 'YYMMDD'(예 2026-06-07 → 260607).

    하드코딩 Day1/Day2 폐기 — services.date 에서 동적 산출(미래 주차 자동 날짜 라벨).
    """
    digits = "".join(ch for ch in str(date_iso) if ch.isdigit())
    return digits[2:8] if len(digits) >= 8 else digits


def service_days(conn) -> tuple[tuple[str, str], ...]:
    """처리된 예배의 distinct 날짜를 (YYMMDD 라벨, ISO 날짜) 오름차순으로 반환(동적 주차).

    같은 날 1부/2부는 한 주차(라벨)로 묶인다. 단일 출처 — 대시보드·매트릭스·노션 일관.
    """
    rows = conn.execute("SELECT DISTINCT date FROM services ORDER BY date ASC").fetchall()
    return tuple((iso_to_label(r[0]), r[0]) for r in rows)


# 셀 값(거짓확정 0).
CELL_CONFIRMED = "O"
CELL_PENDING = "검수대기"
CELL_ABSENT = ""


@dataclass(frozen=True)
class MatrixRow:
    """명단 1인의 매트릭스 행 — 식별 메타 + 주차별 셀(O|검수대기|공란)."""

    name: str
    department: str | None
    district: str | None
    title_display: str  # 표시용 직분(원문. '성도'·공란은 빈 문자열)
    cells: dict  # {day_label: "O"|"검수대기"|""}


@dataclass
class AttendanceState:
    """DB 에서 읽은 출석 상태(읽기전용 스냅샷 — 이름/주차 단위, 생체 0)."""

    confirmed_days: dict = field(default_factory=dict)   # {name: set(date)} 정식·확정
    pending_days: dict = field(default_factory=dict)     # {name: set(date)} 정식·검수대기
    provisional_pool: dict = field(default_factory=dict)  # {date: 미확인 잠정 distinct 수}


def _title_display(title_raw: str | None) -> str:
    """직분 표시 규칙 — 원문 보존하되 '성도'·공란은 이름만(빈 문자열)."""
    t = (title_raw or "").strip()
    return "" if t in ("", "성도") else t


def fetch_attendance_state(conn) -> AttendanceState:
    """live DB 에서 출석 상태를 읽는다(읽기전용 SELECT — 생체 테이블 미접근).

    confirmed/pending 은 **정식 교인(is_provisional=0)** 만 이름 단위로 모은다(명단행에
    얹기 위함). 잠정 인물(이름 미확정)은 주차별 distinct 수만 센다(검수대기 풀).
    """
    state = AttendanceState()

    for name, date in conn.execute(
        "SELECT m.name, s.date FROM attendance a "
        "JOIN members m ON a.member_id = m.id "
        "JOIN services s ON a.service_id = s.id "
        "WHERE a.status IN ('auto', 'manual_confirmed') AND m.is_provisional = 0"
    ):
        state.confirmed_days.setdefault((name or "").strip(), set()).add(date)

    for name, date in conn.execute(
        "SELECT m.name, s.date FROM attendance a "
        "JOIN members m ON a.member_id = m.id "
        "JOIN services s ON a.service_id = s.id "
        "WHERE a.status = 'pending' AND m.is_provisional = 0"
    ):
        state.pending_days.setdefault((name or "").strip(), set()).add(date)

    for date, cnt in conn.execute(
        "SELECT s.date, COUNT(DISTINCT a.member_id) FROM attendance a "
        "JOIN members m ON a.member_id = m.id "
        "JOIN services s ON a.service_id = s.id "
        "WHERE m.is_provisional = 1 GROUP BY s.date"
    ):
        state.provisional_pool[date] = int(cnt)

    return state


def _cell(name: str, date: str, state: AttendanceState) -> str:
    """이름·날짜의 셀 값 — 확정(O) 우선, 없으면 검수대기, 둘 다 없으면 공란(거짓확정0)."""
    if date in state.confirmed_days.get(name, ()):
        return CELL_CONFIRMED
    if date in state.pending_days.get(name, ()):
        return CELL_PENDING
    return CELL_ABSENT


def build_rows(roster, state: AttendanceState, days) -> list[MatrixRow]:
    """명단(RosterMember 리스트) × 출석 상태 → 정렬된 MatrixRow 리스트.

    정렬 = 교구 → 목장 → 직분(원문) → 이름. 거짓확정0: 셀은 _cell 규칙만 따른다.
    days = service_days(conn) 결과 [(YYMMDD 라벨, ISO 날짜)] — 동적 주차.
    """
    rows: list[MatrixRow] = []
    for m in roster:
        nm = (m.name or "").strip()
        cells = {label: _cell(nm, date, state) for label, date in days}
        rows.append(
            MatrixRow(
                name=nm,
                department=m.department,
                district=m.district,
                title_display=_title_display(m.title_raw),
                cells=cells,
            )
        )
    rows.sort(
        key=lambda r: (
            r.department or "",
            r.district or "",
            r.title_display,
            r.name,
        )
    )
    return rows


def summarize(rows: list[MatrixRow], state: AttendanceState, days) -> dict:
    """요약 집계 — 주차별 확정/검수대기, 교구·목장별, 미확인 잠정 풀(투명·거짓확정0)."""
    day_labels = [label for label, _ in days]
    confirmed_by_day = {d: 0 for d in day_labels}
    pending_by_day = {d: 0 for d in day_labels}
    by_group: dict = {}  # {(교구,목장): {confirmed:{day}, pending:{day}, total}}

    for r in rows:
        key = (r.department or "(미상)", r.district or "(미상)")
        g = by_group.setdefault(
            key,
            {"confirmed": {d: 0 for d in day_labels},
             "pending": {d: 0 for d in day_labels},
             "total": 0},
        )
        g["total"] += 1
        for d in day_labels:
            if r.cells[d] == CELL_CONFIRMED:
                confirmed_by_day[d] += 1
                g["confirmed"][d] += 1
            elif r.cells[d] == CELL_PENDING:
                pending_by_day[d] += 1
                g["pending"][d] += 1

    provisional_pool = {
        label: int(state.provisional_pool.get(date, 0)) for label, date in days
    }
    return {
        "roster_total": len(rows),
        "day_labels": day_labels,
        "confirmed_by_day": confirmed_by_day,
        "pending_by_day": pending_by_day,
        "by_group": by_group,
        "provisional_pool": provisional_pool,
    }


def render_csv(rows: list[MatrixRow], days) -> str:
    """Notion import 호환 평탄 CSV 문자열(이름·교구·목장·직분·<YYMMDD>…). 생체 0."""
    buf = io.StringIO()
    w = csv.writer(buf)
    labels = [label for label, _ in days]
    header = ["이름", "교구", "목장", "직분"] + labels
    w.writerow(header)
    for r in rows:
        w.writerow(
            [r.name, r.department or "", r.district or "", r.title_display]
            + [r.cells[label] for label in labels]
        )
    return buf.getvalue()


def render_md(rows: list[MatrixRow], summary: dict) -> str:
    """운영자 육안 검토용 마크다운 — 요약 + 교구/목장 그룹 표 + 검수대기 투명 노출."""
    day_labels = summary["day_labels"]
    out: list[str] = []
    out.append("# 출석 매트릭스 (1차·로컬·2주치) — 2026-06-15 생성")
    out.append("")
    out.append("> ★거짓확정 0: **O = 확정(자동확정 auto + 교역자 확정 manual_confirmed)** 만. "
               "pending 은 **검수대기**(추정 출석 금지). 미확인 잠정(이름 미확정)은 주차별 "
               "집계로 투명 노출. 임베딩·사진·생체 미포함(로컬 D-13).")
    out.append("")
    out.append("## 요약")
    out.append("")
    out.append(f"- 명단 총원: **{summary['roster_total']}명**")
    for d in day_labels:
        out.append(
            f"- {d}: 확정 **{summary['confirmed_by_day'][d]}** · "
            f"검수대기(명단) {summary['pending_by_day'][d]} · "
            f"미확인 잠정(검수대기) {summary['provisional_pool'][d]}명"
        )
    out.append("")
    out.append("## 교구·목장별 (확정 / 검수대기 / 총원)")
    out.append("")
    head = "| 교구 | 목장 | " + " | ".join(
        f"{d} 확정" for d in day_labels
    ) + " | " + " | ".join(f"{d} 검수대기" for d in day_labels) + " | 총원 |"
    sep = "|" + "---|" * (2 + 2 * len(day_labels) + 1)
    out.append(head)
    out.append(sep)
    for (dept, dist), g in sorted(summary["by_group"].items()):
        cells = [str(g["confirmed"][d]) for d in day_labels] + [
            str(g["pending"][d]) for d in day_labels
        ]
        out.append(f"| {dept} | {dist} | " + " | ".join(cells) + f" | {g['total']} |")
    out.append("")
    out.append("## 명단 매트릭스 (교구→목장→직분→이름)")
    out.append("")
    out.append("| 이름 | 교구 | 목장 | 직분 | " + " | ".join(day_labels) + " |")
    out.append("|" + "---|" * (4 + len(day_labels)))
    for r in rows:
        out.append(
            f"| {r.name} | {r.department or ''} | {r.district or ''} | "
            f"{r.title_display} | " + " | ".join(r.cells[d] for d in day_labels) + " |"
        )
    out.append("")
    out.append("## 미확인 잠정 인물 (이름 미확정 — 전원 검수대기·명단 밖)")
    out.append("")
    out.append("> 영상에서 검출됐으나 아직 이름이 확정되지 않은 인물. 거짓확정0 원칙상 "
               "명단행에 얹지 않고 주차별 집계로만 노출(검출 총원 은폐 0).")
    out.append("")
    for d in day_labels:
        out.append(f"- {d}: 검수대기 **{summary['provisional_pool'][d]}명**")
    out.append("")
    return "\n".join(out)
