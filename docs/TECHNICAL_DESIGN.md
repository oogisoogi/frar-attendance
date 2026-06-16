# 기술 설계서 (Technical Design)

> **버전:** v1.0 · **작성일:** 2026-06-04
> **연관:** `requirements.md` v0.4, `prd.md` v0.4

이 문서는 구현의 기술적 단일 출처다. 코드와 이 문서가 어긋나면 둘 중 하나를 고친다.

---

## 1. 전체 아키텍처

```
┌─────────────────────────────────────────────────┐
│  Streamlit UI (브라우저, localhost)              │
│  등록 · 영상처리 · 검수 · 출석부                 │
└─────────────────────────────────────────────────┘
                      │ (함수 호출, 같은 프로세스)
┌─────────────────────────────────────────────────┐
│  서비스 계층 (app/services/)                     │
│  enrollment · processing · review · report       │
└─────────────────────────────────────────────────┘
          │                          │
┌──────────────────────┐  ┌──────────────────────┐
│ FaceEngine (엔진)     │  │ Repository (DB 접근)  │
│ YuNet 검출            │  │ SQLite CRUD           │
│ SFace 임베딩/비교     │  │                       │
└──────────────────────┘  └──────────────────────┘
                                    │
                          ┌──────────────────────┐
                          │ SQLite (단일 .db 파일)│
                          │ + 암호화된 임베딩     │
                          └──────────────────────┘
```

원칙: UI는 서비스만 호출, 서비스는 엔진·리포지토리만 호출. 계층 건너뛰기 금지.

---

## 2. 디렉토리 구조 (목표)

```
church_attendance/
├── CLAUDE.md
├── requirements.txt
├── run.py                      # streamlit 실행 진입점
├── config.py                   # 임계값·경로·정책 상수
├── docs/
│   ├── requirements.md
│   ├── prd.md
│   ├── TECHNICAL_DESIGN.md
│   ├── ROADMAP.md
│   └── DECISIONS.md
├── app/
│   ├── engine/
│   │   ├── face_engine.py      # FaceEngine 추상 + OpenCVEngine (phase0에서 이관)
│   │   └── facenet_engine.py   # (예비) 업그레이드 경로
│   ├── db/
│   │   ├── schema.sql
│   │   ├── models.py           # 데이터클래스
│   │   └── repository.py       # CRUD
│   ├── services/
│   │   ├── enrollment.py       # 교인 등록 + 임베딩
│   │   ├── processing.py       # 영상 → 검출/매칭 → 출석 후보
│   │   ├── review.py           # 검수 큐 구성·확정
│   │   └── report.py           # 출석부 Excel
│   ├── security/
│   │   ├── crypto.py           # 임베딩 암호화
│   │   └── audit.py            # 감사 로그
│   └── ui/
│       ├── home.py
│       ├── enroll.py
│       ├── process.py
│       ├── review.py
│       └── attendance.py
├── phase0/                     # 벤치마크 키트 (완료)
└── data/                       # 런타임 생성 (gitignore)
    ├── church.db
    ├── models/                 # YuNet/SFace onnx
    └── videos/                 # 처리 대상 영상 (정책따라 파기)
```

---

## 3. 데이터 모델 (SQLite)

