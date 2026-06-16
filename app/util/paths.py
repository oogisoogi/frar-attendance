"""한글·공백 경로에서 안전한 이미지 입출력 유틸 (P-4 / LC-4 해소).

문제(P-4): OpenCV 의 cv2.imread / cv2.imwrite 는 내부적으로 경로를 ASCII 로
다루기 때문에, Windows 에서 한글·공백이 섞인 경로를 주면 imread 는 조용히 None 을
반환하고 imwrite 는 조용히 False(또는 0장 저장)를 반환한다 — 예외도 없이 실패한다.
이 프로젝트의 운영 환경은 한글 교인명·한글 폴더(예: '주일1부.mp4', '내 드라이브')가
일상적이므로 cv2 직접 호출을 금지하고 아래 헬퍼를 통해서만 이미지를 읽고 쓴다.

해법: 파일 입출력은 numpy 가 담당하고(유니코드 경로 안전), 디코딩/인코딩만 cv2 가
담당하게 분리한다.
  - 읽기:  np.fromfile(경로) → cv2.imdecode(메모리)
  - 쓰기:  cv2.imencode(메모리) → ndarray.tofile(경로)
Mac·Windows 공통으로 동작한다(절대원칙 4 — Mac+Win 동시 지원).

경로 인자는 pathlib.Path 또는 str 모두 허용한다(하드코딩된 '/' '\\' 없음).

영상(VideoCapture) 보강(C-2):
  cv2.imread/imwrite 와 달리 cv2.VideoCapture 는 메모리 디코딩(imdecode) 경로가
  없어 위 numpy 우회를 쓸 수 없다. 따라서 한글·비ASCII 경로 영상은 임시 ASCII
  경로로 복사한 뒤 열고, 처리 종료 후 임시 파일을 삭제하는 컨텍스트 매니저
  open_video_kr() 로 다룬다(모두 로컬 임시파일 — 외부 전송 없음).
"""

import contextlib
import os
import shutil
import tempfile
from pathlib import Path

import cv2
import numpy as np


