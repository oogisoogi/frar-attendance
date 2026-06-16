"""CRUD · 완전삭제 · 멱등 (P2 §2.3/§2.4/§2.5 동결 스펙 구현).

왜 이렇게 하는가:
  repository 는 DB 접근의 단일 경계다. 모든 SQL 은 여기에만 두고(파라미터 바인딩으로
  인젝션 차단), 호출자(I5/I6/I7/I8)는 이 함수들로만 DB 를 다룬다. 핵심 책임:

  1) **암복호를 하지 않는다.** repository 는 키를 모른다(키-DB 분리, D-12). *_enc
     컬럼은 *이미 암호화된 암호문 bytes* 를 받아 그대로 저장하고, 읽을 때도 암호문을
     그대로 돌려준다. 평문↔암호문 변환은 호출자가 §3 crypto 로 수행한다.

  2) **완전삭제(D-11/N-3)의 물리 완전성을 보장한다.** 동의 철회(withdraw_member)·
     자동파기(purge_*)는 생체/원본 BLOB 를 물리삭제(secure_delete=ON)하되, WAL 모드
     에서는 삭제된 페이지가 -wal 사이드카에 잔존할 수 있다. 따라서 삭제 트랜잭션
     커밋 직후 wal_checkpoint(TRUNCATE) 로 WAL 을 0바이트로 절단하고, **그 절단이
     확인(True)될 때만 "삭제 성공"** 으로 간주한다(ADV-1/A2/B1).

  3) **멱등(N-5).** upsert_attendance 는 UNIQUE(service_id,member_id) 충돌 시 갱신
     하되, 검수 확정(manual_*)은 재처리가 덮지 않는다(검수 결과 보존).

연결 모델(§2.2 — I2 합류):
  연결은 init_db.connect()(isolation_level=None, autocommit)로 만든 것을 받는다.
  withdraw_member 같은 원자 트랜잭션은 conn.execute("BEGIN IMMEDIATE") 로 직접 lock
  을 선점하고, 그 *같은 conn* 으로 audit.log(..., conn=conn) 를 호출해 audit append
  를 같은 트랜잭션에 합류시킨다(ADV-2 — 작업과 audit 가 함께 커밋/롤백).

로컬 전용(절대원칙 1): 어떤 네트워크 호출도 하지 않는다(로컬 SQLite 만).
Mac+Win(절대원칙 3·4): pathlib·표준 sqlite3 만. fcntl 미사용(직렬화는 SQLite lock).
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime

from app.db.models import (
    Attendance,
    Consent,
    Embedding,
    Member,
    PersonFace,
    Photo,
    Service,
    Unknown,
)

# ── 화이트리스트(인젝션 방지) ────────────────────────────────────────────────
# update_member 가 동적으로 컬럼명을 SET 절에 넣으므로, 허용 컬럼만 화이트리스트로
# 제한한다(컬럼명은 바인딩 불가 — 반드시 검증된 식별자만 f-string 에 넣는다).
_MEMBER_UPDATABLE = frozenset({
    "name", "church_number", "department", "district", "birth_year",
    "consent_date", "consent_status",
})

# attendance 의 검수 확정 상태(재처리가 덮어쓰면 안 되는 상태 — N-5).
_MANUAL_STATUSES = ("manual_confirmed", "manual_rejected")


def _now_iso() -> str:
    """현재 시각 ISO8601 문자열(created_at/updated_at 기본값)."""
    return datetime.now().isoformat()


# ── row → dataclass 변환 헬퍼 ────────────────────────────────────────────────
# 각 변환은 SELECT 의 컬럼 순서에 의존하지 않도록 명시적 인덱스가 아닌 named 매핑을
# 쓴다(스키마 컬럼 순서 그대로 SELECT 하므로 위치 변환도 안전하지만, 가독성·견고성을
# 위해 컬럼을 전부 명시 SELECT 한 뒤 위치로 매핑한다 — 아래 _SELECT_* 상수 참조).

_SELECT_MEMBER = (
    "SELECT id, name, church_number, department, district, birth_year, "
    "consent_date, consent_status, created_at, updated_at, "
    # Phase II 추가 6컬럼(P6 §3.2.1) — Member dataclass 필드 순서와 일치.
    "is_provisional, consent_state, created_from_service_id, "
    "first_seen_date, last_seen_date, provisional_expires_at, "
    "person_class, "
    # v5(2026-06-15) 추가 2컬럼 — Member dataclass 필드 순서와 일치(맨 끝).
    "mission_group, title_raw FROM members"
)
_SELECT_CONSENT = (
    "SELECT id, member_id, type, purpose, items, granted_at, reaffirm_due_at, "
    "withdrawn_at FROM consents"
)
_SELECT_EMBEDDING = (
    "SELECT id, member_id, vector_enc, engine, quality, source, created_at "
    "FROM embeddings"
)
_SELECT_PHOTO = (
    "SELECT id, member_id, image_enc, sha256, consent_id, created_at FROM photos"
)
_SELECT_SERVICE = (
    "SELECT id, date, type, video_path, interval_sec, engine, processed_at, "
    "review_done_at, video_purged_at, status FROM services"
)
_SELECT_ATTENDANCE = (
    "SELECT id, service_id, member_id, status, detection_count, avg_score, "
    "max_score, first_seen_sec, last_seen_sec, verified_by, verified_at, "
    "created_at, "
    # v6(2026-06-15) 추가 — Attendance dataclass 필드 순서와 일치(맨 끝).
    "source FROM attendance"
)
_SELECT_UNKNOWN = (
    "SELECT id, service_id, crop_enc, embedding_enc, best_guess_member_id, "
    "best_score, seen_sec, resolved, expires_at, created_at FROM unknowns"
)
_SELECT_PERSON_FACE = (
    "SELECT id, member_id, vector_enc, crop_enc, engine, quality, service_id, "
    "seen_sec, is_representative, created_at FROM person_faces"
)

# 잠정 인물 동의 상태머신(P6 §3.4) — 합법 전이만 허용(불법 전이 거부).
#   P-B 는 none/named/opted_out 3전이만 *활성* 구현하되(빌드 단계 분리 §3.4),
#   전이표 자체는 완전형으로 동결한다(notified/consented 는 set_person_consent_state
#   가 거부 — D-16 동의서 정책 확정 후 증분 빌드 §9).
_CONSENT_STATES = ("none", "named", "notified", "consented", "opted_out")
# P-B 에서 set_person_consent_state 가 허용하는 도착 상태(named·opted_out 만).
#   notified/consented 는 record_consent_state(persons.py, post-D16)의 관할이므로
#   이 repository 함수에서는 거부한다(미구현 — §3.4).
_PB_CONSENT_TARGETS = ("named", "opted_out")


def _row_member(r) -> Member:
    return Member(*r)


def _row_consent(r) -> Consent:
    return Consent(*r)


def _row_embedding(r) -> Embedding:
    # vector_enc 는 BLOB → bytes 로 강제(sqlite3 는 memoryview 가 아닌 bytes 반환).
    return Embedding(r[0], r[1], bytes(r[2]), r[3], r[4], r[5], r[6])


def _row_photo(r) -> Photo:
    return Photo(r[0], r[1], bytes(r[2]), r[3], r[4], r[5])


def _row_service(r) -> Service:
    return Service(*r)


def _row_attendance(r) -> Attendance:
    return Attendance(*r)


def _row_unknown(r) -> Unknown:
    crop = bytes(r[2]) if r[2] is not None else None
    emb = bytes(r[3]) if r[3] is not None else None
    return Unknown(r[0], r[1], crop, emb, r[4], r[5], r[6], r[7], r[8], r[9])


def _row_person_face(r) -> PersonFace:
    # vector_enc 는 NOT NULL(암호문) — bytes 강제. crop_enc 는 None 가능.
    crop = bytes(r[3]) if r[3] is not None else None
    return PersonFace(
        r[0], r[1], bytes(r[2]), crop, r[4], r[5], r[6], r[7], r[8], r[9]
    )


# ═════════════════════════════════════════════════════════════════════════════
# members / consents (§2.3)
# ═════════════════════════════════════════════════════════════════════════════
def create_member(
    conn: sqlite3.Connection,
    name: str,
    church_number: str | None = None,
    department: str | None = None,
    district: str | None = None,
    birth_year: int | None = None,
    consent_date: str | None = None,
    mission_group: str | None = None,
    title_raw: str | None = None,
) -> int:
    """교인 1명을 등록하고 member_id 를 반환한다.

    consent_status 는 스키마 기본값('active')을 따른다. created_at/updated_at 은
    호출 시각으로 채운다. mission_group·title_raw 는 v5(교적 시스템 HTML 어댑터) 메타로
    선택 인자다(미지정 시 NULL — 기존 호출부 무파손·하위호환).
    """
    now = _now_iso()
    cur = conn.execute(
        "INSERT INTO members "
        "(name, church_number, department, district, birth_year, consent_date, "
        "mission_group, title_raw, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, church_number, department, district, birth_year, consent_date,
         mission_group, title_raw, now, now),
    )
    return int(cur.lastrowid)


def update_member_import_meta(
    conn: sqlite3.Connection,
    member_id: int,
    *,
    district: str | None = None,
    mission_group: str | None = None,
    title_raw: str | None = None,
    church_number: str | None = None,
) -> None:
    """교적 시스템 재import 멱등 갱신 — 명단 출처 메타만 덮어쓴다(생체 무접촉).

    의도적으로 **department·name·birth_year·consent 는 건드리지 않는다**(핵심 불변 게이트:
    기존 정식 교인의 dept 유지·생체 byte-identical 불변). embeddings·consents·person_faces
    에도 일절 손대지 않는다.

    church_number(교적 id) 백필: 기본은 건드리지 않으나(None), 인자가 주어지면 채운다 —
    교적사진 갤러리 전환에서 기존 정식(church_number NULL)에 안정 키(교적 id)를 1회 채우는
    용도다. UNIQUE 충돌은 호출자가 교적 id 선매칭으로 방지한다. 생체 무관.
    """
    if church_number is not None:
        conn.execute(
            "UPDATE members SET district = ?, mission_group = ?, title_raw = ?, "
            "church_number = ?, updated_at = ? WHERE id = ?",
            (district, mission_group, title_raw, church_number, _now_iso(), member_id),
        )
    else:
        conn.execute(
            "UPDATE members SET district = ?, mission_group = ?, title_raw = ?, "
            "updated_at = ? WHERE id = ?",
            (district, mission_group, title_raw, _now_iso(), member_id),
        )


def get_member(conn: sqlite3.Connection, member_id: int) -> Member | None:
    cur = conn.execute(_SELECT_MEMBER + " WHERE id = ?", (member_id,))
    row = cur.fetchone()
    return _row_member(row) if row is not None else None


def find_member_by_church_number(
    conn: sqlite3.Connection, church_number: str
) -> Member | None:
    cur = conn.execute(
        _SELECT_MEMBER + " WHERE church_number = ?", (church_number,)
    )
    row = cur.fetchone()
    return _row_member(row) if row is not None else None


def list_members(
    conn: sqlite3.Connection,
    department: str | None = None,
    district: str | None = None,
) -> list[Member]:
    """부서·구역으로 교인 목록을 조회한다(둘 다 None 이면 전체)."""
    clauses = []
    params: list = []
    if department is not None:
        clauses.append("department = ?")
        params.append(department)
    if district is not None:
        clauses.append("district = ?")
        params.append(district)
    sql = _SELECT_MEMBER
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id ASC"
    cur = conn.execute(sql, params)
    return [_row_member(r) for r in cur.fetchall()]


def update_member(conn: sqlite3.Connection, member_id: int, **fields) -> None:
    """교인 정보를 부분 갱신한다(화이트리스트 컬럼만). updated_at 자동 갱신.

    컬럼명은 SQL 바인딩이 불가능하므로 _MEMBER_UPDATABLE 화이트리스트로만 허용해
    인젝션을 차단한다. 허용 외 컬럼은 거부한다.
    """
    if not fields:
        return
    set_parts = []
    params: list = []
    for col, val in fields.items():
        if col not in _MEMBER_UPDATABLE:
            raise ValueError(
                f"교인 정보에서 수정할 수 없는 항목입니다: '{col}'."
            )
        set_parts.append(f"{col} = ?")
        params.append(val)
    set_parts.append("updated_at = ?")
    params.append(_now_iso())
    params.append(member_id)
    conn.execute(
        f"UPDATE members SET {', '.join(set_parts)} WHERE id = ?", params
    )


def set_consent_status(conn: sqlite3.Connection, member_id: int, status: str) -> None:
    """members.consent_status 를 갱신한다('active'|'withdrawn')."""
    if status not in ("active", "withdrawn"):
        raise ValueError(
            f"동의 상태 값이 올바르지 않습니다: '{status}'(active|withdrawn)."
        )
    conn.execute(
        "UPDATE members SET consent_status = ?, updated_at = ? WHERE id = ?",
        (status, _now_iso(), member_id),
    )


def create_consent(
    conn: sqlite3.Connection,
    member_id: int,
    type: str,
    purpose: str | None,
    items: str | None,
    granted_at: str | None,
    reaffirm_due_at: str | None,
) -> int:
    """동의 1건을 기록하고 consent_id 를 반환한다(D-11 생체+장기보존 동의)."""
    cur = conn.execute(
        "INSERT INTO consents "
        "(member_id, type, purpose, items, granted_at, reaffirm_due_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (member_id, type, purpose, items, granted_at, reaffirm_due_at),
    )
    return int(cur.lastrowid)


def withdraw_consent(
    conn: sqlite3.Connection, consent_id: int, withdrawn_at: str
) -> None:
    """동의 1건을 철회 처리한다(withdrawn_at 기록 — NULL 이면 유효 → 만료)."""
    conn.execute(
        "UPDATE consents SET withdrawn_at = ? WHERE id = ?",
        (withdrawn_at, consent_id),
    )


def list_consents_due_reaffirm(
    conn: sqlite3.Connection, as_of: str
) -> list[Consent]:
    """재확인 기한(reaffirm_due_at)이 as_of 이하로 도래한 유효 동의를 조회한다(D-11).

    철회된 동의(withdrawn_at IS NOT NULL)는 제외한다(이미 무효).
    """
    cur = conn.execute(
        _SELECT_CONSENT
        + " WHERE withdrawn_at IS NULL AND reaffirm_due_at IS NOT NULL "
        "AND reaffirm_due_at <= ? ORDER BY reaffirm_due_at ASC",
        (as_of,),
    )
    return [_row_consent(r) for r in cur.fetchall()]


# ── [D1] active consent 선검증 게이트 (내부 헬퍼) ─────────────────────────────
def _has_active_biometric_consent(
    conn: sqlite3.Connection, member_id: int
) -> bool:
    """member 에게 유효한 active 생체 동의가 있는지 검증한다([D1] 게이트).

    조건: type='biometric_longterm' AND withdrawn_at IS NULL 인 동의가 1건 이상.
    add_embedding·add_photo 가 INSERT 전에 이 게이트를 통과해야 한다(동의 없는
    생체저장 차단 — D-11/로컬전용 개인정보 원칙).
    """
    cur = conn.execute(
        "SELECT 1 FROM consents "
        "WHERE member_id = ? AND type = 'biometric_longterm' "
        "AND withdrawn_at IS NULL LIMIT 1",
        (member_id,),
    )
    return cur.fetchone() is not None


# ═════════════════════════════════════════════════════════════════════════════
# embeddings / photos (§2.3 — 암호문 BLOB 입력, [D1] 게이트, [ADV-4] 키회전)
# ═════════════════════════════════════════════════════════════════════════════
def add_embedding(
    conn: sqlite3.Connection,
    member_id: int,
    vector_enc: bytes,
    engine: str,
    quality: float | None,
    source: str | None,
) -> int:
    """암호화된 임베딩 1건을 저장하고 embedding_id 를 반환한다.

    [D1] 게이트: 해당 member 에 유효한 active 생체 동의가 없으면 거부한다(친절한
    한국어 예외). 동의 확인 + INSERT 는 동일 연결에서 수행한다(원자).

    Args:
        vector_enc: **이미 §3 crypto 로 암호화된 암호문 BLOB**(평문 금지).
    """
    if not _has_active_biometric_consent(conn, member_id):
        raise PermissionError(
            "이 교인에게는 유효한 생체정보 동의가 없어 얼굴 데이터를 저장할 수 "
            "없습니다 — 먼저 생체정보·장기보존 동의를 받아 주세요(D-11)."
        )
    cur = conn.execute(
        "INSERT INTO embeddings "
        "(member_id, vector_enc, engine, quality, source, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (member_id, sqlite3.Binary(vector_enc), engine, quality, source, _now_iso()),
    )
    return int(cur.lastrowid)


def list_embeddings_for_member(
    conn: sqlite3.Connection, member_id: int
) -> list[Embedding]:
    """member 의 임베딩을 조회한다(vector_enc=암호문 그대로 반환)."""
    cur = conn.execute(
        _SELECT_EMBEDDING + " WHERE member_id = ? ORDER BY id ASC", (member_id,)
    )
    return [_row_embedding(r) for r in cur.fetchall()]


def load_gallery_enc(
    conn: sqlite3.Connection, engine: str, *, as_of: str
) -> dict[int, list[bytes]]:
    """인식 갤러리를 1회 로드한다 — {member_id: [vector_enc...]} ([D2] 필터).

    [D2] active+미만료 동의 필터: active 동의(withdrawn_at IS NULL) AND 재확인
    미만료(reaffirm_due_at IS NULL OR > as_of)인 member 의 임베딩만 반환한다.
    철회자뿐 아니라 재확인 기한 경과자(reaffirm_due_at <= as_of)도 갤러리에서
    격리한다(만료자 인식 매칭 제외 — 다음 회차 미인식→검수/재확인 유도).

    Args:
        engine: 엔진 식별자(예: 'opencv_sface'). 다른 엔진의 임베딩은 제외한다.
        as_of: 처리 회차 시작 시각(스냅샷 일관성 — §7.1 A4).

    Returns:
        {member_id: [vector_enc(암호문)...]}. 복호는 호출자(I5)가 §3 crypto 로.
    """
    cur = conn.execute(
        "SELECT e.member_id, e.vector_enc FROM embeddings e "
        "WHERE e.engine = ? AND EXISTS ("
        "  SELECT 1 FROM consents c "
        "  WHERE c.member_id = e.member_id "
        "  AND c.type = 'biometric_longterm' "
        "  AND c.withdrawn_at IS NULL "
        "  AND (c.reaffirm_due_at IS NULL OR c.reaffirm_due_at > ?)"
        ") ORDER BY e.member_id ASC, e.id ASC",
        (engine, as_of),
    )
    gallery: dict[int, list[bytes]] = {}
    for member_id, vec in cur.fetchall():
        gallery.setdefault(member_id, []).append(bytes(vec))
    return gallery


def replace_embeddings_for_member(
    conn: sqlite3.Connection,
    member_id: int,
    items: list[tuple[bytes, str, float | None, str | None]],
) -> None:
    """member 의 임베딩 전체를 일괄 교체한다([ADV-4] 키회전·재임베딩, D-12).

    기존 임베딩을 삭제하고 새 암호문 BLOB(신 kid 재암호화분)으로 재삽입한다 —
    member 단위 트랜잭션으로(WAL 원자). 호출자(키회전 드라이버)가 복호→신 kid
    재암호화한 vector_enc 를 전달한다. 이 경로는 [D1] 게이트를 다시 묻지 않는다
    (이미 저장돼 있던 임베딩의 재암호화 교체이므로 — 동의 상태는 불변).

    Args:
        items: [(vector_enc, engine, quality, source), ...] — vector_enc 는 암호문.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM embeddings WHERE member_id = ?", (member_id,))
        now = _now_iso()
        for vector_enc, engine, quality, source in items:
            conn.execute(
                "INSERT INTO embeddings "
                "(member_id, vector_enc, engine, quality, source, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (member_id, sqlite3.Binary(vector_enc), engine, quality, source, now),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def add_photo(
    conn: sqlite3.Connection,
    member_id: int,
    image_enc: bytes,
    sha256: str | None,
    consent_id: int | None,
) -> int:
    """암호화된 원본사진 1건을 저장하고 photo_id 를 반환한다.

    [D1] 게이트: 유효한 active 생체 동의가 없으면 거부한다(친절한 한국어 예외).

    Args:
        image_enc: **이미 §3 crypto 로 암호화된 암호문 BLOB**(평문·평문파일 금지).
        sha256: 원본 평문의 무결성 해시(복호 후 대조용).
        consent_id: 보존 근거 동의 id(ON DELETE SET NULL).
    """
    if not _has_active_biometric_consent(conn, member_id):
        raise PermissionError(
            "이 교인에게는 유효한 생체정보 동의가 없어 원본 사진을 저장할 수 "
            "없습니다 — 먼저 생체정보·장기보존 동의를 받아 주세요(D-11)."
        )
    cur = conn.execute(
        "INSERT INTO photos (member_id, image_enc, sha256, consent_id, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (member_id, sqlite3.Binary(image_enc), sha256, consent_id, _now_iso()),
    )
    return int(cur.lastrowid)


