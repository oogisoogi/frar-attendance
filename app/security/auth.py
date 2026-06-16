"""auth.py — 관리자 로그인 인증(로컬 대시보드 접근 게이트).

왜 이렇게 하는가:
  frar 는 로컬 전용이지만, 운영자(교역자)가 브라우저로 대시보드에 접속해 출석을
  검수·확인한다(관리자만 사용). 이 화면에 누구나 접근하지 못하도록 **관리자
  비밀번호 로그인 게이트**를 둔다. 인증은 *데이터에 접근하기 전에* 통과해야 한다
  (로그인 화면 자체는 DB·얼굴 데이터를 건드리지 않는다 — 최소 공격면).

  중요(범위 명확화): 이 인증은 "누가 화면에 로그인하느냐"를 막는다. frar 의
  데이터(임베딩·사진·DB·키)는 여전히 **로컬 기기에만** 존재하며 외부로 나가지
  않는다(절대 원칙 1 불변). 이 모듈은 로컬 접근 통제이지 인터넷 노출을 안전하게
  만드는 장치가 아니다.

보안 설계:
  · 비밀번호 평문 저장 금지 — PBKDF2-HMAC-SHA256(표준 라이브러리, 신규 의존성 0)로
    **솔트 + 60만 반복** 해시만 저장한다. 원문은 어디에도 남지 않는다.
  · 검증은 상수시간 비교(hmac.compare_digest — 타이밍 공격 차단).
  · 저장 위치 = config.KEY_DIR/admin_auth.json(0600 권한, data/ 이하라 .gitignore 대상 —
    저장소에 커밋되지 않음). 키 디렉터리와 함께 백업·보호된다.

로컬 전용(절대 원칙 1): 이 모듈은 어떤 네트워크 호출도 하지 않는다.
Mac+Win(절대 원칙 4): pathlib·표준 hashlib 만. fcntl 미사용.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path

import config

_AUTH_FILENAME = "admin_auth.json"
# PBKDF2 반복 횟수 — 로컬 1회 로그인이라 높게 잡아 무차별 대입을 무력화한다.
_PBKDF2_ITERATIONS = 600_000
_SALT_BYTES = 16
_MIN_PASSWORD_LEN = 8


def _auth_path(auth_dir: Path | None = None) -> Path:
    """관리자 인증 파일 경로(기본 config.KEY_DIR/admin_auth.json)."""
    base = Path(auth_dir) if auth_dir is not None else Path(config.KEY_DIR)
    return base / _AUTH_FILENAME


def _hash_pw(password: str, salt: bytes, iterations: int) -> bytes:
    """PBKDF2-HMAC-SHA256 으로 비밀번호를 솔트와 함께 해시한다(표준 라이브러리)."""
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )


def _write_secret(path: Path, data: bytes) -> None:
    """비밀 파일을 소유자 전용(0600) 권한으로 원자적으로 쓴다(crypto._write_secret 패턴)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(path))


def is_admin_password_set(*, auth_dir: Path | None = None) -> bool:
    """관리자 비밀번호가 설정돼 있는지 여부(최초 실행 = False → 설정 유도)."""
    return _auth_path(auth_dir).exists()


def set_admin_password(password: str, *, auth_dir: Path | None = None) -> None:
    """관리자 비밀번호를 설정(또는 재설정)한다 — 솔트 해시만 저장(평문 0).

    Args:
        password: 새 비밀번호(8자 이상 — 약한 비밀번호 거부).
        auth_dir: 저장 디렉터리(기본 config.KEY_DIR — 테스트 시 임시 경로 주입).

    Raises:
        ValueError: 비밀번호가 비었거나 너무 짧을 때(친절한 한국어).
    """
    if not password or len(password) < _MIN_PASSWORD_LEN:
        raise ValueError(
            f"비밀번호는 {_MIN_PASSWORD_LEN}자 이상이어야 합니다 — 더 긴 비밀번호를 "
            "정해 주세요."
        )
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = _hash_pw(password, salt, _PBKDF2_ITERATIONS)
    record = {
        "algo": "pbkdf2_sha256",
        "iterations": _PBKDF2_ITERATIONS,
        "salt": salt.hex(),
        "hash": digest.hex(),
    }
    _write_secret(
        _auth_path(auth_dir), json.dumps(record).encode("utf-8")
    )


def verify_admin_password(password: str, *, auth_dir: Path | None = None) -> bool:
    """입력 비밀번호가 저장된 해시와 일치하는지 검증한다(상수시간 비교).

    비밀번호가 아직 설정되지 않았으면 False(설정 전에는 로그인 불가 — 설정 유도).

    Args:
        password: 검증할 입력 비밀번호.
        auth_dir: 인증 파일 디렉터리(기본 config.KEY_DIR).

    Returns:
        일치하면 True, 아니면 False.
    """
    path = _auth_path(auth_dir)
    if not path.exists():
        return False
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        salt = bytes.fromhex(record["salt"])
        expected = bytes.fromhex(record["hash"])
        iterations = int(record["iterations"])
    except (ValueError, KeyError, OSError):
        # 인증 파일 손상 — 안전하게 실패(로그인 거부). 재설정이 필요하다.
        return False
    digest = _hash_pw(password, salt, iterations)
    return hmac.compare_digest(digest, expected)


def change_admin_password(
    old_password: str, new_password: str, *, auth_dir: Path | None = None
) -> None:
    """현재 비밀번호 확인 후 새 비밀번호로 변경한다.

    Raises:
        PermissionError: 현재 비밀번호가 일치하지 않을 때(친절한 한국어).
        ValueError: 새 비밀번호가 규칙(8자 이상)을 어길 때.
    """
    if not verify_admin_password(old_password, auth_dir=auth_dir):
        raise PermissionError(
            "현재 비밀번호가 일치하지 않습니다 — 비밀번호를 변경할 수 없습니다."
        )
    set_admin_password(new_password, auth_dir=auth_dir)