```sql
-- DB 초기화 시 물리삭제 보장 (D-11/D-13/D-14 삭제 완전성). 대량삭제 후 VACUUM 병행.
PRAGMA secure_delete = ON;

CREATE TABLE members (
    id              INTEGER PRIMARY KEY,
    name            TEXT NOT NULL,        -- 실명(잠정 인물은 라벨 "미확인-{id}")
    church_number   TEXT UNIQUE,          -- 교적 시스템 교번
    department      TEXT,                 -- 부서/교구 (예: 1교구)
    district        TEXT,                 -- 구역
    birth_year      INTEGER,
    consent_date    TEXT,                 -- ISO8601 (요약 플래그; 상세는 consents 테이블 — D-11)
    consent_status  TEXT DEFAULT 'active',-- active | withdrawn
    created_at      TEXT,
    updated_at      TEXT,
    -- ── Phase II(P6 §3.2.1): 잠정 인물 수용 — additive·기본값 동반(하위호환) ──
    is_provisional         INTEGER NOT NULL DEFAULT 0,  -- 1=잠정 인물(name은 라벨)·0=정식 교인
    consent_state          TEXT DEFAULT NULL,           -- none|named|notified|consented|opted_out(정식=NULL)
    created_from_service_id INTEGER,                    -- 창설 영상(provenance·discovery 가드 키. FK 미지정)
    first_seen_date        TEXT,                        -- 최초 등장 예배 날짜(ISO8601)
    last_seen_date         TEXT,                        -- 최근 등장 예배 날짜(보존상한·정리 기준)
    provisional_expires_at TEXT DEFAULT NULL,           -- [prod] 미동의 잠정 생체 자동파기 기한(NULL=dev/동의/휴면)
    -- ── v4(R3): 잠정 인물 분류(additive) ──
    person_class           TEXT DEFAULT 'unclassified', -- unclassified|returning|newcomer|visitor(정식 교인 무의미)
    -- ── v5(출석부 정책 대개편 2026-06-15 — 교적 시스템 HTML 어댑터·매핑A·additive) ──
    mission_group          TEXT DEFAULT NULL,           -- 선교회 전용 컬럼(13종·공란 38%·집계 보조)
    title_raw              TEXT DEFAULT NULL            -- 직분 원문 보존(복합 "권사 시무권사" 구분 노출. '성도'/공란은 표시 생략·저장은 원문)
);

CREATE TABLE consents (                   -- D-11: 생체정보+장기보존 별도 동의
    id              INTEGER PRIMARY KEY,
    member_id       INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    type            TEXT NOT NULL,        -- 'biometric_longterm'
    purpose         TEXT,                 -- 수집·이용 목적
    items           TEXT,                 -- 수집 항목 (얼굴 임베딩·원본 사진 등)
    granted_at      TEXT,                 -- 동의 일시 (ISO8601)
    reaffirm_due_at TEXT,                 -- 연 1회 재확인 기한
    withdrawn_at    TEXT                  -- 철회 일시 (NULL=유효)
);

CREATE TABLE embeddings (
    id          INTEGER PRIMARY KEY,
    member_id   INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    vector_enc  BLOB NOT NULL,            -- 암호화된 임베딩 (평문 저장 금지)
    engine      TEXT NOT NULL,            -- 'opencv_sface' | 'facenet'
    quality     REAL,                     -- 등록 사진 품질 점수
    source      TEXT,                     -- 원본 사진 참조 (photos.id 또는 파일명)
    created_at  TEXT
);

CREATE TABLE photos (                     -- D-11: 등록 원본 사진 조건부 장기 보존 (암호화 BLOB)
    id          INTEGER PRIMARY KEY,
    member_id   INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    image_enc   BLOB NOT NULL,            -- 암호화된 원본 사진 (평문·평문파일 저장 금지)
    sha256      TEXT,                     -- 원본 무결성 해시
    consent_id  INTEGER REFERENCES consents(id) ON DELETE SET NULL,
    created_at  TEXT
);                                        -- BLOB-in-DB 채택 사유: 삭제 원자성(고아 파일 0) = D-11 삭제 완전성

CREATE TABLE services (
    id          INTEGER PRIMARY KEY,
    date        TEXT NOT NULL,            -- 예배 날짜
    type        TEXT NOT NULL,            -- 주일1부 | 주일2부 | ...
    video_path  TEXT,
    interval_sec REAL,                    -- 처리 시 샘플링 간격
    engine      TEXT,
    processed_at TEXT,
    review_done_at  TEXT,                 -- D-14: 검수 완료 시각 (NULL=미완료). 영상 파기 술어 — 이 값이 채워진 service만 video_purged_at 대상
    video_purged_at TEXT,                 -- D-14: 영상 자동 파기 시각 (NULL=미파기)
    status      TEXT DEFAULT 'pending'    -- pending | processing | done
);

CREATE TABLE attendance (
    id              INTEGER PRIMARY KEY,
    service_id      INTEGER NOT NULL REFERENCES services(id) ON DELETE CASCADE,
    member_id       INTEGER REFERENCES members(id) ON DELETE SET NULL,
    status          TEXT NOT NULL,        -- auto | pending | manual_confirmed | manual_rejected
    detection_count INTEGER DEFAULT 0,
    avg_score       REAL,
    max_score       REAL,
    first_seen_sec  REAL,                 -- 영상 내 최초 검출 시각
    last_seen_sec   REAL,
    verified_by     TEXT,
    verified_at     TEXT,
    created_at      TEXT,
    UNIQUE(service_id, member_id)
);

CREATE TABLE unknowns (                   -- 미매칭 검출 (D-13: 암호화 단기보존 + 자동파기)
    id          INTEGER PRIMARY KEY,
    service_id  INTEGER NOT NULL REFERENCES services(id) ON DELETE CASCADE,
    crop_enc    BLOB,                     -- 암호화된 얼굴 crop (평문 파일 저장 금지 — 구 face_crop 폐기)
    embedding_enc BLOB,
    best_guess_member_id INTEGER,         -- 가장 가까운 후보
    best_score  REAL,
    seen_sec    REAL,
    resolved    INTEGER DEFAULT 0,        -- 0=미처리, 1=처리됨
    expires_at  TEXT NOT NULL,            -- D-13: 자동파기 기한 — 항상 설정(NOT NULL). 검수 완료 시 즉시 만료 처리, 미검수는 created_at + UNKNOWN_RETENTION_DAYS 상한으로 자동파기. 철회 후 보존영상 재처리로 재유입된 unknown도 동일하게 상한 내 자동파기(D-16 ④ 고지) — 별도 억제 기제(tombstone) 없음
    created_at  TEXT
);

-- [제거됨 2026-06-12] withdrawal_tombstones 테이블은 폐기되었다(D-16).
-- 사유: 철회자 재유입 억제를 시스템 내부 기제(삭제 후에도 임베딩을 잔존시키는 tombstone)로 푸는 대신,
--       재유입 unknown의 단기 자동파기(unknowns.expires_at NOT NULL) + 동의서 ④ 고지로 해소한다.
--       이로써 "철회 시 완전삭제"(절대원칙 5)와의 긴장도 제거. 상세: DECISIONS D-16.

CREATE TABLE audit_log (                  -- 8열 — schema.sql 정본과 동기화 (D-15 / TC-1)
    id          INTEGER PRIMARY KEY,
    user        TEXT,                     -- 조작 주체 (운영자 역할/세션 — 실명 아님)
    action      TEXT NOT NULL,            -- enroll|withdraw|delete|reaffirm|verify|verify_reject|
                                          -- export|photo_export|key_generated|key_backed_up|
                                          -- key_rotated|key_recovered|unknown_purge|video_purge
    target      TEXT,                     -- D-15: 가명(member_id) 기록 — 실명·교번 등 직접 식별자 금지
    detail      TEXT,                     -- 비식별 보조정보
    timestamp   TEXT NOT NULL,            -- ISO8601
    prev_hash   TEXT,                     -- TC-1: 직전 행 row_hash (무결성 해시체인 연결)
    row_hash    TEXT                      -- TC-1: 본 행 HMAC (append-only 변조 탐지 — D-15)
);

-- ── person_faces (Phase II 신규 — P6 §3.2.2): 잠정 인물 exemplar 생체(암호화 BLOB) ──
-- embeddings 와 분리한 이유: ① [D1] active consent 게이트가 INSERT 를 막는다(잠정 인물=동의 없음)
--   ② exemplar 는 crop 동반 필수(병합/분리 검수의 시각 증거) ③ 보존상한·키회전·삭제 정책이
--   정식 생체와 다르다(테이블 분리=정책 분리). vector_enc·crop_enc 는 §6 crypto 포맷(dtype 0x01/0x03).
--   exemplar 는 창설 시 고정(cross-week 성장 없음). 대표(is_representative=1)는 인물당 정확히 1행.
CREATE TABLE person_faces (
    id               INTEGER PRIMARY KEY,
    member_id        INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,  -- opt-out/병합 완전삭제 CASCADE
    vector_enc       BLOB NOT NULL,        -- 암호화 exemplar 임베딩(dtype 0x01 — 평문 금지)
    crop_enc         BLOB,                 -- 암호화 얼굴 crop(dtype 0x03 — UI 표시용. 평문 파일 금지)
    engine           TEXT NOT NULL,        -- 'opencv_sface' 등(엔진 교체 추적)
    quality          REAL,                 -- 품질 점수(0~1) — 대표 선정·정렬 기준
    service_id       INTEGER,              -- 출처 영상(provenance·FK 미지정)
    seen_sec         REAL,                 -- 출처 영상 내 시각
    is_representative INTEGER NOT NULL DEFAULT 0,  -- 1=대표 얼굴(인물당 정확히 1행)
    created_at       TEXT
);

CREATE INDEX idx_att_service ON attendance(service_id);
CREATE INDEX idx_emb_member ON embeddings(member_id);
CREATE INDEX idx_unknown_service ON unknowns(service_id);
CREATE INDEX idx_photo_member ON photos(member_id);
CREATE INDEX idx_consent_member ON consents(member_id);
CREATE INDEX idx_unknown_expires ON unknowns(expires_at);
-- Phase II 추가(P6 §3.2.2): 갤러리 로드·CASCADE / 잠정 목록·스윕 스캔.
CREATE INDEX idx_pface_member        ON person_faces(member_id);
CREATE INDEX idx_members_provisional ON members(is_provisional, consent_state);

-- ── 스키마 버전(P6 §3.2.3 마이그레이션 러너) ──────────────────────────────────
-- 신규 DB 는 schema.sql 말미 `PRAGMA user_version = 2` 로 생성 즉시 v2. 기존 v1 DB
-- (user_version=0)는 init_db 의 마이그레이션 러너가 단일 트랜잭션으로 v2 로 끌어올린다:
--   판별=`user_version < 2` 단일 조건(데드존 차단) → ① members ADD COLUMN 6건(컬럼
--   존재 검사로 멱등) ② CREATE TABLE IF NOT EXISTS person_faces + 인덱스 2 ③ user_version=2.
--   실패 시 전체 롤백(기존 DB 무손상). executescript 금지(명시 BEGIN/COMMIT — 트랜잭션 경계).
PRAGMA user_version = 2;
```

