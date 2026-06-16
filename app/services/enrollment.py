"""enrollment.py — 교인 명단 import + 얼굴 생체 등록 + 동의/철회 (I7, 운영 모듈).

이 모듈은 frar 의 *등록 서비스*다. 인식 갤러리에 들어갈 정상 등록 데이터를 만드는
유일한 정문(正門)이며, 검수 경로(I6)와 분리된다(R-1 — 검수에서 갤러리 오염 금지).
세 가지 책임을 가진다(§7.4 E3):

  1. **명단 import** — 교적 시스템 엑셀 명단을 members 메타로 적재한다
     (생체·동의는 분리 경로 — import 만으로 생체등록 불가, D-11).
  2. **얼굴 생체 등록** — 원본 사진(메모리 bytes)을 검출→임베딩→암호화해 photos·
     embeddings 에 저장한다. 단일 사진(개별 업로드)과 폴더 일괄(파일명↔교번 매칭)
     두 경로를 제공해, 교적 시스템 사진 일괄 export 가능 여부와 무관하게 어느 사진
     출처든 커버한다(운영자 재설계 지침).
  3. **동의·철회·재확인** — 생체 등록의 선행 동의(D-11) 생성, 동의 철회→완전삭제
     (I4 withdraw_member 위임), 연 1회 재확인(D-11) 기한 조회·갱신.

설계 경계(이 모듈이 *직접* 하지 않는 것):
  · 얼굴 검출·임베딩은 **FaceEngine 추상화**(engine.detect/embed)로만 한다
    (엔진 내부 가정 0 — 절대원칙 6, 엔진 교체 2일).
  · 암호화는 **crypto**(Crypto)로만 한다(키는 모른다 — D-12 키-DB 분리).
  · DB 접근은 **repo**(app.db.repository 함수형)로만 한다(SQL 단일 경계 — I4).
  · 동의 철회·완전삭제는 **I4 withdraw_member 에 위임**한다(중복 구현 금지 —
    물리 완전성·WAL 절단·audit 합류는 I4 가 단일 소유).

평문 사진 비영속(절대원칙 5 · D-11/D-13): 원본 사진의 평문(bytes·디코드 프레임)은
모든 함수에서 *지역변수로만* 존재하며 디스크에 저장하지 않는다(cv2.imwrite·tofile
금지). 영속되는 것은 암호문 BLOB(photos.image_enc)뿐이다. 입력은 메모리 bytes 또는
사용자가 지정한 외부 파일에서 *읽기만* 한다(imread_kr — 한글 경로 안전).

[D1] 동의 없는 생체저장 금지(D-11): enroll_member_face 는 add_photo/add_embedding
([D1] 게이트)을 호출하므로 active 한 biometric_longterm 동의가 없으면 거부된다.
정상 경로는 grant_biometric_consent 로 동의를 먼저 만든 뒤 등록하는 것이다. I7 은
저장 전에 동의를 친절히 선확인해(repository 게이트 의존 + 사용자 안내) 비개발자
교역자가 'PermissionError' 대신 다음 행동을 알 수 있게 한다.

로컬 전용(절대원칙 1): 네트워크 호출 0. 얼굴/사진/임베딩 외부 전송 0.
GPU 비의존(절대원칙 3): CPU 동작(엔진이 보장). 신규 의존성 0(numpy·cv2·openpyxl·
표준만 — openpyxl 은 스택 확정).
Mac+Win(절대원칙 4): pathlib·표준만, 경로 하드코딩 0, fcntl 0. 한글 경로·한글
파일명 안전(imread_kr·pathlib.glob).
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

import cv2
import numpy as np

import config

# 일괄 등록 시 순회할 이미지 확장자(소문자 비교 — 대소문자 무관).
_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".webp"})

# 생체 등록의 동의 종류(D-11 — biometric_longterm). repository [D1] 게이트가 이
# 종류·withdrawn_at IS NULL 로 active 동의를 검증한다(다른 종류는 게이트 통과 못 함).
CONSENT_TYPE_BIOMETRIC = "biometric_longterm"


# ═════════════════════════════════════════════════════════════════════════════
# 교적 시스템 컬럼 매핑 (§7.4 E3 — 헤더 변형 흡수)
# ═════════════════════════════════════════════════════════════════════════════
# 교적 시스템 엑셀 헤더는 교회·버전마다 표기가 조금씩 다르다(예: '교번' vs
# '교적번호' vs '교인번호'). 정규화한 헤더 문자열 → members 컬럼명으로 매핑해
# 변형을 흡수한다. 정규화 = 공백·괄호 제거 + 소문자(영문) — 한글은 그대로.
#
# 미매핑 헤더(주소·전화 등 import 대상 외)는 무시한다(§7.4: "미매핑 헤더 무시").
_HEADER_ALIASES: dict[str, str] = {
    # 이름(필수)
    "이름": "name",
    "성명": "name",
    "교인명": "name",
    "성도명": "name",
    # 교번(필수, UNIQUE)
    "교번": "church_number",
    "교적번호": "church_number",
    "교인번호": "church_number",
    "교적": "church_number",
    "번호": "church_number",
    "교번호": "church_number",
    # 부서/교구(선택)
    "부서": "department",
    "교구": "department",
    "소속": "department",
    "부서명": "department",
    "교구명": "department",
    # 구역(선택)
    "구역": "district",
    "구역명": "district",
    "속회": "district",
    "목장": "district",
    # 생년(선택)
    "생년": "birth_year",
    "출생년도": "birth_year",
    "출생연도": "birth_year",
    "생년월일": "birth_year",
    "출생일": "birth_year",
    "생일": "birth_year",
    "나이": "birth_year",
}


def _normalize_header(raw) -> str:
    """엑셀 헤더 셀 값을 매핑 조회용 키로 정규화한다(변형 흡수).

    공백·괄호·점·하이픈을 제거하고 영문은 소문자로 낮춘다(한글은 보존). 예:
    '교번 (교적번호)' → '교번교적번호'? 가 아니라 — 괄호 안 별칭이 흔하므로
    괄호 *앞* 토큰만 취한다('교번(교적번호)' → '교번'). 매핑은 첫 토큰 우선.
    """
    if raw is None:
        return ""
    s = str(raw).strip()
    # 괄호 별칭은 첫 토큰만 사용('교번(교적번호)' → '교번').
    for opener in ("(", "（", "["):
        if opener in s:
            s = s.split(opener, 1)[0].strip()
            break
    # 잔여 공백·구분문자 제거(헤더 표기 흔들림 흡수).
    for ch in (" ", "\t", ".", "-", "_", "/", "·"):
        s = s.replace(ch, "")
    return s.lower()


def _resolve_header_map(header_row) -> dict[int, str]:
    """엑셀 헤더 행(셀 값 시퀀스)을 {열 인덱스: members 컬럼} 으로 해석한다.

    같은 members 컬럼으로 매핑되는 헤더가 둘 이상이면 *처음 등장한 열*을 채택한다
    (중복 흡수 — 예: '교번'과 '교적번호'가 둘 다 있으면 앞 열). 매핑 안 되는 헤더는
    결과에서 제외한다(무시 — §7.4).
    """
    col_map: dict[int, str] = {}
    taken: set[str] = set()
    for idx, cell in enumerate(header_row):
        key = _normalize_header(cell)
        if not key:
            continue
        member_col = _HEADER_ALIASES.get(key)
        if member_col is None or member_col in taken:
            continue
        col_map[idx] = member_col
        taken.add(member_col)
    return col_map


def _parse_birth_year(raw):
    """생년 셀을 정수 출생연도로 파싱한다(실패 시 (None, 경고문) — 행 거부 아님).

    허용: 정수/실수(2020.0 → 2020), 'YYYY'·'YYYY-MM-DD'·'YYYY.MM.DD'·'YYYY년..'
    형태에서 앞 4자리 연도 추출. datetime(엑셀 날짜 셀) → .year. 범위(1900~현재)를
    벗어나면 경고하고 NULL.

    Returns:
        (birth_year:int|None, warning:str|None) — 파싱 실패면 (None, 사유).
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, None  # 결측은 정상(선택 항목) — 경고도 없음.

    # 엑셀 날짜 셀(openpyxl 이 datetime 으로 반환) — 연도만 취한다.
    if isinstance(raw, datetime):
        year = raw.year
    elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
        year = int(raw)
    else:
        # 문자열 — 앞 4자리 연속 숫자를 연도로 추출('1985년생', '1985-03-02' 등).
        s = str(raw).strip()
        digits = ""
        for ch in s:
            if ch.isdigit():
                digits += ch
                if len(digits) == 4:
                    break
            elif digits:
                break  # 숫자 묶음이 끊기면 거기까지(앞 토큰 우선).
        if len(digits) < 4:
            return None, f"생년 '{raw}' 을(를) 연도로 읽을 수 없어 비워 둡니다."
        year = int(digits)

    this_year = datetime.now().year
    if not (1900 <= year <= this_year):
        return None, f"생년 '{raw}'(연도 {year})이 올바른 범위를 벗어나 비워 둡니다."
    return year, None


