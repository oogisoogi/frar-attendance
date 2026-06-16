"""데이터클래스 (테이블 1:1 — P2 §2.1 동결 스펙 구현).

왜 이렇게 하는가:
  DB 행(row)을 그대로 다니면 컬럼 순서·이름 오타에 취약하고, 평문/암호문 경계가
  코드에서 드러나지 않는다. 각 테이블에 1:1 대응하는 frozen dataclass 를 두어
  ① 읽기 결과를 형(type)으로 고정하고 ② 암호문 컬럼(*_enc)을 `bytes` 로 명시해
  "복호 평문은 dataclass 에 절대 담기지 않는다"(D-13 평문 비영속)는 계약을 형으로
  표현한다.

평문/암호문 경계(P2 §2.1):
  vector_enc · image_enc · crop_enc · embedding_enc 는 **암호문 BLOB(bytes)** 로만
  표현한다. 복호 평문(np.ndarray 임베딩, 원본 이미지 bytes)은 호출자(I5/I7) 경계에서만
  존재하며 이 dataclass 필드에 두지 않는다.

frozen 인 이유:
  repository 가 DB 에서 읽어 만든 스냅샷이므로 불변(frozen)으로 두어, 호출자가 이
  객체를 수정해 DB 와 어긋나는 일을 형 차원에서 막는다(수정은 반드시 repository CRUD
  를 거친다).

로컬 전용(절대원칙 1): 이 모듈은 어떤 네트워크 호출도 하지 않는다(순수 데이터).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Member:
    """members 행 — 교인 기본정보(가명 식별자 id, audit 참조 — D-15).

    Phase II(P6 §3.2.1): 6필드가 **기본값 동반**으로 추가됐다 — 기존 생성 코드
    (정식 교인 매핑·`Member(*row)`)는 v1 컬럼 순서 그대로 무파손이고, 신규 v2 컬럼은
    DEFAULT(정식 교인 = is_provisional=0·나머지 NULL)로 자연 채워진다. 잠정 인물은
    is_provisional=1·name=라벨("미확인-{id}")·consent_state 동의 상태머신을 가진다.
    """

    id: int
    name: str
    church_number: str | None
    department: str | None
    district: str | None
    birth_year: int | None
    consent_date: str | None
    consent_status: str  # 'active' | 'withdrawn'
    created_at: str | None
    updated_at: str | None
    # ── Phase II 추가(기본값 동반 — 하위호환) ──────────────────────────────
    is_provisional: int = 0  # 1=잠정 인물(name은 라벨)·0=정식 교인
    consent_state: str | None = None  # none|named|notified|consented|opted_out(정식=NULL)
    created_from_service_id: int | None = None  # 창설 영상(provenance·§5.3 가드 키)
    first_seen_date: str | None = None  # 최초 등장 예배 날짜(ISO8601)
    last_seen_date: str | None = None  # 최근 등장 예배 날짜
    provisional_expires_at: str | None = None  # [prod] 미동의 잠정 생체 자동파기 기한
    person_class: str = "unclassified"  # v4(R3): 잠정 인물 분류 unclassified|returning|newcomer|visitor
    # ── v5(출석부 정책 대개편 2026-06-15 — 교적 시스템 HTML 어댑터·매핑A) ──────────
    mission_group: str | None = None  # 선교회 전용 컬럼(13종·공란 38%·집계 보조)
    title_raw: str | None = None  # 직분 원문 보존(복합 "권사 시무권사"·'성도'/공란은 표시 생략)


@dataclass(frozen=True)
class Consent:
    """consents 행 — 생체정보+장기보존 별도 동의(D-11). withdrawn_at IS NULL = 유효."""

    id: int
    member_id: int
    type: str  # 'biometric_longterm'
    purpose: str | None
    items: str | None
    granted_at: str | None
    reaffirm_due_at: str | None  # 연 1회 재확인 기한(D-11)
    withdrawn_at: str | None  # 철회 일시(NULL=유효)


@dataclass(frozen=True)
class Embedding:
    """embeddings 행 — 암호화된 등록 임베딩(vector_enc=암호문 bytes)."""

    id: int
    member_id: int
    vector_enc: bytes  # 암호화된 임베딩(평문 저장 금지 — §3 crypto 포맷)
    engine: str  # 'opencv_sface' | 'facenet'
    quality: float | None  # N-1: 등록 임베딩 품질(writer=I7, 자동확정 미사용)
    source: str | None
    created_at: str | None


@dataclass(frozen=True)
class Photo:
    """photos 행 — 암호화된 등록 원본사진(image_enc=암호문 bytes, D-11)."""

    id: int
    member_id: int
    image_enc: bytes  # 암호화된 원본 사진(평문·평문파일 저장 금지 — §3)
    sha256: str | None  # 원본 평문의 무결성 해시(복호 후 대조용)
    consent_id: int | None  # 보존 근거 동의 연결(ON DELETE SET NULL)
    created_at: str | None


@dataclass(frozen=True)
class Service:
    """services 행 — 예배 처리 단위. review_done_at(ADV-3)/video_purged_at(D-14)."""

    id: int
    date: str
    type: str
    video_path: str | None
    interval_sec: float | None
    engine: str | None
    processed_at: str | None
    review_done_at: str | None  # ADV-3: 검수완료 시각(NULL=미검수)
    video_purged_at: str | None  # D-14: 영상 파기 시각(NULL=미파기)
    status: str  # 'pending' | 'processing' | 'done'


@dataclass(frozen=True)
class Attendance:
    """attendance 행 — 예배별 1인 출석 집계(UNIQUE(service_id,member_id) 멱등 키)."""

    id: int
    service_id: int
    member_id: int | None  # 철회 시 익명화(ON DELETE SET NULL — D-11/N-3)
    status: str  # 'auto' | 'pending' | 'manual_confirmed' | 'manual_rejected'
    detection_count: int
    avg_score: float | None
    max_score: float | None
    first_seen_sec: float | None
    last_seen_sec: float | None
    verified_by: str | None
    verified_at: str | None
    created_at: str | None
    # ── v6(출석부 정책 대개편 2026-06-15 — 출석 출처) ──
    source: str = "video"  # video|broadcast_room|nursery|church_school|other_present(NULL 금지)


@dataclass(frozen=True)
class Unknown:
    """unknowns 행 — 미동의 제3자 암호화 단기보존(D-13). expires_at NOT NULL(무기한 잔존 불가)."""

    id: int
    service_id: int
    crop_enc: bytes | None  # 암호화된 얼굴 crop(평문 파일 금지)
    embedding_enc: bytes | None  # 암호화된 임베딩(검수 매칭용)
    best_guess_member_id: int | None  # 가장 가까운 후보(의도적 FK 미지정)
    best_score: float | None
    seen_sec: float | None
    resolved: int  # 0=미처리, 1=처리됨(L-1 라이프사이클)
    expires_at: str  # D-13: 자동파기 기한(생성 시 항상 설정 — NOT NULL)
    created_at: str | None


@dataclass(frozen=True)
class PersonFace:
    """person_faces 행 — 잠정 인물 exemplar 생체(P6 §3.2.2, 암호화 BLOB).

    vector_enc·crop_enc 는 **암호문 bytes** 로만 표현한다(평문 비영속 — D-13 일반화).
    복호 평문(임베딩 ndarray·crop 이미지 bytes)은 호출자(persons/UI) 경계에서만
    존재하며 이 dataclass 에 담기지 않는다. exemplar 는 창설 시 고정(§3.5).
    """

    id: int
    member_id: int
    vector_enc: bytes  # 암호화 exemplar 임베딩(dtype 0x01 — 평문 금지)
    crop_enc: bytes | None  # 암호화 얼굴 crop(dtype 0x03 — UI 표시용, 없을 수 있음)
    engine: str  # 'opencv_sface' 등
    quality: float | None  # §4.5 품질 점수(0~1)
    service_id: int | None  # 출처 영상(provenance·FK 미지정)
    seen_sec: float | None  # 출처 영상 내 시각
    is_representative: int  # 1=대표 얼굴(인물당 정확히 1행)
    created_at: str | None


@dataclass(frozen=True)
class AuditEntry:
    """audit_log 행 — 가명 기록(D-15) + 해시체인 무결성(TC-1)."""

    id: int
    user: str | None
    action: str
    target: str | None  # 가명(member_id) — DB 에는 문자열로 저장(audit._normalize)
    detail: str | None
    timestamp: str
    prev_hash: str | None  # TC-1: 직전 행 row_hash
    row_hash: str | None  # TC-1: 본 행 HMAC