> **audit action 확장(P6 §5.6 — 8종 추가)**: 기존 14종에 잠정 인물 라이프사이클
> `person_create`·`person_name`·`person_consent`·`person_merge`·`person_split`·
> `person_optout`·`person_purge`·`person_promote` 를 추가(가명 원칙 불변 — 실명 detail 금지).
> **crypto 키회전 스캔(P6 §5.4)**: `_ENC_COLUMNS` 에 `(person_faces, vector_enc, emb)`·
> `(person_faces, crop_enc, img)` 2튜플 추가(4→6) — count/reencrypt/retire 가 person_faces 를
> 자동 포괄(미추가 시 retire_kid 오인 성공·데이터 손실). **withdraw_member(P6 §5.5.4)**:
> person_faces 방어적 삭제 + 반환 dict `person_faces_deleted` + VACUUM 트리거 술어를
> `photos+embeddings+person_faces > 0` 로 확장.

---

## 4. 핵심 알고리즘

### 4.1 영상 처리 (processing.py)
```
입력: service_id, video_path, interval_sec
1. 갤러리 로드: 전 교인 임베딩 복호화 → {member_id: [emb...]}
2. for (t_sec, frame) in 영상_샘플링(interval_sec):
3.     faces = engine.detect(frame)
4.     for face in faces:
5.         if face.w < MIN_FACE_PX: continue        # 너무 작은 얼굴 스킵
6.         emb = engine.embed(frame, face)
7.         best_member, best_score = argmax over 갤러리(engine.compare)
           # 동점 tie-break: 최고 유사도가 같은 후보가 둘 이상이면 member_id
           # 오름차순으로 결정한다(결정론적 재현성 — 같은 입력 → 항상 같은 결과).
           # 또한 best_score 와 2순위 점수의 차(margin)가 MARGIN_THRESHOLD 미만이면
           # 모호 후보로 보고 자동확정 신호에서 배제한다(H-3 마진게이트).
8.         if best_score >= MATCH_THRESHOLD:
9.             검출기록[best_member].append((t_sec, best_score))
10.        else:
11.            unknowns 저장 (face_crop, emb, best_guess)
12. 종합 판정 (4.2)
```
> **argmax 동점 tie-break(확정)**: 동일 최고 유사도 후보가 복수면 `member_id` 오름차순으로
> 1명을 택한다. 부동소수 비교 흔들림에 의한 비결정성을 제거해 재처리 멱등성(N-5)을 보장한다.