# ═════════════════════════════════════════════════════════════════════════════
# 반환 자료구조 (§7.4 — frozen dataclass)
# ═════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class ImportReport:
    """import_members_from_roster 의 결과 요약(불변 — 부분성공 허용).

    created    : 새로 생성한 member 수.
    skipped    : [(엑셀 행번호, 사유)] — 필수(이름·교번) 결측으로 거부한 행.
    duplicates : [(엑셀 행번호, church_number)] — 이미 존재하는 교번이라 신규 생성을
                 건너뛴 행(자동 덮어쓰기 금지 — 갱신은 운영자 명시 후 update_member).
    warnings   : [(엑셀 행번호, 경고문)] — 생성은 했으나 일부 값이 NULL 처리된 경고
                 (예: 생년 파싱 실패). 행 거부가 아님.
    updated    : (교적 시스템 HTML 어댑터·v5) 이름으로 기존 정식 교인을 찾아 명단 메타만
                 멱등 갱신한 수(생체·dept 무접촉). openpyxl 경로는 0 유지.
    """

    created: int
    skipped: list = field(default_factory=list)
    duplicates: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    updated: int = 0


@dataclass(frozen=True)
class EnrollResult:
    """enroll_member_face 1건 등록 결과(불변 — §7.4).

    member_id    : 등록 대상 교인(가명).
    embedding_id : 저장된 embeddings.id.
    photo_id     : 저장된 photos.id.
    quality      : 이 등록 임베딩의 품질점수(0~1, 높을수록 양질 — §1.3 writer=I7).

    **평문 사진/임베딩을 담지 않는다**(절대원칙 5 — 결과는 비식별 메타만).
    """

    member_id: int
    embedding_id: int
    photo_id: int
    quality: float


@dataclass(frozen=True)
class BatchEnrollReport:
    """enroll_faces_from_folder 의 결과 요약(불변 — 부분성공 허용).

    enrolled : [EnrollResult ...] — 성공 등록 결과(파일별 1건).
    failed   : [(파일명, 사유)] — 교번 미매칭·얼굴 0개·동의 없음·디코딩 실패 등.
    """

    enrolled: list = field(default_factory=list)
    failed: list = field(default_factory=list)


# ═════════════════════════════════════════════════════════════════════════════
# 1. 명단 import (§7.4 E3 — 사진·생체와 분리 경로)
# ═════════════════════════════════════════════════════════════════════════════
def import_members_from_roster(
    xlsx_path: Path, *, conn, repo, audit=None
) -> ImportReport:
    """교적 시스템 엑셀 명단을 members 메타로 적재한다(§7.4 E3 컬럼매핑).

    openpyxl 로 첫 시트를 읽어 1행을 헤더로 해석하고(변형 흡수 — _HEADER_ALIASES),
    이후 각 데이터 행을 members 1건으로 생성한다. **생체·동의·사진은 적재하지
    않는다**(분리 경로 — 생체 등록은 동의 후 enroll_member_face 로). 부분성공을
    허용한다(한 행 실패가 전체를 중단시키지 않음).

    행 처리 규칙(§7.4 표):
      · 이름·교번 **필수** — 결측 시 행 거부(ImportReport.skipped 에 행번호·사유).
      · 교번 **UNIQUE** — 이미 존재하면 신규 생성하지 않고 보고(duplicates). 자동
        덮어쓰기 금지(기존 갱신은 운영자 명시 후 update_member — 본 import 는 보고만).
      · 부서·구역 선택(NULL 허용). 생년 정수 파싱 실패 시 NULL+경고(행 거부 아님).

    [audit 정책]: 대량 명단 import 는 행 단위 audit 가 과다하고(수백 행), §4.2 audit
    의 핵심 대상은 *생체 동작*(enroll·withdraw·delete 등)이다 — 명단 메타 적재는
    민감 생체 동작이 아니다. 또한 ACTIONS 열거에 'import' action 이 없어 행 단위
    audit.log 호출은 ValueError 가 된다. 따라서 import 자체는 audit 를 기록하지 않는다
    (audit 인자는 시그니처 계약 유지를 위해 받되 미사용 — 생체 등록·철회가 핵심 audit
    대상). 운영 추적이 필요하면 호출자(UI)가 요약 1건을 별도로 남길 수 있다.

    Args:
        xlsx_path: 교적 시스템 엑셀 파일 경로(str/Path — openpyxl 은 유니코드 경로 안전).
        conn: init_db.connect() 연결(isolation_level=None autocommit). repo 공유.
        repo: app.db.repository 모듈(함수형 — 첫 인자 conn).
        audit: app.security.audit.Audit(미사용 — 위 [audit 정책] 근거). 기본 None.

    Returns:
        ImportReport(created, skipped, duplicates, warnings).

    Raises:
        FileNotFoundError: 엑셀 파일이 없을 때(친절한 한국어).
        ValueError: 엑셀을 열 수 없거나(손상) 헤더에서 필수 컬럼(이름·교번)을
            찾지 못할 때(친절한 한국어 — 교적 시스템 출력 형식 안내).
    """
    from openpyxl import load_workbook

    _ = audit  # 계약상 주입(미사용 — 위 [audit 정책]).

    p = Path(xlsx_path)
    if not p.exists():
        raise FileNotFoundError(
            f"교인 명단 엑셀 파일을 찾을 수 없습니다: {p}\n"
            "교적 시스템에서 내보낸 엑셀(.xlsx) 파일의 경로를 다시 확인해 주세요."
        )

    # read_only=True: 대용량(수백 행)도 메모리 효율적으로 행 스트리밍. data_only=True:
    # 수식 셀은 계산된 값으로(교적 시스템 출력은 보통 값이지만 안전).
    try:
        wb = load_workbook(filename=str(p), read_only=True, data_only=True)
    except Exception as exc:  # openpyxl 은 다양한 예외 — 비개발자용 한국어로 래핑.
        raise ValueError(
            f"교인 명단 엑셀 파일을 열 수 없습니다(손상되었거나 .xlsx 형식이 "
            f"아닐 수 있습니다): {p}\n다른 파일을 지정하거나 교적 시스템에서 다시 "
            f"내보내 주세요.\n(기술 정보: {exc})"
        ) from exc

    try:
        ws = wb.active  # 첫(활성) 시트.
        rows = ws.iter_rows(values_only=True)

        # ── 헤더 행 탐색: 첫 비어있지 않은 행을 헤더로 본다 ──────────────────
        header_row = None
        header_excel_no = 0
        for excel_no, row in enumerate(rows, start=1):
            if row is None:
                continue
            if any(c is not None and str(c).strip() for c in row):
                header_row = row
                header_excel_no = excel_no
                break
        if header_row is None:
            raise ValueError(
                f"교인 명단 엑셀이 비어 있습니다: {p}\n첫 행에 '이름'·'교번' 같은 "
                "머리글이 있어야 합니다(교적 시스템 명단 내보내기 형식)."
            )

        col_map = _resolve_header_map(header_row)
        # 필수 컬럼(이름·교번)이 헤더에 없으면 import 진행 불가(친절한 안내).
        present = set(col_map.values())
        missing_required = [
            ("이름", "name"), ("교번", "church_number"),
        ]
        miss = [k for k, v in missing_required if v not in present]
        if miss:
            raise ValueError(
                "교인 명단에서 필수 항목을 찾지 못했습니다: "
                + ", ".join(miss)
                + ".\n첫 행 머리글에 '이름'과 '교번(교적번호)' 열이 있어야 합니다 "
                "— 교적 시스템에서 이 두 항목을 포함해 다시 내보내 주세요."
            )

        created = 0
        skipped: list = []
        duplicates: list = []
        warnings: list = []

        # ── 데이터 행 처리(헤더 다음 행부터) ────────────────────────────────
        excel_no = header_excel_no
        for row in rows:
            excel_no += 1
            if row is None:
                continue
            # 완전 빈 행은 조용히 건너뛴다(엑셀 말미 공백 행 흔함 — 거부 보고 불필요).
            if not any(c is not None and str(c).strip() for c in row):
                continue

            # 셀 추출(열 인덱스 → members 컬럼). 행 길이가 짧으면 결측으로 처리.
            vals: dict[str, object] = {}
            for idx, member_col in col_map.items():
                vals[member_col] = row[idx] if idx < len(row) else None

            name = vals.get("name")
            church_number = vals.get("church_number")
            name_s = str(name).strip() if name is not None else ""
            church_s = str(church_number).strip() if church_number is not None else ""

            # ── 필수(이름·교번) 결측 거부 ──────────────────────────────────
            if not name_s and not church_s:
                skipped.append((excel_no, "이름과 교번이 모두 비어 있습니다."))
                continue
            if not name_s:
                skipped.append((excel_no, "이름이 비어 있습니다(필수 항목)."))
                continue
            if not church_s:
                skipped.append(
                    (excel_no, f"교번이 비어 있습니다(이름: {name_s}, 필수 항목).")
                )
                continue

            # ── 교번 UNIQUE — 이미 존재하면 신규 생성 금지·보고 ────────────
            existing = repo.find_member_by_church_number(conn, church_s)
            if existing is not None:
                duplicates.append((excel_no, church_s))
                continue

            # ── 선택 항목(부서·구역·생년) 정규화 ──────────────────────────
            dept = vals.get("department")
            dept_s = str(dept).strip() if dept is not None and str(dept).strip() else None
            dist = vals.get("district")
            dist_s = str(dist).strip() if dist is not None and str(dist).strip() else None
            birth_year, warn = _parse_birth_year(vals.get("birth_year"))
            if warn is not None:
                warnings.append((excel_no, f"{name_s}: {warn}"))

            # ── members 메타 생성(생체·동의·사진 없음 — 분리 경로) ─────────
            #   consent_date 는 명단 import 시점엔 미상(생체 동의 시 grant 가 기록).
            repo.create_member(
                conn,
                name_s,
                church_number=church_s,
                department=dept_s,
                district=dist_s,
                birth_year=birth_year,
                consent_date=None,
            )
            created += 1

        return ImportReport(
            created=created,
            skipped=skipped,
            duplicates=duplicates,
            warnings=warnings,
        )
    finally:
        wb.close()  # read_only 워크북 자원 해제(파일 핸들).