def list_photos_for_member(
    conn: sqlite3.Connection, member_id: int
) -> list[Photo]:
    """member 의 원본사진을 조회한다(image_enc=암호문 그대로 반환)."""
    cur = conn.execute(
        _SELECT_PHOTO + " WHERE member_id = ? ORDER BY id ASC", (member_id,)
    )
    return [_row_photo(r) for r in cur.fetchall()]


def replace_photos_for_member(
    conn: sqlite3.Connection,
    member_id: int,
    items: list[tuple[bytes, str | None, int | None]],
) -> None:
    """member 의 원본사진 전체를 일괄 교체한다([ADV-4] 키회전 재암호화, D-12).

    embeddings 와 대칭 — photos(image_enc)도 신 kid 로 재암호화돼야 retire_kid
    게이트가 통과한다(photos 가 구 kid 로 남으면 구키 폐기 영구 차단). sha256 은
    원본 평문 무결성 해시이므로 재암호화로 불변(호출자가 동일 값 전달).

    Args:
        items: [(image_enc, sha256, consent_id), ...] — image_enc 는 신 kid 암호문.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM photos WHERE member_id = ?", (member_id,))
        now = _now_iso()
        for image_enc, sha256, consent_id in items:
            conn.execute(
                "INSERT INTO photos "
                "(member_id, image_enc, sha256, consent_id, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (member_id, sqlite3.Binary(image_enc), sha256, consent_id, now),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ═════════════════════════════════════════════════════════════════════════════
# services / attendance (§2.3 · §2.5 멱등 upsert)
# ═════════════════════════════════════════════════════════════════════════════
def create_service(
    conn: sqlite3.Connection,
    date: str,
    type: str,
    video_path: str | None,
    interval_sec: float | None,
    engine: str | None,
) -> int:
    """예배(처리 단위) 1건을 생성하고 service_id 를 반환한다."""
    cur = conn.execute(
        "INSERT INTO services (date, type, video_path, interval_sec, engine) "
        "VALUES (?, ?, ?, ?, ?)",
        (date, type, video_path, interval_sec, engine),
    )
    return int(cur.lastrowid)


def get_service(conn: sqlite3.Connection, service_id: int) -> Service | None:
    cur = conn.execute(_SELECT_SERVICE + " WHERE id = ?", (service_id,))
    row = cur.fetchone()
    return _row_service(row) if row is not None else None


def set_service_status(
    conn: sqlite3.Connection, service_id: int, status: str
) -> None:
    """services.status 를 갱신한다('pending'|'processing'|'done' — A-1 상태분리)."""
    if status not in ("pending", "processing", "done"):
        raise ValueError(
            f"예배 처리 상태 값이 올바르지 않습니다: '{status}'."
        )
    conn.execute(
        "UPDATE services SET status = ? WHERE id = ?", (status, service_id)
    )


def mark_video_purged(
    conn: sqlite3.Connection, service_id: int, purged_at: str
) -> None:
    """원본 영상 파기 시각을 기록한다(D-14 — video_purged_at)."""
    conn.execute(
        "UPDATE services SET video_purged_at = ? WHERE id = ?",
        (purged_at, service_id),
    )


def set_service_estimate(
    conn: sqlite3.Connection, service_id: int, estimated_persons: int, estimated_at: str
) -> None:
    """미식별 포함 추정 총원(카운트 전용 — v3)을 기록한다.

    스칼라 1쌍만 갱신 — 인물·생체·출석 테이블 무접촉(운영자 결정 ①(iii) 'DB 오염 0').
    """
    conn.execute(
        "UPDATE services SET estimated_persons = ?, estimated_at = ? WHERE id = ?",
        (int(estimated_persons), estimated_at, service_id),
    )


def get_service_estimate(
    conn: sqlite3.Connection, service_id: int
) -> tuple[int, str] | None:
    """추정 총원 (estimated_persons, estimated_at) — 미산정이면 None."""
    row = conn.execute(
        "SELECT estimated_persons, estimated_at FROM services WHERE id = ?",
        (service_id,),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0]), str(row[1])


def upsert_attendance(
    conn: sqlite3.Connection,
    service_id: int,
    member_id: int,
    status: str,
    detection_count: int,
    avg_score: float | None,
    max_score: float | None,
    first_seen_sec: float | None,
    last_seen_sec: float | None,
    source: str = "video",
) -> None:
    """출석 집계를 멱등 upsert 한다(§2.5 N-5 — UNIQUE(service_id,member_id)).

    재처리 시 UNIQUE 위반 없이 최신 집계로 갱신한다. **검수 확정 상태(manual_*)는
    재처리가 덮어쓰지 않는다** — 기존 행이 manual_confirmed/manual_rejected 면
    status 는 보존하고 점수·카운트만 갱신한다(검수 결과 보존). 그 외(auto/pending)
    는 status 도 갱신한다.

    source(v6): 이 경로는 영상 검출 집계이므로 기본 'video' 다(A팀 C-2 — 신규 영상행
    NULL 방지: INSERT 에 source 를 **명시**한다). ON CONFLICT 시 source 도 status 와
    동일 규율로 보존한다 — 기존 행이 manual_* 면(수동 출처) 기존 source 를 유지하고,
    그 외(auto/pending=영상)면 excluded.source 로 갱신한다(영상 재처리가 수동 출처를
    덮어쓰지 않게 한다).

    구현: ON CONFLICT DO UPDATE 에서 CASE 로 분기 — 기존 status 가 manual_* 이면
    excluded.status 대신 기존 status 를(source 도 동일하게) 유지한다.
    """
    now = _now_iso()
    conn.execute(
        "INSERT INTO attendance "
        "(service_id, member_id, status, detection_count, avg_score, max_score, "
        "first_seen_sec, last_seen_sec, created_at, source) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(service_id, member_id) DO UPDATE SET "
        "  status = CASE WHEN attendance.status IN (?, ?) "
        "                THEN attendance.status ELSE excluded.status END, "
        "  source = CASE WHEN attendance.status IN (?, ?) "
        "                THEN attendance.source ELSE excluded.source END, "
        "  detection_count = excluded.detection_count, "
        "  avg_score = excluded.avg_score, "
        "  max_score = excluded.max_score, "
        "  first_seen_sec = excluded.first_seen_sec, "
        "  last_seen_sec = excluded.last_seen_sec",
        (
            service_id, member_id, status, detection_count, avg_score, max_score,
            first_seen_sec, last_seen_sec, now, source,
            _MANUAL_STATUSES[0], _MANUAL_STATUSES[1],
            _MANUAL_STATUSES[0], _MANUAL_STATUSES[1],
        ),
    )


# 출석 출처(v6 — NULL 금지). 영상 자동 + 수동 4종(④방송실 ⑤자모실 ⑥교회학교 ⑦기타).
ATTENDANCE_SOURCES = (
    "video",          # 영상 자동 검출
    "broadcast_room", # ④ 방송실(사진 등재 + 체크)
    "nursery",        # ⑤ 자모실(부분 가시 — 수동·중복경고)
    "church_school",  # ⑥ 교회학교(예배 불참 학생 별도)
    "other_present",  # ⑦ 기타 체류(별도)
)
# 수동 출석이 쓸 수 있는 출처(영상 제외 — 수동 채널만).
_MANUAL_SOURCES = ("broadcast_room", "nursery", "church_school", "other_present")


def add_manual_attendance(
    conn: sqlite3.Connection,
    service_id: int,
    member_id: int,
    source: str,
    *,
    added_by: str,
) -> None:
    """수동 출석 1건을 멱등 upsert 한다(status=manual_confirmed·출처 명시 — ④⑤⑥⑦·D3·D4).

    교역자가 영상에 안 잡힌 출석자(방송실·자모실·교회학교·기타)를 직접 추가하는 경로다.
    source 는 수동 출처 4종 중 하나여야 한다('video' 금지 — 수동 채널 전용·NULL 금지).
    기존 행이 있으면(영상 pending/auto 등) manual_confirmed + 해당 출처로 승격·갱신한다
    (중복경고는 상위 계층이 출석행 기반으로 판단 — D3). audit 합류는 호출 서비스가 한다.
    """
    if source not in _MANUAL_SOURCES:
        raise ValueError(
            f"수동 출석 출처가 올바르지 않습니다: {source!r}. "
            f"허용: {', '.join(_MANUAL_SOURCES)} (영상 자동은 수동 추가 대상이 아닙니다)."
        )
    now = _now_iso()
    conn.execute(
        "INSERT INTO attendance "
        "(service_id, member_id, status, detection_count, avg_score, max_score, "
        "first_seen_sec, last_seen_sec, verified_by, verified_at, created_at, source) "
        "VALUES (?, ?, 'manual_confirmed', 0, NULL, NULL, NULL, NULL, ?, ?, ?, ?) "
        "ON CONFLICT(service_id, member_id) DO UPDATE SET "
        "  status = 'manual_confirmed', source = excluded.source, "
        "  verified_by = excluded.verified_by, verified_at = excluded.verified_at",
        (service_id, member_id, added_by, now, now, source),
    )


def remove_manual_attendance(
    conn: sqlite3.Connection, service_id: int, member_id: int
) -> int:
    """수동 출석을 취소(삭제)한다 — 오입력 정정(A팀 H-1). 삭제 행수를 반환(멱등).

    **수동 출처 행만** 삭제한다(source != 'video') — 영상 검출 출석은 이 경로로 지우지
    않는다(영상 오탐 정정은 검수 reject 경로의 몫). 대상이 없으면 0(멱등·안전).
    """
    cur = conn.execute(
        "DELETE FROM attendance WHERE service_id = ? AND member_id = ? AND source != 'video'",
        (service_id, member_id),
    )
    return int(cur.rowcount)


def count_same_name_attendance(
    conn: sqlite3.Connection, service_id: int, name: str
) -> int:
    """예배에 이미 같은 이름(정식·잠정 불문) 교인의 출석행이 있는지 센다(D3 중복경고).

    자모실 등 수동 추가 시 동일 service 에 그 이름의 출석행이 이미 있으면 중복 가능성을
    경고하기 위한 출석행 기반 카운트다(이름 기준 — 동명/동일인 모두 포착해 경고).
    """
    nm = (name or "").strip()
    row = conn.execute(
        "SELECT COUNT(*) FROM attendance a JOIN members m ON a.member_id = m.id "
        "WHERE a.service_id = ? AND TRIM(m.name) = ?",
        (service_id, nm),
    ).fetchone()
    return int(row[0]) if row else 0


def get_attendance(
    conn: sqlite3.Connection, service_id: int, member_id: int
) -> Attendance | None:
    cur = conn.execute(
        _SELECT_ATTENDANCE + " WHERE service_id = ? AND member_id = ?",
        (service_id, member_id),
    )
    row = cur.fetchone()
    return _row_attendance(row) if row is not None else None


def list_attendance(
    conn: sqlite3.Connection, service_id: int, status: str | None = None
) -> list[Attendance]:
    """예배의 출석 목록을 조회한다(status 로 필터 가능 — 예: 'pending')."""
    sql = _SELECT_ATTENDANCE + " WHERE service_id = ?"
    params: list = [service_id]
    if status is not None:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY id ASC"
    cur = conn.execute(sql, params)
    return [_row_attendance(r) for r in cur.fetchall()]


def set_attendance_verified(
    conn: sqlite3.Connection,
    service_id: int,
    member_id: int,
    status: str,
    verified_by: str,
    verified_at: str,
) -> None:
    """검수 결과를 확정 기록한다(manual_confirmed|manual_rejected — §2.5 멱등).

    재호출해도 동일 상태로 수렴한다(멱등). 검수자·검수시각을 함께 기록한다.
    """
    conn.execute(
        "UPDATE attendance SET status = ?, verified_by = ?, verified_at = ? "
        "WHERE service_id = ? AND member_id = ?",
        (status, verified_by, verified_at, service_id, member_id),
    )


# ═════════════════════════════════════════════════════════════════════════════
# unknowns (§2.3 — D-13 라이프사이클)
# ═════════════════════════════════════════════════════════════════════════════
def add_unknown(
    conn: sqlite3.Connection,
    service_id: int,
    crop_enc: bytes | None,
    embedding_enc: bytes | None,
    best_guess_member_id: int | None,
    best_score: float | None,
    seen_sec: float | None,
    expires_at: str,
) -> int:
    """미동의 제3자 unknown 1건을 저장하고 unknown_id 를 반환한다(D-13).

    expires_at 은 필수다(스키마 NOT NULL — 생성 시 항상 = created_at +
    UNKNOWN_RETENTION_DAYS 상한). 미검수라도 상한 도달 시 자동파기된다(무기한 잔존
    불가 — X-1 뿌리 해소). crop_enc·embedding_enc 는 암호문 BLOB(또는 None).
    """
    if not expires_at:
        raise ValueError(
            "미동의 검출 항목의 파기 기한(expires_at)이 비어 있습니다 — 생성 시 "
            "반드시 설정해야 합니다(무기한 보관 금지, D-13)."
        )
    cur = conn.execute(
        "INSERT INTO unknowns "
        "(service_id, crop_enc, embedding_enc, best_guess_member_id, best_score, "
        "seen_sec, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            service_id,
            sqlite3.Binary(crop_enc) if crop_enc is not None else None,
            sqlite3.Binary(embedding_enc) if embedding_enc is not None else None,
            best_guess_member_id, best_score, seen_sec, expires_at, _now_iso(),
        ),
    )
    return int(cur.lastrowid)


def list_unknowns(
    conn: sqlite3.Connection, service_id: int, resolved: int | None = None
) -> list[Unknown]:
    """예배의 unknown 목록을 조회한다(resolved 로 필터 가능 — crop_enc 암호문 반환)."""
    sql = _SELECT_UNKNOWN + " WHERE service_id = ?"
    params: list = [service_id]
    if resolved is not None:
        sql += " AND resolved = ?"
        params.append(int(resolved))
    sql += " ORDER BY id ASC"
    cur = conn.execute(sql, params)
    return [_row_unknown(r) for r in cur.fetchall()]


def resolve_unknown(
    conn: sqlite3.Connection, unknown_id: int, *, expires_at: str
) -> None:
    """unknown 을 검수 처리(resolved=1)하고 expires_at 을 조기 파기로 당긴다(§2.3).

    검수 완료 시 expires_at 을 더 이른 시각(상한 이하)으로 갱신해 즉시/조기 파기를
    가능하게 한다(다음 purge 스윕에서 제거). 재호출 무해(멱등).
    """
    conn.execute(
        "UPDATE unknowns SET resolved = 1, expires_at = ? WHERE id = ?",
        (expires_at, unknown_id),
    )


def purge_expired_unknowns(conn: sqlite3.Connection, as_of: str) -> int:
    """만료된 unknown 을 자동파기한다(D-13). 삭제수 반환 + WAL 절단(A2/B1).

    expires_at <= as_of 인 항목을 물리삭제한다(NOT NULL 이므로 전수 대상).
    삭제 트랜잭션 커밋 후 wal_checkpoint(TRUNCATE)로 -wal 사이드카의 평문 crop/
    임베딩 잔존을 제거하고, 절단이 확인될 때만 성공으로 간주한다(완전삭제 — D-13).

    Returns:
        삭제된 unknown 건수(만료 0건이면 0 — no-op, 멱등).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "DELETE FROM unknowns WHERE expires_at <= ?", (as_of,)
        )
        deleted = cur.rowcount
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # [C1-2] 절단은 deleted 와 무관하게 *항상* 시도한다. 직전 스윕이 행을 커밋삭제한
    #   뒤 절단에 실패(busy)했다면, 이번 호출은 만료 0건(deleted=0)이라도 그때 남은 WAL
    #   사이드카의 평문 잔존을 정리해야 한다 — `if deleted>0` 가드로 막으면 재시도가
    #   no-op 이 되어 평문이 영구 잔존한다(§7.3 "다음 스윕 재시도" 계약 보장). 절단은
    #   멱등(WAL 이 이미 깨끗하면 즉시 True). 이번 호출이 *실제로 삭제한* 경우에만
    #   절단 실패를 완전삭제 미완으로 보고(예외)한다.
    truncated = wal_checkpoint_truncate(conn)
    if deleted > 0 and not truncated:
        raise RuntimeError(
            "미동의 검출 데이터를 완전히 삭제하지 못했습니다(WAL 정리 미완 — "
            "삭제된 데이터가 일시적으로 잔존할 수 있습니다). 다른 작업을 닫고 "
            "다시 시도해 주세요."
        )
    return int(deleted)


