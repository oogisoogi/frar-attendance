-- ============================================================================
-- frar DB 스키마 (SQLite) — P2 인터페이스 계약 §1 동결 DDL
-- ----------------------------------------------------------------------------
-- 출처: p2-인터페이스계약.md §1 (정본) · TECHNICAL_DESIGN.md §3.
-- 소비: I1(본 정의) · I2(BLOB 암복호 컬럼) · I4(CRUD) · I5/I6/I7/I8(서비스 쓰기).
--
-- 데이터 라이프사이클 정책(DECISIONS D-11~15)을 스키마 차원에서 강제한다:
--   D-11 등록 원본사진 조건부 장기보존(photos 암호화 BLOB, 철회 시 CASCADE 삭제)
--   D-12 암호화 키는 DB와 분리(키는 이 파일에 없음 — config.KEY_DIR)
--   D-13 미동의 제3자 unknowns 암호화 단기보존 + expires_at 자동파기(생성 시 항상 설정)
--   D-14 원본 영상 처리·검수 후 자동파기(services.review_done_at→video_purged_at)
--   D-15 audit_log 가명(member_id) 기록 — 실명·교번 등 직접식별자 금지
-- ============================================================================

-- DB 초기화 시 물리삭제 보장(D-11/D-13/D-14 삭제 완전성).
-- 논리삭제만으로는 생체데이터가 잔존하므로 secure_delete 로 페이지를 0으로 덮는다.
-- 대량삭제 후에는 VACUUM 을 병행한다(repository).
PRAGMA secure_delete = ON;

-- NOTE: foreign_keys=ON, journal_mode=WAL, busy_timeout(config.BUSY_TIMEOUT_MS)
-- 은 '연결 단위' PRAGMA 이므로 스키마 파일이 아니라 I4 init_db/연결 팩토리에서
-- 매 연결마다 설정한다(계약 §1.1).
-- NOTE(WAL 삭제): journal_mode=WAL 에서 동의 철회·완전삭제(D-11) 후 -wal/-shm 에
-- 잔존하는 페이지를 본 .db 로 합치려면 wal_checkpoint(TRUNCATE) 가 필요하다.
-- secure_delete + VACUUM 만으로는 WAL 측 잔존을 보장하지 못하므로, 실제
-- checkpoint 호출은 repository(I4) 의 완전삭제 경로에서 수행한다(여기는 주석만).


-- ── members ────────────────────────────────────────────────────────────────
-- Phase II(P6 §3.2.1): 잠정 인물(이름 없는 군집 인물)을 같은 테이블에 additive 로
--   수용한다(DM-1 B안). 기존 8테이블·인덱스는 1자도 바꾸지 않고 컬럼만 추가한다 —
--   기존 행은 is_provisional=0(DEFAULT)으로 자동 분류되어 모든 기존 쿼리가 무수정
--   동작한다(하위호환). 잠정 인물의 생체(exemplar)는 별도 person_faces 테이블에 둔다.
CREATE TABLE members (
    id              INTEGER PRIMARY KEY,    -- 가명 식별자(audit 참조 — D-15)
    name            TEXT NOT NULL,          -- 실명(잠정 인물은 라벨 "미확인-{id}")
    church_number   TEXT UNIQUE,            -- 교적 시스템 교번
    department      TEXT,                   -- 부서/교구 (예: 1교구)
    district        TEXT,                   -- 구역
    birth_year      INTEGER,
    consent_date    TEXT,                   -- ISO8601 요약 플래그(상세는 consents — D-11)
    consent_status  TEXT DEFAULT 'active',  -- active | withdrawn
    created_at      TEXT,                   -- ISO8601
    updated_at      TEXT,                   -- ISO8601
    -- ── Phase II 추가 컬럼(P6 §3.2.1 — 전부 additive·기본값 동반 하위호환) ──
    is_provisional         INTEGER NOT NULL DEFAULT 0,  -- 1=잠정 인물(name은 라벨)·0=정식 교인
    consent_state          TEXT DEFAULT NULL,           -- 잠정 동의 상태머신: none|named|notified|consented|opted_out(정식 교인은 NULL — consents가 권위)
    created_from_service_id INTEGER,                    -- 창설 영상(provenance·§5.3 discovery 가드 키. 의도적 FK 미지정)
    first_seen_date        TEXT,                        -- 최초 등장 예배 날짜(ISO8601 — UI 정렬·고지 기준)
    last_seen_date         TEXT,                        -- 최근 등장 예배 날짜(보존상한·정리 기준)
    provisional_expires_at TEXT DEFAULT NULL,           -- [prod] 미동의 잠정 생체 자동파기 기한(NULL=dev/동의/휴면)
    person_class           TEXT DEFAULT 'unclassified',   -- v4(R3): 잠정 인물 분류 unclassified|returning(기신자)|newcomer(새신자)|visitor(방문자). 정식 교인은 의미 없음
    -- ── v5(출석부 정책 대개편 2026-06-15 — 교적 시스템 HTML 어댑터·매핑A) ──
    mission_group          TEXT DEFAULT NULL,             -- 선교회(전용 컬럼·13종·공란 38%·집계 보조). NULL 허용
    title_raw              TEXT DEFAULT NULL              -- 직분 원문 보존(복합 "권사 시무권사" 등 구분 노출. '성도'/공란은 표시 생략·저장은 원문). NULL 허용
);