### 4.2 종합 판정 (예배 단위)
```python
for member, hits in 검출기록.items():
    count = len(hits)
    avg_s = mean(score for _, score in hits)   # 기록·표시용 (자동확정 판정에는 미사용)
    max_s = max(score for _, score in hits)

    # 자동확정 = max-rule (P4 동결 2026-06-11). avg_s 기반 규칙은 폐기됨.
    if max_s >= MATCH_THRESHOLD and count >= AUTO_MIN_COUNT:
        status = "auto"               # 자동 확정 (검수 불필요)
    elif count >= 1:
        status = "pending"            # 검수 대기 (검수밴드: 0.30 ≤ max < 0.363 또는 count < 3)
    # 미검출 → attendance 행 없음 = 결석. 검수에서 unknown 매칭 시 회수.
```

### 4.3 임계값 상수 (config.py — P4 동결 2026-06-11, 260607 실측 근거)
```python
MIN_FACE_PX          = 24      # 이보다 작은 얼굴은 매칭 시도 안 함
MATCH_THRESHOLD      = 0.363   # SFace 코사인 동일인 기준 (OpenCV 공식). Phase 7 시범운영 실측 확정 대상
AUTO_MIN_COUNT       = 3       # 자동 확정 최소 검출 횟수
PENDING_MIN_SCORE    = 0.30    # 검수 대기 최소 유사도 (검수밴드 0.30~0.363 확보)
MARGIN_THRESHOLD     = 0.05    # H-3: best−2nd 마진 하한 (잠정 — Phase 7 시범운영 실측 확정)
UNKNOWN_RETENTION_DAYS = 14     # D-13: unknowns 자동파기 기한 (잠정 — Phase 7 시범 실측 확정)
BUSY_TIMEOUT_MS      = 5000    # SQLite write 경합 대기(ms) — I4 연결 팩토리가 PRAGMA 주입
# AUTO_AVG_THRESHOLD = 0.45    # [폐기 2026-06-11] 실측: 진양성 11명 중 10명 자동확정 탈락 → 미사용

# ── Phase II: 잠정 인물(군집 등록) 상수 (P6 §6.1 — 플래그 2 + 군집 9 + 보조 3 = 14) ──
# 군집 상수는 전부 잠정 — P-C 기각검정/Phase 7 실측 확정. 프라이버시 장치는 코드 보존,
# 호출 지점 플래그(CONSENT_ENFORCEMENT)로만 게이트(§6 설계 불변식).
CONSENT_ENFORCEMENT   = False  # False=개발(동의·자동파기 보류) / True=운영(D-11/13 복원)
DISCOVERY_MODE        = True   # process_service 기본 분기(False=Phase II 이전 처리와 동일)
CLUSTER_LINK_THRESHOLD = 0.45  # 군집 링크 임계(0.363 보다 보수적 — 영상↔영상 동일인 점수 상향)
MIN_CLUSTER_SIZE      = 3      # 잠정 인물 승격 최소 검출 수(AUTO_MIN_COUNT 정합)
CLUSTER_MIN_FACE_PX   = 32     # 군집 입력 최소 얼굴 폭(MIN_FACE_PX=24 보다 엄격)
CLUSTER_MIN_QUALITY   = 0.3    # 군집 입력 최소 품질
EXEMPLARS_PER_PERSON  = 5      # 인물당 exemplar 상한(창설 시 고정)
EXEMPLAR_DIVERSITY_MAX = 0.80  # within-video 다양성 게이트(이보다 유사하면 슬롯 추가 안 함)
REPRESENTATIVE_MIN_QUALITY = 0.4  # 저품질 군집 배지 기준
EVICT_WINDOW_SEC      = 60     # 싱글톤 eviction 윈도(메모리 캡)
PROVISIONAL_RETENTION_DAYS = 90  # [prod] 미동의 잠정 생체 보존상한(운영자 확정 필수)
SHARPNESS_NORM_CONST  = 500.0  # 선명도 고정 정규화 상수(잠정 — P-C 실측 1회 확정)
LABEL_MIN_ATTENDANCE  = 3      # 라벨링 triage 표시 최소 출석수(유령·단발 숨김)
SUGGEST_MERGE_TOP_N   = 3      # suggest_merges 인물당 최근접 이웃 제안 수
# 군집 마진 게이트는 독립 상수 없음 — 기존 MARGIN_THRESHOLD(0.05) 재사용.
```