# ═════════════════════════════════════════════════════════════════════════════
# 라이프사이클 삭제 API (§2.4 — 완전삭제·익명화, D-11/N-3)
# ═════════════════════════════════════════════════════════════════════════════
def wal_checkpoint_truncate(
    conn: sqlite3.Connection, *, max_retries: int = 5, backoff_sec: float = 0.2
) -> bool:
    """WAL 을 main DB 로 병합 후 -wal 을 0바이트로 절단한다([A2/B1/ADV-1]).

    왜 필요한가: secure_delete=ON 은 main DB 페이지만 0 으로 덮는다. WAL 모드에서
    삭제된 생체/원본 BLOB 가 -wal 사이드카에 평문으로 잔존하면 완전삭제(D-11/N-3)
    위배다. wal_checkpoint(TRUNCATE)가 WAL 내용을 main 으로 합치고 WAL 파일을
    0바이트로 잘라 사이드카 잔존을 제거한다.

    동시 리더가 있으면 busy 반환(절단 실패)이므로, 짧은 backoff 로 재시도한다
    (fcntl 미사용 — Windows 호환). PRAGMA wal_checkpoint(TRUNCATE)의 반환은
    (busy, log, checkpointed) 3-튜플이며, busy==0 AND log==0 이면 절단 성공이다.

    Returns:
        True  — WAL 이 0바이트로 절단 확인됨(삭제 성공 전제 충족).
        False — 재시도 후에도 busy 등으로 절단 미확인(호출자가 삭제 미완으로 처리).
    """
    for attempt in range(max_retries):
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        # row = (busy, log, checkpointed). busy==0 이고 WAL 길이(log)==0 이면 절단됨.
        if row is not None:
            busy, log = int(row[0]), int(row[1])
            if busy == 0 and log == 0:
                return True
        if attempt < max_retries - 1:
            time.sleep(backoff_sec)
    return False