-- ── consents ─────────────────────────────────────────────────────────────
-- D-11: 생체정보 + 장기보존에 대한 별도 동의 기록.
CREATE TABLE consents (
    id              INTEGER PRIMARY KEY,
    member_id       INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    type            TEXT NOT NULL,          -- 'biometric_longterm'
    purpose         TEXT,                   -- 수집·이용 목적
    items           TEXT,                   -- 수집 항목(얼굴 임베딩·원본 사진 등)
    granted_at      TEXT,                   -- 동의 일시(ISO8601)
    reaffirm_due_at TEXT,                   -- 연 1회 재확인 기한(D-11)
    withdrawn_at    TEXT                    -- 철회 일시(NULL=유효)
);


-- ── embeddings ───────────────────────────────────────────────────────────
CREATE TABLE embeddings (
    id          INTEGER PRIMARY KEY,
    member_id   INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,  -- 철회 시 CASCADE 삭제
    vector_enc  BLOB NOT NULL,              -- 암호화된 임베딩(평문 저장 금지 — §3 crypto 포맷)
    engine      TEXT NOT NULL,              -- 'opencv_sface' | 'facenet' (엔진 교체 추적)
    quality     REAL,                       -- N-1: 등록 임베딩 품질 점수(0~1). writer=I7. 자동확정 미사용.
    source      TEXT,                       -- 원본 사진 참조(photos.id 또는 파일명)
    created_at  TEXT                        -- ISO8601
);


-- ── photos ───────────────────────────────────────────────────────────────
-- D-11: 등록 원본 사진 조건부 장기 보존(암호화 BLOB).
-- BLOB-in-DB 채택 사유: 삭제 원자성(고아 파일 0) = D-11 삭제 완전성.
CREATE TABLE photos (
    id          INTEGER PRIMARY KEY,
    member_id   INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    image_enc   BLOB NOT NULL,              -- 암호화된 원본 사진(평문·평문파일 저장 금지 — §3)
    sha256      TEXT,                       -- 원본 평문의 무결성 해시(복호 후 대조용)
    consent_id  INTEGER REFERENCES consents(id) ON DELETE SET NULL,  -- 보존 근거 동의 연결
    created_at  TEXT                        -- ISO8601
);


-- ── services ─────────────────────────────────────────────────────────────
CREATE TABLE services (
    id              INTEGER PRIMARY KEY,
    date            TEXT NOT NULL,          -- 예배 날짜
    type            TEXT NOT NULL,          -- 주일1부 | 주일2부 | ...
    video_path      TEXT,                   -- 입력 영상 경로
    interval_sec    REAL,                   -- 샘플링 간격(I5 입력검증 >0 — PB-15)
    engine          TEXT,                   -- 처리 엔진
    processed_at    TEXT,                   -- ISO8601
    review_done_at  TEXT,                   -- ADV-3: 검수완료 시각(pending attendance 0 → review_done). D-14 영상파기 술어. NULL=미검수
    video_purged_at TEXT,                   -- D-14: 영상 자동 파기 시각(NULL=미파기)
    status          TEXT DEFAULT 'pending', -- pending | processing | done (A-1 상태분리)
    estimated_persons INTEGER,              -- v3: 미식별 포함 추정 총원(카운트 전용 — 인물카드·생체 0)
    estimated_at    TEXT                    -- v3: 추정 산정 시각(ISO8601, NULL=미산정)
);


