"""스키마 생성 + 연결 팩토리 (P2 §2.2 동결 스펙 구현 — I2↔I4 합류의 토대).

왜 이렇게 하는가:
  이 모듈은 DB 연결을 *어떻게 여는지* 를 단일 출처로 고정한다. 특히 연결 팩토리
  connect() 가 **isolation_level=None(autocommit)** 으로 연결을 만드는 것이 I2 의
  audit/crypto 가 검증된 전제다 — 이 둘은 `conn.execute("BEGIN IMMEDIATE")` 로
  *수동* 트랜잭션을 건다. Python sqlite3 의 기본(isolation_level="")은 DML 직전에
  자동으로 트랜잭션을 시작해 버려서, 그 뒤 수동 BEGIN 을 만나면
  "cannot start a transaction within a transaction" 오류가 난다. autocommit 이라야
  수동 BEGIN IMMEDIATE/COMMIT/ROLLBACK 이 정확히 동작한다(I2 합류의 핵심).

연결 단위 PRAGMA(§1.1 / [A1]):
  foreign_keys·journal_mode·busy_timeout 은 '연결마다' 설정해야 효과가 있는
  PRAGMA 이므로 스키마 파일이 아니라 여기 연결 팩토리에서 매 연결 적용한다.
    - foreign_keys=ON : CASCADE / SET NULL 동작 전제(없으면 D-11 CASCADE 무력화)
    - journal_mode=WAL: 동시접근·키회전 대량 update 원자성(WAL writer 단일성)
    - busy_timeout    : WAL 동시쓰기 경합 시 즉시실패 대신 대기(config.BUSY_TIMEOUT_MS)

멱등(init_db):
  schema.sql 의 CREATE TABLE 은 IF NOT EXISTS 가 아니므로, 이미 초기화된 DB 에
  executescript 를 다시 돌리면 "table already exists" 가 난다. 따라서 init_db 는
  핵심 테이블 존재를 먼저 검사해, 이미 있으면 스키마 적용을 건너뛴다(재실행 안전).

로컬 전용(절대원칙 1): 어떤 네트워크 호출도 하지 않는다(로컬 SQLite 파일만).
Mac+Win(절대원칙 3·4): 경로는 pathlib 로만 다룬다(하드코딩 '/' '\\' 없음, fcntl 미사용).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import config

# schema.sql 은 이 패키지(app/db/) 안에 동결돼 있다(I1 산출물 — 수정 금지).
_SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"

# 초기화 완료를 판정하는 기준 테이블(8 테이블 중 대표). 이 표가 있으면 초기화됨으로 본다.
_SENTINEL_TABLE = "members"

# 현행 스키마 버전(P6 §3.2.3). schema.sql 말미 `PRAGMA user_version = 4` 와 일치.
#   v3(2026-06-12): services.estimated_persons/estimated_at — 미식별 추정 총원(카운트 전용).
#   v4(2026-06-13): members.person_class — 잠정 인물 분류(R3 기신자/새신자, additive).
_SCHEMA_VERSION = 6

# Phase II 마이그레이션(v1→v2)이 members 에 추가하는 컬럼 정의(P6 §3.2.1).
#   (컬럼명, ADD COLUMN DDL 단편) — ADD COLUMN 은 상수 DEFAULT 만 허용(테이블 재작성 0).
_V2_MEMBER_COLUMNS = (
    ("is_provisional", "is_provisional INTEGER NOT NULL DEFAULT 0"),
    ("consent_state", "consent_state TEXT DEFAULT NULL"),
    ("created_from_service_id", "created_from_service_id INTEGER"),
    ("first_seen_date", "first_seen_date TEXT"),
    ("last_seen_date", "last_seen_date TEXT"),
    ("provisional_expires_at", "provisional_expires_at TEXT DEFAULT NULL"),
)

# v5 마이그레이션(출석부 정책 대개편 2026-06-15 — 교적 시스템 HTML 어댑터·매핑A)이
# members 에 추가하는 컬럼. 둘 다 NULL 허용·additive(기존 행 무영향·테이블 재작성 0).
#   · mission_group: 선교회 전용 컬럼(13종·공란 38%·집계 보조)
#   · title_raw    : 직분 원문 보존(복합 "권사 시무권사" 구분 노출. 저장은 원문)
_V5_MEMBER_COLUMNS = (
    ("mission_group", "mission_group TEXT DEFAULT NULL"),
    ("title_raw", "title_raw TEXT DEFAULT NULL"),
)


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    """DB 연결을 열고 연결 단위 PRAGMA 를 적용한다(§2.2 · [A1]).

    [중대] isolation_level=None(autocommit)로 연결한다 — I2 의 audit.log/
    crypto.reencrypt_all_stale 이 수동 BEGIN IMMEDIATE 를 걸기 때문이다(위 모듈
    docstring 참조). 이 값을 바꾸면 I2 합류가 깨진다.

    Args:
        db_path: 열 DB 파일 경로. 기본값은 config.DB_PATH(테스트 시 임시 경로 주입).

    Returns:
        autocommit + 연결 단위 PRAGMA 가 적용된 sqlite3.Connection.
    """
    path = Path(db_path) if db_path is not None else Path(config.DB_PATH)
    # 상위 디렉터리가 없으면 만든다(최초 기동 — data/ 미생성 상황 방어).
    path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(path), isolation_level=None)
    # ── 연결 단위 PRAGMA(§1.1) — 매 연결 반드시 설정 ──────────────────────────
    conn.execute("PRAGMA foreign_keys = ON")  # CASCADE/SET NULL 활성(D-11)
    conn.execute("PRAGMA journal_mode = WAL")  # 트랜잭션·키회전 원자성(N-4/D-12)
    conn.execute(f"PRAGMA busy_timeout = {int(config.BUSY_TIMEOUT_MS)}")  # 경합 대기
    # secure_delete 는 연결 단위 PRAGMA 다 — 연결마다 켜지 않으면 다음 연결에서
    # 기본값(0)으로 돌아가 삭제 페이지가 0 으로 덮이지 않는다(완전삭제 미보장).
    # schema.sql 헤더 선언만으로는 새 연결에 전이되지 않으므로 여기서 매 연결 강제한다
    # (D-11/D-13/D-14 물리삭제 전제 — 모든 삭제 경로가 이 연결로 수행됨).
    conn.execute("PRAGMA secure_delete = ON")
    return conn


def _is_initialized(conn: sqlite3.Connection) -> bool:
    """기준 테이블(members) 존재로 스키마 초기화 여부를 판정한다(멱등 init_db 용)."""
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (_SENTINEL_TABLE,),
    )
    return cur.fetchone() is not None


def _user_version(conn: sqlite3.Connection) -> int:
    """현재 DB 의 PRAGMA user_version 을 읽는다(마이그레이션 판별)."""
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0]) if row is not None else 0


def _members_columns(conn: sqlite3.Connection) -> set[str]:
    """members 의 현재 컬럼명 집합을 반환한다(ADD COLUMN 멱등 검사용)."""
    cur = conn.execute("PRAGMA table_info(members)")
    return {row[1] for row in cur.fetchall()}


def _migrate_to_v2(conn: sqlite3.Connection) -> None:
    """기존 DB 를 스키마 v2 로 끌어올린다(P6 §3.2.3 마이그레이션 러너 — 단일 트랜잭션).

    **판별은 `user_version < 2` 단일 조건**이다(R2A-6 — 데드존 차단). r2 의
    `user_version=0 ∧ is_provisional 부재 ∧ members 존재` 3중 AND 술어는 데드존이
    있었다: ADD COLUMN 은 적용됐으나 `PRAGMA user_version=2` set 직전 크래시한 DB 는
    `is_provisional 존재 ∧ user_version=0` 이라 어느 분기에도 안 걸려 영구 미완이 된다.
    버전 단일 조건이면 그런 데드존 DB 를 재실행해도 정상 수렴한다.

    수행(전부 단일 트랜잭션 — 어느 한 단계 실패 시 전체 롤백, 기존 DB 무손상):
      ① §3.2.1 members ADD COLUMN 6건(각각 `PRAGMA table_info` 컬럼 존재 검사로
         멱등 skip — 데드존 DB 의 이미 추가된 컬럼은 건너뛴다)
      ② §3.2.2 `CREATE TABLE IF NOT EXISTS person_faces` + 인덱스 2건 `IF NOT EXISTS`
      ③ `PRAGMA user_version = 2`

    **SQLite 트랜잭션 경계 주의(P6 §3.2.3)**: `executescript` 는 암묵 COMMIT 을
    유발하므로 쓰지 않는다 — 명시 `BEGIN IMMEDIATE` + 개별 `execute` 로 원자성을
    보장한다. ALTER/CREATE 같은 DDL 과 `PRAGMA user_version` 쓰기는 모두 명시
    트랜잭션 안에서 동작한다(SQLite 는 DDL 도 트랜잭션 가능, user_version 쓰기도
    트랜잭션에 포함되어 롤백 시 함께 되돌려진다).

    멱등·재개 안전: 컬럼 존재 검사 + IF NOT EXISTS 로 데드존 DB(컬럼 있음·version<2)
    재실행 시 ADD/CREATE 를 전부 건너뛰고 version 만 2로 set 돼 정상 수렴한다.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = _members_columns(conn)
        # ① members ADD COLUMN 6건(컬럼 존재 검사로 멱등 skip).
        for col_name, col_ddl in _V2_MEMBER_COLUMNS:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE members ADD COLUMN {col_ddl}")

        # ② person_faces 테이블 + 인덱스 2건(전부 IF NOT EXISTS — 멱등).
        conn.execute(
            "CREATE TABLE IF NOT EXISTS person_faces ("
            "  id               INTEGER PRIMARY KEY,"
            "  member_id        INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,"
            "  vector_enc       BLOB NOT NULL,"
            "  crop_enc         BLOB,"
            "  engine           TEXT NOT NULL,"
            "  quality          REAL,"
            "  service_id       INTEGER,"
            "  seen_sec         REAL,"
            "  is_representative INTEGER NOT NULL DEFAULT 0,"
            "  created_at       TEXT"
            ")"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pface_member "
            "ON person_faces(member_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_members_provisional "
            "ON members(is_provisional, consent_state)"
        )

        # ③ user_version=2(트랜잭션 안 — 롤백 시 함께 되돌려진다).
        #    리터럴 2 고정 — v3 이후 단계는 각자의 러너가 올린다(단계적 수렴).
        conn.execute("PRAGMA user_version = 2")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _migrate_to_v3(conn: sqlite3.Connection) -> None:
    """v2 DB 를 v3 으로 끌어올린다 — services 추정 총원 컬럼 2건(카운트 전용 지표).

    v2 러너와 동형 규율: `user_version < 3` 단일 조건(데드존 차단), 컬럼 존재 검사로
    멱등 ADD COLUMN, 단일 명시 트랜잭션(실패 시 전체 롤백 — 기존 DB 무손상).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = {
            row[1] for row in conn.execute("PRAGMA table_info(services)").fetchall()
        }
        if "estimated_persons" not in existing:
            conn.execute("ALTER TABLE services ADD COLUMN estimated_persons INTEGER")
        if "estimated_at" not in existing:
            conn.execute("ALTER TABLE services ADD COLUMN estimated_at TEXT")
        conn.execute("PRAGMA user_version = 3")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _migrate_to_v4(conn: sqlite3.Connection) -> None:
    """v3 DB 를 v4 로 끌어올린다 — members.person_class(R3 잠정 인물 분류, additive).

    v2/v3 러너와 동형 규율: `user_version < 4` 단일 조건, 컬럼 존재 검사로 멱등 ADD
    COLUMN, 단일 명시 트랜잭션(실패 시 전체 롤백 — 기존 DB 무손상).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = {
            row[1] for row in conn.execute("PRAGMA table_info(members)").fetchall()
        }
        if "person_class" not in existing:
            conn.execute(
                "ALTER TABLE members ADD COLUMN person_class TEXT DEFAULT 'unclassified'"
            )
        conn.execute("PRAGMA user_version = 4")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _migrate_to_v5(conn: sqlite3.Connection) -> None:
    """v4 DB 를 v5 로 끌어올린다 — members.mission_group·title_raw(교적 시스템 HTML 어댑터, additive).

    v2/v3/v4 러너와 동형 규율: `user_version < 5` 단일 조건(데드존 차단), 컬럼 존재
    검사로 멱등 ADD COLUMN, 단일 명시 트랜잭션(실패 시 전체 롤백 — 기존 DB 무손상).
    두 컬럼 모두 NULL 허용 additive 라 기존 행(정식 18·잠정 다수)은 무영향이며
    생체(embeddings)·동의(consents)·잠정 갤러리(person_faces)에 일절 손대지 않는다.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = {
            row[1] for row in conn.execute("PRAGMA table_info(members)").fetchall()
        }
        for col_name, col_ddl in _V5_MEMBER_COLUMNS:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE members ADD COLUMN {col_ddl}")
        conn.execute("PRAGMA user_version = 5")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _migrate_to_v6(conn: sqlite3.Connection) -> None:
    """v5 DB 를 v6 로 끌어올린다 — attendance.source(출석 출처, additive + 백필).

    v2~v5 러너와 동형 규율: `user_version < 6` 단일 조건(데드존 차단), 컬럼 존재 검사로
    멱등 ADD COLUMN, 단일 명시 트랜잭션(실패 시 전체 롤백 — 기존 DB 무손상).

    백필(A팀 C-2 — source 일원화): 기존 출석행은 전부 영상 검출에서 만들어졌으므로
    ADD COLUMN 직후 `UPDATE attendance SET source='video' WHERE source IS NULL` 로
    NULL 을 0건으로 만든다. (ADD COLUMN 이 DEFAULT 'video' 라 신규 컬럼 값은 이미
    'video' 지만, 방어적으로 NULL 백필을 명시해 '일원화 = NULL 0건'을 보장한다.)
    생체(embeddings)·동의(consents)·잠정(person_faces) 에는 일절 손대지 않는다.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = {
            row[1] for row in conn.execute("PRAGMA table_info(attendance)").fetchall()
        }
        if "source" not in existing:
            conn.execute(
                "ALTER TABLE attendance ADD COLUMN source TEXT NOT NULL DEFAULT 'video'"
            )
        # 백필 — 기존 영상 출석행 source 일원화(NULL 0건 보장).
        conn.execute("UPDATE attendance SET source = 'video' WHERE source IS NULL")
        conn.execute("PRAGMA user_version = 6")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def init_db(db_path: Path | None = None) -> None:
    """스키마(schema.sql)를 적용하고 secure_delete=ON 을 확인한다(§2.2). 멱등.

    이미 초기화된 DB(members 테이블 존재)면 스키마 적용을 건너뛴다(executescript
    재실행 시 'table already exists' 회피 — 재실행 안전).

    Args:
        db_path: 초기화할 DB 파일 경로. 기본값은 config.DB_PATH.

    Raises:
        FileNotFoundError: schema.sql 이 없을 때(친절한 한국어 메시지 — 배포 손상).
        RuntimeError: secure_delete 가 ON 으로 적용되지 않을 때(완전삭제 전제 미충족).
    """
    if not _SCHEMA_PATH.exists():
        raise FileNotFoundError(
            "데이터베이스 스키마 파일(schema.sql)을 찾을 수 없습니다 — 프로그램 "
            f"설치가 손상되었을 수 있습니다(경로: {_SCHEMA_PATH})."
        )

    conn = connect(db_path)
    try:
        if not _is_initialized(conn):
            # schema.sql 전체를 적용(CREATE TABLE/INDEX + PRAGMA secure_delete +
            # 말미 PRAGMA user_version=3). 신규 DB 는 생성 즉시 v3 라 아래 마이그레이션
            # 러너들은 no-op 이다.
            ddl = _SCHEMA_PATH.read_text(encoding="utf-8")
            conn.executescript(ddl)

        # Phase II 마이그레이션(P6 §3.2.3) — user_version < 2 면 v2 로 끌어올린다.
        #   · 신규 DB: 위 schema.sql 이 이미 v3 → 두 러너 모두 no-op.
        #   · 기존 v1 DB(user_version=0): ADD COLUMN 6 + person_faces + 인덱스 2.
        #   · 데드존 DB(컬럼 있음·version<2): 컬럼/테이블 skip + version 만 set(수렴).
        #   단일 트랜잭션·멱등(실패 시 전체 롤백 — 기존 DB 무손상).
        if _user_version(conn) < 2:
            _migrate_to_v2(conn)
        # v3(2026-06-12): services 추정 총원 컬럼 — v2 까지 수렴한 DB 를 v3 으로.
        if _user_version(conn) < 3:
            _migrate_to_v3(conn)
        # v4(2026-06-13): members.person_class — R3 잠정 인물 분류(additive).
        # ★호출조건은 리터럴 고정(A팀 H1) — _SCHEMA_VERSION 이 올라가도 이 v4 러너가
        #   엉뚱한 버전대(예: v4 DB)를 다시 건드리지 않게 한다.
        if _user_version(conn) < 4:
            _migrate_to_v4(conn)
        # v5(2026-06-15): members.mission_group·title_raw — 교적 시스템 HTML 어댑터·매핑A(additive).
        if _user_version(conn) < 5:
            _migrate_to_v5(conn)
        # v6(2026-06-15): attendance.source — 출석 출처(additive + 'video' 백필).
        if _user_version(conn) < 6:
            _migrate_to_v6(conn)

        # secure_delete 확인(D-11/D-13/D-14 물리삭제 전제). schema.sql 헤더가
        # PRAGMA secure_delete=ON 을 선언하지만, 적용을 런타임에서 한 번 더 확정한다.
        cur = conn.execute("PRAGMA secure_delete")
        row = cur.fetchone()
        if row is None or int(row[0]) == 0:
            # 혹시 적용되지 않았다면 직접 설정 후 재확인(완전삭제는 타협 불가 전제).
            conn.execute("PRAGMA secure_delete = ON")
            row = conn.execute("PRAGMA secure_delete").fetchone()
            if row is None or int(row[0]) == 0:
                raise RuntimeError(
                    "안전 삭제(secure_delete) 기능을 켤 수 없습니다 — 이 환경에서는 "
                    "삭제된 데이터의 완전 제거(D-11)를 보장할 수 없습니다."
                )
    finally:
        conn.close()