def vacuum(conn: sqlite3.Connection) -> None:
    """물리 공간을 회수한다(대량삭제 후 — withdraw/purge 뒤 호출, secure_delete 병행).

    VACUUM 은 트랜잭션 밖에서 실행돼야 하므로(autocommit 전제), 호출 시점에 진행
    중인 트랜잭션이 없어야 한다(연결은 isolation_level=None).
    """
    conn.execute("VACUUM")


def withdraw_member(
    conn: sqlite3.Connection,
    member_id: int,
    *,
    audit_user: str,
    audit,
    withdrawn_at: str | None = None,
) -> dict:
    """동의 철회 → 생체/원본 완전삭제 + 출석 익명화(§2.4 — 원자 트랜잭션, D-11/N-3).

    한 BEGIN IMMEDIATE 트랜잭션 안에서 다음을 수행한다(작업과 audit 가 함께
    커밋/롤백 — ADV-2):
      1. members.consent_status='withdrawn' + 유효 consents.withdrawn_at 기록
      2. photos 삭제(member_id) — 원본사진 BLOB 물리삭제
      3. embeddings 삭제 — member FK CASCADE 로 자동되지만 명시 삭제·카운트
      4. unknowns 정리 — best_guess_member_id==member_id 가명참조 해제(상태 무관)
      5. attendance.member_id=NULL(SET NULL) — 출석 이력 익명화(통계 보존)
      6. audit.log(action='withdraw' + action='delete', target=member_id, conn=conn)
         — **conn 합류**로 같은 트랜잭션에 기록(audit 독립커밋 금지 — 원자성)

    커밋 후 wal_checkpoint(TRUNCATE)로 -wal 사이드카 평문 잔존을 제거하고, 절단이
    확인(True)될 때만 "삭제 성공"으로 간주한다(ADV-1). 미확인이면 삭제 미완으로
    예외 전파(평문 WAL 잔존 가능 — 친절한 한국어).

    Args:
        member_id: 철회 대상 교인(가명 식별자).
        audit_user: 조작 주체(운영자 역할/세션 — 실명 아님, audit user 컬럼).
        audit: app.security.audit.Audit 인스턴스(integrity_key 보유 — conn 합류 호출).
        withdrawn_at: 철회 시각(ISO8601). 기본은 현재시각.

    Returns:
        {photos_deleted, embeddings_deleted, person_faces_deleted, unknowns_cleared,
        attendance_anonymized} — I10 잔존 0 회귀 검증용 카운트(P6 §5.5.4: person_faces
        방어적 삭제 포함).

    Raises:
        RuntimeError: 커밋 후 WAL 절단이 확인되지 않을 때(완전삭제 미완).
    """
    wat = withdrawn_at if withdrawn_at is not None else _now_iso()

    conn.execute("BEGIN IMMEDIATE")
    try:
        # 1) 동의 상태 철회 + 유효 동의(withdrawn_at IS NULL) 철회시각 기록.
        conn.execute(
            "UPDATE members SET consent_status = 'withdrawn', updated_at = ? "
            "WHERE id = ?",
            (wat, member_id),
        )
        conn.execute(
            "UPDATE consents SET withdrawn_at = ? "
            "WHERE member_id = ? AND withdrawn_at IS NULL",
            (wat, member_id),
        )

        # 2) photos 물리삭제(원본사진 BLOB).
        cur = conn.execute("DELETE FROM photos WHERE member_id = ?", (member_id,))
        photos_deleted = cur.rowcount

        # 3) embeddings 명시 삭제(CASCADE 와 별개로 카운트·검증).
        cur = conn.execute(
            "DELETE FROM embeddings WHERE member_id = ?", (member_id,)
        )
        embeddings_deleted = cur.rowcount

        # 3-bis) person_faces 방어적 삭제(P6 §5.5.4 — 공용 헬퍼 DRY).
        #   promote 를 거친 정식 교인은 person_faces 가 비어 있어야 정상이나,
        #   promote 중단·증분 빌드 시기·예외 경로의 잔존 가능성을 방어적으로 봉합한다
        #   (완전삭제 계약은 "있을 수 있는 모든 생체"를 지워야 성립 — D-11/N-3).
        #   삭제 SQL 은 optout·purge 와 단일 헬퍼 공용(R2A-9/R2B-2).
        person_faces_deleted = delete_person_faces_for_member(conn, member_id)

        # 4) unknowns 가명참조 해제(best_guess_member_id == member_id, 상태 무관).
        #    unknowns 는 member FK 가 없어 CASCADE 미적용 → 명시 처리. crop/임베딩
        #    자체는 일반 자동파기(expires_at)로 단기 제거되므로 여기선 참조만 끊는다.
        cur = conn.execute(
            "UPDATE unknowns SET best_guess_member_id = NULL "
            "WHERE best_guess_member_id = ?",
            (member_id,),
        )
        unknowns_cleared = cur.rowcount

        # 5) attendance 익명화(SET NULL — 출석 통계는 보존, 신원만 제거).
        cur = conn.execute(
            "UPDATE attendance SET member_id = NULL WHERE member_id = ?",
            (member_id,),
        )
        attendance_anonymized = cur.rowcount

        # 6) audit 기록(conn 합류 — 같은 트랜잭션. 독립커밋 금지 ADV-2).
        #    철회 사실 + 완전삭제 사실 2행. target=member_id(가명, D-15).
        audit.log(
            "withdraw", member_id,
            detail="동의 철회",
            user=audit_user, conn=conn,
        )
        audit.log(
            "delete", member_id,
            detail=(
                f"완전삭제 photos={photos_deleted} embeddings={embeddings_deleted} "
                f"person_faces={person_faces_deleted} "
                f"unknowns_cleared={unknowns_cleared} "
                f"attendance_anon={attendance_anonymized}"
            ),
            user=audit_user, conn=conn,
        )

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # 커밋 후: WAL 사이드카 평문 잔존 제거(완전삭제는 여기까지 닿아야 성립 — ADV-1).
    # 순서(§2.4): 커밋 → wal_checkpoint(TRUNCATE) → (대량)VACUUM → 최종 절단 확인.
    #   1차 절단: 삭제로 비워진 페이지를 WAL 에서 main 으로 병합·절단(평문 잔존 제거).
    if not wal_checkpoint_truncate(conn):
        raise RuntimeError(
            "교인의 얼굴 데이터를 완전히 삭제하지 못했습니다(저장소 정리 미완 — "
            "삭제된 데이터가 일시적으로 잔존할 수 있습니다). 다른 창/작업을 모두 "
            "닫은 뒤 다시 시도해 주세요(자동으로 다음 실행 시 재시도됩니다)."
        )

    # 대량삭제였다면 물리 공간 회수(VACUUM 은 트랜잭션 밖 — autocommit 전제).
    # 주의: WAL 모드의 VACUUM 은 재구축 내용을 다시 -wal 에 쌓으므로(삭제분이 아닌
    # 정상 페이지지만 사이드카가 0바이트가 아니게 됨), VACUUM 뒤 한 번 더
    # wal_checkpoint(TRUNCATE)로 절단해 "삭제 성공 = WAL 0바이트" 불변식을 유지한다.
    # [R2B-1] VACUUM 트리거 술어 확장: person_faces_deleted 합산. promote 정식 교인
    #   (photos·embeddings 보유)이나 person_faces 만 잔존하다 삭제된 경우에도 생체 BLOB
    #   물리회수가 스킵되지 않도록, 생체가 어느 테이블에서든 1건이라도 지워졌으면
    #   VACUUM 후보로 본다(§5.5.4).
    if photos_deleted + embeddings_deleted + person_faces_deleted > 0:
        conn.execute("VACUUM")
        if not wal_checkpoint_truncate(conn):
            raise RuntimeError(
                "교인의 얼굴 데이터 삭제 후 저장소 정리를 마치지 못했습니다 — "
                "다른 창/작업을 모두 닫은 뒤 다시 시도해 주세요."
            )

    return {
        "photos_deleted": int(photos_deleted),
        "embeddings_deleted": int(embeddings_deleted),
        "person_faces_deleted": int(person_faces_deleted),
        "unknowns_cleared": int(unknowns_cleared),
        "attendance_anonymized": int(attendance_anonymized),
    }


