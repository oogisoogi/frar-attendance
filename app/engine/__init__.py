"""얼굴 검출·인식 엔진 패키지 (I3).

P2 §5 FaceEngine 계약(detect/embed/compare — "compare 높을수록 동일인" 불변)을
phase0 OpenCVEngine 에서 이관해 구현한다. 검출 상수(DET_*)는 하드코딩하지 않고
config 에서 주입한다(PB-22·교차위험 #5). 모델 조달은 E6(이 패키지 단일 소유)로,
체크섬 검증·원자적 다운로드·timeout·친절한 한국어 안내를 갖춘다(TC-3/TC-4/PB-6).

공개 API:
  - Face, FaceEngine, OpenCVEngine          (face_engine)
  - GalleryMatch, match_gallery             (matching — argmax+tie-break+마진게이트)
  - ensure_models, MODEL_SPECS              (model_procurement — E6)
  - VideoClusterer, FaceObservation,        (clustering — P-C 비지도 증분 군집)
    ClusterResult, quality
"""

from app.engine.clustering import (
    ClusterResult,
    FaceObservation,
    VideoClusterer,
    quality,
)
from app.engine.face_engine import Face, FaceEngine, OpenCVEngine
from app.engine.matching import GalleryMatch, match_gallery
from app.engine.model_procurement import MODEL_SPECS, ensure_models

__all__ = [
    "Face",
    "FaceEngine",
    "OpenCVEngine",
    "GalleryMatch",
    "match_gallery",
    "MODEL_SPECS",
    "ensure_models",
    "VideoClusterer",
    "FaceObservation",
    "ClusterResult",
    "quality",
]