-- ── attendance ───────────────────────────────────────────────────────────
CREATE TABLE attendance (
    id              INTEGER PRIMARY KEY,
    service_id      INTEGER NOT NULL REFERENCES services(id) ON DELETE CASCADE,
    member_id       INTEGER REFERENCES members(id) ON DELETE SET NULL,  -- 철회 시 익명화(D-11/N-3, 이력 보존)
    status          TEXT NOT NULL,          -- auto | pending | manual_confirmed | manual_rejected
    detection_count INTEGER DEFAULT 0,      -- 고유 샘플프레임 수(PB-4: 프레임당 1히트)
    avg_score       REAL,                   -- 매칭프레임 평균 유사도
    max_score       REAL,                   -- 매칭프레임 최고 유사도(자동확정 1차 신호 — §6)
    first_seen_sec  REAL,                   -- 영상 내 최초 검출 시각
    last_seen_sec   REAL,
    verified_by     TEXT,                   -- 검수자
    verified_at     TEXT,                   -- ISO8601
    created_at      TEXT,                   -- ISO8601
    -- ── v6(출석부 정책 대개편 2026-06-15 — 출석 출처) ──
    source          TEXT NOT NULL DEFAULT 'video',  -- video|broadcast_room|nursery|church_school|other_present (NULL 금지·④⑤⑥⑦·D3·D4)
    UNIQUE(service_id, member_id)           -- N-5 멱등 upsert 키(교차위험·재처리)
);


-- ── unknowns ─────────────────────────────────────────────────────────────
-- D-13: 미동의 제3자 검출. 암호화 단기보존 + 자동파기.
-- expires_at 은 생성 시 항상 설정한다(NOT NULL — 무기한 잔존 불가). 상한 =
--   created_at + UNKNOWN_RETENTION_DAYS. 검수완료(resolved=1) 시 더 이른 시각으로
--   당겨 즉시 파기 가능하나, 미검수라도 이 상한 도달 시 자동파기된다(X-1 뿌리 해소).
CREATE TABLE unknowns (
    id                   INTEGER PRIMARY KEY,
    service_id           INTEGER NOT NULL REFERENCES services(id) ON DELETE CASCADE,
    crop_enc             BLOB,              -- 암호화된 얼굴 crop(평문 파일 금지 — 구 face_crop 폐기)
    embedding_enc        BLOB,              -- 암호화된 임베딩(검수 매칭용)
    best_guess_member_id INTEGER,           -- 가장 가까운 후보(의도적 FK 미지정 — 계약 §1.2)
    best_score           REAL,
    seen_sec             REAL,
    resolved             INTEGER DEFAULT 0, -- 0=미처리, 1=처리됨(L-1 라이프사이클)
    expires_at           TEXT NOT NULL,     -- D-13: 자동파기 기한(생성 시 항상 설정 — created_at+UNKNOWN_RETENTION_DAYS 상한, 검수완료 시 조기). 무기한 잔존 불가
    created_at           TEXT               -- ISO8601
);


-- ── audit_log ────────────────────────────────────────────────────────────
-- D-15: 가명 기록. prev_hash/row_hash 2열 = TC-1 무결성 해시체인(계약 §1.2/§4.3 동결).
-- (DB 직접수정 무력화 방어 — 앱 자체 무결성. fcntl 금지(Windows 호환)는 I2 구현 책임.)
CREATE TABLE audit_log (
    id          INTEGER PRIMARY KEY,
    user        TEXT,                       -- 조작 주체(운영자 — 실명 아님, 역할/세션)
    action      TEXT NOT NULL,              -- enroll|withdraw|delete|reaffirm|verify|verify_reject|
                                            -- export|photo_export|key_generated|key_backed_up|
                                            -- key_rotated|key_recovered|unknown_purge|video_purge
    target      TEXT,                       -- D-15: 가명(member_id) — 실명·교번 등 직접식별자 금지
    detail      TEXT,                       -- 비식별 보조정보
    timestamp   TEXT NOT NULL,              -- ISO8601
    prev_hash   TEXT,                       -- TC-1: 직전 행 row_hash(해시체인 연결)
    row_hash    TEXT                        -- TC-1: 본 행 HMAC(append-only 변조 탐지)
);