# ═════════════════════════════════════════════════════════════════════════════
# 잠정 인물·생체 (Phase II — P6 §5.5.1 무트랜잭션 CRUD)
# ═════════════════════════════════════════════════════════════════════════════
# 소유 경계(P6 §5.5 — I6 review 패턴 동일): 트랜잭션(BEGIN IMMEDIATE)·audit 합류·
#   wal_checkpoint_truncate 확인은 전부 서비스 계층(persons.py)이 단일 소유한다.
#   아래 repository 함수는 **무트랜잭션 CRUD/단계 연산**(첫 인자 conn — 호출자 tx 에
#   자연 합류)이며 audit 의무가 없다. 인젝션 0(파라미터 바인딩·화이트리스트).
def create_provisional_person(
    conn: sqlite3.Connection,
    *,
    label: str,
    created_from_service_id: int | None,
    first_seen_date: str | None,
    provisional_expires_at: str | None,
) -> int:
    """잠정 인물 1명(members 행)을 창설하고 member_id 를 반환한다(P6 §3.4 → none).

    members INSERT(name=label, is_provisional=1, consent_state='none') 후
    "미확인-{id:04d}" 확정 UPDATE 를 같은 호출 내 2문으로 수행한다(호출자 tx 안).
    label 이 비어 있으면 임시로 INSERT 한 뒤 확정 라벨로 덮는다(id 가 라벨에 필요).

    [게이트] CONSENT_ENFORCEMENT=True 면 provisional_expires_at 필수다 — None 이면
    거부한다(상한 없는 prod 생체 창설 차단 — §6.2). dev(False)는 None 허용(무기한).

    Args:
        label: 초기 표시 라벨(보통 빈 문자열/임시값 — id 확정 후 "미확인-NNNN" 로 덮음).
        created_from_service_id: 창설 영상 id(provenance·§5.3 discovery 가드 키).
        first_seen_date: 최초 등장 예배 날짜(last_seen_date 도 동일값으로 초기화).
        provisional_expires_at: prod 보존상한(dev=None). True 모드에서 None 거부.

    Returns:
        새 잠정 인물 member_id.
    """
    import config as _config

    if getattr(_config, "CONSENT_ENFORCEMENT", False) and provisional_expires_at is None:
        raise ValueError(
            "운영 모드에서는 잠정 인물의 보존 기한 없이 얼굴 데이터를 만들 수 "
            "없습니다 — 보존상한(provisional_expires_at)을 지정해야 합니다(D-13)."
        )
    now = _now_iso()
    cur = conn.execute(
        "INSERT INTO members "
        "(name, consent_status, created_at, updated_at, is_provisional, "
        " consent_state, created_from_service_id, first_seen_date, last_seen_date, "
        " provisional_expires_at) "
        "VALUES (?, 'active', ?, ?, 1, 'none', ?, ?, ?, ?)",
        (
            label or "", now, now, created_from_service_id,
            first_seen_date, first_seen_date, provisional_expires_at,
        ),
    )
    member_id = int(cur.lastrowid)
    # id 확정 후 표준 라벨로 name 을 덮는다("미확인-0017").
    conn.execute(
        "UPDATE members SET name = ? WHERE id = ?",
        (f"미확인-{member_id:04d}", member_id),
    )
    return member_id


