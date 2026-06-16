"""model_procurement.py — YuNet·SFace ONNX 모델 조달 (E6, I3 단일 소유).

P2 §7.5 [E6]: 운영 모델 조달(다운로드·무결성 검증·원자적 교체)은 I3 엔진이
단일 소유한다. phase0/download_models.py 는 벤치마크 키트 전용이며 운영 경로로
재사용하지 않는다(키트 격리) — 본 모듈은 그 견고화 버전을 독립 구현한다.

견고화(REVIEW-FINDINGS-v2 코드#3/#4 · 구현 계획 TC-3/TC-4/PB-6 해소):
  - `.part` 임시 파일에 스트리밍 다운로드 후, **SHA-256 해시 검증을 통과한 뒤에만**
    원자적 rename(부분 파일이 '완료'로 통과하던 결함 차단).
  - `urlopen(timeout=...)` + 청크 read 로 행 멈춤 방지(urlretrieve 무한 블록 차단).
  - 어떤 예외에서든 `.part` 임시 파일을 unlink(부분 파일 미정리 → min_bytes 우회 차단).
  - 미러 폴백 + 최종 실패 시 수동 다운로드 안내(친절한 한국어).

로컬전용(절대원칙 1): 이 모듈의 유일한 네트워크 이그레스는 **공개 OpenCV Zoo 의
모델 가중치 취득**뿐이다 — 얼굴/교인/영상 데이터는 절대 외부로 전송하지 않는다
(모델 weight fetch ≠ 데이터 전송, P2 §7.5).

라이선스(LC-7/LC-8 정합): YuNet = MIT, SFace = MIT/Apache-2.0 계열(OpenCV Zoo),
opencv-python 휠 번들 FFmpeg = LGPLv2.1 동적링크 예외(CLAUDE.md 절대원칙 2·D-3).
모두 자유 라이선스 — 협의·결제 의존성 없음.
"""

from __future__ import annotations

import hashlib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ModelSpec:
    """조달 대상 모델 1개의 명세(이름·미러 URL·SHA-256 핀·최소 크기)."""

    filename: str
    urls: tuple[str, ...]
    sha256: str           # 무결성 핀(OpenCV Zoo 공개 가중치 — phase0 검증본과 동일)
    min_bytes: int        # 1차 빠른 거름(해시 검증 전 명백한 잘림 조기 탐지)


# ── 모델 명세(SHA-256 = phase0 검증본 실측 핀) ────────────────────────────────
# 해시는 phase0/models/ 의 검증된(R3 실데이터 11/12 식별 실증) 모델에서 산출했다.
# 다운로드본이 이 해시와 다르면 손상·드리프트로 보고 거부한다(P-1 SHA 핀 정합).
MODEL_SPECS: tuple[ModelSpec, ...] = (
    ModelSpec(
        filename="face_detection_yunet_2023mar.onnx",
        urls=(
            "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
            "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
        ),
        sha256="8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
        min_bytes=100_000,  # 정상 약 230KB
    ),
    ModelSpec(
        filename="face_recognition_sface_2021dec.onnx",
        urls=(
            "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
            "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
        ),
        sha256="0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
        min_bytes=10_000_000,  # 정상 약 37MB
    ),
)

_CHUNK = 1 << 16  # 64KiB 스트리밍 청크


