"""conftest.py — I10 공유 픽스처(합성/익명·tmp_path 레포 무오염).

이 파일은 통합 검증 스위트가 *실제 모듈을 호출해 실제 동작을 검증*할 수 있도록
와이어링과 결정적 스텁 엔진·합성 데이터 헬퍼를 제공한다.

규율(절대원칙):
  · 로컬 전용(절대원칙 1): 어떤 픽스처도 외부로 전송하지 않는다. 합성 데이터만.
  · Mac+Win(절대원칙 4): pathlib·tmp_path 만. fcntl 미사용. 레포·동기화 트리에
    산출물 0(모든 DB·키·출력은 tmp_path).
  · 결정적: 스텁 엔진·고정 시드. 같은 입력이면 항상 같은 결과.

스텁 엔진(결정적 — 모델·실영상 비의존):
  실 OpenCVEngine 대신 FaceEngine 인터페이스를 구현한 StubEngine 을 쓴다. 합성
  '얼굴 프레임'은 BGR 의 파란 채널 중앙값에 인물코드(person code)를 실어 만든다.
  - detect : 프레임 1개당 얼굴 1개(전체 프레임을 덮는 bbox)를 반환한다.
  - embed  : 프레임의 파란 채널 중앙값을 코드로 양자화(/25 반올림)해, 그 코드에서
             결정적 임베딩 벡터를 만든다. 인물코드는 25 이상 간격으로 떨어뜨려
             손실 코덱(mp4v)의 +-12 드리프트에도 인물이 섞이지 않는다.
  - compare: 두 임베딩의 코사인 유사도(높을수록 동일인 — FaceEngine 계약).
  결과: 같은 인물 임베딩 ≈ 1.0, 다른 인물 ≈ 0.1(MATCH_THRESHOLD 0.363 대비 명확 분리).
  PNG(무손실 등록사진)와 mp4v(손실 영상)가 동일 코드로 양자화됨을 conftest 가 실측
  검증했다(레포 빌드 노트 참조).
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

# 프로젝트 루트를 import 경로에 둔다(어디서 pytest 를 돌리든 config·app.* import 가능).
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


# ═════════════════════════════════════════════════════════════════════════════
# 결정적 스텁 엔진 (FaceEngine 구현 — 모델·실영상 비의존)
# ═════════════════════════════════════════════════════════════════════════════
# 인물코드 양자화 간격(파란 채널 중앙값 / _CODE_STEP 반올림). 손실 코덱 드리프트
# (mp4v 에서 관측된 +-12)보다 충분히 큰 25 로 잡아 인물 혼선을 막는다.
_CODE_STEP = 25.0

# 인물코드 -> 임베딩 차원(SFace 고정차원과 동일 의미 — 128).
_EMB_DIM = 128


def _frame_person_code(frame_bgr: np.ndarray) -> int:
    """합성 얼굴 프레임에서 인물코드를 복원한다(파란 채널 중앙값 양자화).

    PNG(무손실 등록사진)와 mp4v(손실 영상)가 같은 코드로 양자화되도록 /25 반올림한다.
    """
    blue_median = float(np.median(frame_bgr[:, :, 0]))
    return int(round(blue_median / _CODE_STEP))


def _emb_for_code(code: int) -> np.ndarray:
    """인물코드에서 결정적 임베딩 벡터(float32, 1D)를 만든다.

    같은 코드 -> 같은 벡터 -> compare ≈ 1.0(동일인). 다른 코드 -> 거의 직교 벡터
    -> compare ≈ 0.1(타인). 시드를 코드에 고정해 결정적이다(난수·시계 비의존).
    """
    rng = np.random.RandomState(int(code) * 100003 + 7)
    return rng.randn(_EMB_DIM).astype(np.float32)


class StubFace:
    """스텁 검출 얼굴 — 운영 Face 의 (x,y,w,h,score,raw) 계약과 호환되는 최소 형."""

    __slots__ = ("x", "y", "w", "h", "score", "raw")

    def __init__(self, x, y, w, h, score, raw):
        self.x, self.y, self.w, self.h = x, y, w, h
        self.score = score
        self.raw = raw


class StubEngine:
    """FaceEngine 결정적 구현 — detect 1얼굴·embed 픽셀코드 기반·compare 코사인.

    운영 face_engine.FaceEngine 의 3개 메서드 시그니처·의미(특히 compare '높을수록
    동일인')를 그대로 따른다. 모델·실영상 없이 결정적 E2E 를 가능하게 한다.
    """

    #: 등록 엔진 식별자(load_gallery_enc·process_service 의 'opencv_sface' 와 일치).
    engine_id = "opencv_sface"

    def detect(self, frame_bgr: np.ndarray) -> list:
        """프레임 1개당 얼굴 1개(전체 프레임 덮는 bbox)를 반환한다(검출 결정적).

        bbox 폭은 MIN_FACE_PX(24) 이상이어야 매칭 대상이 된다 — 합성 프레임을 충분히
        크게(>=32px) 만들어 MIN_FACE_PX 스킵에 걸리지 않게 한다.
        """
        h, w = frame_bgr.shape[:2]
        # raw 는 인물코드를 첫 칸에 실어 embed 가 코드를 결정적으로 읽게 한다(SFace raw
        # 의 alignCrop 역할 대체 — 스텁은 프레임 픽셀에서 코드를 복원하므로 raw 미사용).
        raw = np.zeros(15, dtype=np.float32)
        return [StubFace(0, 0, int(w), int(h), 0.99, raw)]

    def embed(self, frame_bgr: np.ndarray, face) -> np.ndarray:
        """검출 얼굴의 임베딩 — 프레임 픽셀코드에서 결정적으로 생성한다."""
        code = _frame_person_code(frame_bgr)
        return _emb_for_code(code)

    def compare(self, emb1: np.ndarray, emb2: np.ndarray) -> float:
        """코사인 유사도 — 값이 높을수록 동일인(FaceEngine 불변 계약)."""
        a = np.asarray(emb1, dtype=np.float64).reshape(-1)
        b = np.asarray(emb2, dtype=np.float64).reshape(-1)
        na = np.linalg.norm(a)
        nb = np.linalg.norm(b)
        if na == 0 or nb == 0:
            return 0.0
        return float(np.dot(a, b) / (na * nb))


# ═════════════════════════════════════════════════════════════════════════════
# 합성 데이터 헬퍼 (인물 프레임 · 등록사진 PNG · 합성 영상)
# ═════════════════════════════════════════════════════════════════════════════
def person_frame(code: int, size: int = 160) -> np.ndarray:
    """인물코드를 파란 채널에 실은 합성 얼굴 프레임(BGR ndarray)을 만든다.

    파란 채널 = code * _CODE_STEP(인물 간 25 간격). _frame_person_code 가 이 값을
    되돌려 같은 코드로 양자화한다(PNG·mp4v 양쪽에서 동일).
    """
    img = np.zeros((size, size, 3), dtype=np.uint8)
    blue = int(min(255, max(0, code * _CODE_STEP)))
    img[:, :] = (blue, 100, 150)
    return img


def person_photo_png(code: int, size: int = 160) -> bytes:
    """인물코드의 등록사진을 무손실 PNG 인코딩 bytes 로 만든다(enroll 입력용)."""
    frame = person_frame(code, size)
    ok, buf = cv2.imencode(".png", frame)
    assert ok, "합성 등록사진 PNG 인코딩 실패"
    return bytes(buf.tobytes())


def write_synthetic_video(
    path: Path, code_sequence: list[int], *, fps: float = 10.0, size: int = 160
) -> Path:
    """인물코드 시퀀스대로 합성 영상(mp4v)을 생성한다(레포 무오염 — tmp_path 전용).

    code_sequence 의 각 원소가 한 프레임의 인물코드다(예: [2,2,2,4] = 인물2 3프레임 +
    인물4 1프레임). 손실 코덱이지만 _CODE_STEP 양자화로 인물은 섞이지 않는다.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    vw = cv2.VideoWriter(str(path), fourcc, fps, (size, size))
    try:
        for code in code_sequence:
            vw.write(person_frame(code, size))
    finally:
        vw.release()
    if not path.exists() or path.stat().st_size == 0:
        raise RuntimeError(f"합성 영상 생성 실패(코덱 미지원?): {path}")
    return path


# ═════════════════════════════════════════════════════════════════════════════
# config monkeypatch — tmp DB·KEY_DIR 로 격리(레포 무오염)
# ═════════════════════════════════════════════════════════════════════════════
@pytest.fixture()
def tmp_config(tmp_path, monkeypatch):
    """config 의 DB_PATH·KEY_DIR·DATA_DIR 등을 tmp_path 로 돌린다(레포 무오염).

    config 는 단일 모듈 상수라 monkeypatch.setattr 로 안전하게 임시 경로를 주입한다.
    audit.Audit._open_conn 은 config.DB_PATH 를 직접 읽으므로 이 패치가 audit 자체
    연결까지 tmp DB 로 일관시킨다(전구간 격리).
    """
    import config

    data_dir = tmp_path / "data"
    db_path = data_dir / "church.db"
    key_dir = data_dir / "keys"
    models_dir = data_dir / "models"
    videos_dir = data_dir / "videos"
    for d in (data_dir, key_dir, models_dir, videos_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path, raising=False)
    monkeypatch.setattr(config, "DATA_DIR", data_dir, raising=False)
    monkeypatch.setattr(config, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(config, "KEY_DIR", key_dir, raising=False)
    monkeypatch.setattr(config, "MODELS_DIR", models_dir, raising=False)
    monkeypatch.setattr(config, "VIDEOS_DIR", videos_dir, raising=False)
    return config


@pytest.fixture()
def tmp_db(tmp_config):
    """tmp_path 에 init_db + connect 한 단일 연결을 돌려준다(레포 무오염).

    yield 후 연결을 닫는다. DB·키는 모두 tmp_path(tmp_config) 아래 — 커밋 트리 0.
    """
    from app.db import init_db

    init_db.init_db(tmp_config.DB_PATH)
    conn = init_db.connect(tmp_config.DB_PATH)
    try:
        yield conn
    finally:
        conn.close()


class Wired:
    """전구간 와이어링 묶음 — (conn, repo, crypto, audit, km, engine).

    속성으로 접근한다(w.conn·w.repo·...). engine 은 결정적 StubEngine.
    """

    def __init__(self, conn, repo, crypto, audit, km, engine, config, db_path):
        self.conn = conn
        self.repo = repo
        self.crypto = crypto
        self.audit = audit
        self.km = km
        self.engine = engine
        self.config = config
        self.db_path = db_path


@pytest.fixture()
def wired(tmp_db, tmp_config):
    """(conn, repo, crypto, audit, km, engine) 결정적 와이어링을 제공한다.

    - conn   : tmp DB 단일 연결(autocommit — I2 수동 BEGIN IMMEDIATE 전제).
    - repo   : app.db.repository 모듈(함수형 — 첫 인자 conn).
    - km     : KeyManager(tmp KEY_DIR — DB 와 분리, D-12). load_active 로 최초 키 부트.
    - crypto : Crypto(km).
    - audit  : Audit(km) — get_integrity_key 가 km 의 integrity.key 를 사용.
    - engine : 결정적 StubEngine(모델·실영상 비의존).
    """
    from app.db import repository
    from app.security.audit import Audit
    from app.security.crypto import Crypto, KeyManager

    km = KeyManager(tmp_config.KEY_DIR)
    km.load_active()  # 최초 활성 키 + 무결성 키 생성(이후 멱등).
    crypto = Crypto(km)
    audit = Audit(km)
    engine = StubEngine()

    return Wired(
        conn=tmp_db,
        repo=repository,
        crypto=crypto,
        audit=audit,
        km=km,
        engine=engine,
        config=tmp_config,
        db_path=Path(tmp_config.DB_PATH),
    )


# ═════════════════════════════════════════════════════════════════════════════
# 동의 헬퍼 — 등록 전 [D1] 게이트 통과용(합성 동의 생성)
# ═════════════════════════════════════════════════════════════════════════════
def grant_consent(conn, repo, member_id, *, reaffirm_due_at=None):
    """member 에 active biometric_longterm 동의를 1건 만든다([D1] 게이트 통과용)."""
    return repo.create_consent(
        conn,
        member_id,
        "biometric_longterm",
        "주일예배 출석 자동기록(테스트)",
        "얼굴 임베딩·원본사진",
        "2026-01-01T00:00:00",
        reaffirm_due_at,
    )


def enroll_synth_member(wired, *, name, church_number, code, department=None, district=None):
    """합성 교인 1명 등록(명단 + 동의 + 얼굴) — E2E·SP 픽스처 공용.

    enroll_member_face 를 실제로 호출해 photos·embeddings 암호문 BLOB 을 저장한다.
    반환: (member_id, EnrollResult).
    """
    from app.services import enrollment

    member_id = wired.repo.create_member(
        wired.conn, name, church_number=church_number,
        department=department, district=district,
    )
    grant_consent(wired.conn, wired.repo, member_id)
    result = enrollment.enroll_member_face(
        member_id,
        person_photo_png(code),
        conn=wired.conn,
        repo=wired.repo,
        engine=wired.engine,
        crypto=wired.crypto,
        audit=wired.audit,
        config=wired.config,
    )
    return member_id, result