> **CONSENT_ENFORCEMENT 게이트(P6 §5.7 — behavior change)**: 기동 스윕(run.py
> `run_startup_sweep`)이 `CONSENT_ENFORCEMENT` 게이트 뒤로 이동한다 — dev(False)는 자동파기
> 보류(데이터 보존), prod(True)는 현행 + 잠정 생체 보존상한 스윕(`purge_expired_provisionals`)
> + 모드 전환 backfill(`reconcile_consent_enforcement`)을 멱등 실행. 따라서 기존 회귀는
> `CONSENT_ENFORCEMENT=True` 로 실행해야 현행 동작과 비교 가능하다.
>
> **운영자 결정(D-17, 2026-06-12) — dev 유예 공식 확정 + 시범 연말 연장:** 개발 전과정 +
> 품질 검증 완료까지 `CONSENT_ENFORCEMENT=False`(dev) 유지를 운영자가 공식 확정. dev 모드가
> 시간 기반 자동파기(D-13·D-14·잠정 보존상한)를 전부 보류하므로, 시범 검증 기간을 3개월 →
> **연말(2026-12-31)까지 연장**해도 데이터가 무기한 보존되어 **코드 변경 없이 자동 커버**된다
> (`UNKNOWN_RETENTION_DAYS=14`·`PROVISIONAL_RETENTION_DAYS=90`은 prod 전용·dev 무력). 동의 방식
> 최종 선택·`promote`/`record_consent`·D-16 동의서 문구는 품질 검증 후 법률 검토와 함께 확정.
> **자동확정 규칙 (P4 운영자 승인·동결)**: `max(유사도) ≥ MATCH_THRESHOLD AND count ≥ AUTO_MIN_COUNT`.
> 근거 = 260607 실측 — max 기반이 진양성 11명을 정확 자동확정(거짓확정 0)한 반면, 평균 기반(avg≥0.45)은
> 측면·부분 프레임이 평균을 끌어내려 10명을 검수로 오분류(자동확정률 8% 붕괴). 따라서 `AUTO_AVG_THRESHOLD` 폐기.
> outlier 위험은 `AUTO_MIN_COUNT≥3` + H-3 마진게이트로 차단. **검수밴드** = `0.30 ≤ max < 0.363` 또는 `count < 3`.
> 이 값들은 출발점이며 Phase 7 시범운영에서 Ground Truth로 실측 확정한다(코사인 유사도, 높을수록 동일인).

