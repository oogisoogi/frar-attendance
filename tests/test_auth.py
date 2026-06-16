"""관리자 인증(auth) 회귀 — 로컬 대시보드 접근 게이트.

비밀번호는 평문 저장 안 함(PBKDF2 솔트 해시)·상수시간 비교·약한 비밀번호 거부·
손상 파일 안전 실패를 박제한다. 이 인증은 *로컬 접근 통제*이며 frar 데이터는
여전히 로컬 기기에만 존재한다(절대 원칙 1 불변 — SP-1 스위트가 무전송 보증).
"""

import json
import os
import stat

import pytest

from app.security import auth


def test_초기_미설정(tmp_path):
    assert auth.is_admin_password_set(auth_dir=tmp_path) is False
    assert auth.verify_admin_password("anything", auth_dir=tmp_path) is False


def test_약한_비밀번호_거부(tmp_path):
    with pytest.raises(ValueError):
        auth.set_admin_password("short", auth_dir=tmp_path)


def test_설정_검증_라운드트립(tmp_path):
    auth.set_admin_password("MySecret123", auth_dir=tmp_path)
    assert auth.is_admin_password_set(auth_dir=tmp_path)
    assert auth.verify_admin_password("MySecret123", auth_dir=tmp_path)
    assert auth.verify_admin_password("WrongPass99", auth_dir=tmp_path) is False


def test_평문_미저장(tmp_path):
    """저장 파일에 비밀번호 평문이 없어야 한다(PBKDF2 솔트 해시만)."""
    auth.set_admin_password("PlainNeverStored1", auth_dir=tmp_path)
    raw = (tmp_path / "admin_auth.json").read_text(encoding="utf-8")
    assert "PlainNeverStored1" not in raw
    rec = json.loads(raw)
    assert rec["algo"] == "pbkdf2_sha256"
    assert rec["iterations"] >= 100_000
    assert {"salt", "hash"} <= rec.keys()


def test_파일_권한_0600(tmp_path):
    auth.set_admin_password("PermCheck123", auth_dir=tmp_path)
    mode = stat.S_IMODE(os.stat(tmp_path / "admin_auth.json").st_mode)
    assert mode == 0o600


def test_비밀번호_변경(tmp_path):
    auth.set_admin_password("OldSecret123", auth_dir=tmp_path)
    with pytest.raises(PermissionError):
        auth.change_admin_password("WrongOld", "NewSecret456", auth_dir=tmp_path)
    auth.change_admin_password("OldSecret123", "NewSecret456", auth_dir=tmp_path)
    assert auth.verify_admin_password("NewSecret456", auth_dir=tmp_path)
    assert auth.verify_admin_password("OldSecret123", auth_dir=tmp_path) is False


def test_손상_파일_안전_실패(tmp_path):
    auth.set_admin_password("Whatever123", auth_dir=tmp_path)
    (tmp_path / "admin_auth.json").write_text("깨진 내용 not json", encoding="utf-8")
    # 손상 파일은 예외가 아니라 안전하게 로그인 거부(False)로 처리.
    assert auth.verify_admin_password("Whatever123", auth_dir=tmp_path) is False


def test_run_py_인증_게이트_와이어링():
    """run.py 가 데이터 화면 전에 require_auth 로 게이트한다(코드 회귀)."""
    from pathlib import Path

    runtext = Path(__file__).resolve().parent.parent / "run.py"
    text = runtext.read_text(encoding="utf-8")
    assert "login.require_auth(st, config)" in text
    assert "return  # 미인증" in text
