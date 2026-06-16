"""frar 전역 설정 — 임계값·검출·정책 상수 + 경로의 단일 출처(SOT).

이 파일은 I1(설정 정의)의 산출물이며, I3(검출상수)·I5(처리·종합판정)·
I6(검수밴드)가 이 상수들을 주입/참조한다. 값을 코드 곳곳에 하드코딩하지 말고
반드시 여기서 가져다 쓴다(절대 기준 2 — 단일 출처).

근거 문서:
  - TECHNICAL_DESIGN.md §4.3 (임계값 — P4 운영자 승인·동결 2026-06-11, 260607 실측)
  - p2-인터페이스계약.md §6 (config 상수 계약)
  - CLAUDE.md 절대원칙 4 (Mac+Win — 경로 하드코딩 금지, pathlib 사용)
  - DECISIONS.md D-12 (키-DB 분리 저장)
"""

from pathlib import Path

# ─────────────────────────────────────────────────────────────────────────
# 1. 경로 (pathlib — OS 분기·하드코딩 '/' '\\' 금지. 절대원칙 4)
# ─────────────────────────────────────────────────────────────────────────
# 모든 경로는 이 config.py가 위치한 프로젝트 루트를 기준으로 한 상대 경로다.
# 절대경로를 하드코딩하지 않으므로 Mac·Windows·이동 설치 어디서나 동작한다.

PROJECT_ROOT = Path(__file__).resolve().parent

# 런타임 데이터 디렉터리 (data/ 이하 — .gitignore 대상, 로컬 전용 운영 데이터)
DATA_DIR = PROJECT_ROOT / "data"

# SQLite 단일 DB 파일 (암호화된 임베딩·사진 BLOB 포함)
DB_PATH = DATA_DIR / "church.db"

# 얼굴 검출/인식 ONNX 모델 (YuNet·SFace)
MODELS_DIR = DATA_DIR / "models"

# 처리 대상 원본 영상 (D-14 정책에 따라 처리·검수 후 자동 파기)
VIDEOS_DIR = DATA_DIR / "videos"

# 암호화 키 저장소 — D-12 핵심: 키를 DB 파일과 분리 저장한다.
# (church.db 안에 키가 없어야 단일 클라우드 동기화 시에도 at-rest 가치 유지)
# 운영 시 동기화 트리 밖 또는 백업키 패스프레이즈로 보호. KeyManager(I2)가 사용.
KEY_DIR = DATA_DIR / "keys"


# ─────────────────────────────────────────────────────────────────────────
# 2. 매칭·종합판정 임계값 (TD §4.3 — P4 동결 2026-06-11, 260607 실측 근거)
# ─────────────────────────────────────────────────────────────────────────
# 이 값들은 출발점이며 시범운영(ROADMAP Phase 7)에서 Ground Truth로 재보정한다.
# (SFace 코사인 유사도 — 값이 높을수록 동일인)

# 이보다 작은(픽셀 폭) 얼굴은 매칭을 시도하지 않는다(저해상 오인식 방지).
MIN_FACE_PX = 24

# SFace 코사인 동일인 기준(OpenCV 공식 출발값). r4 실측 마진 0.084 건전.
MATCH_THRESHOLD = 0.363

# 자동 확정 최소 검출 횟수(단일 고득점 프레임만으로 확정되는 것을 차단).
AUTO_MIN_COUNT = 3

# 검수 대기(pending) 최소 유사도.
# MATCH_THRESHOLD(0.363)와 같으면 검수밴드가 공백이 되므로 0.30으로 하향한다.
# 검수밴드 = (0.30 <= max < 0.363) 또는 (count < 3). r4 §6 / r5 §C-2.
PENDING_MIN_SCORE = 0.30

# ── 자동 확정 규칙 (P4 운영자 승인·동결 2026-06-11) ──────────────────────────
# 규칙:  max(유사도) >= MATCH_THRESHOLD(0.363)  AND  count >= AUTO_MIN_COUNT(3)
#   근거 = 260607 실측: max 기반이 진양성 11명을 정확 자동확정(거짓확정 0)한 반면,
#   평균 기반(avg>=0.45)은 측면·부분 프레임이 평균을 끌어내려 10명을 검수로 오분류
#   (자동확정률 8% 붕괴). 따라서 AUTO_AVG_THRESHOLD 는 폐기되었다(아래 참조).
#   outlier 위험은 AUTO_MIN_COUNT>=3 + H-3 best-2nd 마진게이트(I3)로 차단한다.
#
# AUTO_AVG_THRESHOLD = 0.45  # [폐기 2026-06-11] 평균 기반 자동확정은 사용하지 않는다.
#                            # 진양성 11명 중 10명을 검수로 오분류 → 상수에서 제거.

