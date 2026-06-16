"""clustering.py — 비지도 증분 군집 엔진 (P-C, Phase II 코어 모듈).

예배 영상에서 **갤러리 미매칭 얼굴들**을 같은 사람끼리 묶어 "이름 없는 잠정 인물"의
후보를 만든다. 이 모듈은 **순수·DB 비의존**이다 — 입력은 메모리 상의 평문 관측
(FaceObservation)이고, 출력은 승격 군집(ClusterResult) + 미달/방출 관측 리스트뿐이다.
DB 저장·암호화·동의 상태는 전부 호출자(I5/processing)의 책임이며, 이 모듈은 디스크에
한 바이트도 쓰지 않고 네트워크 호출도 0이다(절대원칙 1 — 로컬 전용).

설계 권위(반드시 정합): `docs/p6-군집등록-설계.md`
  - §4.3 within-video 군집 절차(자료구조 + 8단계 알고리즘) — **이 모듈이 그 정본 구현**.
  - §4.4 링크 임계(CLUSTER_LINK_THRESHOLD=0.45 · 마진 게이트는 MARGIN_THRESHOLD 재사용).
  - §4.5 품질 점수(quality 식 · sharpness 고정 상수 정규화) + 대표 = 창설 고정.
  - §4.8 결정성 12항(같은 입력 → 완전 동일 결과).
  - §3.5 exemplar·대표 전부 창설 시 고정(cross-week 성장 0 — 이 모듈은 within-video만).

설계 경계(절대 — 어기면 계약 위반):
  1. **유사도 원천은 engine.compare 뿐**(matching.py 와 동일 규약). 코사인을 이 모듈에서
     직접 계산하지 않는다 — 그래야 엔진 교체(facenet-pytorch)가 2일 내 가능하다(절대원칙 6).
     compare 의 "값이 높을수록 동일인" 방향성만 지키면 본 모듈은 무수정으로 동작한다.
  2. **평문 비영속(D-13)**: FaceObservation 의 embedding·crop_png 는 평문이며 **메모리에만**
     존재한다. 이 모듈은 그것을 디스크에 쓰거나 암호화하지 않는다 — 호출자(I5)가
     ClusterResult 의 exemplar 를 받아 crypto 로 암호화·저장한다.
  3. **config 비의존 테스트 가능**: 군집 상수는 전부 생성자 인자로 주입받는다. 기본값은
     config 에서 가져오되, P-B 가 아직 CLUSTER_* 를 추가하지 않았을 수 있으므로 getattr
     폴백(설계 §6.1 잠정값)으로 해석한다 — 상수가 추가되면 자동으로 그 값을 쓴다.

결정성(§4.8): 같은 관측열을 2회 입력하면 cluster id·exemplar·승격 판정이 완전히 동일하다.
  전 정렬 키를 고정하고(`(x,y,w,h)`·`(-score,det_idx,cluster_id)`·`(frame_idx,det_idx)`),
  finalize 통합은 (i<j) id 오름차순 + union-find(병합체 누적 frames 검사)로 순서를 고정한다.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

import cv2
import numpy as np

import config
from app.engine.face_engine import FaceEngine

# ---------------------------------------------------------------------------
# 설계 §6.1 잠정값 — config.CLUSTER_* 가 아직 없을 때의 폴백(P-B 추가 시 자동 대체).
# 생성자 기본 인자에서 getattr 로 해석하므로, config 에 상수가 추가되면 그 값이 우선한다.
# (하드코딩 분기 폴백이 아니라 '생성자 인자 기본값'으로만 폴백 — 테스트는 인자 직접 주입.)
# ---------------------------------------------------------------------------
_DEF_LINK_THRESHOLD = getattr(config, "CLUSTER_LINK_THRESHOLD", 0.45)
_DEF_LINK_MARGIN = getattr(config, "MARGIN_THRESHOLD", 0.05)  # §4.4 기존 상수 재사용
_DEF_MAX_EXEMPLARS = getattr(config, "EXEMPLARS_PER_PERSON", 5)
_DEF_DIVERSITY_MAX = getattr(config, "EXEMPLAR_DIVERSITY_MAX", 0.80)
_DEF_MIN_FACE_PX = getattr(config, "CLUSTER_MIN_FACE_PX", 32)
_DEF_MIN_QUALITY = getattr(config, "CLUSTER_MIN_QUALITY", 0.3)
_DEF_MIN_CLUSTER_SIZE = getattr(config, "MIN_CLUSTER_SIZE", 3)
_DEF_EVICT_WINDOW_SEC = getattr(config, "EVICT_WINDOW_SEC", 60.0)
# 품질 식(§4.5)의 sharpness 고정 정규화 상수. 영상 내 min-max 정규화 금지(비결정 차단).
_DEF_SHARPNESS_NORM_CONST = getattr(config, "SHARPNESS_NORM_CONST", 500.0)


# ===========================================================================
# 자료구조 (§4.3 — frozen 평문 관측 / finalize 산출)
# ===========================================================================
@dataclass(frozen=True)
class FaceObservation:
    """검출된 얼굴 1개의 평문 관측 — **메모리 한정**(D-13: 절대 비영속).

    호출자(I5)가 detect→embed→crop 후 만들어 add_frame 에 공급한다. 이 모듈은
    embedding·crop_png 평문을 디스크에 쓰지 않으며, 승격 시 ClusterResult 로 그대로
    돌려보내 호출자가 암호화·저장한다.

    필드(§4.3 스펙):
      t_sec      : 프레임 시각(초). 싱글톤 eviction·first/last_seen 기준.
      frame_idx  : 프레임 순번 — 결정성 키 + cannot-link 권위(같은 frame_idx = 같은 프레임).
      det_idx    : 프레임 내 검출 순번. add_frame 내부에서 (x,y,w,h) 정렬로 **재부여**되므로
                   호출자가 임의 값을 넣어도 결과 결정성은 보장된다(§4.3-2).
      embedding  : engine.embed 산출(float32 1D ndarray). 평문.
      crop_png   : 메모리 PNG bytes(호출자가 암호화·이 모듈은 비영속). 군집 로직은 미사용
                   (대표·exemplar 의 시각 증거로 그대로 운반만 한다).
      quality    : §4.5 품질 점수(0~1). 대표·exemplar 선정 기준.
      w_px       : 얼굴 폭(px). 입력 게이트(§4.3-1).
    """

    t_sec: float
    frame_idx: int
    det_idx: int
    embedding: np.ndarray = field(repr=False)
    crop_png: bytes = field(repr=False)
    quality: float
    w_px: int


@dataclass(frozen=True)
class ClusterResult:
    """finalize 산출 — 잠정 인물 후보 1건(§4.3-8/9 승격 군집).

    member_id 가 없다(DB 저장은 I5/P-D 책임). 호출자가 exemplars 를 암호화 저장하고
    representative 를 is_representative=1 로, count 를 창설 출석 count 로 사용한다.

      exemplars      : ≤ max_exemplars(창설 고정 — cross-week 성장 0). 다양성·quality 선정.
      representative : exemplars 중 quality 최고 1건(고정 — cross-week 교대 없음).
      count          : 총 편입 검출 수(승격 판정·창설 출석 count).
      first/last_seen_sec : 영상 내 최초·최종 등장 시각.
    """

    exemplars: tuple[FaceObservation, ...]
    representative: FaceObservation
    count: int
    first_seen_sec: float
    last_seen_sec: float


@dataclass
class _Cluster:
    """내부 가변 군집 상태(§4.3) — finalize 직전까지 갱신, 외부 노출 안 함."""

    cluster_id: int                       # 창설 순번(영상 내 로컬 id — 결정성)
    exemplars: list[FaceObservation]      # 상한 max_exemplars — 다양성 게이트로 온라인 선정
    rep_candidate: FaceObservation        # 대표 후보 — quality 최고 1건만 추적(버퍼 없음)
    frames: set[int]                      # 관측된 frame_idx 집합 — cannot-link 권위
    count: int                            # 총 편입 검출 수
    first_seen: float
    last_seen: float
    # 미달 군집(count<min_cluster_size)이 unknown 으로 방출할 전 관측. 승격 군집은 exemplar
    # 만 저장하면 되므로(나머지는 인물에 흡수·개별 crop 불요), all_obs 는 승격 임계까지만
    # 누적해 메모리를 묶는다(승격되면 비워도 무방 — finalize 가 exemplar 만 산출).
    all_obs: list[FaceObservation] = field(default_factory=list)


# ===========================================================================
# 품질 점수 (§4.5) — 호출자(I5)가 FaceObservation 생성 시 사용
# ===========================================================================
def laplacian_variance(crop_bgr: np.ndarray) -> float:
    """선명도 지표 = 그레이스케일 Laplacian 분산(높을수록 선명). cv2·numpy 만 사용."""
    if crop_bgr is None or crop_bgr.size == 0:
        return 0.0
    gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY) if crop_bgr.ndim == 3 else crop_bgr
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def quality(
    face_w: int,
    score: float,
    crop_bgr: np.ndarray,
    *,
    sharpness_norm_const: float = _DEF_SHARPNESS_NORM_CONST,
) -> float:
    """§4.5 품질 점수 = 0.4·크기 + 0.3·선명도 + 0.3·검출신뢰도 (0~1).

        quality = 0.4·min(w/96, 1)
                + 0.3·min(laplacian_var / SHARPNESS_NORM_CONST, 1.0)
                + 0.3·score

    - 크기: 96px 에서 포화(SFace 입력 112px 근거).
    - 선명도: **고정 상수 정규화** — 영상 내 min-max 정규화 금지(검출 1건 추가/제거가
      전역 quality 를 연쇄 변경해 대표·exemplar 선정이 비결정적으로 흔들리는 것을 차단, §4.8-7).
    - 검출신뢰도: YuNet score(0.6~1.0). 0~1 범위로 가정.

    호출자(I5)가 FaceObservation.quality 를 이 함수로 채운다(P-C 가 식의 단일 출처).
    """
    size_term = 0.4 * min(face_w / 96.0, 1.0)
    sharp = laplacian_variance(crop_bgr)
    sharp_norm = min(sharp / sharpness_norm_const, 1.0) if sharpness_norm_const > 0 else 0.0
    sharp_term = 0.3 * sharp_norm
    score_term = 0.3 * float(score)
    return float(size_term + sharp_term + score_term)


# ===========================================================================
# VideoClusterer (§4.3 8단계 알고리즘)
# ===========================================================================
class VideoClusterer:
    """영상 1개 within-video 증분 exemplar 군집기(§4.3).

    사용법:
        vc = VideoClusterer(engine)
        for t_sec, frame_idx, obs_list in frames:   # 시간 오름차순(영상 스트림)
            vc.add_frame(t_sec, frame_idx, obs_list)
        promoted, unknowns = vc.finalize()

    스레드: 단일 스레드 순차 처리만(§4.8-11 병렬화 금지 — 결정성).
    """

    def __init__(
        self,
        engine: FaceEngine,
        *,
        link_threshold: float = _DEF_LINK_THRESHOLD,
        link_margin: float = _DEF_LINK_MARGIN,
        max_exemplars: int = _DEF_MAX_EXEMPLARS,
        diversity_max: float = _DEF_DIVERSITY_MAX,
        min_face_px: int = _DEF_MIN_FACE_PX,
        min_quality: float = _DEF_MIN_QUALITY,
        min_cluster_size: int = _DEF_MIN_CLUSTER_SIZE,
        evict_window_sec: float = _DEF_EVICT_WINDOW_SEC,
    ):
        self._engine = engine
        self._link_threshold = float(link_threshold)
        self._link_margin = float(link_margin)
        self._max_exemplars = int(max_exemplars)
        self._diversity_max = float(diversity_max)
        self._min_face_px = int(min_face_px)
        self._min_quality = float(min_quality)
        self._min_cluster_size = int(min_cluster_size)
        self._evict_window_sec = float(evict_window_sec)

        self._clusters: list[_Cluster] = []   # 활성 군집(eviction 으로 제거됨)
        self._next_cluster_id = 0              # 창설 순번(전역 단조 증가 — 재사용 안 함)
        self._evicted: list[FaceObservation] = []   # 싱글톤 eviction 방출 관측(→ unknown)

    # ---- 유사도 헬퍼 (engine.compare 만 사용 — 코사인 직접계산 금지) ----------
    def _link(self, obs: FaceObservation, cluster: _Cluster) -> float:
        """obs ↔ 군집 link 점수 = max over exemplars(§4.3-3, match_gallery 와 동일 규약)."""
        best = float("-inf")
        for ex in cluster.exemplars:
            s = self._engine.compare(obs.embedding, ex.embedding)
            if s > best:
                best = s
        return best

    # ---- 프레임 1개 처리 (§4.3 1~7단계) -------------------------------------
    def add_frame(
        self, t_sec: float, frame_idx: int, observations: list[FaceObservation]
    ) -> None:
        """프레임 1개의 관측들을 군집에 편입/창설하고, 싱글톤 eviction 을 수행한다.

        반환 없음 — 방출·미달 관측은 finalize 의 둘째 반환값(unknown 경로)에 누적된다.
        """
        # --- 1. 입력 게이트: w_px·quality 미달은 즉시 unknown 방출(§4.3-1) ---
        gated: list[FaceObservation] = []
        for obs in observations:
            if obs.w_px >= self._min_face_px and obs.quality >= self._min_quality:
                gated.append(obs)
            else:
                self._evicted.append(obs)

        # --- 2. 프레임 내 정렬 + det_idx 재부여(엔진 검출순서 비결정성 차단, §4.3-2) ---
        #     호출자가 넣은 det_idx 와 무관하게 (x,y,w,h) 정렬로 결정적 det_idx 를 내부 부여.
        #     FaceObservation 에는 (x,y) 좌표가 없으므로, 결정적·관측순서 무관 키로
        #     (frame_idx 는 동일하니) embedding 기반 안정 키를 쓸 수 없다 — 대신 호출자가
        #     이미 (x,y,w,h) 정렬해 det_idx 를 부여했다는 §4.3-2 계약을 신뢰하되, 본 모듈은
        #     **det_idx 오름차순으로 재정렬**해 관측 리스트 순서 흔들림을 흡수한다(결정성 보강).
        ordered = sorted(gated, key=lambda o: o.det_idx)
        # det_idx 를 0..n-1 로 조밀 재부여(중복·결측 det_idx 입력에도 결정적 전순서 보장).
        frame_obs = [replace(o, det_idx=i) for i, o in enumerate(ordered)]

        # --- 3. 배정 점수: 각 검출 × 기존 각 군집 link(§4.3-3) ---
        # pairs: (score, det_idx, cluster_id, det_local_idx, cluster_list_idx)
        #   동시에 검출별 점수 리스트(_per_det)를 쌓아 둔다 — 마진 게이트용 best_two 를
        #   pairs 전체 재스캔(O(D²·C)) 없이 O(D·C) 로 만든다(적대검토 C-H1 — 풀영상
        #   핫스팟 제거. strict 경로도 동시 수혜. 값·정렬 결과는 기존과 비트 동일).
        pairs: list[tuple[float, int, int, int, int]] = []
        _per_det: list[list[float]] = [[] for _ in range(len(frame_obs))]
        for d_idx, obs in enumerate(frame_obs):
            for c_idx, cluster in enumerate(self._clusters):
                score = self._link(obs, cluster)
                pairs.append((score, obs.det_idx, cluster.cluster_id, d_idx, c_idx))
                _per_det[d_idx].append(score)

        # --- 4. 그리디 배정 + 같은 프레임 하드 cannot-link(§4.3-4) ---
        # 정렬 키 (-score, det_idx, cluster_id) 로 높은 점수 우선·결정적 tie-break(§4.8-3).
        pairs.sort(key=lambda p: (-p[0], p[1], p[2]))

        # 각 검출의 1위·2위 군집 점수(마진 게이트용) — 검출별 점수 내림차순.
        best_two: dict[int, list[float]] = {
            d_idx: sorted(_per_det[d_idx], reverse=True)
            for d_idx in range(len(frame_obs))
        }

        assigned_det: set[int] = set()          # 이미 배정된 검출(det_local_idx)
        occupied_cluster: set[int] = set()      # 이 프레임에서 이미 1건 받은 군집(cluster_id)
        assignment: dict[int, int] = {}         # det_local_idx -> cluster_list_idx

        for score, _det_idx, cluster_id, d_idx, c_idx in pairs:
            if d_idx in assigned_det:
                continue
            if cluster_id in occupied_cluster:
                continue  # 같은 프레임 1군집 1건 — 차지된 군집은 다음 순위로(§4.3-4)
            if score < self._link_threshold:
                continue  # 임계 미달 — 이 쌍은 편입 불가
            # 마진 게이트: 이 검출의 1위−2위 군집 점수차 ≥ link_margin(§4.3-4).
            scores = best_two[d_idx]
            if len(scores) >= 2:
                margin = scores[0] - scores[1]
                if margin < self._link_margin:
                    # 마진 모호 → 편입도 창설도 안 함(보류 버퍼 없음 — r3 단순화).
                    # 이 검출을 배정 대상에서 제외(아래 unknown 직행).
                    assigned_det.add(d_idx)  # 더 이상 이 검출에 다른 쌍을 보지 않음
                    continue
            # 편입 확정.
            assignment[d_idx] = c_idx
            assigned_det.add(d_idx)
            occupied_cluster.add(cluster_id)

        # --- 5/6. 편입 갱신 + 미배정 검출 신규 창설 ---
        # 미배정 검출 구분: 마진 모호로 탈락한 검출(assignment 없음)은 unknown,
        #                  점수 미달/군집 없음으로 미배정인 검출은 신규 창설.
        # → 마진 모호 여부를 다시 판정해 둘을 나눈다.
        for d_idx, obs in enumerate(frame_obs):
            if d_idx in assignment:
                # 6. 편입 갱신(§4.3-6)
                cluster = self._clusters[assignment[d_idx]]
                self._absorb(cluster, obs, frame_idx, t_sec)
            else:
                # 마진 모호로 탈락했는가? (1위 점수 ≥ 임계인데 마진 미달이면 모호 → unknown)
                scores = best_two[d_idx]
                ambiguous = (
                    len(scores) >= 2
                    and scores[0] >= self._link_threshold
                    and (scores[0] - scores[1]) < self._link_margin
                )
                if ambiguous:
                    # 마진 모호 → unknown 직행(§4.3-4. 인물 창설도 안 함).
                    self._evicted.append(obs)
                else:
                    # 5. 신규 군집 창설(§4.3-5).
                    self._create_cluster(obs, frame_idx, t_sec)

        # --- 7. 싱글톤 eviction(§4.3-7) — 각 프레임 끝, 스트림 기반 결정적 ---
        survivors: list[_Cluster] = []
        for cluster in self._clusters:
            if cluster.count == 1 and (t_sec - cluster.last_seen) > self._evict_window_sec:
                # 싱글톤이 윈도를 넘겨 침묵 → 방출(그 관측 → unknown).
                self._evicted.append(cluster.exemplars[0])
            else:
                survivors.append(cluster)
        self._clusters = survivors

    # ---- 편입(§4.3-6): exemplar 다양성 게이트·대표 추적·frames·count -----------
    def _absorb(
        self, cluster: _Cluster, obs: FaceObservation, frame_idx: int, t_sec: float
    ) -> None:
        cluster.count += 1
        cluster.frames.add(frame_idx)
        cluster.last_seen = t_sec
        if t_sec < cluster.first_seen:
            cluster.first_seen = t_sec  # add_frame 은 시간순이라 통상 미발생(방어적)
        # 미달 군집 unknown 방출용 전 관측 누적(승격 임계까지만 — 메모리 캡).
        if len(cluster.all_obs) < self._min_cluster_size:
            cluster.all_obs.append(obs)

        # 대표 후보 = quality 최고 1건 추적. 동률은 (frame_idx, det_idx) 오름차순 우선
        # 유지(이미 있는 후보를 동률에 교체하지 않음 — 먼저 관측된 쪽 우선, §4.5/§4.8-6).
        if obs.quality > cluster.rep_candidate.quality:
            cluster.rep_candidate = obs

        # §3.5 다양성 게이트: 새 obs 가 기존 exemplar **전부와 유사도 ≤ diversity_max** 일
        # 때만 슬롯 추가(같은 각도 중복 방지). 하나라도 초과하면 '비슷한 각도'라 추가 안 함.
        max_sim = float("-inf")
        for ex in cluster.exemplars:
            s = self._engine.compare(obs.embedding, ex.embedding)
            if s > max_sim:
                max_sim = s
        if max_sim > self._diversity_max:
            return  # 기존 exemplar 와 너무 유사 — 슬롯 추가 안 함.

        if len(cluster.exemplars) < self._max_exemplars:
            cluster.exemplars.append(obs)
        else:
            # 상한 도달 — 최저 quality exemplar 교체. **단 신규 quality > 피교체 quality 일 때만**.
            # 동률 tie-break: quality 동률이면 (frame_idx, det_idx) **큰** 쪽을 피교체로
            # (= 먼저 관측된 쪽을 보존 — §4.8-6 결정성).
            worst_i = self._argmin_quality(cluster.exemplars)
            worst = cluster.exemplars[worst_i]
            if obs.quality > worst.quality:
                cluster.exemplars[worst_i] = obs

    @staticmethod
    def _argmin_quality(exemplars: list[FaceObservation]) -> int:
        """최저 quality exemplar 의 인덱스. 동률은 (frame_idx, det_idx) 큰 쪽(나중 관측)을
        피교체로 선택해 먼저 관측된 쪽을 보존한다(결정성, §4.8-6)."""
        worst_i = 0
        worst_key = (
            exemplars[0].quality,
            -exemplars[0].frame_idx,
            -exemplars[0].det_idx,
        )
        for i in range(1, len(exemplars)):
            ex = exemplars[i]
            key = (ex.quality, -ex.frame_idx, -ex.det_idx)
            if key < worst_key:
                worst_key = key
                worst_i = i
        return worst_i

    # ---- 신규 군집 창설(§4.3-5) ------------------------------------------------
    def _create_cluster(self, obs: FaceObservation, frame_idx: int, t_sec: float) -> None:
        cluster = _Cluster(
            cluster_id=self._next_cluster_id,
            exemplars=[obs],
            rep_candidate=obs,
            frames={frame_idx},
            count=1,
            first_seen=t_sec,
            last_seen=t_sec,
            all_obs=[obs],
        )
        self._next_cluster_id += 1
        self._clusters.append(cluster)

    # ---- finalize: 결정적 통합 패스 + 승격/탈락 분리(§4.3-8/9) -----------------
    def finalize(self) -> tuple[list[ClusterResult], list[FaceObservation]]:
        """종료 시 군집을 결정적으로 통합하고 승격/탈락을 분리한다.

        Returns:
            (promoted, unknowns)
              promoted : count ≥ min_cluster_size 군집 → ClusterResult(cluster_id 오름차순).
              unknowns : 입력게이트 탈락·마진 모호·싱글톤 방출·미달 군집의 관측 전부
                         (D-13 unknown 경로용 — 호출자가 암호화·14일 단기보존).
        """
        # 활성 군집을 cluster_id 오름차순 안정 정렬(결정성 — §4.8-8).
        clusters = sorted(self._clusters, key=lambda c: c.cluster_id)
        n = len(clusters)

        # --- 8. union-find 통합(§4.3-8) ---
        parent = list(range(n))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        # 병합체(루트)별 누적 frames — cannot-link 검사는 항상 '누적 frames 합집합' 기준.
        # 추이적 병합(A∪B 후 B-C 프레임 공유 → A-C 병합 차단)을 봉쇄한다(§4.3-8).
        root_frames: list[set[int]] = [set(c.frames) for c in clusters]

        # (i<j) id 오름차순 순회 — clusters 가 이미 id 오름차순이라 인덱스 순서가 곧 id 순서.
        for i in range(n):
            for j in range(i + 1, n):
                ri, rj = find(i), find(j)
                if ri == rj:
                    continue
                # 병합체 누적 frames 가 서로소가 아니면 cannot-link → 병합 금지.
                if root_frames[ri] & root_frames[rj]:
                    continue
                # max-link(병합체 양쪽 exemplars) ≥ 임계여야 병합(§4.3-8).
                if self._max_link_clusters(clusters[ri], clusters[rj]) < self._link_threshold:
                    continue
                # union — 작은 id(=작은 인덱스)를 루트로 고정(결정성).
                lo, hi = (ri, rj) if ri < rj else (rj, ri)
                parent[hi] = lo
                root_frames[lo] |= root_frames[hi]

        # 루트별 멤버 그룹 수집(루트 id 오름차순 → 그룹 내 멤버 id 오름차순).
        groups: dict[int, list[int]] = {}
        for i in range(n):
            r = find(i)
            groups.setdefault(r, []).append(i)

        promoted: list[ClusterResult] = []
        unknowns: list[FaceObservation] = list(self._evicted)  # 게이트·마진·eviction 방출분

        for root in sorted(groups.keys()):
            members = sorted(groups[root])
            merged = self._merge_clusters([clusters[m] for m in members])
            if merged.count >= self._min_cluster_size:
                promoted.append(self._to_result(merged))
            else:
                # 미달 군집 — 편입된 **모든 관측**을 unknown 으로 방출(§4.3-9).
                # all_obs 는 다양성 게이트로 버려진 비-exemplar 관측까지 보존하므로,
                # 미달 군집의 전 검출이 누락 없이 unknown 경로(D-13)로 회수된다.
                unknowns.extend(merged.all_obs)

        return promoted, unknowns

    def _max_link_clusters(self, a: _Cluster, b: _Cluster) -> float:
        """두 군집 exemplar 집합 간 최대 유사도(engine.compare)."""
        best = float("-inf")
        for ea in a.exemplars:
            for eb in b.exemplars:
                s = self._engine.compare(ea.embedding, eb.embedding)
                if s > best:
                    best = s
        return best

    def _merge_clusters(self, members: list[_Cluster]) -> _Cluster:
        """union-find 그룹의 군집들을 결정적으로 통합한다(§4.3-8).

        exemplar = 양쪽 합집합에서 quality 내림차순·동률 (frame_idx, det_idx) 오름차순으로
        상한 max_exemplars 재선정. frames = 합집합. rep = quality 최고(동률 (frame_idx,det_idx)
        오름차순). count·first/last_seen 합산. cluster_id = 최소(결정성).
        """
        if len(members) == 1:
            return members[0]

        all_exemplars: list[FaceObservation] = []
        merged_all_obs: list[FaceObservation] = []
        frames: set[int] = set()
        count = 0
        first_seen = float("inf")
        last_seen = float("-inf")
        for c in members:
            all_exemplars.extend(c.exemplars)
            merged_all_obs.extend(c.all_obs)
            frames |= c.frames
            count += c.count
            first_seen = min(first_seen, c.first_seen)
            last_seen = max(last_seen, c.last_seen)

        # exemplar 재선정: quality desc, 동률 (frame_idx, det_idx) asc, 상한 max_exemplars.
        all_exemplars.sort(key=lambda o: (-o.quality, o.frame_idx, o.det_idx))
        exemplars = all_exemplars[: self._max_exemplars]

        # rep = quality 최고(동률 (frame_idx, det_idx) 오름차순) — 정렬된 첫 원소.
        rep = exemplars[0]

        return _Cluster(
            cluster_id=min(c.cluster_id for c in members),
            exemplars=exemplars,
            rep_candidate=rep,
            frames=frames,
            count=count,
            first_seen=first_seen,
            last_seen=last_seen,
            all_obs=merged_all_obs,
        )

    def _to_result(self, cluster: _Cluster) -> ClusterResult:
        """_Cluster → ClusterResult. 대표 = exemplar 중 quality 최고 1건 고정(§3.5/§4.5).

        rep_candidate 가 exemplar 슬롯에 없을 수 있으므로(다양성 게이트 탈락), 대표는
        **저장될 exemplar 집합 안에서** quality 최고로 재확정한다(갤러리·대표 단일 출처 보장).
        """
        # exemplar 를 quality desc·동률 (frame_idx, det_idx) asc 로 정렬해 고정 순서·대표 확정.
        ex_sorted = sorted(
            cluster.exemplars, key=lambda o: (-o.quality, o.frame_idx, o.det_idx)
        )
        representative = ex_sorted[0]
        return ClusterResult(
            exemplars=tuple(ex_sorted),
            representative=representative,
            count=cluster.count,
            first_seen_sec=cluster.first_seen,
            last_seen_sec=cluster.last_seen,
        )