---

## 5. FaceEngine 인터페이스 (고정 계약)

```python
class FaceEngine(ABC):
    def detect(self, frame_bgr) -> list[Face]: ...
    def embed(self, frame_bgr, face: Face) -> np.ndarray: ...
    def compare(self, emb1, emb2) -> float: ...   # 코사인, 높을수록 동일인
```
- 엔진 교체(SFace → facenet)는 이 세 메서드만 다시 구현하면 됨.
- `compare`의 반환 의미(높을수록 동일인)는 엔진이 달라도 동일하게 맞춘다.
  facenet은 L2 거리(낮을수록 동일인)이므로 부호 변환/정규화로 계약을 지킨다.

---

## 6. 보안 설계 (데이터 라이프사이클 — D-11~16)

> 객체별 수명: 등록 원본사진=조건부 장기보존(D-11) · 임베딩=암호화 저장, 철회 시 CASCADE 삭제 · 암호화 키=백업+회전(D-12) · 미동의 제3자 unknowns=암호화 단기+자동파기(D-13) · 원본 영상=처리+검수 후 자동파기(D-14) · audit_log=가명 기록(D-15). 이 라이프사이클의 *적법성·투명성*은 **교인 정보 활용 동의서의 고지**(D-16)가 완성한다 — 적법성은 기술 기제가 아니라 *고지*로 완성된다. 결정 근거는 `DECISIONS.md` D-11~16.