# H-3 마진게이트 하한 — argmax 1순위(best)와 2순위(2nd) 코사인 유사도의 차이가
# 이 값 미만이면 후보가 모호하다고 보고 자동확정 신호에서 배제한다(outlier·오인식 차단).
# 잠정 placeholder — UNKNOWN_RETENTION_DAYS 처럼 시범운영(ROADMAP Phase 7) 실측으로 확정한다.
MARGIN_THRESHOLD = 0.05

# unknowns(미동의 제3자) 자동파기 기한(일). D-13.
# 이 값은 검수 주기를 덮는 '보존 상한'이다 — unknown 은 생성 시 expires_at 을
#   created_at + UNKNOWN_RETENTION_DAYS 로 항상 설정하므로(스키마 NOT NULL),
#   검수 여부와 무관하게 이 기한 도달 시 자동파기된다(무기한 잔존 불가).
#   검수완료(resolved=1)면 더 이른 시각으로 당겨 즉시 파기 가능하다.
# 잠정 placeholder — Phase 7 시범 실측으로 확정한다(검수 주기를 덮는 상한으로).
UNKNOWN_RETENTION_DAYS = 14


# ─────────────────────────────────────────────────────────────────────────
# 2-bis. Phase II — 잠정 인물(군집 등록) 상수 (P6 §6.1 — 플래그 2 + 군집 9 + 보조 3 = 14)
# ─────────────────────────────────────────────────────────────────────────
# 군집 상수는 전부 잠정이다 — P-C 기각검정 / Phase 7 시범 실측으로 확정한다(§10).
# 프라이버시 장치(D-1 게이트·D-13·완전삭제·암호화·가명 audit)는 코드에서 삭제하지
# 않고 호출 지점의 플래그(CONSENT_ENFORCEMENT)로만 게이트한다(§6 설계 불변식).

# ── 동의 정책 스위치 ───────────────────────────────────────────────────────
CONSENT_ENFORCEMENT = False   # False=개발·검증(격리 로컬 — 동의 적용·자동파기 보류) / True=운영(D-11/13 복원)
                              # ※ 시범 운영 진입 시 기본값을 True 로 전환(dev 는 명시 opt-out — §9)
DISCOVERY_MODE = True         # process_service 기본 분기(False 면 Phase II 이전 처리와 동일)

# ── 군집 상수(전부 잠정 — P-C 기각검정/Phase 7 실측 확정, §10) ────────────────
CLUSTER_LINK_THRESHOLD = 0.45     # 군집 링크 임계(§4.4 — 0.363 보다 보수적: 영상↔영상은 동일인 점수 상향)
# 군집 마진 게이트는 독립 상수 없음 — 기존 MARGIN_THRESHOLD(0.05) 재사용(§4.4).
MIN_CLUSTER_SIZE = 3              # 잠정 인물 승격 최소 검출 수(AUTO_MIN_COUNT 정합 — 단발 증거로 인물 안 만듦)
CLUSTER_MIN_FACE_PX = 32          # 군집 입력 최소 얼굴 폭(MIN_FACE_PX=24 보다 엄격 — 신규 생체 원판 저해상 오염 차단)
CLUSTER_MIN_QUALITY = 0.3         # 군집 입력 최소 품질(§4.5)
EXEMPLARS_PER_PERSON = 8          # 인물당 within-video exemplar 상한(C안 다지점 — 5→8 상향, dev)
EXEMPLAR_DIVERSITY_MAX = 0.80     # 기존 exemplar 와 이보다 유사하면 슬롯 추가 안 함(within-video 다양성 게이트)
REPRESENTATIVE_MIN_QUALITY = 0.4  # 저품질 군집 배지 기준(§4.5)
EVICT_WINDOW_SEC = 60             # 싱글톤 eviction 윈도(§4.3-7 — 메모리 캡, 잠정)
PROVISIONAL_RETENTION_DAYS = 90   # [prod] 미동의 잠정 생체 보존상한(잠정 — 운영자 확정 필수, §10)

