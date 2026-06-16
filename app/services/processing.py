"""processing.py — 영상 1개 → 출석 후보(자동확정·검수대기·미동의) (I5, 운영 모듈).

이 모듈은 frar 의 핵심 오케스트레이터다. 예배 영상 1개를 받아 프레임을 표본추출하고,
각 얼굴을 갤러리와 비교해 인물별로 집계한 뒤, §6.2(P4 동결) 종합판정으로
**자동확정(auto)·검수대기(pending)·미동의 unknown** 으로 분기해 DB 에 멱등 기록한다.

설계 경계(중요 — 이 모듈이 *직접* 하지 않는 것):
  · 얼굴 검출·임베딩·비교는 **FaceEngine 추상화**(engine.detect/embed/compare)와
    matching.match_gallery 로만 한다(엔진 내부 가정 0 — 절대원칙 6, 엔진 교체 2일).
  · 암복호는 **crypto**(Crypto)로만 한다(키는 모른다 — D-12 키-DB 분리).
  · DB 접근은 **repo**(app.db.repository 함수형)로만 한다(SQL 단일 경계 — I4).
    예외: 재처리 멱등(N-5)을 위한 unknowns 선삭제 1줄은 repository 에 헬퍼가 없어
    processing 내부에서 conn 으로 직접 실행한다(아래 [선삭제] 주석 참조).

흐름(§7.1 + TD §4.1):
  1. 선검증(PB-17/PB-15): service 행 로드 → video_path·interval_sec 확인 →
     video_meta 로 영상 메타 선검증 → status='processing'(A-1).
  2. 갤러리 1회 복호(A4 스냅샷·TD §7): load_gallery_enc(as_of=처리시작) →
     crypto.decrypt_embedding → 메모리 numpy dict. 회차 전체를 이 스냅샷으로 처리
     (처리 중 재로드 금지 — 신규 등록은 다음 회차 반영).
  3. 프레임 순회: iter_video_frames → engine.detect → (MIN_FACE_PX 미만 스킵) →
     engine.embed → match_gallery.
  4. per-detection 분류(§6.2): best >= PENDING_MIN_SCORE 이고 매칭 있으면 member
     히트(프레임당 member 1히트 — PB-4), best < 0.30 또는 매칭 없으면 unknown 후보.
  5. member별 집계 → 종합판정(§6.2 P4 동결): auto/pending.
  6. 부작용: unknowns 선삭제 → upsert_attendance(멱등) + add_unknown(암호화) →
     status='done'.

Phase II — discovery(군집 자동등록) 분기(P6 §5.2 — 본 모듈 확장):
  `process_service(..., discovery=...)` 키워드 인자로 분기를 켠다(None 이면
  config.DISCOVERY_MODE 따름). **discovery=False 면 위 현행 경로와 바이트 동일**(회귀
  가드 — 절대). discovery=True 면 미매칭 얼굴을 버리는 대신 VideoClusterer 로 군집해
  '잠정 인물(is_provisional=1)'을 자동 창설한다:
  - 1-bis. discovery 가드(§5.3): service_has_discovery(이미 done·창설 이력) 면
    discovery 를 비활성으로 강등(미매칭→unknown 직행·신규창설 0 — 우발적 재호출 멱등).
  - 2-bis. 통합 갤러리(§4.6): load_gallery_enc ∪ load_provisional_gallery_enc 를
    합쳐 1회 복호(member_id 전역유일 — 키 충돌 0). member 별 is_provisional 룩업을
    스냅샷 시점에 1회 보관(pending 강제용).
  - 3-bis. 잠정 인물 매칭 출석 pending 강제(R2A-8): 잠정 인물의 cross-week 매칭은
    종합판정이 auto 여도 pending 으로 강등(영상 유래 갤러리 0.363 타인 오확정 차단).
    정식 교인만 auto. classify_member 순수성은 보존(호출부 후처리 1줄).
  - 4-bis. 군집 승격 → 잠정 인물 창설: create_provisional_person + exemplar 암호화
    저장(add_person_face) + 대표 지정 + **창설 출석=auto**(자기 영상 군집 — 타인
    오확정 위험 0, 동어반복적 사실).
  - 5-bis. 부작용 단일 BEGIN IMMEDIATE(§5.2-5): tx 진입 member 존재검증 1회 →
    unknowns 선삭제 → attendance upsert(잠정 매칭 pending·창설 auto) →
    touch_person_seen(매칭 잠정 인물 last_seen) → 인물 창설 → unknown 저장 →
    audit 'person_create' 1행(회차 요약·target=None) → status='done'. 부분실패 롤백.
  평문 crop/임베딩은 클러스터러 메모리에만 — 디스크·ProcessResult 절대 비노출(D-13).

자료구조(§7.1 frozen dataclass 동결): DetectionHit·AttendanceCandidate·
UnknownCandidate·ProcessResult. **결과는 비식별 요약만 담는다** — 평문 crop/임베딩은
ProcessResult 에 절대 담지 않는다(D-13 비영속). crop/emb 평문은 암호화 직후 폐기.

로컬 전용(절대원칙 1): 네트워크 호출 0. 얼굴/영상/임베딩 외부 전송 0.
GPU 비의존(절대원칙 2): CPU 동작(엔진이 보장). 신규 의존성 0(numpy·표준만).
Mac+Win(절대원칙 3): pathlib·표준만, 경로 하드코딩 0, fcntl 0(영상 자원해제는
iter_video_frames 의 open_video_kr with 블록이 보장).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import cv2
import numpy as np

import config

# crop 암호화 dtype(0x03) — 모듈 로드 1회 해석(반복 지연 import 회피).
from app.security.crypto import DTYPE_CROP as _DTYPE_CROP


# ═════════════════════════════════════════════════════════════════════════════
# 출력 자료구조 (§7.1 — frozen dataclass 동결)
# ═════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class DetectionHit:
    """한 member 의 검출 히트 1건(프레임 단위, 불변).

    프레임당 member 1히트(PB-4) — 한 프레임에서 같은 member 가 여러 얼굴로 잡혀도
    최고점 1건만 누적한다(중복 가중 차단).
    """

    t_sec: float   # 표본 프레임의 영상 내 시각(초)
    score: float   # 그 검출의 갤러리 best 코사인 점수(높을수록 동일인)


@dataclass(frozen=True)
class AttendanceCandidate:
    """member 1인의 출석 후보 집계(종합판정 결과, 불변).

    status 는 §6.2(P4 동결) 종합판정 산출('auto'|'pending'). count/avg/max·
    first/last_seen_sec 는 그 member 의 히트들에서 집계한 비식별 요약이다.
    """

    member_id: int
    status: str          # 'auto' | 'pending'
    count: int
    avg_score: float
    max_score: float
    first_seen_sec: float
    last_seen_sec: float


@dataclass(frozen=True)
class UnknownCandidate:
    """미동의(미매칭) 검출 1건의 **비식별** 요약(불변).

    **D-13 비영속**: 이 자료구조는 평문 crop/임베딩을 담지 않는다 — 저장(add_unknown)에
    쓰는 암호화 crop/emb 는 process_service 내부 지역변수로만 존재하다 암호화 직후
    폐기되며, 결과(ProcessResult)에는 아래 비식별 메타만 노출한다.
    """

    best_guess_member_id: int | None   # 가장 가까운 후보(없으면 None — 빈 갤러리 등)
    best_score: float                  # best 코사인 점수(< PENDING_MIN_SCORE)
    seen_sec: float                    # 검출 시각(초)


@dataclass(frozen=True)
class NewPersonSummary:
    """이번 회차 창설된 잠정 인물 1명의 **비식별** 요약(불변 — P6 §5.1).

    discovery=True 처리에서 미매칭 얼굴 군집이 잠정 인물로 승격될 때 만들어진다.
    **D-13 비영속**: 평문 crop/임베딩을 담지 않는다 — 군집 결과(ClusterResult)의
    exemplar 평문은 부작용 단계에서 암호화 직후 폐기되며, 여기에는 아래 비식별 메타만
    노출한다(ProcessResult 규약 유지).
    """

    member_id: int            # 새 잠정 인물의 가명 id(members.id)
    label: str                # 자동 라벨("미확인-0017")
    detection_count: int      # 군집 편입 검출 수(창설 출석 count)
    first_seen_sec: float
    last_seen_sec: float
    exemplar_count: int       # 저장된 exemplar 수(≤ EXEMPLARS_PER_PERSON)
    rep_quality: float        # 대표 얼굴 quality(0~1)


@dataclass(frozen=True)
class ProcessResult:
    """process_service 의 반환 — 영상 1개 처리의 비식별 요약(불변).

    detections : {member_id: [DetectionHit...]} — member 별 히트 원자료(UI 표시·진단).
    unknowns   : [UnknownCandidate...] — 미동의 검출 비식별 요약.
    summary    : [AttendanceCandidate...] — member 별 종합판정 결과(member_id 오름차순).
    new_persons       : 이번 회차 창설 잠정 인물(discovery=True 일 때만 비어있지 않음).
    provisional_created : 창설 잠정 인물 수(= len(new_persons)) — 편의 카운터.

    **평문 crop/embedding 을 담지 않는다**(D-13 — 결과는 비식별 요약만).

    [하위호환] new_persons·provisional_created 는 **기본값 동반 추가 필드**다 — 기존
    소비처(I5 시절 ProcessResult 를 위치/키워드로 만드는 코드)는 무수정으로 동작한다.
    discovery=False 경로는 항상 빈 new_persons·0 을 돌려준다(현행 의미 보존).
    """

    detections: dict[int, list[DetectionHit]]
    unknowns: list[UnknownCandidate]
    summary: list[AttendanceCandidate]
    new_persons: tuple[NewPersonSummary, ...] = ()
    provisional_created: int = 0
    # 운영자 결정 2026-06-12 — 기본값 동반 추가 필드(하위호환):
    estimated_persons: int | None = None  # ①(iii) 미식별 포함 추정 총원(카운트 전용)
    rep_photo_updates: int = 0            # ③(D-19) 이번 회차 대표 사진 개선 건수
    templates_added: int = 0             # C안(2026-06-13) 이번 회차 다지점 템플릿 추가 수


# ═════════════════════════════════════════════════════════════════════════════
# 종합판정 (§6.2 P4 동결 — 단위검증 가능하도록 순수 함수로 분리)
# ═════════════════════════════════════════════════════════════════════════════
def classify_member(
    count: int,
    max_score: float,
    *,
    max_margin_ok: bool,
    match_threshold: float,
    auto_min_count: int,
) -> str:
    """한 member 의 집계로 자동확정/검수대기를 판정한다(§6.2 P4 동결 2026-06-11).

    규칙(3중 조건 — 셋 다 충족해야 auto):
      auto    : max >= MATCH_THRESHOLD(0.363) AND count >= AUTO_MIN_COUNT(3)
                AND max_margin_ok(마진게이트 통과).
      pending : 그 외(검수밴드) — 0.30 <= max < 0.363 / count < 3 / 마진 미통과.
      (max < 0.30 은 호출 전에 이미 unknown 으로 분기되어 member 히트로 잡히지 않으므로
       이 함수에는 max >= PENDING_MIN_SCORE 인 집계만 들어온다.)

    [E1] 마진게이트 집계 해석(설계 판단·근거):
      마진(best−2nd)은 *per-detection* 신호다. 한 member 가 여러 프레임에 히트할 때
      "어느 검출의 마진을 종합판정에 쓸 것인가"가 모호하다. 본 구현은
      **max(최고점)를 만든 바로 그 검출의 margin_ok 를 채택**한다(max_margin_ok).
      근거: 자동확정의 정당성은 *가장 강한 증거 프레임*이 보증한다. 그 최강 증거
      프레임이 2등 후보와 모호하게 가까우면(margin < 0.05) 혼동(H-3 outlier) 위험이
      크므로, 다른 프레임이 명확하더라도 보류(pending)해 사람 검수로 회수한다.
      이는 "Precision 우선·자동확정은 보수적"이라는 정확도 철학과 정합한다.
      (대안: 다수결·평균 마진 — 그러나 최강 프레임의 모호성을 희석해 거짓확정
       위험을 키우므로 채택하지 않는다.)

    Args:
        count: 검출 히트 수.
        max_score: 히트들의 최고 코사인 점수.
        max_margin_ok: max 를 만든 그 검출의 마진게이트 통과 여부([E1]).
        match_threshold: 동일인 임계(config.MATCH_THRESHOLD 주입 — 하드코딩 0).
        auto_min_count: 자동확정 최소 횟수(config.AUTO_MIN_COUNT 주입).

    Returns:
        'auto' 또는 'pending'.
    """
    if max_score >= match_threshold and count >= auto_min_count and max_margin_ok:
        return "auto"
    return "pending"


# ═════════════════════════════════════════════════════════════════════════════
# 내부 집계 헬퍼 (프레임 순회 중 member 별 히트 누적 — 가변 상태)
# ═════════════════════════════════════════════════════════════════════════════
class _MemberAgg:
    """한 member 의 히트 누적기(프레임 순회 중 가변 — 결과는 frozen 으로 환원).

    프레임당 member 1히트(PB-4)를 보장하기 위해, 같은 프레임(t_sec)에서 동일 member
    가 여러 얼굴로 매칭되면 최고점 1건만 반영한다(_apply_frame_best 호출자 책임).

    max 를 만든 검출의 margin_ok 를 함께 추적한다([E1] — 종합판정 마진게이트 입력).
    동점 max 가 여러 프레임에 걸치면 *처음 max 를 만든 검출*의 margin_ok 를 유지한다
    (결정성 — 같은 영상이면 프레임 순서가 고정이라 항상 같은 검출이 선택됨).
    """

    __slots__ = ("hits", "max_score", "max_margin_ok")

    def __init__(self) -> None:
        self.hits: list[DetectionHit] = []
        self.max_score: float = float("-inf")
        self.max_margin_ok: bool = False

    def add(self, t_sec: float, score: float, margin_ok: bool) -> None:
        self.hits.append(DetectionHit(t_sec=float(t_sec), score=float(score)))
        # 새 점수가 현재 max 를 *엄격히* 초과할 때만 max·margin_ok 를 갱신한다.
        # (동점은 갱신하지 않음 — 처음 max 를 만든 검출의 margin_ok 를 유지 → 결정성.)
        if score > self.max_score:
            self.max_score = float(score)
            self.max_margin_ok = bool(margin_ok)


# ═════════════════════════════════════════════════════════════════════════════
# process_service — 영상 1개 처리 오케스트레이션 (§7.1)
# ═════════════════════════════════════════════════════════════════════════════
def process_service(
    service_id: int,
    *,
    conn,
    repo,
    engine,
    crypto,
    audit,
    config=config,
    discovery: bool | None = None,
) -> ProcessResult:
    """예배 영상 1개를 처리해 출석 후보(auto/pending/unknown)를 DB 에 멱등 기록한다.

    [conn 주입 판단 — 계약 §7.1 구체화]:
      §7.1 시그니처는 `process_service(service_id, *, repo, engine, crypto, audit,
      config)` 이나, repository(I4)가 **함수형**(첫 인자가 conn)이므로 repo 함수를
      호출하려면 conn 이 필수다. 따라서 계약의 repo 주입을 **conn+repo 주입**으로
      구체화했다(시그니처에 conn 추가). 근거: ① repository 가 conn 을 받는 함수
      모듈이라 conn 없이는 어떤 repo 호출도 불가, ② crypto/audit 는 conn 을 보유하지
      않으므로(키만 보유) conn 주입이 자연스럽다, ③ caller(I9/run.py)가 init_db.connect()
      로 만든 단일 연결을 이 처리·repo·audit 합류에 일관 사용한다(연결 일관성).
      이는 계약 §7.1 의 repo 주입을 깨지 않고 *구체화*한 것이다(audit 도 conn 합류).

    Args:
        service_id: 처리 대상 예배 id.
        conn: init_db.connect() 연결(isolation_level=None autocommit). repo·audit 공유.
        repo: app.db.repository 모듈(함수형 — 첫 인자 conn).
        engine: FaceEngine(OpenCVEngine) — detect/embed/compare.
        crypto: security.crypto.Crypto — 임베딩 복호·crop/emb 암호화.
        audit: security.audit.Audit — 처리 자체는 미기록(아래 근거). discovery=True
            창설 시에만 'person_create' 회차 요약 1행을 기록한다(§5.2-5 ⑥).
        config: 임계·정책 상수 모듈(기본 config — 테스트 주입 가능).
        discovery: Phase II 군집 자동등록 분기 스위치(P6 §5.1). None 이면
            config.DISCOVERY_MODE 를 따른다. **False 면 현행 I5 와 바이트 동일**
            (회귀 가드). True 면 미매칭 얼굴을 군집해 잠정 인물을 자동 창설한다.

    Returns:
        ProcessResult(detections·unknowns·summary[+new_persons·provisional_created]
        — 비식별 요약). discovery=False 면 new_persons=()·provisional_created=0.

    Raises:
        ValueError: service 부재 / video_path 미설정 / interval_sec<=0(친절한 한국어).
        FileNotFoundError: 영상 파일 부재(video_meta/iter_video_frames 가 던짐).
    """
    # 지연 import(순환 회피·테스트 단위검증 용이) — 엔진/매칭은 함수 진입 시 로드.
    from app.engine.face_engine import iter_video_frames, video_meta
    from app.engine.matching import match_gallery

    # ── 0. 처리 시작 시각(ISO8601) — A4 갤러리 스냅샷 as_of + expires_at 기준 1회 고정 ──
    started_dt = datetime.now()
    started_iso = started_dt.isoformat()

    # ── 1. 선검증(PB-17/PB-15) ───────────────────────────────────────────────
    service = repo.get_service(conn, service_id)
    if service is None:
        raise ValueError(
            f"예배(service) 정보를 찾을 수 없습니다(번호 {service_id}). "
            "먼저 예배를 등록하고 영상을 지정해 주세요."
        )
    if not service.video_path:
        raise ValueError(
            f"예배(번호 {service_id})에 처리할 영상이 지정되지 않았습니다 — "
            "영상 파일 경로를 먼저 지정해 주세요."
        )
    interval_sec = service.interval_sec
    if interval_sec is None or interval_sec <= 0:
        raise ValueError(
            "표본 추출 간격(interval_sec)은 0보다 커야 합니다 — 예배 설정에서 "
            f"간격을 올바르게 지정해 주세요(현재 값: {interval_sec}).\n"
            "예: 1초마다 1장을 보려면 1 을 지정합니다."
        )

    # 영상 메타 선검증(PB-17) — 파일 부재/손상/빈 영상을 처리 시작 전에 친절히 차단.
    meta = video_meta(service.video_path)  # 부재 시 FileNotFoundError(친절한 한국어).
    if meta.get("frames", 0) <= 0 or meta.get("duration_sec", 0) <= 0:
        raise ValueError(
            f"영상에서 읽을 수 있는 프레임이 없습니다(파일이 손상되었거나 길이가 "
            f"0입니다): {service.video_path}\n다른 영상 파일을 지정해 주세요."
        )

    # 엔진 식별자 — 갤러리/임베딩 엔진 일관성(다른 엔진 임베딩 격리). service.engine
    # 우선, 없으면 운영 기본('opencv_sface' — add_embedding 의 기본 등록 엔진).
    engine_id = service.engine or "opencv_sface"

    # ── 1-bis. discovery 분기 해석 + 가드(P6 §5.1·§5.3) ───────────────────────
    #   discovery=None 이면 config.DISCOVERY_MODE 를 따른다(키워드 명시값이 우선).
    #   **discovery=False 면 아래 군집 경로는 일절 발화하지 않는다 — 현행 I5 와 바이트
    #   동일**(회귀 가드). discovery 가드(§5.3): 이미 done 이며 이 service 가 인물을
    #   창설한 적 있으면(= 우발적 재호출) discovery 를 비활성으로 강등한다 — 미매칭은
    #   현행 unknown 직행, 동일 service 재처리 한정 신규 창설 0(멱등 N-5).
    #   가드 판정은 **status 를 'processing' 으로 바꾸기 전**에 해야 한다
    #   (service_has_discovery 술어가 status='done' 을 요구하므로 — §5.3).
    discovery_on = bool(
        getattr(config, "DISCOVERY_MODE", False) if discovery is None else discovery
    )
    discovery_guard_tripped = False
    if discovery_on and repo.service_has_discovery(conn, service_id):
        discovery_on = False
        discovery_guard_tripped = True

    # 처리 시작 표시(A-1 상태분리) — 처리 중임을 UI/동시성에 알린다.
    repo.set_service_status(conn, service_id, "processing")

    # ── 2. 갤러리 1회 복호(A4 스냅샷·TD §7) ──────────────────────────────────
    #   load_gallery_enc 가 [D2] active+미만료 동의 필터를 적용해 암호문 갤러리를
    #   반환한다(철회·만료자 격리). 여기서 crypto 로 1회 복호해 메모리 numpy dict 로
    #   고정하고, 회차 전체를 이 스냅샷으로 처리한다(처리 중 재로드 금지 — A4).
    #
    #   discovery=True 면 통합 갤러리(§4.6): 정식(load_gallery_enc) ∪ 잠정
    #   (load_provisional_gallery_enc) 을 합쳐 복호한다. 두 로더의 key 는 모두 동일
    #   members PK(member_id)라 전역 유일 — 키 충돌 0(§3.1). 합집합 후 복호 루프는
    #   기존과 동일하게 1회만 돈다(match_gallery 무수정).
    #   provisional_ids: 잠정 인물 member_id 집합(pending 강제용 — 스냅샷 시점 1회 보관).
    gallery_enc = repo.load_gallery_enc(conn, engine_id, as_of=started_iso)
    provisional_ids: set[int] = set()
    if discovery_on:
        prov_enc = repo.load_provisional_gallery_enc(
            conn, engine_id, as_of=started_iso
        )
        # 합집합 — 키 충돌 불가(동일 members PK). 같은 member_id 가 양쪽에 동시에
        # 나타날 수 없으므로(정식 is_provisional=0 ∧ 잠정 is_provisional=1 상호배타),
        # dict 갱신은 안전하다. 잠정 key 만 provisional_ids 로 표시한다.
        for prov_member_id, prov_list in prov_enc.items():
            provisional_ids.add(prov_member_id)
            gallery_enc.setdefault(prov_member_id, []).extend(prov_list)
    gallery: dict[int, list[np.ndarray]] = {}
    for member_id, enc_list in gallery_enc.items():
        vecs = [crypto.decrypt_embedding(blob) for blob in enc_list]
        if vecs:
            gallery[member_id] = vecs
    # (빈 갤러리도 정상 진행 — 모든 검출이 unknown 으로 분기된다.)

    # ── 3~4. 프레임 순회 + per-detection 분류 ────────────────────────────────
    aggs: dict[int, _MemberAgg] = {}          # member_id -> 히트 누적기
    # unknown 후보(암호화 BLOB 동반) — 결과에는 비식별 요약만, 저장에는 암호문만.
    pending_unknowns: list[tuple] = []         # (best_guess, best_score, seen_sec, crop_enc, emb_enc)

    min_face_px = config.MIN_FACE_PX
    pending_min = config.PENDING_MIN_SCORE
    margin_threshold = config.MARGIN_THRESHOLD

    # discovery=True 면 within-video 군집기를 1개 생성(§4.3). frame_idx 는 표본 프레임
    # 순번(시간순 — 결정성 키 + cannot-link 권위). config 의 CLUSTER_* 상수는 생성자
    # 기본 인자의 getattr 가 해석한다(테스트가 config 를 주입하면 그 값이 우선되도록
    # 명시 인자로 넘긴다 — 폴백 하드코딩 아님).
    clusterer = None
    if discovery_on:
        from app.engine.clustering import (
            FaceObservation,
            VideoClusterer,
            quality as _cluster_quality,
        )

        clusterer = VideoClusterer(
            engine,
            link_threshold=getattr(config, "CLUSTER_LINK_THRESHOLD", 0.45),
            link_margin=margin_threshold,                       # §4.4 기존 상수 재사용
            max_exemplars=getattr(config, "EXEMPLARS_PER_PERSON", 5),
            diversity_max=getattr(config, "EXEMPLAR_DIVERSITY_MAX", 0.80),
            min_face_px=getattr(config, "CLUSTER_MIN_FACE_PX", 32),
            min_quality=getattr(config, "CLUSTER_MIN_QUALITY", 0.3),
            min_cluster_size=getattr(config, "MIN_CLUSTER_SIZE", 3),
            evict_window_sec=getattr(config, "EVICT_WINDOW_SEC", 60.0),
        )

    # D-19 대표 사진 개선 후보: 잠정 인물별 (이번 영상 최고 품질, 평문 crop PNG).
    #   PB-4 프레임 승자 + 확실 매칭(score ≥ REP_UPDATE_MIN_SCORE AND margin_ok)에서만
    #   채집 — 평문은 메모리 한정(D-13), 인물당 최고 1장만 보유(상한 = 잠정 인물 수).
    #   rep_qualify_count = 그 자격 히트 수(게이트용 — 0.30 약매칭 카운트 혼입 차단).
    rep_best: dict[int, tuple[float, bytes]] = {}
    rep_qualify_count: dict[int, int] = {}
    rep_min_score = float(getattr(config, "REP_UPDATE_MIN_SCORE", 0.45))

    # C안 다지점 템플릿 후보 풀: 잠정 인물별 확실 매칭 검출의 (품질, 임베딩, crop PNG)을
    #   품질 상위 TEMPLATE_POOL_MAX 개만 메모리에 보관(평문 — D-13 메모리 한정·암호화 후
    #   영속). 처리 말미 별도 tx 에서 다양성·상한 게이트로 ADD-only 신규 템플릿 선별한다.
    template_pool: dict[int, list[tuple[float, "np.ndarray", bytes]]] = {}
    tmpl_pool_max = int(getattr(config, "TEMPLATE_POOL_MAX", 8))
    tmpl_accum_on = bool(getattr(config, "TEMPLATE_ACCUMULATE_ENABLED", False))

    frame_idx = -1
    for t_sec, frame in iter_video_frames(service.video_path, interval_sec):
        frame_idx += 1
        faces = engine.detect(frame)
        if not faces:
            continue

        # 프레임당 member 1히트(PB-4): 같은 프레임에서 동일 member 가 여러 얼굴로
        # 매칭되면 최고점 1건만 반영하기 위해, 프레임 내 member 최고 히트를 모은다.
        #   3번째 원소 = 승자 검출 face(D-19 대표 사진 채집 — PB-4 승자만, 적대검토 B-H1).
        frame_member_best: dict[int, tuple[float, bool, object]] = {}
        # discovery=True 군집 입력 관측(이 프레임의 미매칭 검출만 — §4.3 입력 게이트는
        # VideoClusterer.add_frame 내부에서 적용된다). det_idx 는 add_frame 이 (x,y,w,h)
        # 정렬로 재부여하므로 여기서는 검출 순번을 임시로 넣는다(§4.3-2).
        frame_obs: list = []

        for det_i, face in enumerate(faces):
            # 너무 작은 얼굴 스킵(저해상 오인식 방지 — MIN_FACE_PX, w 기준).
            if face.w < min_face_px:
                continue

            emb = engine.embed(frame, face)
            gm = match_gallery(
                emb, gallery, engine, margin_threshold=margin_threshold
            )

            # per-detection 분류(§6.2):
            #   best >= PENDING_MIN_SCORE 이고 매칭 있으면 member 히트,
            #   best < 0.30(또는 매칭 없음/빈 갤러리) 이면 unknown(또는 discovery 군집).
            if gm.member_id is not None and gm.score >= pending_min:
                # 프레임 내 같은 member 최고점만 유지(PB-4) — 승자 face·임베딩 동반 보관
                #   (임베딩 = C안 템플릿 후보용. 재계산 없이 probe 그대로 재사용).
                prev = frame_member_best.get(gm.member_id)
                if prev is None or gm.score > prev[0]:
                    frame_member_best[gm.member_id] = (gm.score, gm.margin_ok, face, emb)
            elif discovery_on:
                # 미매칭 + discovery 활성 → 군집 입력 관측으로 적재(§5.2-3).
                #   평문 crop PNG·임베딩은 **클러스터러 메모리에만** 존재하고 디스크·
                #   ProcessResult 에 절대 닿지 않는다(D-13 일반화). 입력 게이트(폭·품질)
                #   탈락분은 add_frame 이 내부에서 unknown 으로 방출한다(finalize 에서 회수).
                crop_png = _crop_png_for_face(frame, face)
                crop_bgr = _crop_bgr_for_face(frame, face)
                q = _cluster_quality(int(face.w), float(face.score), crop_bgr)
                frame_obs.append(
                    FaceObservation(
                        t_sec=float(t_sec),
                        frame_idx=frame_idx,
                        det_idx=det_i,
                        embedding=emb,
                        crop_png=crop_png,
                        quality=float(q),
                        w_px=int(face.w),
                    )
                )
            else:
                # unknown 후보 — crop·emb 를 암호화해 누적(평문은 메모리에서만, 즉시 폐기).
                crop_enc = _encrypt_face_crop(frame, face, crypto)
                emb_enc = crypto.encrypt_embedding(emb)
                pending_unknowns.append(
                    (
                        gm.member_id,                       # best_guess(빈 갤러리면 None)
                        float(gm.score) if gm.score != float("-inf") else None,
                        float(t_sec),
                        crop_enc,
                        emb_enc,
                    )
                )
                # 평문 emb 는 지역변수로만 — 루프 다음 회차에 자연 폐기(외부 미노출).

        # 프레임 내 member 최고 히트들을 누적기에 반영(프레임당 member 1히트).
        for member_id, (score, margin_ok, win_face, win_emb) in frame_member_best.items():
            aggs.setdefault(member_id, _MemberAgg()).add(t_sec, score, margin_ok)
            # D-19 대표 사진 채집(적대검토 B-H1 후속): **PB-4 프레임 승자**만, 그리고
            #   *확실* 매칭(score ≥ REP_UPDATE_MIN_SCORE AND margin_ok — 1·2위 member
            #   점수차 안전)일 때만. 닮은 타인의 동프레임 약매칭 crop 유입을 차단한다.
            #   인물당 자격 히트 수를 세어 게이트(≥AUTO_MIN_COUNT)에 쓴다.
            if (
                discovery_on
                and member_id in provisional_ids
                and score >= rep_min_score
                and margin_ok
            ):
                rep_qualify_count[member_id] = rep_qualify_count.get(member_id, 0) + 1
                cand_q = float(_cluster_quality(
                    int(win_face.w), float(win_face.score),
                    _crop_bgr_for_face(frame, win_face),
                ))
                crop_png = _crop_png_for_face(frame, win_face)
                best = rep_best.get(member_id)
                if best is None or cand_q > best[0]:
                    rep_best[member_id] = (cand_q, crop_png)
                # C안 템플릿 후보 풀: 같은 확실-매칭 검출을 (품질, 임베딩, crop)로 적재.
                #   품질 상위 TEMPLATE_POOL_MAX 개만 보관(메모리 캡). 다양성·상한 선별은
                #   처리 말미 _accumulate_templates 가 기존 템플릿과 대조해 수행한다.
                if tmpl_accum_on:
                    pool = template_pool.setdefault(member_id, [])
                    pool.append((cand_q, win_emb, crop_png))
                    if len(pool) > tmpl_pool_max:
                        pool.sort(key=lambda c: -c[0])
                        del pool[tmpl_pool_max:]

        # discovery=True: 이 프레임의 미매칭 관측을 군집기에 공급(시간순 스트림).
        if discovery_on and clusterer is not None:
            clusterer.add_frame(float(t_sec), frame_idx, frame_obs)

    # ── 5. member별 집계 → 종합판정(§6.2 P4 동결) ────────────────────────────
    detections: dict[int, list[DetectionHit]] = {}
    summary: list[AttendanceCandidate] = []
    # member 순회는 정렬(결정성 — 같은 영상·갤러리 → 같은 순서).
    for member_id in sorted(aggs.keys()):
        agg = aggs[member_id]
        hits = agg.hits
        count = len(hits)
        scores = [h.score for h in hits]
        max_s = max(scores)
        avg_s = sum(scores) / count
        first_seen = min(h.t_sec for h in hits)
        last_seen = max(h.t_sec for h in hits)

        status = classify_member(
            count,
            max_s,
            max_margin_ok=agg.max_margin_ok,
            match_threshold=config.MATCH_THRESHOLD,
            auto_min_count=config.AUTO_MIN_COUNT,
        )

        # 3-bis. 잠정 인물 매칭 출석 pending 강제(R2A-8 — §4.6/§5.2-3bis):
        #   잠정 인물(is_provisional=1)의 cross-week 매칭은 종합판정이 auto 여도
        #   pending 으로 강등한다(영상 유래 갤러리 0.363 타인 오확정 차단 — §10-1
        #   타인분포 실측 전까지 사람 검수 강제). classify_member 순수성은 보존하고
        #   호출부에서 후처리 1줄로 강등한다. 정식 교인(provisional_ids 에 없음)은
        #   현행 auto/pending 그대로. provisional_ids 는 discovery=False 면 항상 비어
        #   있어 이 분기는 발화하지 않는다(회귀 보존).
        if status == "auto" and member_id in provisional_ids:
            status = "pending"

        detections[member_id] = hits
        summary.append(
            AttendanceCandidate(
                member_id=member_id,
                status=status,
                count=count,
                avg_score=float(avg_s),
                max_score=float(max_s),
                first_seen_sec=float(first_seen),
                last_seen_sec=float(last_seen),
            )
        )

    # unknown 만료 상한(공통) — expires_at = 처리시작 + UNKNOWN_RETENTION_DAYS.
    #   무기한 잔존 불가(D-13) — 미검수라도 상한 도달 시 자동파기된다(X-1 정합).
    expires_at = (
        started_dt + timedelta(days=config.UNKNOWN_RETENTION_DAYS)
    ).isoformat()

    if not discovery_on:
        # ── 6. 부작용(§7.1 — 현행 I5 경로, autocommit 순차 쓰기. **바이트 동일 회귀**) ──
        # [선삭제] 재처리 멱등(N-5): 집계 쓰기 前 이 service 의 unknowns 를 선삭제한다.
        #   repository 에 service 단위 unknowns 삭제 헬퍼가 없고 repository 수정은 금지이므로,
        #   processing 내부에서 conn 으로 직접 1줄 SQL 을 실행한다(파라미터 바인딩 — 인젝션 0).
        #   attendance 는 upsert_attendance 가 멱등(manual_* 보존)이라 선삭제 불필요.
        conn.execute("DELETE FROM unknowns WHERE service_id = ?", (service_id,))

        # 출석 집계 멱등 upsert(manual_* 검수 결과는 repository 가 보존).
        for cand in summary:
            repo.upsert_attendance(
                conn,
                service_id,
                cand.member_id,
                cand.status,
                cand.count,
                cand.avg_score,
                cand.max_score,
                cand.first_seen_sec,
                cand.last_seen_sec,
            )

        # unknown 저장(암호문 — 평문 미노출 D-13).
        unknowns_result: list[UnknownCandidate] = []
        for best_guess, best_score, seen_sec, crop_enc, emb_enc in pending_unknowns:
            repo.add_unknown(
                conn,
                service_id,
                crop_enc,
                emb_enc,
                best_guess,
                best_score,
                seen_sec,
                expires_at,
            )
            # 결과에는 비식별 요약만(D-13 — 평문 crop/emb 미노출, 암호문도 미노출).
            unknowns_result.append(
                UnknownCandidate(
                    best_guess_member_id=best_guess,
                    best_score=float(best_score) if best_score is not None else float("-inf"),
                    seen_sec=float(seen_sec),
                )
            )

        # 처리 완료 표시(A-1).
        repo.set_service_status(conn, service_id, "done")

        # [audit 미호출 근거]: §4.2 action 열거(ACTIONS)에 '처리(process)'는 없다 —
        #   처리 자체는 감사 대상이 아니다(감사 대상 = 등록·철회·삭제·검수·내보내기·
        #   키관리·자동파기). action 열거에 없는 값으로 audit.log 를 부르면 거부(ValueError)
        #   되므로, 처리 단계에서 audit.log 를 호출하지 않는다. 영상 자동파기(D-14)는 I5 가
        #   아니라 검수완료 후 배치(run.py 기동 스윕·I6)의 책임이다 — I5 는 영상을 파기하지
        #   않는다(§7.3). audit 는 시그니처 계약 유지를 위해 주입만 받고 사용하지 않는다.
        _ = audit  # 계약상 주입(미사용 — 위 근거).

        return ProcessResult(
            detections=detections,
            unknowns=unknowns_result,
            summary=summary,
        )

    # ════════════════════════════════════════════════════════════════════════
    # discovery=True 경로 — 군집 finalize + 단일 BEGIN IMMEDIATE 부작용(§5.2-4/5)
    # ════════════════════════════════════════════════════════════════════════
    # ── 4. finalize: 승격 군집 + unknown 방출(군집 미달·게이트·마진·eviction) ──
    promoted, cluster_unknowns = clusterer.finalize()  # cluster_id 오름차순(결정성)

    # 군집 unknown 방출분을 암호화해 pending_unknowns 에 합류(평문은 즉시 폐기 — D-13).
    #   FaceObservation 의 crop_png(메모리 PNG)·embedding(평문)을 여기서 암호화한다.
    for obs in cluster_unknowns:
        crop_enc = crypto.encrypt_image(obs.crop_png, _DTYPE_CROP)
        emb_enc = crypto.encrypt_embedding(obs.embedding)
        pending_unknowns.append(
            (
                None,                       # best_guess — 군집 미매칭분(빈/미상)
                None,                       # best_score 미상
                float(obs.t_sec),
                crop_enc,
                emb_enc,
            )
        )

    # ── 부작용 단일 BEGIN IMMEDIATE(§5.2-5) — 인물 창설·생체·창설 출석 원자성 ──
    #   conn 은 autocommit(isolation_level=None) 이라 수동 BEGIN/COMMIT 으로 감싼다.
    conn.execute("BEGIN IMMEDIATE")
    try:
        # ⓪ tx 진입 직후 member 존재검증 1회(R2A-10): 이 회차 매칭 summary 의 member 가
        #    처리 중 다른 세션에서 삭제(optout)됐을 수 있다 — 부재 member 의 출석 후보를
        #    unknown 으로 강등(제외)해 FK 위반·전체 롤백을 회피한다. BEGIN IMMEDIATE
        #    write-lock 단일성상 tx 내 member 집합은 고정 — 매 upsert 직전 반복 검증 불요.
        matched_ids = [c.member_id for c in summary]
        present_ids: set[int] = set()
        if matched_ids:
            placeholders = ",".join("?" for _ in matched_ids)
            rows = conn.execute(
                f"SELECT id FROM members WHERE id IN ({placeholders})", matched_ids
            ).fetchall()
            present_ids = {int(r[0]) for r in rows}
        # 부재 member 의 출석 후보는 제외(유령 히트 흡수 — A4 stale 정직 기록).
        effective_summary = [c for c in summary if c.member_id in present_ids]

        # ① unknowns 선삭제(N-5).
        conn.execute("DELETE FROM unknowns WHERE service_id = ?", (service_id,))

        # ② attendance upsert 전건(잠정 매칭은 3-bis 로 이미 pending 강제됨).
        for cand in effective_summary:
            repo.upsert_attendance(
                conn,
                service_id,
                cand.member_id,
                cand.status,
                cand.count,
                cand.avg_score,
                cand.max_score,
                cand.first_seen_sec,
                cand.last_seen_sec,
            )

        # ③ touch_person_seen — 매칭된 **잠정 인물**의 last_seen 갱신(cross-week 유일
        #    쓰기 — 생체·대표 불변). prod 보존상한 연장은 §6.2 정책(rolling — 활동
        #    인물 유지·휴면 인물 소멸): new_expires_at = 처리시작 + PROVISIONAL_RETENTION_DAYS.
        #    dev(CONSENT_ENFORCEMENT=False)는 None(무기한 — 상한 미설정).
        consent_enforce = bool(getattr(config, "CONSENT_ENFORCEMENT", False))
        seen_date = service.date if getattr(service, "date", None) else started_iso[:10]
        new_expires = None
        if consent_enforce:
            prov_days = getattr(config, "PROVISIONAL_RETENTION_DAYS", 90)
            new_expires = (started_dt + timedelta(days=prov_days)).isoformat()
        for cand in effective_summary:
            if cand.member_id in provisional_ids:
                repo.touch_person_seen(
                    conn, cand.member_id, seen_date, new_expires_at=new_expires
                )

        # ④ 인물 창설 전건(cluster_id 오름차순 — promoted 는 이미 결정적 정렬).
        #    create_provisional_person → exemplar 암호화 add_person_face(대표 1건) →
        #    set_representative_face → 창설 출석 upsert(status='auto' — 자기 영상 군집,
        #    타인 오확정 위험 0). 평문 crop/emb 는 암호화 직후 폐기(D-13).
        new_persons: list[NewPersonSummary] = []
        prov_expires = new_expires  # prod 면 상한 동반(create_provisional_person 게이트)
        for cluster in promoted:
            new_member_id = repo.create_provisional_person(
                conn,
                label="",                       # id 확정 후 "미확인-NNNN" 자동 라벨
                created_from_service_id=service_id,
                first_seen_date=seen_date,
                provisional_expires_at=prov_expires,
            )
            rep_face_id = None
            for ex in cluster.exemplars:
                vec_enc = crypto.encrypt_embedding(ex.embedding)
                crop_enc = crypto.encrypt_image(ex.crop_png, _DTYPE_CROP)
                is_rep = 1 if ex is cluster.representative else 0
                face_id = repo.add_person_face(
                    conn,
                    new_member_id,
                    vec_enc,
                    crop_enc,
                    engine_id,
                    float(ex.quality),
                    service_id,
                    float(ex.t_sec),
                    is_representative=is_rep,
                )
                if is_rep:
                    rep_face_id = face_id
            # 대표를 원자 확정(창설 시 — §5.5.1 r3: 창설/병합/분리에서만 호출).
            if rep_face_id is not None:
                repo.set_representative_face(conn, new_member_id, rep_face_id)

            # 창설 출석 status (CCP-1 보수모드 게이트 — config.CREATION_AUTO_GATE_ENABLED):
            #   보수모드(True·검증기간 기본)면 창설을 **pending**(검수대기)으로 둔다 —
            #   무게이트 창설-auto(REVIEW C-1: 거짓 출석 자동 증식·dedup 붕괴)를 제거하고
            #   교역자 1회 확인으로 회수(과소계상 방지·거짓 출석 0). False=레거시 auto(자기
            #   영상 군집 동어반복 — discovery 회귀 byte-identical). 생체·벡터는 무변경(ADD-only).
            #   점수는 군집 링크 통계가 없으므로(ClusterResult 미노출) 대표 quality 를
            #   비식별 요약값으로 둔다(max/avg 동일 — 출석 점수는 군집 결속의 대용지표).
            founding_status = (
                "pending"
                if getattr(config, "CREATION_AUTO_GATE_ENABLED", False)
                else "auto"
            )
            rep_q = float(cluster.representative.quality)
            repo.upsert_attendance(
                conn,
                service_id,
                new_member_id,
                founding_status,
                int(cluster.count),
                rep_q,
                rep_q,
                float(cluster.first_seen_sec),
                float(cluster.last_seen_sec),
            )
            new_persons.append(
                NewPersonSummary(
                    member_id=new_member_id,
                    label=f"미확인-{new_member_id:04d}",
                    detection_count=int(cluster.count),
                    first_seen_sec=float(cluster.first_seen_sec),
                    last_seen_sec=float(cluster.last_seen_sec),
                    exemplar_count=len(cluster.exemplars),
                    rep_quality=rep_q,
                )
            )

        # ⑤ unknown 저장(암호문 — 평문 미노출 D-13).
        unknowns_result = []
        for best_guess, best_score, seen_sec, crop_enc, emb_enc in pending_unknowns:
            repo.add_unknown(
                conn,
                service_id,
                crop_enc,
                emb_enc,
                best_guess,
                best_score,
                seen_sec,
                expires_at,
            )
            unknowns_result.append(
                UnknownCandidate(
                    best_guess_member_id=best_guess,
                    best_score=float(best_score) if best_score is not None else float("-inf"),
                    seen_sec=float(seen_sec),
                )
            )

        # ⑥ audit 'person_create' 회차 요약 1행(target=None·비식별 detail — D-15).
        #    창설이 0건이어도 기록할지: 회차 요약은 창설 사실이 있을 때만 남긴다(0건은
        #    생체 신규 창설이 없으므로 감사 대상 아님 — ACTIONS 'process' 부재 정신).
        if new_persons:
            audit.log(
                "person_create",
                None,
                detail=f"service={service_id} persons={len(new_persons)}",
                conn=conn,
            )

        # ⑦ status='done'.
        repo.set_service_status(conn, service_id, "done")

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # ── 8. 대표 사진 자동 개선(D-19) — 확실 매칭 + 품질 히스테리시스, **사진만** ──
    #   본 tx(창설) 밖 별도 소형 tx: 기존 잠정 인물의 대표 행 crop_enc/quality 만
    #   제자리 교체(벡터·행 수 불변 — r4 봉합 'drift 0' 보존). 실패해도 처리 결과는
    #   이미 확정(개선은 보조 경로 — 예외는 전파해 운영자에게 보이되 출석은 무손상).
    rep_photo_updates = _apply_rep_photo_updates(
        conn, repo=repo, crypto=crypto, audit=audit,
        rep_best=rep_best, rep_qualify_count=rep_qualify_count,
        provisional_ids=provisional_ids, config=config,
    )

    # ── 8-bis. 다지점 다중 템플릿 누적(C안) — 확실 재매칭의 새 각도·상황을 **새 템플릿
    #   행으로 추가**(ADD-only — 기존 vector_enc 불변). 별도 소형 tx. 잠정 인물 전용
    #   (정식은 add_person_face 가 구조적 거부 → R3 GT 격리). 실패해도 핵심 처리 무손상.
    templates_added = _accumulate_templates(
        conn, repo=repo, crypto=crypto, audit=audit, engine=engine,
        service_id=service_id, template_pool=template_pool,
        rep_qualify_count=rep_qualify_count, provisional_ids=provisional_ids,
        config=config,
    )

    # ── 9. 미식별 포함 추정 총원(카운트 전용 — 운영자 결정 ①(iii)) ──────────────
    #   완화 군집으로 '구별되는 사람 수'만 추정해 services 스칼라 2컬럼에 기록한다.
    #   인물 카드·생체 저장 0(estimate 모듈은 DB 무접촉 — 저장은 여기서 스칼라만).
    #   **보조 지표 강등(적대검토 B/C-M1)**: 추정은 영상 2차 패스라 실패(코덱·파일
    #   소실)가 가능한데, 핵심 처리(출석·창설)는 이미 COMMIT 됐다. 추정 실패가 "처리
    #   실패"로 전파돼 운영자를 오인시키지 않도록 try 로 감싸 None 으로 강등한다.
    estimated_persons = None
    if getattr(config, "COUNT_ESTIMATE_ENABLED", False):
        try:
            from app.services.estimate import estimate_distinct_persons

            est = estimate_distinct_persons(
                service.video_path, engine=engine, config=config
            )
            repo.set_service_estimate(
                conn, service_id, est.estimated_persons, datetime.now().isoformat()
            )
            estimated_persons = est.estimated_persons
        except Exception:
            estimated_persons = None  # 추정 미산정(보조 지표 — 핵심 결과는 무손상)

    return ProcessResult(
        detections=detections,
        unknowns=unknowns_result,
        summary=summary,
        new_persons=tuple(new_persons),
        provisional_created=len(new_persons),
        estimated_persons=estimated_persons,
        rep_photo_updates=rep_photo_updates,
        templates_added=templates_added,
    )


def _select_templates_to_add(
    existing_embs, candidates, *, engine, diversity_max, quality_floor,
    per_service_cap, total_cap,
):
    """C안 — 추가할 다지점 템플릿을 결정적으로 선별한다(순수 함수 — 단위 검증 가능).

    Args:
        existing_embs: 기존 템플릿 임베딩(복호 평문) 리스트.
        candidates: (품질, 임베딩, crop_png) 후보 리스트.
        engine: FaceEngine(compare — 다양성 측정).
        diversity_max: 기존·기채택 템플릿과 이보다 유사하면 추가 안 함(중복 각도 차단).
        quality_floor: 품질 하한(저품질 오염 차단).
        per_service_cap: 이번 회차 인당 최대 추가 수.
        total_cap: 인당 총 템플릿 상한(기존 포함).

    Returns:
        추가할 (품질, 임베딩, crop_png) 리스트(품질 내림차순·다양성 통과분).
    """
    selected: list = []
    accepted = list(existing_embs)  # 기존 + 이번에 채택한 것 누적(다양성 기준)
    for q, emb, crop in sorted(candidates, key=lambda c: -c[0]):  # 품질 desc
        if len(selected) >= per_service_cap:
            break
        if len(accepted) >= total_cap:
            break
        if q < quality_floor:
            continue
        max_sim = max((engine.compare(emb, e) for e in accepted), default=float("-inf"))
        if max_sim < diversity_max:  # 새 각도·상황(충분히 다름)만 추가
            selected.append((q, emb, crop))
            accepted.append(emb)
    return selected


def _accumulate_templates(
    conn,
    *,
    repo,
    crypto,
    audit,
    engine,
    service_id,
    template_pool: dict,
    rep_qualify_count: dict,
    provisional_ids: set,
    config,
) -> int:
    """C안 — 잠정 인물에 다지점 다중 템플릿을 **추가**한다(ADD-only·단일 소형 tx).

    추가 조건(③ 거짓확정 0 게이트):
      ① 잠정 인물이며 이번 회차 **자격 히트**(PB-4 승자·score≥TEMPLATE_ADD_MIN_SCORE·
         margin_ok) 수 ≥ AUTO_MIN_COUNT — 확실 재매칭만(rep_qualify_count 재사용).
      ② 후보 품질 ≥ TEMPLATE_ADD_MIN_QUALITY, 기존 템플릿과 다양성(<EXEMPLAR_DIVERSITY_MAX).
      ③ 인당 회차 추가 ≤ TEMPLATE_ADD_PER_SERVICE_MAX, 총 ≤ MULTI_TEMPLATE_MAX.
    기존 vector_enc 는 절대 수정 안 함 — add_person_face 로 **새 행만** 삽입(불변·drift 0).
    정식 교인은 add_person_face 가 PermissionError 로 거부(R3 GT 격리). 잠정 매칭은 항상
    pending 강제라 템플릿이 늘어도 AUTO 거짓확정 0.
    """
    if not bool(getattr(config, "TEMPLATE_ACCUMULATE_ENABLED", False)):
        return 0
    min_count = int(getattr(config, "AUTO_MIN_COUNT", 3))
    diversity_max = float(getattr(config, "EXEMPLAR_DIVERSITY_MAX", 0.80))
    quality_floor = float(getattr(config, "TEMPLATE_ADD_MIN_QUALITY", 0.4))
    per_service_cap = int(getattr(config, "TEMPLATE_ADD_PER_SERVICE_MAX", 3))
    total_cap = int(getattr(config, "MULTI_TEMPLATE_MAX", 12))
    engine_id = getattr(engine, "engine_id", "opencv_sface")

    targets = sorted(
        m for m in template_pool
        if m in provisional_ids and rep_qualify_count.get(m, 0) >= min_count
    )
    if not targets:
        return 0

    added_total = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for member_id in targets:
            existing = repo.list_person_faces(conn, member_id)
            if existing is None:
                continue
            existing_embs = [crypto.decrypt_embedding(bytes(f.vector_enc)) for f in existing]
            to_add = _select_templates_to_add(
                existing_embs, template_pool[member_id], engine=engine,
                diversity_max=diversity_max, quality_floor=quality_floor,
                per_service_cap=per_service_cap, total_cap=total_cap,
            )
            for q, emb, crop_png in to_add:
                repo.add_person_face(
                    conn, member_id,
                    crypto.encrypt_embedding(emb),
                    crypto.encrypt_image(crop_png, _DTYPE_CROP),
                    engine_id, float(q), service_id, None,
                    is_representative=0,           # 대표 교대 없음(D-19 별도 경로)
                )
            if to_add:
                audit.log(
                    "person_template_add", member_id,
                    detail=f"+{len(to_add)} templates", user="system", conn=conn,
                )
                added_total += len(to_add)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return added_total


def _apply_rep_photo_updates(
    conn,
    *,
    repo,
    crypto,
    audit,
    rep_best: dict[int, tuple[float, bytes]],
    rep_qualify_count: dict[int, int],
    provisional_ids: set[int],
    config,
) -> int:
    """D-19 — 잠정 인물 대표 **사진** 자동 개선(벡터·행 수 불변, 단일 소형 tx).

    교체 조건(전부 충족 — '같은 사람이 확실한 경우'의 코드화):
      ① 잠정 인물이며 **자격 히트**(PB-4 프레임 승자 · score ≥ REP_UPDATE_MIN_SCORE
         · margin_ok) 수 ≥ AUTO_MIN_COUNT — 0.30 약매칭/모호 검출은 세지 않는다
         (적대검토 B-H1: cand.count 는 0.30+ 히트 집계라 '확실 매칭 3회'를 보장 못 함).
      ② 후보 crop 품질(§4.5) ≥ 현 대표 quality + REP_UPDATE_MIN_GAIN(왕복 교체 차단)
    rep_best 자체가 이미 '프레임 승자 + 확실 매칭 + margin_ok'만 담으므로(채집 단계
    필터), 여기서는 자격 히트 수와 품질 히스테리시스만 본다.
    반영 = update_person_face_crop(crop_enc·quality 만) + audit 'person_rep_update'
    (가명 target·품질 구→신 detail — D-15). 매칭 갤러리(vector_enc)는 불변(drift 0).
    """
    min_gain = float(getattr(config, "REP_UPDATE_MIN_GAIN", 0.05))
    min_count = int(getattr(config, "AUTO_MIN_COUNT", 3))

    candidates: list[tuple[int, float, bytes]] = []
    for member_id, (q_new, crop_png) in rep_best.items():
        if (
            member_id in provisional_ids
            and rep_qualify_count.get(member_id, 0) >= min_count
        ):
            candidates.append((member_id, q_new, crop_png))
    if not candidates:
        return 0

    updated = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for member_id, q_new, crop_png in sorted(candidates):  # id 오름차순(결정성)
            rep = repo.get_representative_face(conn, member_id)
            if rep is None:
                continue  # 휴면(생체 파기) 등 — 개선 대상 아님
            q_old = float(rep.quality) if rep.quality is not None else 0.0
            if q_new < q_old + min_gain:
                continue  # 히스테리시스 미달 — 교체 안 함
            crop_enc = crypto.encrypt_image(crop_png, _DTYPE_CROP)
            repo.update_person_face_crop(
                conn, rep.id, crop_enc=crop_enc, quality=float(q_new)
            )
            audit.log(
                "person_rep_update",
                member_id,
                detail=f"q {q_old:.3f}->{q_new:.3f}",
                user="system",
                conn=conn,
            )
            updated += 1
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return updated


# ═════════════════════════════════════════════════════════════════════════════
# 내부 — 얼굴 crop 추출·암호화(D-13 비영속: 평문 디스크 저장·외부전송 0)
# ═════════════════════════════════════════════════════════════════════════════
def _crop_bgr_for_face(frame_bgr: np.ndarray, face) -> np.ndarray:
    """검출 얼굴 영역을 프레임 경계 클리핑해 BGR ndarray(평문, 메모리)로 잘라낸다.

    bbox(x,y,w,h)가 프레임 밖으로 약간 넘칠 수 있으므로(YuNet 좌표) 0~프레임크기로
    안전 클리핑한다. 빈 crop(좌표 이상) 은 최소 1px 로 보정한다(imencode 실패 방지).
    **이 평문 crop 은 호출자 메모리에만 존재한다**(디스크·전송 0 — D-13).
    """
    h, w = frame_bgr.shape[:2]
    x0 = max(0, int(face.x))
    y0 = max(0, int(face.y))
    x1 = min(w, int(face.x) + int(face.w))
    y1 = min(h, int(face.y) + int(face.h))
    if x1 <= x0:
        x1 = min(w, x0 + 1)
    if y1 <= y0:
        y1 = min(h, y0 + 1)
    return frame_bgr[y0:y1, x0:x1]


def _crop_png_for_face(frame_bgr: np.ndarray, face) -> bytes:
    """검출 얼굴 영역을 메모리 PNG bytes(평문)로 인코딩한다(D-13 비영속).

    군집 입력(FaceObservation.crop_png)·unknown 저장 양쪽의 단일 출처다. 평문 PNG 는
    호출자 메모리에만 존재하고 암호화 직후 폐기된다(파일 I/O·임시파일 0).
    인코딩 실패(드묾) 시 1x1 검정 PNG 로 대체해 항상 bytes 를 반환한다.
    """
    crop_bgr = _crop_bgr_for_face(frame_bgr, face)
    ok, buf = cv2.imencode(".png", crop_bgr)
    if not ok:
        ok, buf = cv2.imencode(".png", np.zeros((1, 1, 3), dtype=np.uint8))
    return bytes(buf.tobytes())


def _encrypt_face_crop(frame_bgr: np.ndarray, face, crypto) -> bytes:
    """검출 얼굴 영역을 PNG 인코딩 → crypto 로 암호화한 crop_enc BLOB 을 반환한다.

    **D-13 비영속**: crop 평문(bgr ndarray·PNG bytes)은 메모리 지역변수로만 존재하고
    디스크 저장·외부 전송 0 — 메모리 PNG bytes 를 만들어 즉시 encrypt_image(.., 0x03)로
    암호화하고 평문은 폐기된다. crop 추출·PNG 인코딩은 _crop_png_for_face 가 단일 출처다.

    Args:
        frame_bgr: 원본 프레임(BGR ndarray).
        face: Face(x,y,w,h — 검출 bbox).
        crypto: security.crypto.Crypto.

    Returns:
        암호화된 crop BLOB(bytes) — 정상 경로에서 항상 반환.
    """
    crop_png = _crop_png_for_face(frame_bgr, face)
    # 메모리 PNG bytes → 암호화(DTYPE_CROP=0x03). 평문 디스크 경유 0(D-13).
    return crypto.encrypt_image(crop_png, _DTYPE_CROP)
