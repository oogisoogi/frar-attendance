"""face_engine.py — 얼굴 검출·인식 엔진 추상화 계층 (I3, 운영 모듈).

phase0/face_engine.py 의 검증된 엔진(R3 실데이터 11/12 식별 실증)을 운영 모듈로
직접 이관(port)한다. FaceEngine 인터페이스·Face 데이터클래스·OpenCVEngine 의
구조와 로직(YuNet 검출 + SFace 인식, CPU 전용·GPU 불필요·MIT)을 보존하되,
운영 환경에서 견고하도록 아래를 보강한다(phase0 대비 견고화점):

  1. 모델 경로를 자기 디렉터리에 하드코딩하지 않고 config.MODELS_DIR 에서 가져온다
     (phase0 는 phase0/models/ 하드코딩 — 운영은 단일 출처 config 를 따른다).
  2. 검출 상수(score/nms/top_k)를 엔진에 하드코딩하지 않고 config.DET_* 에서 주입한다
     (PB-22·교차위험 #5 — Phase 0 실측 기준값과 운영치 일치로 점수 일관성 보장).
  3. 모델 파일 부재/손상 시 친절한 한국어 메시지로 cv2.error 를 래핑한다
     (TC-3/TC-4·PB-6 — 비개발자 교역자가 다음 행동을 알 수 있게).
  4. 영상 순회는 raw cv2.VideoCapture 대신 app.util.paths.open_video_kr 를 사용한다
     (한글경로 '내 드라이브'·'주일1부.mp4' 안전성 + 자원해제 보장 — P-4/C-2 해소).
  5. iter_video_frames 는 seek(POS_FRAMES) 대신 순차 grab + EOF 루프로 동작한다
     (P2 §7.1 코드#3/#4 — VFR·스트리밍 코덱에서 seek 부정확/실패를 회피, 견고).
  6. interval_sec 입력 검증(PB-15) — 0 이하면 친절한 한국어 에러로 조기 차단.

엔진 교체 경로(업그레이드 = facenet-pytorch): FaceEngine 인터페이스만 맞추면 된다.
compare 의 "높을수록 동일인" 불변 의미를 깨지 않도록 facenet(L2 거리·낮을수록
동일인)으로 교체할 때는 부호변환/정규화로 계약을 유지한다(아래 compare docstring).

로컬전용(절대원칙 1): 이 모듈은 네트워크 호출이 0 이다. 모델 가중치 취득은
model_procurement.ensure_models 의 경계이며(공개 OpenCV Zoo weight fetch),
엔진은 로드 시점에 모델 파일의 '존재만' 가정한다(조달과 로드의 분리 — phase0 유지).
"""
from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

import config
from app.util.paths import open_video_kr

# 모델 파일명(OpenCV Zoo 검증본 — model_procurement.MODEL_SPECS 와 동일 이름).
# 경로는 config.MODELS_DIR(= data/models) 아래로 해석한다(단일 출처, 하드코딩 0).
YUNET_FILENAME = "face_detection_yunet_2023mar.onnx"
SFACE_FILENAME = "face_recognition_sface_2021dec.onnx"


@dataclass
class Face:
    """검출된 얼굴 1개.

    phase0 정본 그대로 이관한다. raw 는 엔진 원본 행(YuNet 의 15개 값 — bbox 4 +
    랜드마크 10 + score 1)으로, SFace alignCrop 이 정렬에 사용하므로 보존한다.
    엔진을 교체해도 detect→embed 사이에 raw 를 전달하는 계약은 동일하다.
    """

    x: int
    y: int
    w: int
    h: int
    score: float
    raw: np.ndarray = field(repr=False)  # 엔진별 원본 행 (alignCrop 등에 사용)


class FaceEngine(ABC):
    """얼굴 검출·임베딩·비교 인터페이스. 엔진 교체 시 이 클래스만 구현한다.

    이 추상화를 깨지 않는 한 기본 엔진(OpenCV YuNet+SFace)을 facenet-pytorch 등으로
    2일 내 교체할 수 있다(CLAUDE.md 절대원칙 6). 교체 엔진도 아래 3개 메서드의
    시그니처와 의미(특히 compare 의 "높을수록 동일인" 불변)를 반드시 지켜야 한다.
    """

    @abstractmethod
    def detect(self, frame_bgr: np.ndarray) -> list[Face]:
        """프레임(BGR ndarray)에서 얼굴들을 검출해 Face 리스트로 반환한다."""

    @abstractmethod
    def embed(self, frame_bgr: np.ndarray, face: Face) -> np.ndarray:
        """검출된 얼굴 1개의 임베딩(특징) 벡터를 1차원 ndarray 로 반환한다."""

    @abstractmethod
    def compare(self, emb1: np.ndarray, emb2: np.ndarray) -> float:
        """두 임베딩의 유사도를 반환한다 — **값이 높을수록 동일인**(불변 계약).

        기본 엔진(SFace)은 코사인 유사도를 쓰므로 자연히 "높을수록 동일인"이다.
        엔진 교체 시에도 이 방향성을 반드시 유지한다(I5 종합판정·검수밴드가
        MATCH_THRESHOLD 등 임계와 '이상이면 동일인'으로 비교하기 때문).
        """