# ── 보조 상수 ──────────────────────────────────────────────────────────────
# 선명도 고정 정규화 상수(§4.5 — 영상 내 상대 정규화 금지·비결정 차단).
#   잠정값 500.0 — P-C 에서 실측 표본으로 1회 확정한다(현재는 군집 엔진 미구현, P-C 후속).
SHARPNESS_NORM_CONST = 500.0
LABEL_MIN_ATTENDANCE = 3          # 라벨링 triage 표시 최소 출석수(§7.1 — 유령·단발 숨김)
SUGGEST_MERGE_TOP_N = 3           # suggest_merges 인물당 최근접 이웃 제안 수(§5.5.2)
# 주: merge cannot-link 근사(§5.5.2)의 "±interval_sec/2"는 신규 상수가 아니라 해당
#     service 의 services.interval_sec 값을 가리킨다(config 추가 없음).

# ── 대표 사진 자동 개선 (D-19, 운영자 결정 2026-06-12) ─────────────────────────
# 같은 사람이 *확실한* 매칭일 때, 더 선명한 캡쳐로 대표 **사진(crop)만** 교체한다.
# 매칭용 임베딩(vector_enc)은 창설 고정 그대로 둔다 — r4 봉합(대표 교대 제거 = drift 0)의
# 근거가 '벡터 drift'이므로, 벡터 불변 + 사진만 개선은 봉합 정신을 보존한다.
REP_UPDATE_MIN_SCORE = 0.45       # 대표 사진 교체 허용 최소 매칭 점수(군집 링크 임계 수준)
REP_UPDATE_MIN_GAIN = 0.05        # 품질(§4.5) 히스테리시스 — 이만큼 이상 좋아질 때만 교체(왕복 차단)

# ── 다지점 다중 템플릿 누적 (C안, 운영자 결정 2026-06-13) ──────────────────────
# 잠정 인물이 다른 회차에서 *확실히* 재매칭되면, 새 각도·상황의 고품질 검출을 **새
# 템플릿으로 추가**(ADD-only)한다 — 기존 vector_enc 는 절대 수정 안 함(불변 — D-19/r4
# '벡터 drift 0' 보존, 추가만 허용). 인당 다중 템플릿이 쌓이면 cross-service 재매칭이
# 강해진다(match_gallery 는 이미 인물별 max-over-templates — 무수정 활용).
# ⚖️ 거짓확정 0 게이트(③): 정식 교인은 add_person_face 가 구조적으로 거부(R3 GT 격리),
#   잠정 매칭은 항상 pending 강제(AUTO 거짓확정 0). 추가는 확실 매칭+다양성+품질하한+상한.
TEMPLATE_ACCUMULATE_ENABLED = True   # cross-service 템플릿 누적 on/off(before/after 측정용)
MULTI_TEMPLATE_MAX = 12              # 인당 누적 템플릿 총 상한(within-video 8 + cross-service 추가)
TEMPLATE_ADD_PER_SERVICE_MAX = 3     # 한 회차에 인당 최대 추가(템플릿 폭증 방지)
TEMPLATE_ADD_MIN_SCORE = 0.45        # 확실 매칭 하한(REP_UPDATE_MIN_SCORE 수준 — 오매칭 템플릿 차단)
TEMPLATE_ADD_MIN_QUALITY = 0.4       # 추가 템플릿 품질 하한(저품질 오염 차단 — REPRESENTATIVE_MIN_QUALITY 수준)
TEMPLATE_POOL_MAX = 8                # 처리 중 인당 후보 풀 상한(메모리 캡 — 품질 상위 보관)
# 다양성 게이트는 EXEMPLAR_DIVERSITY_MAX(0.80) 재사용 — 기존 템플릿과 너무 닮으면 추가 안 함.