def imread_kr(path, flags: int = cv2.IMREAD_COLOR) -> np.ndarray:
    """한글·공백 경로에서 안전하게 이미지를 읽어 BGR ndarray 로 반환한다.

    cv2.imread 의 한글 경로 실패(None 반환)를 우회한다.

    Args:
        path: 이미지 파일 경로(str 또는 pathlib.Path).
        flags: cv2 디코딩 플래그(기본 cv2.IMREAD_COLOR).

    Returns:
        디코딩된 이미지(numpy ndarray, BGR).

    Raises:
        FileNotFoundError: 파일이 존재하지 않을 때(친절한 한국어 메시지).
        ValueError: 파일은 있으나 이미지로 디코딩할 수 없을 때(손상/비이미지).
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"이미지 파일을 찾을 수 없습니다: {p}")

    # 파일을 바이트로 직접 읽는다(numpy 는 유니코드 경로를 안전하게 처리).
    buf = np.fromfile(str(p), dtype=np.uint8)
    if buf.size == 0:
        raise ValueError(f"이미지 파일이 비어 있습니다: {p}")

    img = cv2.imdecode(buf, flags)
    if img is None:
        raise ValueError(
            f"이미지를 읽을 수 없습니다(손상되었거나 지원하지 않는 형식): {p}"
        )
    return img


def imwrite_kr(path, img: np.ndarray, params: list | None = None) -> None:
    """한글·공백 경로에 안전하게 이미지를 저장한다.

    cv2.imwrite 의 한글 경로 실패(조용한 False 반환)를 우회하고,
    인코딩/쓰기 실패 시 예외를 던져 '0장 저장' 같은 무경고 실패를 막는다(LC-4).

    Args:
        path: 저장할 파일 경로(str 또는 pathlib.Path). 확장자로 형식이 결정된다.
        img: 저장할 이미지(numpy ndarray).
        params: cv2.imencode 인코딩 파라미터(예: [cv2.IMWRITE_JPEG_QUALITY, 95]).

    Raises:
        ValueError: 확장자가 없거나 인코딩에 실패했을 때(친절한 한국어 메시지).
    """
    p = Path(path)
    ext = p.suffix  # 예: '.jpg', '.png' — cv2.imencode 는 확장자로 형식을 정한다.
    if not ext:
        raise ValueError(f"저장 경로에 이미지 확장자가 없습니다: {p}")

    # 상위 디렉터리가 없으면 만든다(저장 실패 예방).
    p.parent.mkdir(parents=True, exist_ok=True)

    ok, buf = cv2.imencode(ext, img, params if params is not None else [])
    if not ok:
        raise ValueError(f"이미지를 인코딩할 수 없습니다(형식 '{ext}' 확인): {p}")

    # 인코딩된 바이트를 파일에 직접 쓴다(numpy — 유니코드 경로 안전).
    buf.tofile(str(p))


def _is_ascii_path(p: Path) -> bool:
    """경로 전체가 ASCII 문자로만 이루어졌는지 판정한다(공백은 허용).

    cv2.VideoCapture 는 ASCII 경로는 안전하게 열 수 있으므로, ASCII 경로일 때는
    불필요한 임시 복사를 건너뛰기 위한 빠른 판별이다.
    """
    try:
        str(p).encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


@contextlib.contextmanager
def open_video_kr(path):
    """한글·비ASCII 경로의 영상을 안전하게 여는 컨텍스트 매니저.

    cv2.VideoCapture 는 imread 와 달리 메모리 디코딩(imdecode) 우회가 불가능하고,
    Windows 에서 한글·비ASCII 경로를 주면 조용히 열기에 실패한다(isOpened()==False).
    이를 우회하기 위해, 경로에 비ASCII 문자가 있으면 영상 파일을 임시 ASCII 경로로
    복사한 뒤 그 임시 파일을 연다. with 블록을 빠져나갈 때 VideoCapture 를 해제하고
    임시 파일을 삭제한다(로컬 임시파일만 사용 — 외부 전송 없음, 절대원칙 1).

    경로가 이미 ASCII 면 복사 없이 원본을 바로 연다(불필요한 I/O 회피).

    사용 예:
        with open_video_kr(video_path) as cap:
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                ...

    Args:
        path: 영상 파일 경로(str 또는 pathlib.Path).

    Yields:
        cv2.VideoCapture: 열린 VideoCapture 객체.

    Raises:
        FileNotFoundError: 영상 파일이 존재하지 않을 때(친절한 한국어 메시지).
        ValueError: 영상을 열 수 없을 때(손상/지원하지 않는 코덱 등).
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"영상 파일을 찾을 수 없습니다: {p}")

    tmp_path: str | None = None
    cap = None
    try:
        if _is_ascii_path(p):
            # ASCII 경로 — 임시 복사 없이 바로 연다.
            open_target = str(p)
        else:
            # 비ASCII(한글 등) 경로 — 확장자를 보존한 임시 ASCII 파일로 복사한다.
            # (mkstemp 는 OS 기본 임시 디렉터리에 ASCII 경로로 생성된다.)
            fd, tmp_path = tempfile.mkstemp(suffix=p.suffix)
            os.close(fd)  # 파일 디스크립터는 닫고 경로만 사용(shutil 이 다시 연다).
            shutil.copy2(str(p), tmp_path)
            open_target = tmp_path

        cap = cv2.VideoCapture(open_target)
        if not cap.isOpened():
            raise ValueError(
                f"영상을 열 수 없습니다(손상되었거나 지원하지 않는 코덱): {p}"
            )

        yield cap
    finally:
        # VideoCapture 해제 + 임시 파일 정리(예외 발생 여부와 무관하게 항상 수행).
        if cap is not None:
            cap.release()
        if tmp_path is not None:
            # 임시 파일 삭제 실패는 무시한다(이미 없거나 잠긴 경우).
            with contextlib.suppress(OSError):
                os.remove(tmp_path)
