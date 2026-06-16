"""test_real_engine_smoke.py — 실 OpenCVEngine 통합 스모크(모델 있으면 1케이스).

스텁 엔진이 결정적 E2E 를 담당하므로 실 모델은 *런타임 동작 재증명*만 한다(AU-2).
phase0/models/ 또는 data/models/ 에 ONNX 가 있으면 검출·자기비교를 확인하고, 없으면
skip(환경 표식 — 다른 머신에서 모델 부재 시 CI 게이트는 비차단).

로컬전용: 모델 weight 는 사전 배치본을 *읽기만* 한다(테스트가 다운로드하지 않음).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

_ROOT = Path(__file__).resolve().parent.parent
_YUNET = "face_detection_yunet_2023mar.onnx"
_SFACE = "face_recognition_sface_2021dec.onnx"


def _find_models():
    """모델이 있는 디렉터리를 찾는다(phase0/models 우선, 없으면 data/models)."""
    for d in (_ROOT / "phase0" / "models", _ROOT / "data" / "models"):
        if (d / _YUNET).exists() and (d / _SFACE).exists():
            return d
    return None


def test_real_opencv_engine_smoke():
    """실 OpenCVEngine 로드 + 합성 얼굴 검출 시도 + compare 자기비교 ≈ 1.0(AU-2)."""
    models_dir = _find_models()
    if models_dir is None:
        pytest.skip("실 모델(ONNX) 부재 — 실엔진 스모크 skip(환경 표식, 비차단).")

    import cv2

    from app.engine.face_engine import OpenCVEngine

    engine = OpenCVEngine(
        det_model=models_dir / _YUNET,
        rec_model=models_dir / _SFACE,
    )

    # OpenCV 동봉 합성 얼굴이 없으므로, 검출이 0개여도 정상(합성 패턴엔 얼굴 없음).
    # 핵심은 ① 엔진이 모델을 정상 로드했는가 ② compare 가 자기비교에서 ≈1.0 인가.
    rng = np.random.RandomState(0)
    fake_emb = rng.randn(128).astype(np.float32)
    self_sim = engine.compare(fake_emb, fake_emb)
    assert self_sim > 0.99, f"SFace compare 자기비교가 1.0 근처여야 한다: {self_sim}"

    # detect 가 예외 없이 동작(합성 프레임 — 얼굴 0개 반환은 정상).
    frame = (rng.rand(160, 160, 3) * 255).astype(np.uint8)
    faces = engine.detect(frame)
    assert isinstance(faces, list), "detect 는 list 를 반환해야 한다(계약)."