# ── 창설-auto 게이트 (CCP-1 보수모드 — 운영자 승인 2026-06-14·REVIEW C-1) ───────
# 영상에서 처음 생성된 잠정 군집(창설)의 출석을 auto 가 아니라 **pending(검수대기)**로 둔다.
# 근거: V0 baseline 실측 = 전체 auto 의 76%(85/112)가 임계·마진·게이트 0개의 무방비 창설-auto.
#   over-split 시 같은 사람이 매주 "새 군집=창설=auto" → 거짓 출석 자동 증식 + dedup 붕괴.
# 보수모드는 그 창설을 pending 으로 강등 → 교역자 1회 확인으로 회수(과소계상 방지·거짓 출석 0).
#   생체(person_faces)·벡터는 무변경(ADD-only) — 출석 status 만 보수화. 정식 교인 무접촉.
# True=보수모드(검증기간 기본·창설=pending) / False=레거시(창설=auto·discovery 회귀 byte-identical).
CREATION_AUTO_GATE_ENABLED = True

# ── blind audit (CCP-2 — auto 무작위 재검수, REVIEW C-2) ──────────────────────
# auto 는 정의상 검수 생략 → 틀린 auto 가 조용히 잔류(거짓양성률 ≠ reject율). auto 표본을
# 무작위(결정적·seed)로 뽑아 교역자가 맞음/틀림 판정 → 조용한 오확정의 실제 발생률을 측정한다.
BLIND_AUDIT_SAMPLE_SIZE = 15      # 1회 재검수 표본 수(주당 권장 — 운영자 조정 가능)
BLIND_AUDIT_SEED = 20260614       # 결정적 표본 seed(재현·감사 가능 — Math.random 금지)


# ── 미식별 추정 인원(카운트 전용 지표 — 운영자 결정 2026-06-12 ①(iii)) ─────────
# 완화 군집으로 '구별되는 사람 수'만 추정해 services 에 스칼라로 기록한다.
# 인물 카드·생체 저장 0(식별 불가급 포함 집계 전용 — 상한 분석 실측 방법 그대로).
COUNT_ESTIMATE_ENABLED = True     # process_service(discovery) 끝에 추정 실행 여부
# 추정은 영상 2차 전체 패스다 — 풀 예배 영상(90분)에서 0.5s 는 CPU 수 시간(적대검토
# C-H1). 2.0s 로 완화: 회중은 같은 좌석에 오래 머물러 표본 1장만 잡혀도 1명으로 세지므로
# 카운트 손실은 미미하고 비용은 1/4. (정밀 카운트가 필요하면 Phase 7 실측으로 재조정.)
ESTIMATE_INTERVAL_SEC = 2.0       # 추정용 샘플링 간격(풀영상 CPU 상한 — 적대검토 C-H1)
ESTIMATE_MIN_FACE_PX = 16         # 추정용 최소 얼굴 폭(미만은 임베딩 신뢰 0 — 원천 제외)


# ─────────────────────────────────────────────────────────────────────────
# 3. YuNet 검출 상수 (PB-22 — 'Phase 0 실측 기준값')
# ─────────────────────────────────────────────────────────────────────────
# I3 엔진(OpenCVEngine) 생성자에 명시 주입한다(엔진 내부 하드코딩 0).
# Phase 0 벤치마크 실측 기준값과 운영치를 일치시켜 점수 일관성을 보장한다.

# YuNet 검출 점수 임계(이보다 낮은 검출은 버림).
DET_SCORE_THRESHOLD = 0.6

# YuNet 비최대억제(NMS) 임계(겹치는 박스 정리).
DET_NMS_THRESHOLD = 0.3

# YuNet top-k(검출 후보 상한).
DET_TOP_K = 5000


# ─────────────────────────────────────────────────────────────────────────
# 4. SQLite 동시성·쓰기 경합 (I4 연결 팩토리가 주입)
# ─────────────────────────────────────────────────────────────────────────
# SQLite write 경합(WAL 하에서도 writer 는 1명) 발생 시, 즉시 실패(SQLITE_BUSY)하지
# 않고 이 시간(ms)만큼 락 해제를 기다린다. Streamlit 멀티탭·백그라운드 처리와
# 검수 동시 쓰기가 겹쳐도 'database is locked' 무경고 실패를 막는다.
# (I4 연결 팩토리가 매 연결마다 `PRAGMA busy_timeout = BUSY_TIMEOUT_MS` 로 적용)
BUSY_TIMEOUT_MS = 5000