# ═════════════════════════════════════════════════════════════════════════════
# 1-B. 교적 시스템 HTML(.xls) 어댑터 + 매핑A (v5 — 출석부 정책 대개편 2026-06-15)
# ═════════════════════════════════════════════════════════════════════════════
# 교적 시스템의 "엑셀 내보내기"는 확장자만 .xls 일 뿐 실체는 HTML 테이블
# (`<table id="mainResult">`, 교인별 중첩 table)이다 — openpyxl 은 못 읽는다(실데이터
# 100% 거부). 그래서 표준 라이브러리 html.parser 만으로 읽는 전용 어댑터를 둔다
# (신규 의존성 0). 레거시 openpyxl 경로(import_members_from_roster)와 분리하며,
# 특히 _HEADER_ALIASES 를 **공유하지 않는다** — 교적 시스템 HTML 의 `번호` 셀은 매 내보내기
# 마다 재배열되는 비영속 순번이라, 이를 교번(UNIQUE)으로 흘리면 안 되기 때문이다(트랩).
#
# 실측 근거(다교구 명단·독립 재현):
#   · 교인별 15필드(이름(직분)/배우자/…/목장/목자/선교회/…).
#   · 이름 셀 = `<span ...><span onclick="RigthPerosonModify('id')">홍길동</span></span>
#                \xa0(권사 시무권사)\xa0남` — NBSP(\xa0) 구분자·복합 직분·성별.
#     ★이름에 내부 공백이 있는 사람 존재(예 "김 원"·외국인 "피스 치케지 뉴오구"):
#       태그 제거 후 공백 분할은 이름을 파손한다 → 반드시 **onclick 내부 span 텍스트**
#       에서 이름을 뽑는다(환각0 실측 발견).
#   · 교구는 목장 셀에 박혀 있다: `장년 > 3교구(사랑) > 3-01` → department="1교구"
#     (N교구(이름) 패턴), district="3-01"(말단). 패턴 실패(예 "장년 > 목회자")는
#     파일명/디렉터리 힌트로 fallback.
#   · 선교회 = 전용 컬럼(mission_group). 직분 원문 = title_raw('성도'/공란은 표시 생략).


@dataclass(frozen=True)
class RosterMember:
    """교적 시스템 HTML 1행을 파싱한 결과(순수·DB 무관 — 골든 회귀 대상).

    name         : 교인 이름(내부 onclick span 에서 추출·정규화. 내부 공백 보존).
    title_raw    : 직분 원문(복합 "권사 시무권사" 보존). 공란/'성도'면 None 이 아니라
                   원문 그대로 — 단 빈 괄호 '()'는 None. 표시 생략은 상위 계층이 판단.
    gender       : '남'|'여'|None(표시 보조 — members 스키마엔 저장 안 함).
    department   : 교구("X교구" 고정). 목장 셀 N교구(이름) → 실패 시 힌트 fallback.
    district     : 목장(목장 셀 말단 세그먼트, 예 "3-01").
    mission_group: 선교회(공란이면 None).
    raw_mokjang  : 원본 목장 셀(진단·미리보기용).
    jeokjeok_id  : 교적 id(이름 span onclick RigthPerosonModify('<id>') — 안정·고유 키).
                   church_number 로 채택(번호 순번 셀과 다름). 사진 URL id 와 동일.
    photo_url    : 교적사진 URL(DisplayImage.ashx?id=<교적id>). 다운로드는 별도 단계(J-2).
    """

    name: str
    title_raw: str | None
    gender: str | None
    department: str | None
    district: str | None
    mission_group: str | None
    raw_mokjang: str | None
    jeokjeok_id: str | None = None
    photo_url: str | None = None


# 교적 시스템 HTML 의 이름(직분) 라벨(정규화 후 비교). 이 라벨이 한 사람 레코드의 시작.
_ROSTER_NAME_LABEL = "이름 (직분)"
_ROSTER_MOKJANG_LABEL = "목장"
_ROSTER_MISSION_LABEL = "선교회"


def _normalize_cell(s) -> str:
    """교적 시스템 셀 텍스트를 정규화한다 — \\xa0(NBSP)→공백, NFC, 중복공백 축약, strip.

    이 정규화를 **분해보다 먼저** 하지 않으면 NBSP 구분자 때문에 일반 \\s 매칭이 전부
    실패한다(전원 파싱 실패). html.parser(convert_charrefs=True)가 &nbsp; 를
    '\\xa0' 로 디코드하므로 여기서 일반 공백으로 바꾼 뒤 NFC 정규화한다.
    """
    if s is None:
        return ""
    t = unicodedata.normalize("NFC", str(s).replace("\xa0", " "))
    return re.sub(r"\s+", " ", t).strip()