- **임베딩 암호화**: `cryptography.Fernet` 대칭키. 평문 임베딩을 DB에 쓰지 않는다.
- **원본 사진 (D-11, 변경됨)**: 임베딩 추출 후 **파기하지 않고** 암호화 BLOB(`photos.image_enc`)로 조건부 장기 보존. 근거 = 검수 영상↔원본 대조 + 엔진 교체 재임베딩. 보존 4조건(별도 동의·암호화·접근통제+audit·보존기간/파기트리거)과 보존기간(동의 유효기간, 철회·탈퇴·이명 시 즉시삭제, 연1회 재확인, 폐기 시 전량파기)은 DECISIONS D-11 참조.
- **암호화 키 (D-12)**: 키-DB 분리 저장. 생성 시 봉인 백업 강제 유도(백업키 패스프레이즈 이중보호), 복구 절차 매뉴얼화, 회전 시 전 임베딩·원본 재암호화, 생성·백업·회전·복구 audit 기록, 미백업 시 홈 경고배너. 키·암호데이터가 동일 클라우드 동기화 트리에 있어도 키 분리+패스프레이즈로 at-rest 가치 유지.
- **미동의 제3자 unknowns (D-13)**: 임베딩·crop을 암호화 저장(`crop_enc` BLOB, 평문 파일 금지). **`expires_at`은 항상 설정(스키마 NOT NULL)** — 검수 완료 시 즉시 만료, 미검수는 `created_at + UNKNOWN_RETENTION_DAYS`(잠정 14일) 상한으로 자동 전량 파기. 보존상한 없는 unknown은 존재할 수 없다.
- **철회자 재유입 — 억제 기제 없이 자동파기로 해소 (tombstone 제거, D-16)**: 철회 후 *아직 자동파기 전인* 보존 영상을 재처리하면 해당 인물이 일시적으로 unknown으로 재생성될 수 있다. 이를 **시스템 내부 억제 기제(구 `withdrawal_tombstones`)로 차단하지 않는다** — 그 기제는 철회자의 임베딩을 *삭제 후에도* 잔존시켜 "철회 시 완전삭제"(절대원칙 5)와 긴장하므로 **제거**됐다. 대신 재유입 unknown은 위 보존상한(`expires_at` NOT NULL) 내 자동파기되며, 이 동작은 **동의서 ④항으로 정보주체에게 고지**된다(D-16). 즉 재유입 문제는 *억제*가 아니라 *단기 자동파기 + 고지*로 해소한다.
- **얼굴 포함 이미지 산출물 일반화 (D-13 확장)**: 검출 시각화·벤치마크 산출물(예: phase0 `annotated_frames/`)을 포함해 **얼굴이 담긴 모든 이미지 산출물은 평문 디스크 상시 저장·외부 전송/공유 금지** — 암호화 보존 또는 처리 후 즉시 삭제.검출 시각화·벤치마크 산출물은 비식별 통계(집계 수치)만 공유하고 얼굴 이미지는 공유하지 않는다.
- **원본 영상 (D-14)**: 처리+검수 완료 후 자동 파기(`services.video_purged_at` 기록).
- **audit_log (D-15)**: 등록·삭제·철회·검수확정·내보내기·키 관리·자동파기 등 민감 동작 기록. `target`은 **가명(member_id)** 으로 기록(실명·교번 금지) — 철회·삭제 후에도 감사추적성과 PII 비잔존을 양립.
- **동의 철회 → 완전삭제**: `members.consent_status='withdrawn'` + 원본사진(photos)·임베딩(embeddings CASCADE)·관련 unknowns crop 삭제 + 출석 이력 익명화(member_id SET NULL) + audit 기록. **물리 삭제 보장**: `PRAGMA secure_delete = ON` + 대량삭제 후 `VACUUM`. 리포가 Google Drive 동기화 트리에 있어 **Drive 휴지통·버전이력에 최대 30일 잔존** → 파기 절차에 클라우드 휴지통 비우기 포함, 동의서에 "철회 후 N일 내 완전삭제" 고지(D-16 ④). 별도 tombstone 잔존 없음(D-16).
- **동의서 고지 (D-16) — 적법성은 고지로 완성**: 위 라이프사이클(보관기간·처리규칙·삭제)의 적법성·투명성은 기술 기제가 아니라 **교인 정보 활용 동의서의 고지**가 완성한다. 동의서 필수 고지 5항목 = ① 수집 항목(얼굴 임베딩·원본 사진) ② 데이터 유형별 보관기간(사진=조건부 장기·임베딩=철회 시 삭제·unknown=암호화 단기 상한 자동파기·영상=검수 후 자동파기·audit=가명) ③ 처리 규칙(로컬 전용·암호화·외부전송 0) ④ 철회권(임베딩·사진 완전삭제, 단 보존영상 재처리로 unknown 일시 재생성될 수 있으나 단기 자동파기됨) ⑤ 연 1회 재확인. 실제 법률 문구는 운영자(운영자) 영역. 상세: `DECISIONS.md` D-16.
- **로컬 바인딩**: Streamlit은 `localhost`에만 바인딩. 외부 접속 필요 시 별도 인증 추가(v2).
- **추정 총원·대표 사진 개선 (D-19, 운영자 결정 2026-06-12)**: ⑴ `services.estimated_persons/estimated_at`(스키마 v3) — 완화 군집 카운트 전용 지표(인물·생체 0, estimate.py DB 무접촉). ⑵ 대표 **사진만** 자동 개선 — 확실 매칭(≥0.45·count≥3)+품질 히스테리시스(+0.05)에서 대표 행 crop_enc/quality 제자리 교체, **vector_enc·행 수 불변**(r4 '대표 교대 제거' 봉합의 근거인 벡터 drift 0 보존). audit `person_rep_update`. 상세: DECISIONS D-19.
- **교역자 원격 대시보드 (D-18, 운영자 승인 2026-06-12)**: 인증된 교역자(≤5인)에 한해 **Cloudflare Tunnel + Access** 경유 TLS 화면 전송 허용. 경로 = 브라우저 → CF 엣지(Access 이메일 OTP) → cloudflared 터널(아웃바운드) → `127.0.0.1:8501`. **N-6 불변**(Streamlit 127.0.0.1 바인딩 유지·인바운드 포트 개방 0)·**데이터 저장소 로컬 불변**(DB·키·원본 클라우드 이전 금지 — 터널은 화면 전송용일 뿐)·OTP 통과 후에도 관리자 비밀번호(auth) 2차 필요. 운영 = `scripts/tunnel_start.sh`/`tunnel_stop.sh`. 상세: DECISIONS D-18.

---

## 7. 성능 설계

- 갤러리 임베딩은 처리 시작 시 1회 복호화하여 메모리 유지(매 비교마다 복호화 금지).
- 수백 명 × 3~5장 = 약 1,200~2,000 임베딩. numpy 행렬로 묶어 벡터 연산.
- `compare`를 1:1 반복 대신 행렬곱(코사인 유사도 일괄 계산)으로 최적화 가능 — Phase 1에서 적용.
- 프레임 샘플링 3~5초. YuNet 검출이 빨라 병목은 SFace 임베딩(얼굴당 ~65ms CPU).

---

## 8. 교적 시스템 연동 (Phase 3)

- **명단**: 교적 시스템 → 엑셀 출력 → `enrollment.py`가 pandas로 읽어 members 매핑.
  필요 컬럼 매핑표를 Phase 3에서 확정(이름/교번/부서/구역/생년).
- **사진**: 일괄 내보내기 가능 여부 미확인(교적 시스템 업체 02-393-7133).
  - 가능 시: 교번-파일명 규칙으로 일괄 등록
  - 불가 시: 교구별 사진 별도 수집(동의와 함께) → 폴더 등록