def _sha256_of(path: Path) -> str:
    """파일의 SHA-256 16진 다이제스트를 스트리밍으로 계산한다(대용량 안전)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_existing(dest: Path, spec: ModelSpec) -> bool:
    """이미 존재하는 모델이 무결성 핀을 만족하는지 검사한다.

    크기(min_bytes)만 보던 phase0 결함을 닫기 위해 **SHA-256 까지 확인**한다 —
    10MB+ 잘린 SFace 부분파일이 '이미 존재'로 통과하던 경로를 차단(TC-3/TC-4).
    """
    if not dest.exists():
        return False
    if dest.stat().st_size < spec.min_bytes:
        return False
    return _sha256_of(dest) == spec.sha256


def _download_one(spec: ModelSpec, dest: Path, *, timeout: float) -> None:
    """모델 1개를 미러 순서대로 시도해 원자적·검증 후 배치한다.

    절차(코드#3/#4 권고): `.part` 임시파일에 timeout 스트리밍 → 크기·SHA-256
    검증 통과 시에만 원자적 rename. 어떤 예외에서든 `.part` 를 정리한다.

    Raises:
        RuntimeError: 모든 미러가 실패했을 때(친절한 한국어 + 수동 안내).
    """
    part = dest.with_suffix(dest.suffix + ".part")
    errors: list[str] = []

    for url in spec.urls:
        host = url.split("/")[2] if "//" in url else url
        # 매 시도마다 직전 시도의 잔여 .part 를 제거(부분 파일 누적 방지).
        part.unlink(missing_ok=True)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "frar-model-fetch"})
            with urllib.request.urlopen(req, timeout=timeout) as resp, open(part, "wb") as out:
                for chunk in iter(lambda: resp.read(_CHUNK), b""):
                    out.write(chunk)

            size = part.stat().st_size
            if size < spec.min_bytes:
                errors.append(f"  미러({host}): 비정상 크기({size:,} bytes) — 다음 미러 시도")
                part.unlink(missing_ok=True)
                continue

            digest = _sha256_of(part)
            if digest != spec.sha256:
                errors.append(
                    f"  미러({host}): 무결성 해시 불일치(손상/버전 드리프트) — 다음 미러 시도"
                )
                part.unlink(missing_ok=True)
                continue

            # 검증 통과 — 원자적 교체(rename). 이 시점에서만 dest 가 '완료'가 된다.
            part.replace(dest)
            return

        except (urllib.error.URLError, TimeoutError, OSError) as e:
            # 행 멈춤(timeout)·네트워크 오류·쓰기 오류 — 부분파일 정리 후 다음 미러.
            errors.append(f"  미러({host}) 실패: {e}")
            part.unlink(missing_ok=True)
            continue
        finally:
            # 방어적 정리: 성공 분기는 이미 replace 로 part 가 사라졌고, 실패 분기도
            # 위에서 unlink 했지만, 예기치 못한 잔존이 없도록 한 번 더 보장한다.
            if part.exists():
                part.unlink(missing_ok=True)

    manual = spec.urls[-1]
    detail = "\n".join(errors)
    raise RuntimeError(
        f"모델 '{spec.filename}' 을(를) 내려받지 못했습니다.\n"
        f"{detail}\n"
        f"인터넷 연결을 확인한 뒤 다시 시도하거나, 아래 주소를 브라우저로 열어 받은 파일을\n"
        f"'{dest.parent}' 폴더에 같은 이름으로 넣어 주세요:\n"
        f"    {manual}"
    )


def ensure_models(
    models_dir: Path,
    *,
    specs: tuple[ModelSpec, ...] = MODEL_SPECS,
    timeout: float = 60.0,
) -> dict[str, Path]:
    """필요한 모델이 모두 무결성 검증을 통과한 상태로 존재함을 보장한다.

    이미 검증된 파일은 건너뛰고, 없거나 손상된 파일만 조달한다(멱등). 운영 진입점이
    엔진 생성 전에 호출하는 것을 권장(엔진은 로드 시점에 존재만 가정).

    Args:
        models_dir: 모델을 둘 디렉터리(보통 config.MODELS_DIR = data/models).
        specs: 조달 명세(기본 MODEL_SPECS — YuNet·SFace).
        timeout: 각 네트워크 read 의 timeout(초). 불안정망 행 멈춤 방지(TC-4/PB-6).

    Returns:
        {파일명: 경로} — 검증 완료된 모델 경로 매핑.

    Raises:
        RuntimeError: 어떤 모델도 조달·검증에 실패했을 때(친절한 한국어 + 수동 안내).
    """
    models_dir = Path(models_dir)
    models_dir.mkdir(parents=True, exist_ok=True)

    result: dict[str, Path] = {}
    for spec in specs:
        dest = models_dir / spec.filename
        if _verify_existing(dest, spec):
            result[spec.filename] = dest
            continue
        # 손상/부분 파일이 있으면 제거 후 새로 받는다(min_bytes 우회 차단).
        if dest.exists():
            dest.unlink(missing_ok=True)
        _download_one(spec, dest, timeout=timeout)
        result[spec.filename] = dest
    return result
