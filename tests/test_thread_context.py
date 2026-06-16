"""test_thread_context.py — Streamlit rerun 스레드 × sqlite3 연결 구조 회귀(2026-06-12 실측 버그).

버그: run.py 가 @st.cache_resource 로 **단일 conn** 을 캐시 → Streamlit 은 rerun 마다
다른 script-runner 스레드를 쓰므로 모든 화면에서 sqlite3.ProgrammingError
("SQLite objects created in a thread can only be used in that same thread") 폭발
(원격 2인 체제에서 표면화 — 박사 실측).

수정: bootstrap_once(무거운 1회: 스키마·키·스윕·엔진) + build_run_context(rerun 마다
새 conn). 본 파일은 그 구조를 스레드 수준에서 단정한다:

  T-1 버그 재현: 한 스레드가 만든 conn 을 다른 스레드가 쓰면 ProgrammingError
        (이 클래스가 존재하는 한 단일 conn 캐시는 영원히 금지 — 회귀 박제).
  T-2 수정 구조: 스레드마다 build_run_context 로 새 conn → 실제 폭발 지점이던
        repository.list_members·report.attendance_matrix·persons.build_person_board
        가 서로 다른 스레드 5개에서 전부 정상.
  T-3 동시 쓰기 직렬화: 두 스레드(각자 새 conn)가 동시에 BEGIN IMMEDIATE 쓰기 —
        WAL+busy_timeout 으로 양쪽 다 성공(2인 세션 안전).
  T-4 run.py 구조 가드: 소스에 cache_resource 가 conn 을 직접 캐시하는 패턴이
        재도입되지 않았는지 단정(bootstrap_once 는 conn 을 반환하지 않는다).
"""

from __future__ import annotations

import sqlite3
import threading

import pytest


# ═════════════════════════════════════════════════════════════════════════════
# T-1 — 버그 클래스 재현(단일 conn 의 스레드 간 공유 = ProgrammingError)
# ═════════════════════════════════════════════════════════════════════════════
def test_cross_thread_conn_raises(wired):
    """생성 스레드가 아닌 스레드에서 conn 사용 → sqlite3.ProgrammingError(버그 박제)."""
    conn = wired.conn  # 메인 스레드에서 생성된 연결
    captured = {}

    def use_in_other_thread():
        try:
            conn.execute("SELECT 1")
            captured["error"] = None
        except sqlite3.ProgrammingError as exc:
            captured["error"] = str(exc)

    th = threading.Thread(target=use_in_other_thread)
    th.start(); th.join(timeout=10)
    assert captured["error"] is not None, (
        "다른 스레드에서 conn 사용이 허용되면 안 된다(check_same_thread 기본 유지 전제)."
    )
    assert "thread" in captured["error"].lower()


# ═════════════════════════════════════════════════════════════════════════════
# T-2 — 수정 구조: 스레드마다 새 conn → 실제 폭발 지점 전부 정상
# ═════════════════════════════════════════════════════════════════════════════
def test_per_thread_fresh_conn_renders_all_crash_sites(wired, tmp_path):
    """rerun 스레드 시뮬레이션 5개 — 각자 새 conn 으로 폭발 지점 호출 전부 성공.

    폭발 지점(박사 실측 트레이스): report._services_in_range(attendance_matrix 경유)
    · repository.list_members · persons.build_person_board.
    """
    from app.db import init_db
    from app.db import repository as repo
    from app.services import report, persons

    errors: list[str] = []

    def script_run(i: int):
        try:
            conn = init_db.connect(wired.db_path)   # rerun 마다 새 연결(수정 구조)
            try:
                members = repo.list_members(conn)
                assert isinstance(members, list)
                mx = report.attendance_matrix(
                    "2026-06-01", "2026-06-30", conn=conn, repo=repo,
                )
                assert mx is not None
                board = persons.build_person_board(
                    conn=conn, repo=repo, crypto=wired.crypto, config=wired.config,
                )
                assert board is not None
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 — 스레드 경계 수집
            errors.append(f"thread{i}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=script_run, args=(i,)) for i in range(5)]
    for t in threads: t.start()
    for t in threads: t.join(timeout=30)
    assert not errors, f"스레드별 새 conn 구조에서 폭발 지점이 실패: {errors}"


# ═════════════════════════════════════════════════════════════════════════════
# T-3 — 동시 쓰기: 서로 다른 conn 의 BEGIN IMMEDIATE 직렬화(2인 세션)
# ═════════════════════════════════════════════════════════════════════════════
def test_concurrent_begin_immediate_serializes(wired):
    """두 스레드가 각자 새 conn 으로 동시에 BEGIN IMMEDIATE 쓰기 → 둘 다 성공.

    WAL + busy_timeout(연결단위 PRAGMA) + BEGIN IMMEDIATE 가 DB 수준에서 writer 를
    직렬화한다 — 단일 conn 공유 없이 2인 세션 동시 사용이 안전함을 단정.
    """
    from app.db import init_db

    barrier = threading.Barrier(2)
    errors: list[str] = []

    def writer(i: int):
        try:
            conn = init_db.connect(wired.db_path)
            try:
                barrier.wait(timeout=10)            # 동시 진입 강제
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO services (date, type, video_path, interval_sec, engine) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (f"2099-01-0{i+1}", f"동시성검사{i}", None, 1.0, "opencv_sface"),
                )
                conn.execute("COMMIT")
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"writer{i}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(2)]
    for t in threads: t.start()
    for t in threads: t.join(timeout=30)
    assert not errors, f"동시 BEGIN IMMEDIATE 가 실패(직렬화 깨짐): {errors}"

    n = wired.conn.execute(
        "SELECT COUNT(*) FROM services WHERE type LIKE '동시성검사%'"
    ).fetchone()[0]
    assert n == 2, "두 쓰기 모두 커밋되어야 한다."