class OpenCVEngine(FaceEngine):
    """OpenCV 내장 YuNet(검출) + SFace(인식). MIT, CPU 전용, GPU 불필요.

    검출 상수(score/nms/top_k)는 생성자 인자로 받되 **기본값을 config.DET_* 에서
    가져온다**(하드코딩 0 — PB-22). 모델 경로도 기본값을 config.MODELS_DIR 에서
    해석한다. 따라서 인자 없이 OpenCVEngine() 만 호출하면 운영 표준 설정으로
    동작하고, 필요 시(테스트·벤치마크) 인자로 덮어쓸 수 있다.
    """

    def __init__(
        self,
        det_model: str | Path | None = None,
        rec_model: str | Path | None = None,
        score_threshold: float = config.DET_SCORE_THRESHOLD,
        nms_threshold: float = config.DET_NMS_THRESHOLD,
        top_k: int = config.DET_TOP_K,
    ):
        # 모델 경로 기본값 — config.MODELS_DIR(data/models) 아래로 해석(단일 출처).
        # None 이면 운영 표준 경로를 쓰고, 명시되면(테스트 등) 그 경로를 존중한다.
        if det_model is None:
            det_model = config.MODELS_DIR / YUNET_FILENAME
        if rec_model is None:
            rec_model = config.MODELS_DIR / SFACE_FILENAME

        det_path, rec_path = Path(det_model), Path(rec_model)

        # 모델 부재 검사(TC-3 — 친절한 한국어). 조달은 model_procurement 의 경계이므로
        # 여기서는 '존재만' 확인하고, 다음 행동(자동 내려받기·수동 배치)을 안내한다.
        for p in (det_path, rec_path):
            if not p.exists():
                raise FileNotFoundError(
                    f"얼굴 인식 모델 파일이 없습니다: {p}\n"
                    f"'{config.MODELS_DIR}' 폴더에 모델이 없습니다. 최초 실행 시 자동 "
                    f"내려받기를 진행하거나, 인터넷이 안 되는 환경이면 OpenCV Zoo 에서 "
                    f"'{YUNET_FILENAME}' 와 '{SFACE_FILENAME}' 을(를) 받아 해당 폴더에 "
                    f"같은 이름으로 넣어 주세요."
                )

        # cv2 로 모델을 로드한다. 파일은 있으나 내용이 손상된 ONNX(예: 잘린 다운로드,
        # 형식 깨짐)이면 cv2 가 cv2.error 를 던진다 — 이를 친절한 한국어로 래핑한다
        # (TC-4/PB-6 — '파일은 있는데 왜 안 되지'를 비개발자가 이해할 수 있게).
        try:
            # 입력 크기는 프레임마다 setInputSize 로 갱신하므로 초기값은 임의(320x320).
            self._detector = cv2.FaceDetectorYN.create(
                str(det_path), "", (320, 320),
                score_threshold, nms_threshold, top_k,
            )
            self._recognizer = cv2.FaceRecognizerSF.create(str(rec_path), "")
        except cv2.error as e:
            raise RuntimeError(
                "얼굴 인식 모델을 불러오지 못했습니다(파일이 손상되었거나 형식이 "
                "올바르지 않습니다).\n"
                f"손상되었을 수 있는 파일을 '{config.MODELS_DIR}' 폴더에서 삭제한 뒤 "
                "프로그램을 다시 실행하면 자동으로 다시 내려받습니다.\n"
                f"(기술 정보: {e})"
            ) from e

        self._cur_size: tuple[int, int] | None = None
        # 스레드 직렬화 락(2026-06-12 적대검토 A-H1): 이 인스턴스는 Streamlit
        #   @st.cache_resource 로 **단일 공유**되는데, cv2.FaceDetectorYN(setInputSize
        #   + _cur_size 변이)·FaceRecognizerSF 는 스레드 안전이 문서화돼 있지 않다.
        #   2인 동시 세션(영상 처리 ∥ 사진 등록)이 같은 인스턴스로 detect/embed 를 동시
        #   호출하면 setInputSize↔detect 인터리브로 garbage bbox·네이티브 크래시 가능.
        #   네이티브 호출을 락으로 직렬화한다(연산은 ms 단위 — 처리량 영향 미미).
        self._lock = threading.Lock()

    def detect(self, frame_bgr: np.ndarray) -> list[Face]:
        """프레임에서 얼굴들을 검출한다(phase0 로직 보존 — 네이티브 호출 직렬화)."""
        with self._lock:
            h, w = frame_bgr.shape[:2]
            # YuNet 은 입력 크기가 바뀌면 setInputSize 로 알려줘야 한다. 같은 크기 프레임이
            # 연속될 때(영상)는 매번 갱신하지 않도록 직전 크기를 캐시한다.
            if self._cur_size != (w, h):
                self._detector.setInputSize((w, h))
                self._cur_size = (w, h)
            _, rows = self._detector.detect(frame_bgr)
        if rows is None:
            return []
        faces = []
        for r in rows:
            faces.append(
                Face(
                    x=int(r[0]), y=int(r[1]), w=int(r[2]), h=int(r[3]),
                    score=float(r[14]), raw=r,
                )
            )
        return faces

    def embed(self, frame_bgr: np.ndarray, face: Face) -> np.ndarray:
        """얼굴 1개를 정렬·크롭(alignCrop)한 뒤 SFace 특징 벡터를 추출한다(직렬화)."""
        with self._lock:
            aligned = self._recognizer.alignCrop(frame_bgr, face.raw)
            feat = self._recognizer.feature(aligned)
        return feat.flatten()

    def compare(self, emb1: np.ndarray, emb2: np.ndarray) -> float:
        """두 임베딩의 SFace 코사인 유사도 — **값이 높을수록 동일인**(불변 계약).

        facenet-pytorch 로 교체할 경우 그 엔진은 L2 거리(낮을수록 동일인)를 쓰므로,
        이 메서드 안에서 부호변환/정규화(예: 1/(1+거리) 또는 -거리)로 변환해
        "높을수록 동일인" 방향을 반드시 유지한다(FaceEngine 계약 — I5 임계비교 호환).
        """
        with self._lock:
            return float(
                self._recognizer.match(
                    emb1.reshape(1, -1), emb2.reshape(1, -1),
                    cv2.FaceRecognizerSF_FR_COSINE,
                )
            )
        # 참고: OpenCV 공식 문서의 SFace 코사인 동일인 기준값은 0.363
        # (config.MATCH_THRESHOLD). 실제 임계값은 시범 운영 Ground Truth 실측으로 확정.