def _split_name_title_gender(name_text: str, value_text: str) -> tuple[str, str | None, str | None]:
    """이름 셀에서 (이름, 직분원문, 성별)을 분리한다.

    이름 = onclick 내부 span 텍스트(name_text — 내부 공백 보존). 직분 = 값 셀 전체
    텍스트(value_text)의 첫 괄호 안 원문(빈 괄호는 None). 성별 = 값 셀 말미 남/여.
    """
    name = _normalize_cell(name_text)
    v = _normalize_cell(value_text)
    m = re.search(r"\(([^)]*)\)", v)
    title = _normalize_cell(m.group(1)) if m else ""
    title = title or None  # 빈 괄호 '()' → None
    gm = re.search(r"([남여])\s*$", v)
    gender = gm.group(1) if gm else None
    return name, title, gender


def _dept_from_mokjang(mokjang: str, fallback: str | None) -> str | None:
    """목장 셀에서 교구("X교구")를 추출한다 — `N교구(이름)` 패턴 1차, 실패 시 fallback."""
    m = re.search(r"\d+\s*교구\s*\(([^)]+)\)", mokjang)
    if m:
        return f"{m.group(1).strip()}교구"
    return fallback


def _district_from_mokjang(mokjang: str) -> str | None:
    """목장 셀 말단 세그먼트(예 "3-01"·"목회자")를 구역(district)으로 추출한다."""
    parts = [p.strip() for p in mokjang.split(">")]
    parts = [p for p in parts if p]
    return parts[-1] if parts else None


def _dept_hint_from_path(path) -> str | None:
    """파일 경로(파일명·상위 디렉터리)에서 'X교구' 힌트를 뽑는다(목장 패턴 fallback용)."""
    p = Path(path)
    for cand in (p.stem, p.parent.name):
        m = re.search(r"([가-힣]+교구)", cand)
        if m:
            return m.group(1)
    return None


