"""estimate.py — 미식별 포함 추정 총원(카운트 전용 지표 — 운영자 결정 2026-06-12 ①(iii)).

영상에서 '구별되는 사람 수'만 추정한다. **식별이 아니라 집계다** — 완화 게이트
(≥ESTIMATE_MIN_FACE_PX·quality 0·마진 off·싱글톤 허용)의 군집 수를 세서 스칼라
1개를 돌려준다. 상한 분석(docs/phase7-실측-추적.md 보충 #2)의 실측 방법 그대로다.

경계(절대):
  - **DB 무접촉** — 이 모듈은 저장하지 않는다(저장은 호출자가 services 스칼라 컬럼에만).
  - **생체 비영속 강화** — FaceObservation.crop_png 를 빈 bytes 로 둔다(평문 crop 을
    아예 만들지 않음 — 추정에는 사진이 필요 없다). 임베딩은 메모리에서만 쓰고 버린다.
  - 인물 카드·잠정 인물 창설과 완전 분리 — strict 식별 경로(discovery)와 별도 트랙.

품질: 추정치는 link 임계에 민감하다(상한 분석: 0.40→299연 · 0.45→454연 · 0.50→786연).
운영 보정값(CLUSTER_LINK_THRESHOLD)을 쓰며, UI 는 '약 N명(추정)'으로만 표시한다.
"""

from __future__ import annotations

from dataclasses import dataclass

import config as _default_config
from app.engine.clustering import FaceObservation, VideoClusterer
from app.engine.face_engine import FaceEngine, iter_video_frames


@dataclass(frozen=True)
class EstimateResult:
    """추정 결과(비식별 스칼라만 — 임베딩·crop 미포함)."""

    estimated_persons: int   # 완화 군집 수(싱글톤 포함 — '구별되는 사람 수' 추정)
    frames: int              # 표본 프레임 수
    detections: int          # 게이트(≥min_face_px) 통과 검출 수


def _count_quality(w_px: int, score: float) -> float:
    """추정용 경량 품질(크기+신뢰도 — Laplacian 생략: crop 자체를 만들지 않으므로)."""
    return 0.4 * min(w_px / 96.0, 1.0) + 0.3 * float(score)


def estimate_distinct_persons(
    video_path,
    *,
    engine: FaceEngine,
    config=_default_config,
) -> EstimateResult:
    """영상 1개의 '구별되는 사람 수'를 완화 군집으로 추정한다(카운트 전용).

    Args:
        video_path: 입력 영상 경로(처리 본문과 같은 파일 — 별도 패스로 재순회).
        engine: FaceEngine(detect/embed/compare).
        config: 상수 모듈(ESTIMATE_INTERVAL_SEC·ESTIMATE_MIN_FACE_PX·
            CLUSTER_LINK_THRESHOLD — 테스트 주입 가능).

    Returns:
        EstimateResult — DB 저장은 호출자 책임(services 스칼라 컬럼만, 인물·생체 0).
    """
    interval = float(getattr(config, "ESTIMATE_INTERVAL_SEC", 0.5))
    min_px = int(getattr(config, "ESTIMATE_MIN_FACE_PX", 16))
    link = float(getattr(config, "CLUSTER_LINK_THRESHOLD", 0.45))

    vc = VideoClusterer(
        engine,
        link_threshold=link,
        link_margin=0.0,          # 마진 게이트 off — 집계는 모호 검출도 사람 1로 센다
        max_exemplars=8,
        diversity_max=0.80,
        min_face_px=min_px,
        min_quality=0.0,          # 품질 게이트 off(집계 전용)
        min_cluster_size=1,       # 싱글톤 허용(잠깐 보인 사람도 1명)
        evict_window_sec=1e9,     # eviction off(전 구간 보존 — 집계 손실 0)
    )

    frames = 0
    detections = 0
    for frame_idx, (t_sec, frame) in enumerate(iter_video_frames(video_path, interval)):
        frames += 1
        obs: list[FaceObservation] = []
        for det_i, face in enumerate(engine.detect(frame)):
            if face.w < min_px:
                continue  # 임베딩 신뢰 0 구간 — 원천 제외(상한 분석 (b) 근거)
            detections += 1
            obs.append(
                FaceObservation(
                    t_sec=float(t_sec),
                    frame_idx=frame_idx,
                    det_idx=det_i,
                    embedding=engine.embed(frame, face),
                    crop_png=b"",  # 평문 crop 0 — 집계에 사진 불요(D-13 강화)
                    quality=_count_quality(int(face.w), float(face.score)),
                    w_px=int(face.w),
                )
            )
        vc.add_frame(float(t_sec), frame_idx, obs)

    promoted, _unknowns = vc.finalize()
    return EstimateResult(
        estimated_persons=len(promoted),
        frames=frames,
        detections=detections,
    )