def iter_video_frames(video_path: str | Path, interval_sec: float):
    """영상에서 interval_sec 간격으로 (시각초, 프레임 BGR) 튜플을 생성한다.

    phase0 대비 견고화(P2 §7.1):
      - seek(`cap.set(POS_FRAMES, idx)`) 대신 **순차 grab + EOF 루프**로 순회한다
        (코드#3/#4). 가변 프레임레이트(VFR)·스트리밍 코덱에서 seek 은 부정확하거나
        조용히 실패할 수 있어, 프레임을 순서대로 grab 하면서 step 간격마다 1장씩
        디코딩(retrieve)하는 방식이 견고하다. grab() 은 디코딩 없이 다음 프레임으로
        넘어가므로(가벼움), 건너뛰는 프레임은 grab 만, 표본 프레임만 retrieve 한다.
      - 한글·비ASCII 경로 영상도 안전하게 열기 위해 open_video_kr 컨텍스트매니저를
        사용한다(P-4/C-2 — 자원해제도 with 블록이 보장).
      - interval_sec 입력 검증(PB-15): 0 이하면 친절한 한국어 에러로 조기 차단한다
        (음수면 phase0 는 매 프레임 스캔으로 조용히 빠졌고, 0 은 ZeroDivision 위험).

    Args:
        video_path: 영상 파일 경로(str 또는 pathlib.Path).
        interval_sec: 표본 추출 간격(초). 반드시 0보다 커야 한다.

    Yields:
        (시각초: float, 프레임: np.ndarray) — 시각초는 표본 프레임의 영상 내 시각.

    Raises:
        ValueError: interval_sec 가 0 이하일 때, 또는 영상을 열 수 없을 때(친절한 한국어).
        FileNotFoundError: 영상 파일이 존재하지 않을 때(open_video_kr 가 던짐).
    """
    if interval_sec <= 0:
        raise ValueError(
            f"표본 추출 간격(interval_sec)은 0보다 커야 합니다. 입력값: {interval_sec}\n"
            "예: 5초마다 1장을 보려면 5 를 지정하세요."
        )

    with open_video_kr(video_path) as cap:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        # step = 한 표본 사이에 넘길 프레임 수(최소 1). 음수/0 은 위에서 차단됨.
        step = max(1, int(round(fps * interval_sec)))

        idx = 0
        while True:
            # grab() 은 디코딩 없이 다음 프레임으로 커서를 옮긴다(가볍다).
            # 표본 위치(step 의 배수)에서만 retrieve() 로 실제 디코딩한다.
            ok = cap.grab()
            if not ok:
                break  # EOF(코드#4) — 영상 끝.
            if idx % step == 0:
                ok, frame = cap.retrieve()
                if not ok:
                    break  # 마지막 프레임 디코딩 실패도 EOF 로 간주.
                yield idx / fps, frame
            idx += 1


def video_meta(video_path: str | Path) -> dict:
    """영상 메타데이터(fps·프레임수·해상도·길이초)를 반환한다.

    한글경로 안전·자원해제를 위해 open_video_kr 를 사용한다(phase0 raw VideoCapture
    대체 — P-4/C-2). I5 처리(process_service)가 선검증·진척 표시에 소비한다(P2 §7.1).
    """
    with open_video_kr(video_path) as cap:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        meta = {
            "fps": fps,
            "frames": frames,
            "width": width,
            "height": height,
            "duration_sec": frames / fps if fps else 0,
        }
    return meta