class _RosterHtmlParser(HTMLParser):
    """교적 시스템 HTML 테이블에서 (라벨, 값텍스트, 이름텍스트) 쌍을 문서 순서로 수집한다.

    tdtitle4 클래스 td = 라벨, 그 *다음* td = 값 셀. 값 셀이 중첩 table 을 품어도
    td 깊이를 세어 정확히 닫는다. 이름은 값 셀 안의 onclick="RigthPerosonModify(...)"
    span 텍스트만 따로 모은다(내부 공백 보존·태그분할 파손 방지).
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.pairs: list[tuple[str, str, str, str]] = []
        self._state: str | None = None  # None|'label'|'value'
        self._label_buf: list[str] = []
        self._value_buf: list[str] = []
        self._name_buf: list[str] = []
        self._name_id: str = ""  # 이름 span onclick 의 교적 id(RigthPerosonModify('<id>'))
        self._cur_label: str = ""
        self._pending_value = False
        self._value_td_depth = 0
        self._capturing_name = False
        self._name_span_depth = 0

    def handle_starttag(self, tag, attrs):
        ad = dict(attrs)
        cls = ad.get("class") or ""
        if tag == "td" and "tdtitle4" in cls:
            self._state = "label"
            self._label_buf = []
            return
        if self._pending_value and tag == "td":
            self._state = "value"
            self._value_buf = []
            self._name_buf = []
            self._name_id = ""
            self._value_td_depth = 1
            self._capturing_name = False
            self._name_span_depth = 0
            self._pending_value = False
            return
        if self._state == "value":
            if tag == "td":
                self._value_td_depth += 1
            if tag == "span":
                onclick = ad.get("onclick") or ""
                if "RigthPerosonModify" in onclick:
                    self._capturing_name = True
                    self._name_span_depth = 1
                    # 교적 id 추출(RigthPerosonModify('<id>')) — 이름 span 1회만.
                    mid = re.search(r"RigthPerosonModify\('(\d+)'\)", onclick)
                    if mid and not self._name_id:
                        self._name_id = mid.group(1)
                elif self._capturing_name:
                    self._name_span_depth += 1

    def handle_data(self, data):
        if self._state == "label":
            self._label_buf.append(data)
        elif self._state == "value":
            self._value_buf.append(data)
            if self._capturing_name:
                self._name_buf.append(data)

    def handle_endtag(self, tag):
        if self._state == "label" and tag == "td":
            self._cur_label = _normalize_cell("".join(self._label_buf))
            self._state = None
            self._pending_value = True
            return
        if self._state == "value":
            if tag == "span" and self._capturing_name:
                self._name_span_depth -= 1
                if self._name_span_depth <= 0:
                    self._capturing_name = False
            elif tag == "td":
                self._value_td_depth -= 1
                if self._value_td_depth <= 0:
                    self.pairs.append(
                        (self._cur_label, "".join(self._value_buf),
                         "".join(self._name_buf), self._name_id)
                    )
                    self._state = None


def parse_roster_html(html_text: str, *, dept_hint: str | None = None) -> list[RosterMember]:
    """교적 시스템 HTML(.xls 본문 문자열)을 RosterMember 리스트로 파싱한다(순수·DB 무관).

    레코드 경계 = '이름 (직분)' 라벨 등장(15필드 고정 가정에 의존하지 않아 결측에 견고).
    """
    parser = _RosterHtmlParser()
    parser.feed(html_text)

    # 교적사진 URL 템플릿(호스트 교회마다 다름) — 문서서 1회 추출 후 교적 id 로 채운다.
    # 예: https://<church-record-system-host>/Handler/DisplayImage.ashx?id=<id>
    url_m = re.search(r"(https?://[^\"'\s]*DisplayImage\.ashx\?id=)\d+", html_text)
    url_prefix = url_m.group(1) if url_m else None

    records: list[dict] = []
    cur: dict | None = None
    for label, value_text, name_text, name_id in parser.pairs:
        if label == _ROSTER_NAME_LABEL:
            if cur is not None:
                records.append(cur)
            cur = {"_name_value": value_text, "_name_text": name_text, "_name_id": name_id}
        elif cur is not None:
            cur[label] = value_text
    if cur is not None:
        records.append(cur)

    out: list[RosterMember] = []
    for rec in records:
        name, title, gender = _split_name_title_gender(
            rec.get("_name_text", ""), rec.get("_name_value", "")
        )
        if not name:
            continue  # 이름 없는 레코드는 골격에 넣지 않는다(방어).
        mokjang = _normalize_cell(rec.get(_ROSTER_MOKJANG_LABEL, ""))
        mission = _normalize_cell(rec.get(_ROSTER_MISSION_LABEL, "")) or None
        jid = (rec.get("_name_id") or "").strip() or None
        photo_url = (url_prefix + jid) if (url_prefix and jid) else None
        out.append(
            RosterMember(
                name=name,
                title_raw=title,
                gender=gender,
                department=_dept_from_mokjang(mokjang, dept_hint),
                district=_district_from_mokjang(mokjang),
                mission_group=mission,
                raw_mokjang=mokjang or None,
                jeokjeok_id=jid,
                photo_url=photo_url,
            )
        )
    return out


def import_members_from_roster_html(
    html_path,
    *,
    conn,
    repo,
    department_hint: str | None = None,
    audit=None,
    dry_run: bool = False,
) -> ImportReport:
    """교적 시스템 HTML(.xls) 명단을 members 메타로 적재한다(매핑A·v5·멱등).

    매핑(운영자 확정 매핑A): department=교구("X교구")·district=목장·
    mission_group=선교회·title_raw=직분원문. **church_number 는 NULL 강제**(교적 시스템
    '번호'는 비영속 순번이라 교번으로 쓰지 않는다).

    멱등(재import 안전): 이름으로 기존 **정식** 교인을 찾으면(resolve_member_by_name)
    신규 생성하지 않고 명단 메타(district·mission_group·title_raw)만 갱신한다
    (update_member_import_meta). 이때 **department·name·생체(embeddings)·동의
    (consents)·잠정 갤러리(person_faces)는 일절 건드리지 않는다** — 핵심 불변 게이트
    (기존 정식 교인 dept 유지·생체 byte-identical 불변). 동명 정식이 2명+이면 자동
    분기 금지(skipped 보고 — 교역자 확인).

    dry_run=True 면 DB 에 쓰지 않고 분류 카운트만 집계해 반환한다(미리보기용).

    Args:
        html_path: 교적 시스템 .xls(HTML) 파일 경로.
        conn: init_db.connect() 연결(autocommit). repo 공유.
        repo: app.db.repository 모듈(함수형).
        department_hint: 목장 패턴 실패 시 쓸 교구 힌트(미지정 시 파일명/디렉터리에서 추론).
        audit: 계약상 주입(미사용 — 명단 메타 적재는 생체 audit 대상 아님).
        dry_run: True 면 쓰기 없이 카운트만(미리보기).

    Returns:
        ImportReport(created, updated, skipped, duplicates, warnings).

    Raises:
        FileNotFoundError: 파일이 없을 때(친절한 한국어).
        ValueError: HTML 에서 교인 레코드를 하나도 찾지 못할 때(형식 안내).
    """
    _ = audit  # 계약상 주입(미사용).
    p = Path(html_path)
    if not p.exists():
        raise FileNotFoundError(
            f"교인 명단 파일을 찾을 수 없습니다: {p}\n"
            "교적 시스템에서 내보낸 명단(.xls) 파일의 경로를 다시 확인해 주세요."
        )

    try:
        html_text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        html_text = p.read_text(encoding="cp949", errors="replace")

    hint = department_hint or _dept_hint_from_path(p)
    members = parse_roster_html(html_text, dept_hint=hint)
    if not members:
        raise ValueError(
            f"교인 명단에서 교인 정보를 찾지 못했습니다: {p}\n"
            "교적 시스템 '교인명부' 화면에서 '엑셀' 내보내기로 받은 파일이어야 합니다 "
            "(이름·목장·선교회가 포함된 HTML 표 형식)."
        )

    created = 0
    updated = 0
    skipped: list = []
    duplicates: list = []
    warnings: list = []

    for idx, m in enumerate(members, start=1):
        if m.department is None:
            warnings.append((idx, f"{m.name}: 교구를 판정하지 못해 부서가 비었습니다(목장: {m.raw_mokjang})."))

        # ── 멱등 매칭: ① 교적 id(church_number·안정 키) 우선 → ② 이름 fallback ──
        existing = (
            repo.find_member_by_church_number(conn, m.jeokjeok_id)
            if m.jeokjeok_id else None
        )
        if existing is not None:
            # 교적 id 로 이미 존재 → 메타만 멱등 갱신(church_number 이미 있음·생체 무접촉).
            if not dry_run:
                repo.update_member_import_meta(
                    conn, existing.id,
                    district=m.district, mission_group=m.mission_group, title_raw=m.title_raw,
                )
            updated += 1
            duplicates.append((idx, m.name))
            continue

        # 교적 id 미존재 → 이름으로 기존 정식(예: church_number NULL 인 기존 18) 탐색.
        mid, status = resolve_member_by_name(conn, repo, m.name)
        if status == "ambiguous":
            skipped.append((idx, f"{m.name}: 동명 정식 교인이 2명 이상 — 교역자 확인 필요."))
            continue
        if status == "ok":
            # 기존 정식 교인 — 교적 id(church_number) 백필 + 메타 갱신(생체 무접촉·dept 유지).
            if not dry_run:
                repo.update_member_import_meta(
                    conn, mid,
                    district=m.district, mission_group=m.mission_group, title_raw=m.title_raw,
                    church_number=m.jeokjeok_id,
                )
            updated += 1
            duplicates.append((idx, m.name))
        else:  # not_found → 신규 골격 생성(church_number = 교적 id·안정 키)
            if not dry_run:
                repo.create_member(
                    conn,
                    m.name,
                    church_number=m.jeokjeok_id,
                    department=m.department,
                    district=m.district,
                    birth_year=None,
                    consent_date=None,
                    mission_group=m.mission_group,
                    title_raw=m.title_raw,
                )
            created += 1

    return ImportReport(
        created=created,
        skipped=skipped,
        duplicates=duplicates,
        warnings=warnings,
        updated=updated,
    )


# ═════════════════════════════════════════════════════════════════════════════
# 2. 동의 생성·재확인 (D-11 — 생체 등록 선행)
# ═════════════════════════════════════════════════════════════════════════════
def grant_biometric_consent(
    member_id,
    *,
    conn,
    repo,
    purpose,
    items,
    granted_at,
    reaffirm_due_at,
) -> int:
    """생체정보·장기보존 동의(biometric_longterm)를 생성하고 consent_id 를 반환한다.

    [D1] 정상 경로: enroll_member_face 전에 이 함수로 동의를 먼저 만든다(동의 없는
    생체저장 차단 — D-11). repository 의 add_photo/add_embedding 게이트가 이
    type='biometric_longterm' AND withdrawn_at IS NULL 동의를 요구한다.

    members.consent_date 도 함께 기록한다(이 동의로 생체등록이 가능해진 시점 표시 —
    import 시엔 비어 있던 값을 채운다). 동의 자체는 생체 BLOB 을 만들지 않으므로
    audit('enroll')은 실제 등록(enroll_member_face) 시점에 남긴다(동의만으로는
    아직 생체가 저장되지 않음 — 등록이 핵심 audit 대상).

    Args:
        member_id: 동의 대상 교인(가명).
        conn: init_db.connect() 연결. repo 공유.
        repo: app.db.repository 모듈(함수형).
        purpose: 동의 목적 문구(D-11 — 예: '주일예배 출석 자동기록').
        items: 동의 항목 문구(D-11 — 예: '얼굴 임베딩·원본사진 장기보존').
        granted_at: 동의 받은 시각(ISO8601).
        reaffirm_due_at: 다음 재확인 기한(ISO8601 — D-11 연 1회). NULL 허용.

    Returns:
        생성된 consent_id.

    Raises:
        ValueError: member 가 존재하지 않을 때(친절한 한국어).
    """
    member = repo.get_member(conn, member_id)
    if member is None:
        raise ValueError(
            f"동의를 받을 교인을 찾을 수 없습니다(번호 {member_id}) — 먼저 교인을 "
            "명단에 등록한 뒤 동의를 받아 주세요."
        )

    consent_id = repo.create_consent(
        conn,
        member_id,
        CONSENT_TYPE_BIOMETRIC,
        purpose,
        items,
        granted_at,
        reaffirm_due_at,
    )
    # members.consent_status 는 스키마 기본 'active'. consent_date 를 동의 시각으로
    # 채운다(import 시엔 None 이던 값 — 이 동의로 생체등록 가능해진 시점 표시).
    repo.update_member(conn, member_id, consent_date=granted_at)
    return int(consent_id)


def list_reaffirm_due(as_of, *, conn, repo) -> list:
    """재확인 기한(reaffirm_due_at)이 도래한 유효 동의 목록을 반환한다(D-11 연 1회).

    repository.list_consents_due_reaffirm 에 위임한다(철회된 동의 제외). 호출자(UI)는
    이 목록을 교역자에게 보여 재확인을 유도하고, 확인되면 reaffirm_consent 로 기한을
    갱신한다(미갱신 시 다음 회차 갤러리에서 격리 — load_gallery_enc 의 [D2] 필터).

    Args:
        as_of: 기준 시각(ISO8601 — 보통 현재시각). 이 시각 이하로 도래한 동의 대상.
        conn: 연결. repo 공유.
        repo: app.db.repository 모듈.

    Returns:
        list[Consent] — reaffirm_due_at 오름차순(임박 순).
    """
    return repo.list_consents_due_reaffirm(conn, as_of)


def reaffirm_consent(
    member_id, *, conn, repo, audit, new_reaffirm_due_at, verified_by
) -> None:
    """member 의 유효 동의 재확인을 기록한다(다음 기한으로 갱신 — D-11 연 1회).

    교역자가 교인에게 동의 유지를 재확인하면, 해당 member 의 active(withdrawn_at IS
    NULL) biometric_longterm 동의의 reaffirm_due_at 을 다음 기한으로 당긴다(보통
    +1년). 이로써 다음 회차 갤러리 격리([D2])를 면한다. audit('reaffirm') 1건을
    가명 기록한다(§4.2 — D-15).

    repository 에 consents.reaffirm_due_at 갱신 전용 헬퍼가 없고 repository 수정은
    금지이므로, 이 모듈에서 conn 으로 직접 1줄 UPDATE 를 실행한다(파라미터 바인딩 —
    인젝션 0). audit 는 같은 conn 에 합류시켜 갱신과 함께 기록한다(원자 — ADV-2).

    Args:
        member_id: 재확인 대상 교인(가명).
        conn: 연결. repo·audit 공유.
        repo: app.db.repository 모듈.
        audit: app.security.audit.Audit(conn 합류 호출 — 'reaffirm').
        new_reaffirm_due_at: 갱신할 다음 재확인 기한(ISO8601).
        verified_by: 재확인한 운영자 역할/세션(실명 아님 — audit user).

    Raises:
        ValueError: member 에 유효한 biometric_longterm 동의가 없을 때(친절한 한국어).
    """
    member = repo.get_member(conn, member_id)
    if member is None:
        raise ValueError(
            f"재확인할 교인을 찾을 수 없습니다(번호 {member_id})."
        )

    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "UPDATE consents SET reaffirm_due_at = ? "
            "WHERE member_id = ? AND type = ? AND withdrawn_at IS NULL",
            (new_reaffirm_due_at, member_id, CONSENT_TYPE_BIOMETRIC),
        )
        if cur.rowcount == 0:
            # 유효 동의가 없으면 재확인할 대상이 없다 — 롤백 후 친절히 거부.
            conn.execute("ROLLBACK")
            raise ValueError(
                f"이 교인에게는 재확인할 유효한 생체정보 동의가 없습니다(번호 "
                f"{member_id}) — 먼저 동의를 받아 주세요(이미 철회되었을 수 있습니다)."
            )
        # audit 합류(같은 트랜잭션 — 독립커밋 금지 ADV-2). target=member_id 가명(D-15).
        audit.log(
            "reaffirm", member_id,
            detail="생체정보 동의 재확인",
            user=verified_by, conn=conn,
        )
        conn.execute("COMMIT")
    except ValueError:
        raise  # 위에서 이미 ROLLBACK 한 친절한 거부 — 그대로 전파.
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ═════════════════════════════════════════════════════════════════════════════
# 3. 단일 사진 생체등록 (§7.4 E3 — 검출→임베딩→consent검증→암호화→저장)
# ═════════════════════════════════════════════════════════════════════════════
def _quality_from_score(score: float) -> float:
    """검출 점수(Face.score)를 0~1 품질점수로 정규화한다(§1.3 writer=I7).

    YuNet 의 검출 점수는 통상 0~1 범위이나 모델·프레임에 따라 1.0 을 살짝 넘는
    경우가 있어 [0,1] 로 clamp 한다. 값 의미 = "이 등록 임베딩의 신뢰도"(높을수록
    양질). consumer(다중사진 정렬·저품질 경고)는 이 값으로 후순위 판단한다.

    설계 판단: 선명도(라플라시안 분산 등) 기반 정교화도 가능하나, ① Face.score 가
    이미 검출 신뢰도를 담고 ② 자동확정 판정에는 미사용(§1.3 — 보조신호)이라
    단순·결정적인 score clamp 를 채택한다(과도한 추정 회피 — 정확도 철학).
    """
    return float(max(0.0, min(1.0, score)))


def _select_largest_face(faces):
    """검출된 얼굴들 중 면적(w*h)이 가장 큰 1개를 고른다(다수 얼굴 처리).

    등록 사진에 배경 인물 등 여러 얼굴이 잡히면, 보통 *등록 대상 본인*이 가장 크게
    찍힌다(증명사진·근접 촬영). 따라서 가장 큰 얼굴을 선택하고 호출자에 다수 검출
    사실을 경고로 알린다(운영자 확인 유도). 동률이면 검출 순서상 처음을 택한다(결정성).
    """
    return max(faces, key=lambda f: int(f.w) * int(f.h))


def enroll_member_face(
    member_id,
    image_bytes: bytes,
    *,
    conn,
    repo,
    engine,
    crypto,
    audit,
    config=config,
) -> EnrollResult:
    """원본 사진 1장으로 member 의 얼굴 생체를 등록한다(§7.4 E3 흐름 — 정확히).

    흐름(검출→임베딩→consent 선검증→암호화→원자 저장→audit):
      1. 입력: 원본 image_bytes(메모리만 — 평문 디스크 상시저장 금지, 절대원칙 5).
      2. 디코드+검출: imdecode → engine.detect. 0개면 친절한 경고(얼굴 못 찾음),
         다수면 가장 큰 얼굴 1개 선택 + 경고. MIN_FACE_PX 미만 거부.
      3. 임베딩: engine.embed → np.float32. quality = Face.score clamp(§1.3 writer).
      4. [D1] consent 선검증: active biometric_longterm 동의 확인 — 없으면 친절히
         거부(repository 게이트도 강제하나 I7 이 비개발자용으로 선확인·안내).
      5. 암호화: 임베딩→encrypt_embedding, 원본 bytes→encrypt_image(DTYPE_IMAGE).
         sha256 = 원본 평문 bytes 의 hexdigest(복호 후 대조용).
      6. 저장(단일 BEGIN IMMEDIATE): add_photo + add_embedding(둘 다 [D1] 게이트)
         + audit('enroll') 합류. 부분실패 롤백(고아 0).
      7. 반환 EnrollResult(member_id, embedding_id, photo_id, quality).

    다중 사진: 동일 member 다중 등록 허용(누적). 저품질 정렬은 §1.3 consumer(조회 시).

    Args:
        member_id: 등록 대상 교인(가명).
        image_bytes: 원본 사진 인코딩 바이트(JPEG/PNG — 메모리만, 평문 디스크 금지).
        conn: 연결. repo·audit 공유.
        repo: app.db.repository 모듈(함수형).
        engine: FaceEngine(OpenCVEngine) — detect/embed.
        crypto: security.crypto.Crypto — 임베딩·사진 암호화.
        audit: security.audit.Audit — 'enroll'(conn 합류).
        config: 임계·정책 상수 모듈(MIN_FACE_PX — 테스트 주입 가능).

    Returns:
        EnrollResult(member_id, embedding_id, photo_id, quality).

    Raises:
        ValueError: 사진 디코딩 실패 / 얼굴 0개 / 얼굴이 너무 작음(친절한 한국어).
        PermissionError: active 생체 동의가 없을 때([D1] — 친절한 한국어, 다음 행동 안내).
    """
    # ── 1. 입력 검증(메모리 bytes — 평문 디스크 경유 0) ──────────────────────
    if not isinstance(image_bytes, (bytes, bytearray)) or len(image_bytes) == 0:
        raise ValueError(
            "등록할 사진 데이터가 비어 있습니다 — 올바른 사진 파일을 선택해 주세요."
        )

    # ── 2. 디코드 + 검출(평문 프레임은 지역변수로만) ─────────────────────────
    buf = np.frombuffer(bytes(image_bytes), dtype=np.uint8)
    frame = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if frame is None:
        raise ValueError(
            "사진을 읽을 수 없습니다(손상되었거나 지원하지 않는 형식) — JPG·PNG "
            "사진으로 다시 시도해 주세요."
        )

    faces = engine.detect(frame)
    if not faces:
        raise ValueError(
            "사진에서 얼굴을 찾지 못했습니다 — 얼굴이 정면으로, 너무 작지 않게 "
            "나온 사진을 사용해 주세요(어둡거나 흐린 사진은 인식이 어렵습니다)."
        )

    multi_face_warned = len(faces) > 1
    face = _select_largest_face(faces) if multi_face_warned else faces[0]

    # MIN_FACE_PX 미만(저해상)이면 등록 거부 — 저품질 갤러리 오염 방지(정확도 철학).
    if int(face.w) < int(config.MIN_FACE_PX):
        raise ValueError(
            f"사진 속 얼굴이 너무 작습니다(가로 {int(face.w)}px, 최소 "
            f"{int(config.MIN_FACE_PX)}px 필요) — 얼굴이 더 크게 나온 사진을 "
            "사용해 주세요."
        )

    # ── 3. 임베딩 + quality(§1.3 writer=I7) ─────────────────────────────────
    emb = engine.embed(frame, face)
    emb = np.asarray(emb, dtype=np.float32).reshape(-1)
    quality = _quality_from_score(float(face.score))

    # ── 4. [D1] consent 선검증(비개발자용 친절 안내 — repository 게이트도 강제) ──
    member = repo.get_member(conn, member_id)
    if member is None:
        raise ValueError(
            f"등록할 교인을 찾을 수 없습니다(번호 {member_id}) — 먼저 교인을 명단에 "
            "등록하고 생체정보 동의를 받아 주세요."
        )
    consent_id = _find_active_consent_id(conn, member_id)
    if consent_id is None:
        raise PermissionError(
            "이 교인에게는 유효한 생체정보 동의가 없어 얼굴을 등록할 수 없습니다 — "
            "먼저 생체정보·장기보존 동의를 받아 주세요(D-11)."
        )

    # ── 5. 암호화(평문은 여기까지만 — 메모리. 이후 암호문 BLOB 만 영속) ───────
    vector_enc = crypto.encrypt_embedding(emb)
    from app.security.crypto import DTYPE_IMAGE

    image_enc = crypto.encrypt_image(bytes(image_bytes), DTYPE_IMAGE)
    sha256 = hashlib.sha256(bytes(image_bytes)).hexdigest()

    # ── 6. 저장(단일 트랜잭션 — photo+embedding 원자, audit 합류) ────────────
    #   둘 다 repository [D1] 게이트를 재확인한다(동의 없으면 PermissionError 롤백).
    #   엔진 식별자는 갤러리 일관성을 위해 운영 기본('opencv_sface' — load_gallery_enc
    #   /process_service 와 동일). source = photos.id 문자열(임베딩↔원본 연결 — 재임베딩).
    engine_id = "opencv_sface"
    conn.execute("BEGIN IMMEDIATE")
    try:
        photo_id = repo.add_photo(conn, member_id, image_enc, sha256, consent_id)
        embedding_id = repo.add_embedding(
            conn, member_id, vector_enc, engine_id, quality, str(photo_id)
        )
        # audit('enroll') 합류 — 같은 트랜잭션(독립커밋 금지 ADV-2). target 가명(D-15).
        detail = f"얼굴 등록 photo={photo_id} embedding={embedding_id} quality={quality:.3f}"
        if multi_face_warned:
            detail += " (사진에 여러 얼굴 — 가장 큰 얼굴 선택)"
        audit.log("enroll", member_id, detail=detail, user="enrollment", conn=conn)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # 평문(frame·image_bytes·emb)은 모두 지역변수 — 함수 종료 시 폐기. 디스크 0.
    return EnrollResult(
        member_id=int(member_id),
        embedding_id=int(embedding_id),
        photo_id=int(photo_id),
        quality=float(quality),
    )


def _find_active_consent_id(conn, member_id) -> int | None:
    """member 의 active biometric_longterm 동의 id 를 1건 반환한다(없으면 None).

    add_photo 의 consent_id(보존 근거 연결)로 쓴다. repository 에 동의 조회 헬퍼가
    없고 repository 수정은 금지이므로, 이 모듈에서 conn 으로 직접 1줄 SELECT 한다
    (파라미터 바인딩 — 인젝션 0). 여러 건이면 가장 최근(id DESC) 1건을 택한다.
    """
    cur = conn.execute(
        "SELECT id FROM consents "
        "WHERE member_id = ? AND type = ? AND withdrawn_at IS NULL "
        "ORDER BY id DESC LIMIT 1",
        (member_id, CONSENT_TYPE_BIOMETRIC),
    )
    row = cur.fetchone()
    return int(row[0]) if row is not None else None


# ═════════════════════════════════════════════════════════════════════════════
# 4. 폴더 일괄 등록 (§7.4 — 파일명↔교번 매칭, 사진 출처 불문)
# ═════════════════════════════════════════════════════════════════════════════
def enroll_faces_from_folder(
    folder: Path,
    *,
    conn,
    repo,
    engine,
    crypto,
    audit,
    config=config,
    filename_to_church_number=None,
) -> BatchEnrollReport:
    """폴더 내 사진을 파일명↔교번 매칭으로 일괄 생체등록한다(부분성공 — §7.4).

    교적 시스템 사진 일괄 export 가능 여부와 무관하게 *어느 사진 출처든* 커버하는 경로다.
    folder 안의 이미지 파일을 순회하며, 파일명에서 교번을 얻어(기본 = 파일 stem 이
    교번; 또는 주입된 filename_to_church_number 콜러블) find_member_by_church_number
    로 member 를 찾고 enroll_member_face 를 호출한다.

    매칭 실패(교번 없음)·얼굴 0개·동의 없음·디코딩 실패 등은 BatchEnrollReport.failed
    에 (파일명, 사유)로 누적한다(한 장 실패가 나머지를 막지 않음). 각 사진은
    imread_kr 로 읽지 않고 *파일 bytes 를 직접 read* 한다 — enroll_member_face 가
    원본 bytes(인코딩 그대로)를 받아 sha256·암호화하므로, 디코딩 없이 원본 무결성을
    보존하기 위함이다(imdecode 는 enroll 내부에서 수행). 평문 bytes 는 메모리만
    (암호화 후 폐기 — 절대원칙 5).

    파일명↔교번 규칙:
      · 기본: 파일 stem 이 교번(예: 'C-100.jpg' → 교번 'C-100', '홍길동_C-100.jpg'는
        stem 전체 '홍길동_C-100' 가 교번이 아니므로 매칭 실패 — 콜러블로 커스텀).
      · 커스텀: filename_to_church_number(filename:str) -> church_number|None 을
        주입하면 stem 대신 그 결과를 교번으로 쓴다(None 반환 시 매칭 실패 보고).

    Args:
        folder: 사진 폴더 경로(한글 파일명 안전 — pathlib.glob).
        conn: 연결. repo·audit 공유.
        repo: app.db.repository 모듈.
        engine: FaceEngine(OpenCVEngine).
        crypto: security.crypto.Crypto.
        audit: security.audit.Audit('enroll' — enroll_member_face 가 합류 기록).
        config: 임계 상수 모듈.
        filename_to_church_number: (선택) 파일명→교번 콜러블. None 이면 stem 사용.

    Returns:
        BatchEnrollReport(enrolled:[EnrollResult], failed:[(filename, reason)]).

    Raises:
        FileNotFoundError: 폴더가 존재하지 않을 때(친절한 한국어).
        NotADirectoryError: 경로가 폴더가 아닐 때.
    """
    d = Path(folder)
    if not d.exists():
        raise FileNotFoundError(
            f"사진 폴더를 찾을 수 없습니다: {d}\n폴더 경로를 다시 확인해 주세요."
        )
    if not d.is_dir():
        raise NotADirectoryError(
            f"사진 폴더가 폴더가 아닙니다(파일입니다): {d}"
        )

    enrolled: list = []
    failed: list = []

    # 이미지 파일만 순회(확장자 소문자 비교 — 대소문자 무관). 파일명 정렬(결정성).
    image_files = sorted(
        p for p in d.iterdir()
        if p.is_file() and p.suffix.lower() in _IMAGE_SUFFIXES
    )

    for img_path in image_files:
        filename = img_path.name
        # ── 파일명 → 교번 ───────────────────────────────────────────────────
        if filename_to_church_number is not None:
            try:
                church_number = filename_to_church_number(filename)
            except Exception as exc:  # 콜러블 오류도 파일 단위 실패로 격리.
                failed.append((filename, f"파일명에서 교번을 정하지 못했습니다: {exc}"))
                continue
        else:
            church_number = img_path.stem  # 기본: stem 이 교번.

        if not church_number or not str(church_number).strip():
            failed.append((filename, "파일명에서 교번을 찾지 못했습니다."))
            continue
        church_number = str(church_number).strip()

        # ── 교번 → member ──────────────────────────────────────────────────
        member = repo.find_member_by_church_number(conn, church_number)
        if member is None:
            failed.append(
                (filename, f"교번 '{church_number}' 에 해당하는 교인이 명단에 없습니다.")
            )
            continue

        # ── 파일 bytes 직접 read(원본 무결성 보존 — 평문은 메모리만) ─────────
        try:
            image_bytes = img_path.read_bytes()
        except OSError as exc:
            failed.append((filename, f"사진 파일을 읽을 수 없습니다: {exc}"))
            continue

        # ── 단일 등록 위임(검출·동의·암호화·저장·audit) ──────────────────────
        try:
            result = enroll_member_face(
                member.id,
                image_bytes,
                conn=conn,
                repo=repo,
                engine=engine,
                crypto=crypto,
                audit=audit,
                config=config,
            )
            enrolled.append(result)
        except (ValueError, PermissionError) as exc:
            # 얼굴 0개·너무 작음·동의 없음 등 — 친절한 사유를 그대로 보고(부분성공).
            failed.append((filename, str(exc)))
            continue
        # (그 외 예외 — DB 깨짐 등 시스템 오류는 전파해 호출자가 인지하게 한다.)

    return BatchEnrollReport(enrolled=enrolled, failed=failed)


# ═════════════════════════════════════════════════════════════════════════════
# 5. 동의 철회 → 완전삭제 (I4 withdraw_member 위임 — 중복 구현 금지)
# ═════════════════════════════════════════════════════════════════════════════
def withdraw_member_enrollment(
    member_id, *, conn, repo, audit, audit_user
) -> dict:
    """동의 철회 → 생체/원본 완전삭제 + 출석 익명화를 수행한다(I4 위임).

    물리 완전성(secure_delete·WAL 절단·VACUUM)·audit 합류('withdraw'+'delete')는
    repository.withdraw_member 가 단일 소유한다(중복 구현 금지 — 절대원칙·DRY). I7 은
    등록의 역연산으로서 이 함수를 *위임 호출*만 하고, 반환 카운트를 그대로 돌린다
    (I10 잔존 0 회귀 검증용).

    Args:
        member_id: 철회 대상 교인(가명).
        conn: 연결. repo·audit 공유.
        repo: app.db.repository 모듈(withdraw_member 보유).
        audit: security.audit.Audit(withdraw_member 가 conn 합류로 'withdraw'·'delete').
        audit_user: 조작 주체(운영자 역할/세션 — 실명 아님).

    Returns:
        {photos_deleted, embeddings_deleted, unknowns_cleared, attendance_anonymized}.

    Raises:
        RuntimeError: 완전삭제 후 WAL 절단 미확인(삭제 미완 — withdraw_member 가 던짐).
    """
    return repo.withdraw_member(
        conn, member_id, audit_user=audit_user, audit=audit
    )


# ═════════════════════════════════════════════════════════════════════════════
# 5. 이름→교번 리졸버 + 교적 동의(D-22) — 사진 배치 등록 보조 (additive·앵커 무접촉)
# ═════════════════════════════════════════════════════════════════════════════
#: 파일명 '이름+직분' 파싱용 직분 토큰(명단 매칭은 이름으로 — 직분은 표시·분류 보조).
_ROLE_TOKENS = (
    "권사", "안수집사", "집사", "원로목사", "담임목사", "부목사", "목사", "전도사",
    "강도사", "장로", "교사", "청년", "학생", "성도",
)

#: D-22 교적 등록 동의 근거 문자열([D1] 게이트 정직 충족 — 별도 동의 절차 없음).
JEOKJEOK_CONSENT_PURPOSE = "교적 등록 동의 — 본인 제공 사진·목회적 활용 허락"
JEOKJEOK_CONSENT_ITEMS = "얼굴 임베딩(생체)·원본 사진 장기보존(교적 등록 동의 재사용 — D-22)"


def parse_name_role(filename) -> tuple[str, str | None]:
    """파일명에서 (이름, 직분|None)을 파싱한다('가나다권사.jpg'→('가나다','권사')).

    동명이인 구분자('-교번' 또는 '_교번')는 이름에서 분리하지 않고 호출자가 따로 쓴다
    (여기서는 stem 의 직분 접미사만 떼어 순수 이름을 돌려준다). 직분 토큰이 없으면
    직분=None(이름 전체). 매칭은 이름으로 하며 직분은 표시·중복판단 보조다.
    """
    from pathlib import Path as _P
    stem = _P(str(filename)).stem.strip()
    role = None
    for t in _ROLE_TOKENS:        # 긴 토큰 우선(안수집사 > 집사)은 _ROLE_TOKENS 순서로 보장.
        if stem.endswith(t):
            role = t
            stem = stem[: -len(t)].strip()
            break
    return stem, role


def split_name_and_church_number(filename) -> tuple[str, str | None, str | None]:
    """파일명 → (이름, 직분|None, 교번|None). 동명이인 '이름직분-교번' 분기.

    규칙: stem 에 '-' 또는 '_' 가 있으면 마지막 토큰을 교번 후보로 본다(동명이인 구분).
    앞부분에서 직분을 떼어 순수 이름을 얻는다. '가나다권사'→('가나다','권사',None) /
    '홍길동집사-1234'→('홍길동','집사','1234').
    """
    from pathlib import Path as _P
    stem = _P(str(filename)).stem.strip()
    church = None
    for sep in ("-", "_"):
        if sep in stem:
            head, tail = stem.rsplit(sep, 1)
            if tail.strip():
                church = tail.strip(); stem = head.strip()
            break
    name, role = parse_name_role(stem + ".x")  # 직분 접미사 분리(확장자 더미)
    return name, role, church


def resolve_member_by_name(conn, repo, name, *, church_number=None) -> tuple[int | None, str]:
    """이름(+선택 교번)으로 명단 정식 교인을 찾는다(동명이인은 교번으로 분기).

    Returns:
        (member_id, status) — status ∈ {'ok','not_found','ambiguous'}.
        교번 주어지면 그것으로 우선 매칭. 이름만이면 동명 정식 교인 정확히 1명이어야 'ok',
        0명 'not_found', 2명+ 'ambiguous'(교번 필요 — 호출자가 실패목록·교역자 처리).
    """
    if church_number:
        m = repo.find_member_by_church_number(conn, str(church_number).strip())
        return (int(m.id), "ok") if m is not None else (None, "not_found")
    nm = (name or "").strip()
    cands = [
        m for m in repo.list_members(conn)
        if not getattr(m, "is_provisional", 0) and (m.name or "").strip() == nm
    ]
    if not cands:
        return (None, "not_found")
    if len(cands) > 1:
        return (None, "ambiguous")
    return (int(cands[0].id), "ok")


def grant_jeokjeok_consent(member_id, *, conn, repo, granted_at, reaffirm_due_at=None) -> int:
    """교적 등록 동의(D-22)를 biometric_longterm consent 행으로 기록한다([D1] 정직 충족).

    grant_biometric_consent 를 D-22 근거 문자열로 호출한다(게이트 우회 금지 — 동의 출처가
    consents·audit 에 가명으로 남는다). 별도 동의 수집 절차 신설 없음(기존 교적 동의 재사용).
    """
    return grant_biometric_consent(
        member_id, conn=conn, repo=repo,
        purpose=JEOKJEOK_CONSENT_PURPOSE, items=JEOKJEOK_CONSENT_ITEMS,
        granted_at=granted_at, reaffirm_due_at=reaffirm_due_at,
    )