def list_provisional_members(
    conn: sqlite3.Connection,
    *,
    consent_state: str | None = None,
    dormant: bool | None = None,
    order: str = "last_seen",
) -> list[Member]:
    """잠정 인물 목록을 조회한다(P6 §5.5.1 — 라벨링 화면·스윕 스캔).

    Args:
        consent_state: 지정 시 그 상태만(none|named|notified|consented|opted_out).
        dormant: True → 휴면(person_faces 0행)만 / False → 생체 보유만 / None → 전체.
        order: 'last_seen'(기본 — last_seen_date desc) | 'id'(id asc).

    Returns:
        is_provisional=1 인 Member 목록.
    """
    clauses = ["m.is_provisional = 1"]
    params: list = []
    if consent_state is not None:
        clauses.append("m.consent_state = ?")
        params.append(consent_state)
    if dormant is True:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM person_faces pf WHERE pf.member_id = m.id)"
        )
    elif dormant is False:
        clauses.append(
            "EXISTS (SELECT 1 FROM person_faces pf WHERE pf.member_id = m.id)"
        )
    # _SELECT_MEMBER 는 "FROM members" 로 끝난다 — 별칭 m 을 붙여 EXISTS 와 결합한다.
    sql = _SELECT_MEMBER.replace("FROM members", "FROM members m")
    sql += " WHERE " + " AND ".join(clauses)
    if order == "id":
        sql += " ORDER BY m.id ASC"
    else:
        sql += " ORDER BY m.last_seen_date DESC, m.id ASC"
    cur = conn.execute(sql, params)
    return [_row_member(r) for r in cur.fetchall()]


def add_person_face(
    conn: sqlite3.Connection,
    member_id: int,
    vector_enc: bytes,
    crop_enc: bytes | None,
    engine: str,
    quality: float | None,
    service_id: int | None,
    seen_sec: float | None,
    *,
    is_representative: int = 0,
) -> int:
    """잠정 인물 exemplar 생체 1건을 저장하고 face_id 를 반환한다(P6 §5.5.1).

    [게이트] 대상 member 가 is_provisional=1 인지 검증한다 — 정식 교인에 person_face
    저장을 거부한다(정식 생체의 정문은 I7 enrollment 뿐 — R-1 정합). vector_enc·
    crop_enc 는 **이미 §3 crypto 로 암호화된 암호문 BLOB**(평문 금지).

    Args:
        vector_enc: 암호화 exemplar 임베딩(dtype 0x01).
        crop_enc: 암호화 얼굴 crop(dtype 0x03) 또는 None.
        is_representative: 1 이면 대표(인물당 정확히 1행 — 호출자가 원자 교대 보장).
    """
    row = conn.execute(
        "SELECT is_provisional FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    if row is None:
        raise ValueError(
            f"존재하지 않는 인물에 얼굴 데이터를 저장할 수 없습니다(번호 {member_id})."
        )
    if int(row[0]) != 1:
        raise PermissionError(
            "정식 교인에는 잠정 얼굴 데이터를 저장할 수 없습니다 — 정식 등록은 "
            "사진+동의 등록(enrollment) 경로로만 가능합니다(R-1)."
        )
    cur = conn.execute(
        "INSERT INTO person_faces "
        "(member_id, vector_enc, crop_enc, engine, quality, service_id, seen_sec, "
        " is_representative, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            member_id, sqlite3.Binary(vector_enc),
            sqlite3.Binary(crop_enc) if crop_enc is not None else None,
            engine, quality, service_id, seen_sec, int(is_representative), _now_iso(),
        ),
    )
    return int(cur.lastrowid)


def list_person_faces(
    conn: sqlite3.Connection, member_id: int
) -> list[PersonFace]:
    """잠정 인물의 exemplar 목록을 조회한다(암호문 반환 — 복호는 호출자)."""
    cur = conn.execute(
        _SELECT_PERSON_FACE + " WHERE member_id = ? ORDER BY id ASC", (member_id,)
    )
    return [_row_person_face(r) for r in cur.fetchall()]


def delete_person_faces_for_member(
    conn: sqlite3.Connection, member_id: int
) -> int:
    """잠정 인물 exemplar 를 물리삭제한다(P6 §5.5.1 — **단일 헬퍼 DRY**).

    optout_person·purge_expired_provisionals(휴면)·withdraw_member(§5.5.4 방어)가
    이 헬퍼를 **공용**한다 — 생체 삭제 SQL 을 세 곳에 복붙하지 않아 누락·불일치를
    차단한다(R2A-9/R2B-2). 물리 완전성(secure_delete·WAL 절단)은 호출 서비스 계층이
    커밋 후 wal_checkpoint_truncate 로 보장한다(여기는 DELETE 만).

    Returns:
        삭제된 person_faces 행수.
    """
    cur = conn.execute(
        "DELETE FROM person_faces WHERE member_id = ?", (member_id,)
    )
    return int(cur.rowcount)


def load_provisional_gallery_enc(
    conn: sqlite3.Connection, engine: str, *, as_of: str
) -> dict[int, list[bytes]]:
    """잠정 인물 갤러리를 1회 로드한다 — {member_id: [vector_enc...]}(P6 §5.5.1).

    조건: is_provisional=1 AND person_faces 존재(휴면=0행 자연 제외) AND 보존상한
    미도래(provisional_expires_at IS NULL OR > as_of). 반환 포맷이 load_gallery_enc
    와 **동일**(dict[int, list[bytes]])이라 호출자(I5)의 복호 루프·match_gallery 는
    무수정으로 동작한다 — 정식∪잠정 합집합 후 복호 1회만 추가된다(§3.1·§4.6).

    Args:
        engine: 엔진 식별자(다른 엔진의 exemplar 는 제외).
        as_of: 처리 회차 시작 시각(스냅샷 일관성 — A4. 상한 도래분 격리).

    Returns:
        {member_id: [vector_enc(암호문)...]}. 복호는 호출자가 §3 crypto 로.
    """
    cur = conn.execute(
        "SELECT pf.member_id, pf.vector_enc FROM person_faces pf "
        "JOIN members m ON m.id = pf.member_id "
        "WHERE pf.engine = ? AND m.is_provisional = 1 "
        "AND (m.provisional_expires_at IS NULL OR m.provisional_expires_at > ?) "
        "ORDER BY pf.member_id ASC, pf.id ASC",
        (engine, as_of),
    )
    gallery: dict[int, list[bytes]] = {}
    for member_id, vec in cur.fetchall():
        gallery.setdefault(member_id, []).append(bytes(vec))
    return gallery


def get_representative_face(
    conn: sqlite3.Connection, member_id: int
) -> PersonFace | None:
    """잠정 인물의 대표 얼굴 1건을 반환한다(UI 표시용 — crop_enc 암호문)."""
    cur = conn.execute(
        _SELECT_PERSON_FACE
        + " WHERE member_id = ? AND is_representative = 1 ORDER BY id ASC LIMIT 1",
        (member_id,),
    )
    row = cur.fetchone()
    return _row_person_face(row) if row is not None else None


def update_person_face_crop(
    conn: sqlite3.Connection, face_id: int, *, crop_enc: bytes, quality: float
) -> None:
    """대표 얼굴 행의 **사진(crop_enc)과 quality 만** 제자리 교체한다(D-19).

    **vector_enc 는 절대 건드리지 않는다** — 매칭 갤러리는 창설 고정 그대로(r4 봉합
    '대표 교대 제거'의 근거인 벡터 drift 0 보존). 행 수도 불변(exemplar 성장 0 —
    §3.5). 더 선명한 캡쳐로 표시 사진만 개선하는 단일 통로다(processing D-19 경로
    전용 — 호출 조건: 확실 매칭 + 품질 히스테리시스, audit 'person_rep_update' 동반).

    [주의·B-L2] 교체 후 이 행의 quality·crop_enc 는 *영상 crop* 출처이고 vector_enc 는
    *원 exemplar 프레임* 출처다 — "행의 crop = 그 vector 의 출처 프레임" 불변식이 이
    행에서만 깨진다. 현 소비처는 표시 복호뿐이라 무해하나, 향후 crop 재임베딩(엔진
    교체)이나 quality 를 임베딩 품질 프록시로 쓰는 로직이 생기면 이 사실을 고려할 것.
    """
    conn.execute(
        "UPDATE person_faces SET crop_enc = ?, quality = ? WHERE id = ?",
        (crop_enc, float(quality), face_id),
    )


def set_representative_face(
    conn: sqlite3.Connection, member_id: int, face_id: int
) -> None:
    """대표 얼굴을 원자 교대한다(기존 1→0, 신규 0→1 — P6 §5.5.1).

    **[r3] 호출 시점 = 창설·병합·분리 시에만**(cross-week 대표 교대 제거 — §3.5/§4.6.
    processing 부작용 단계는 이 함수를 호출하지 않는다 — person_faces 는 인물 수명 내
    불변. 단 D-19: 대표 행의 *사진만* update_person_face_crop 으로 개선 가능 — 벡터·
    행 수 불변). face_id 가 member_id 소속이 아니면 무효과(WHERE 로 자연 격리).
    """
    conn.execute(
        "UPDATE person_faces SET is_representative = 0 "
        "WHERE member_id = ? AND is_representative = 1",
        (member_id,),
    )
    conn.execute(
        "UPDATE person_faces SET is_representative = 1 "
        "WHERE id = ? AND member_id = ?",
        (face_id, member_id),
    )


def touch_person_seen(
    conn: sqlite3.Connection,
    member_id: int,
    seen_date: str,
    *,
    new_expires_at: str | None = None,
) -> None:
    """잠정 인물의 last_seen_date 를 갱신한다(P6 §5.5.1 — cross-week 유일 쓰기).

    cross-week 매칭 출석 기록 시 호출되는 **유일한 쓰기**다(생체·대표 불변 — 비식별
    메타데이터만). prod 면 new_expires_at 로 보존상한을 연장한다(rolling — 활동 인물
    유지·휴면 인물 소멸). new_expires_at=None 이면 상한은 건드리지 않는다(dev).
    """
    if new_expires_at is not None:
        conn.execute(
            "UPDATE members SET last_seen_date = ?, provisional_expires_at = ?, "
            "updated_at = ? WHERE id = ?",
            (seen_date, new_expires_at, _now_iso(), member_id),
        )
    else:
        conn.execute(
            "UPDATE members SET last_seen_date = ?, updated_at = ? WHERE id = ?",
            (seen_date, _now_iso(), member_id),
        )