# ═════════════════════════════════════════════════════════════════════════════
# T-4 — run.py 구조 가드: conn 캐시 패턴 재도입 금지
# ═════════════════════════════════════════════════════════════════════════════
def test_run_py_does_not_cache_connection():
    """bootstrap_once 는 conn 을 반환하지 않고, build_run_context 가 rerun 마다 연결한다."""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "run.py").read_text(encoding="utf-8")
    assert "def bootstrap_once" in src and "def build_run_context" in src, (
        "스레드 안전 구조(bootstrap_once/build_run_context)가 제거되면 안 된다."
    )
    # 부트스트랩 캐시가 ctx(conn 포함)를 통째로 캐시하던 옛 패턴 금지.
    assert "_cached_context" not in src, (
        "conn 을 포함한 컨텍스트 전체를 cache_resource 로 캐시하는 패턴 재도입 금지"
        "(sqlite3 스레드 전용 — 2026-06-12 실측 버그)."
    )
    # bootstrap_once 본문이 conn 을 반환 튜플에 싣지 않는다(engine·error·sweep만).
    import run as run_mod
    assert run_mod.bootstrap_once.__doc__ and "DB 연결은 여기서" in run_mod.bootstrap_once.__doc__


# ═════════════════════════════════════════════════════════════════════════════
# T-5 — 엔진 동시 호출 직렬화(적대검토 A-H1): 캐시 공유 cv2 객체 스레드 안전
# ═════════════════════════════════════════════════════════════════════════════
def test_engine_concurrent_detect_embed_no_crash():
    """단일 OpenCVEngine 인스턴스에 5스레드가 동시 detect/embed — 락으로 직렬화·무크래시.

    @st.cache_resource 로 공유되는 엔진을 2인 세션(영상 처리 ∥ 사진 등록)이 동시
    호출하는 상황. cv2.FaceDetectorYN(setInputSize 변이)·SFace 는 스레드 안전이
    아니므로, OpenCVEngine 이 내부 락으로 네이티브 호출을 직렬화함을 단정한다.
    """
    import threading
    import numpy as np

    try:
        from app.engine.face_engine import OpenCVEngine
        engine = OpenCVEngine()
    except Exception:
        import pytest
        pytest.skip("OpenCV 모델 부재 — 실엔진 동시성 테스트 건너뜀")

    assert hasattr(engine, "_lock"), "OpenCVEngine 에 직렬화 락이 있어야 한다(A-H1)."

    # 서로 다른 해상도 프레임(setInputSize 인터리브 유발 시나리오).
    frames = [
        np.random.RandomState(i).randint(0, 255, (h, w, 3), dtype=np.uint8)
        for i, (h, w) in enumerate([(1080, 1920), (480, 640), (720, 1280)] * 2)
    ]
    errors: list[str] = []

    def hammer(i: int):
        try:
            for _ in range(8):
                fr = frames[i % len(frames)]
                faces = engine.detect(fr)
                for f in faces[:2]:
                    engine.embed(fr, f)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"t{i}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=hammer, args=(i,)) for i in range(5)]
    for t in threads: t.start()
    for t in threads: t.join(timeout=60)
    assert not errors, f"동시 detect/embed 가 크래시/에러: {errors}"