-- ── person_faces (Phase II 신규 — 잠정 인물 exemplar 생체, 암호화) ──────────
-- P6 §3.2.2: 잠정 인물의 exemplar 임베딩+crop 을 암호화 BLOB 으로 둔다(평문 금지).
--   embeddings 에 합치지 않는 이유: ① embeddings 는 [D1] active consent 게이트가
--   INSERT 를 막는다(잠정 인물은 동의 없음) ② exemplar 는 crop 동반 필수(병합/분리
--   검수의 시각 증거) ③ 보존상한·키회전·삭제 정책이 정식 생체와 다르다(테이블 분리 =
--   정책 분리). member_id ON DELETE CASCADE 로 opt-out/병합 삭제 시 완전삭제.
--   exemplar 는 창설 시 고정(cross-week 성장 없음 — §3.5). 대표(is_representative=1)는
--   인물당 정확히 1행(창설·병합·분리 시에만 원자 교대).
CREATE TABLE IF NOT EXISTS person_faces (
    id               INTEGER PRIMARY KEY,
    member_id        INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,  -- 잠정 인물(완전삭제 CASCADE)
    vector_enc       BLOB NOT NULL,         -- 암호화 exemplar 임베딩(§3 crypto 포맷 dtype 0x01 — 평문 금지)
    crop_enc         BLOB,                  -- 암호화 얼굴 crop(dtype 0x03 — 라벨링·병합/분리 UI 표시용. 평문 파일 금지)
    engine           TEXT NOT NULL,         -- 'opencv_sface' 등(엔진 교체 추적 — embeddings 와 동일 규약)
    quality          REAL,                  -- §4.5 품질 점수(0~1) — 대표 선정·정렬 기준
    service_id       INTEGER,               -- 출처 영상(provenance·의도적 FK 미지정 — 서비스 삭제와 독립)
    seen_sec         REAL,                  -- 출처 영상 내 시각
    is_representative INTEGER NOT NULL DEFAULT 0,  -- 1=이 인물의 대표 얼굴(인물당 정확히 1행)
    created_at       TEXT                   -- ISO8601
);


-- ── 인덱스 (6종 — 계약 §1.4 동결 + Phase II 추가 2종) ──────────────────────
CREATE INDEX idx_att_service     ON attendance(service_id);  -- 예배별 출석 조회(I8 리포트)
CREATE INDEX idx_emb_member      ON embeddings(member_id);   -- 갤러리 로드·CASCADE 삭제(I5/I4)
CREATE INDEX idx_unknown_service ON unknowns(service_id);    -- 검수 큐 구성(I6)
CREATE INDEX idx_photo_member    ON photos(member_id);       -- 원본 조회·완전삭제(I7/I4)
CREATE INDEX idx_consent_member  ON consents(member_id);     -- 동의 상태 조회(I7)
CREATE INDEX idx_unknown_expires ON unknowns(expires_at);    -- D-13 자동파기 스캔(만료 일괄 조회)
-- Phase II 추가(P6 §3.2.2): 갤러리 로드·CASCADE / 잠정 목록·스윕 스캔.
CREATE INDEX IF NOT EXISTS idx_pface_member        ON person_faces(member_id);
CREATE INDEX IF NOT EXISTS idx_members_provisional ON members(is_provisional, consent_state);


-- ── 스키마 버전(P6 §3.2.3) ─────────────────────────────────────────────────
-- 신규 DB 는 이 스키마로 생성되는 즉시 v3 다. 기존 v1/v2 DB 는 init_db 의
-- 마이그레이션 러너가 v2(잠정 인물)→v3(추정 총원 컬럼)까지 단계적으로 끌어올린다.
PRAGMA user_version = 6;