def set_person_name(conn: sqlite3.Connection, member_id: int, name: str) -> None:
    """잠정 인물의 name(라벨→실명 등)을 갱신한다(P6 §5.5.1 — none→named 의 일부)."""
    conn.execute(
        "UPDATE members SET name = ?, updated_at = ? WHERE id = ?",
        (name, _now_iso(), member_id),
    )


#: R3(v4) 잠정 인물 분류값 — 행정 라벨(매칭·출석 판정 무관).
PERSON_CLASSES = frozenset({"unclassified", "returning", "newcomer", "visitor"})


def set_person_class(
    conn: sqlite3.Connection, member_id: int, person_class: str
) -> None:
    """잠정 인물 분류(R3 기신자/새신자/방문자)를 갱신한다(v4 — 행정 메타).

    [게이트] 잠정 인물(is_provisional=1)에만 적용한다 — 정식 교인 분류는 의미 없음.
    person_class 는 매칭 갤러리·strict 출석 판정과 무관(거짓확정 영향 0).
    """
    if person_class not in PERSON_CLASSES:
        raise ValueError(f"분류 값이 올바르지 않습니다: '{person_class}'.")
    row = conn.execute(
        "SELECT is_provisional FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"존재하지 않는 인물입니다(번호 {member_id}).")
    if int(row[0]) != 1:
        raise PermissionError("정식 교인은 분류 대상이 아닙니다(잠정 인물 전용).")
    conn.execute(
        "UPDATE members SET person_class = ?, updated_at = ? WHERE id = ?",
        (person_class, _now_iso(), member_id),
    )


def set_member_formal(conn: sqlite3.Connection, member_id: int) -> None:
    """잠정 인물을 정식 교인으로 전환한다(is_provisional 1→0 — promote 새신자, D-16).

    [게이트] is_provisional=1 검증 — 이미 정식이면 거부한다(이중 promote 방지·R-1).
    **이 함수는 플래그만 전환**한다(provisional_expires_at 도 NULL 로 해제 — 더 이상
    잠정 보존상한 대상 아님). 임베딩 이관(person_faces→embeddings ADD-only)·동의 행
    생성·이름 부여·audit 는 호출 서비스(persons.promote_person_newcomer)가 같은 트랜
    잭션에서 수행한다(원자 — ADV-2). 전환 후:
      · load_provisional_gallery_enc 가 is_provisional=1 만 로드하므로 잠정 갤러리에서
        자연 제외된다(person_faces 행은 대표 crop 표시용으로 유지 — 매칭엔 미사용).
      · load_gallery_enc(정식)는 consents 테이블의 active biometric_longterm 을 요구
        하므로, 서비스가 dev 동의 행을 만들고 임베딩을 이관해야 매칭에 편입된다.

    벡터 불변(ADD-only) 원칙: 이 경로는 기존 어떤 임베딩도 수정·삭제하지 않는다.
    """
    row = conn.execute(
        "SELECT is_provisional FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"존재하지 않는 인물입니다(번호 {member_id}).")
    if int(row[0]) != 1:
        raise PermissionError(
            "이미 정식 교인이거나 잠정 인물이 아니어서 정식 전환할 수 없습니다 "
            f"(번호 {member_id})."
        )
    conn.execute(
        "UPDATE members SET is_provisional = 0, provisional_expires_at = NULL, "
        "updated_at = ? WHERE id = ?",
        (_now_iso(), member_id),
    )


def set_person_consent_state(
    conn: sqlite3.Connection, member_id: int, state: str
) -> None:
    """잠정 인물 동의 상태를 전이한다(P6 §3.4 전이표 검증 — 불법 전이 거부).

    **P-B 범위**: none/named/opted_out 만 허용한다(빌드 단계 분리 — §3.4). notified·
    consented 는 record_consent_state(persons.py, post-D16)의 관할이므로 이 함수는
    거부한다(미구현). 전이 합법성(현 상태 → state)도 검증한다.
    """
    if state not in _CONSENT_STATES:
        raise ValueError(
            f"잠정 인물 동의 상태 값이 올바르지 않습니다: '{state}'."
        )
    if state not in _PB_CONSENT_TARGETS:
        raise NotImplementedError(
            f"동의 상태 '{state}' 전이는 아직 지원되지 않습니다 — 동의서 정책(D-16) "
            "확정 후 제공됩니다."
        )
    row = conn.execute(
        "SELECT is_provisional, consent_state FROM members WHERE id = ?",
        (member_id,),
    ).fetchone()
    if row is None or int(row[0]) != 1:
        raise ValueError(
            f"잠정 인물이 아니어서 동의 상태를 바꿀 수 없습니다(번호 {member_id})."
        )
    current = row[1]
    # 합법 전이(§3.4): named ← none / opted_out ← {none,named,notified,consented,휴면}.
    legal = {
        "named": {"none"},
        "opted_out": {"none", "named", "notified", "consented"},
    }
    if current not in legal[state]:
        raise ValueError(
            f"동의 상태 전이가 허용되지 않습니다: '{current}' → '{state}'."
        )
    conn.execute(
        "UPDATE members SET consent_state = ?, updated_at = ? WHERE id = ?",
        (state, _now_iso(), member_id),
    )


def service_has_discovery(conn: sqlite3.Connection, service_id: int) -> bool:
    """이 service 가 이미 done 이며 잠정 인물을 창설한 적 있는지 판정한다(P6 §5.3 가드).

    술어(R3-2 정합): `services.status = 'done' AND EXISTS(SELECT 1 FROM members
    WHERE created_from_service_id = ?)`. status 를 술어에 명시해야 의도적 재처리
    (status 리셋)가 가드를 자연 해제하고, 우발적 재호출(done 유지)만 억제된다 —
    순수 EXISTS 만이면 정상 재처리도 차단되는 데드존이 생긴다.
    """
    row = conn.execute(
        "SELECT 1 FROM services s "
        "WHERE s.id = ? AND s.status = 'done' AND EXISTS ("
        "  SELECT 1 FROM members m WHERE m.created_from_service_id = ?"
        ") LIMIT 1",
        (service_id, service_id),
    ).fetchone()
    return row is not None


def move_person_faces(
    conn: sqlite3.Connection, from_member_id: int, into_member_id: int
) -> int:
    """from 인물의 exemplar 를 into 인물로 이속한다(P6 §5.5.1 — 병합 단계).

    is_representative 는 0 으로 내려 이속한다(대표 재지정은 호출 서비스가
    set_representative_face 로 원자 수행 — 인물당 1대표 불변 유지). 상한(5) 초과분
    정리는 호출 서비스(merge_persons)가 quality 기준으로 수행한다.

    Returns:
        이속한 행수.
    """
    cur = conn.execute(
        "UPDATE person_faces SET member_id = ?, is_representative = 0 "
        "WHERE member_id = ?",
        (into_member_id, from_member_id),
    )
    return int(cur.rowcount)


def merge_attendance(
    conn: sqlite3.Connection, from_member_id: int, into_member_id: int
) -> dict:
    """from·into 의 출석을 결정적으로 병합한다(P6 §5.5.1 — UNIQUE 충돌 해소).

    같은 service 에 from·into 출석이 모두 있으면(UNIQUE(service_id, member_id) 충돌
    회차) 결정 규칙으로 병합한다:
      · status 우선순위: manual_confirmed > manual_rejected > auto > pending
        (충돌 발생 시 그 사실을 반환 dict 의 status_conflicts 에 적재 — 서비스가
        audit detail 에 기록 [ATK-11])
      · detection_count 합산 · max_score=max · avg_score=count 가중평균
      · first_seen_sec=min · last_seen_sec=max
    충돌 없는 회차는 from→into 로 member_id 재배선. **병합 후 from 측 잔여
    attendance 행은 명시 DELETE**(members 행 삭제 시 SET NULL 로 유령 익명행이 생기는
    것을 차단 [ATK-11]).

    Returns:
        {merged, reassigned, status_conflicts} — 병합 회차수·재배선 회차수·충돌 목록.
    """
    _STATUS_RANK = {
        "manual_confirmed": 3, "manual_rejected": 2, "auto": 1, "pending": 0,
    }
    # 충돌 회차(같은 service 에 둘 다 존재)를 모은다.
    rows = conn.execute(
        "SELECT a_from.service_id, "
        "  a_from.status, a_from.detection_count, a_from.avg_score, a_from.max_score, "
        "  a_from.first_seen_sec, a_from.last_seen_sec, "
        "  a_into.status, a_into.detection_count, a_into.avg_score, a_into.max_score, "
        "  a_into.first_seen_sec, a_into.last_seen_sec "
        "FROM attendance a_from "
        "JOIN attendance a_into ON a_into.service_id = a_from.service_id "
        "  AND a_into.member_id = ? "
        "WHERE a_from.member_id = ?",
        (into_member_id, from_member_id),
    ).fetchall()

    status_conflicts: list[int] = []
    merged = 0
    for r in rows:
        service_id = r[0]
        f_status, f_cnt, f_avg, f_max, f_first, f_last = r[1], r[2] or 0, r[3], r[4], r[5], r[6]
        i_status, i_cnt, i_avg, i_max, i_first, i_last = r[7], r[8] or 0, r[9], r[10], r[11], r[12]
        # status: 우선순위 높은 쪽. 둘 다 manual_* 등으로 다르면 충돌 기록.
        if _STATUS_RANK.get(f_status, 0) >= _STATUS_RANK.get(i_status, 0):
            new_status = f_status
        else:
            new_status = i_status
        if f_status != i_status:
            status_conflicts.append(int(service_id))
        new_cnt = f_cnt + i_cnt
        # avg = count 가중평균(둘 다 None 이면 None).
        vals = [(f_avg, f_cnt), (i_avg, i_cnt)]
        num = sum((v * c) for v, c in vals if v is not None)
        den = sum(c for v, c in vals if v is not None)
        new_avg = (num / den) if den > 0 else None
        new_max = max([v for v in (f_max, i_max) if v is not None], default=None)
        new_first = min([v for v in (f_first, i_first) if v is not None], default=None)
        new_last = max([v for v in (f_last, i_last) if v is not None], default=None)
        conn.execute(
            "UPDATE attendance SET status = ?, detection_count = ?, avg_score = ?, "
            "max_score = ?, first_seen_sec = ?, last_seen_sec = ? "
            "WHERE service_id = ? AND member_id = ?",
            (new_status, new_cnt, new_avg, new_max, new_first, new_last,
             service_id, into_member_id),
        )
        merged += 1

    # 충돌 회차의 from 행은 명시 DELETE(이속/병합 완료분 — 유령 익명행 차단).
    conn.execute(
        "DELETE FROM attendance WHERE member_id = ? AND service_id IN ("
        "  SELECT service_id FROM attendance WHERE member_id = ?"
        ")",
        (from_member_id, into_member_id),
    )
    # 비충돌 회차는 from→into 재배선(이제 충돌 없음 — 위 DELETE 로 정리됨).
    cur = conn.execute(
        "UPDATE attendance SET member_id = ? WHERE member_id = ?",
        (into_member_id, from_member_id),
    )
    reassigned = int(cur.rowcount)
    return {
        "merged": merged,
        "reassigned": reassigned,
        "status_conflicts": status_conflicts,
    }


def clear_unknown_best_guess(
    conn: sqlite3.Connection,
    member_id: int,
    *,
    expire_at: str,
    hard_delete: bool = False,
) -> int:
    """이 인물을 참조하는 unknown(best_guess_member_id==member_id)을 처리한다(P6 §5.5.1).

    **모드 무관**. 두 분기(R2B-3):
      · hard_delete=False(병합·purge 등): best_guess 해제 + expires_at 을 expire_at
        (즉시)로 당김(실제 crop 파기는 스윕 시점). dev 도 기한만 당긴다.
      · hard_delete=True(**opt-out 본인 거부 전용**): 해당 unknown 행을 **즉시 물리
        삭제**. 호출 서비스가 커밋 후 wal_checkpoint_truncate 로 crop 평문 WAL 잔존
        까지 제거한다(완전삭제). dev 스윕 보류여도 "본인 거부=완전삭제" 약속을 지킨다.

    Returns:
        영향받은 unknown 행수(해제 또는 삭제).
    """
    if hard_delete:
        cur = conn.execute(
            "DELETE FROM unknowns WHERE best_guess_member_id = ?", (member_id,)
        )
        return int(cur.rowcount)
    cur = conn.execute(
        "UPDATE unknowns SET best_guess_member_id = NULL, expires_at = ? "
        "WHERE best_guess_member_id = ?",
        (expire_at, member_id),
    )
    return int(cur.rowcount)


def delete_member_row(conn: sqlite3.Connection, member_id: int) -> None:
    """members 행을 삭제한다(P6 §5.5.1 — optout/병합 from 행 최종 제거).

    person_faces 는 ON DELETE CASCADE 이나, 완전삭제 경로는 호출 서비스가
    delete_person_faces_for_member 로 **명시 선삭제**(카운트·WAL 절단 보장)한 뒤
    이 함수를 부른다(CASCADE 는 안전망).
    """
    conn.execute("DELETE FROM members WHERE id = ?", (member_id,))


def anonymize_attendance(conn: sqlite3.Connection, member_id: int) -> int:
    """이 인물의 attendance 를 익명화한다(SET NULL — 통계 보존, P6 §5.5.1).

    withdraw_member 의 attendance 익명화와 동일 의미(이력 보존·신원 제거).

    Returns:
        익명화한 행수.
    """
    cur = conn.execute(
        "UPDATE attendance SET member_id = NULL WHERE member_id = ?", (member_id,)
    )
    return int(cur.rowcount)


def purge_expired_provisionals(conn: sqlite3.Connection, as_of: str) -> list[int]:
    """[prod] 상한 도달 잠정 인물의 대상 member_id 목록을 반환한다(P6 §5.5.1 — repository 레벨).

    대상 술어: is_provisional=1 AND consent_state IN ('none','named','notified') AND
    provisional_expires_at IS NOT NULL AND <= as_of AND person_faces 존재(이미 휴면은
    제외). **이 함수는 식별만** 한다 — 실제 생체 파기(delete_person_faces_for_member)·
    상한 NULL 화·WAL 절단·audit 는 서비스 계층(persons.purge_expired_provisionals)이
    인물별로 수행한다(소유 경계 §5.5). 멱등(0건 시 빈 목록).

    Returns:
        파기 대상 member_id 목록(오름차순 — 결정성).
    """
    cur = conn.execute(
        "SELECT m.id FROM members m "
        "WHERE m.is_provisional = 1 "
        "AND m.consent_state IN ('none','named','notified') "
        "AND m.provisional_expires_at IS NOT NULL AND m.provisional_expires_at <= ? "
        "AND EXISTS (SELECT 1 FROM person_faces pf WHERE pf.member_id = m.id) "
        "ORDER BY m.id ASC",
        (as_of,),
    )
    return [int(r[0]) for r in cur.fetchall()]


def clear_provisional_expires(conn: sqlite3.Connection, member_id: int) -> None:
    """잠정 인물의 보존상한을 해제한다(P6 §3.4 — 휴면 전환 '파기 완료' 표시 / 동의 획득).

    purge(휴면 전환) 후 provisional_expires_at=NULL 로 두어 재스윕에서 다시 잡히지
    않게 한다(휴면 판별 = is_provisional=1 ∧ person_faces 0행).
    """
    conn.execute(
        "UPDATE members SET provisional_expires_at = NULL, updated_at = ? WHERE id = ?",
        (_now_iso(), member_id),
    )


def reconcile_consent_enforcement(
    conn: sqlite3.Connection, *, as_of: str, retention_days: int
) -> int:
    """False→True 전환 시 dev 누적 잠정 인물에 보존상한을 backfill 한다(P6 §6.3).

    대상: provisional_expires_at IS NULL AND consent_state IN ('none','named',
    'notified') AND person_faces 존재(휴면 제외)인 잠정 인물 전원에
    expires = max(last_seen_date, today) + retention_days 를 설정한다(전환 즉시 일괄
    파기가 아니라 **고지·동의 수집 유예 기간** 부여). 멱등(이미 상한 있으면 skip).

    **P-B 는 dev(False) 전제**라 이 함수는 구현하되 run.py 스윕 게이트(True 분기)에서만
    호출된다(False 분기 미연결 — §6.3·과업 8).

    Args:
        as_of: 기준 날짜(ISO8601). last_seen_date 보다 늦으면 as_of 기준으로 유예.
        retention_days: 보존일수(config.PROVISIONAL_RETENTION_DAYS).

    Returns:
        상한을 backfill 한 인물 수.
    """
    from datetime import date as _date, datetime as _dt, timedelta as _td

    def _parse_day(s: str) -> _date:
        # ISO8601(날짜 또는 일시) 앞 10자리를 날짜로 해석한다(견고).
        return _dt.fromisoformat(s[:10]).date()

    today = _parse_day(as_of)
    rows = conn.execute(
        "SELECT m.id, m.last_seen_date FROM members m "
        "WHERE m.is_provisional = 1 AND m.provisional_expires_at IS NULL "
        "AND m.consent_state IN ('none','named','notified') "
        "AND EXISTS (SELECT 1 FROM person_faces pf WHERE pf.member_id = m.id)",
    ).fetchall()
    n = 0
    for member_id, last_seen in rows:
        base = today
        if last_seen:
            try:
                ls = _parse_day(last_seen)
                if ls > base:
                    base = ls
            except ValueError:
                pass
        expires = (base + _td(days=int(retention_days))).isoformat()
        conn.execute(
            "UPDATE members SET provisional_expires_at = ?, updated_at = ? WHERE id = ?",
            (expires, _now_iso(), member_id),
        )
        n += 1
    return n


def mark_service_review_done(
    conn: sqlite3.Connection, service_id: int, review_done_at: str
) -> None:
    """검수완료 술어를 확인한 뒤 review_done_at 을 기록한다([ADV-3/RV-3], D-14).

    검수완료(review_done) 술어 = 해당 service 의 **pending attendance 가 0 AND
    resolved=0(미검수) unknown 이 0**. 미검수 unknown 이 잔존하는 동안에는 영상
    파기의 근거가 되는 review_done 을 기록하지 않는다(unknown 검수의 원천 증거인
    영상을 보존 — RV-3). 술어 미충족 시 기록을 건너뛴다(no-op).
    """
    pending = conn.execute(
        "SELECT COUNT(*) FROM attendance WHERE service_id = ? AND status = 'pending'",
        (service_id,),
    ).fetchone()[0]
    unresolved = conn.execute(
        "SELECT COUNT(*) FROM unknowns WHERE service_id = ? AND resolved = 0",
        (service_id,),
    ).fetchone()[0]
    if pending == 0 and unresolved == 0:
        conn.execute(
            "UPDATE services SET review_done_at = ? WHERE id = ?",
            (review_done_at, service_id),
        )


def purge_service_videos(conn: sqlite3.Connection, as_of: str) -> int:
    """검수완료된 예배의 원본 영상을 일괄 파기한다([ADV-3], D-14). 파기수 반환.

    대상 술어: review_done_at IS NOT NULL AND review_done_at <= as_of AND 아직
    파기 안 됨(video_purged_at IS NULL). 검수 미완 영상은 파기하지 않는다(검수
    증거 보존). 실제 영상 파일 삭제는 호출자(배치)가 video_path 를 받아 수행하며,
    여기서는 파기 시각(video_purged_at) 기록만 한다(DB 상태 — 영상은 DB 밖 파일).

    Returns:
        파기 표시한 service 건수.
    """
    cur = conn.execute(
        "UPDATE services SET video_purged_at = ? "
        "WHERE review_done_at IS NOT NULL AND review_done_at <= ? "
        "AND video_purged_at IS NULL",
        (as_of, as_of),
    )
    return int(cur.rowcount)
