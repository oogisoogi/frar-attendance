"""process.py — 영상 처리 (I9).

예배(처리 단위)를 등록하고, 그 영상을 처리해 출석 후보(자동확정/검수대기/미동의)를
만든다. 조립·표시만 한다(절대원칙 6):
  · 예배 등록 = repo.create_service(날짜·구분·영상경로·표본간격).
  · 처리      = processing.process_service(엔진·암호화·감사 주입) — st.spinner 로 진행.
  · 요약      = ProcessResult(자동/검수대기/미동의 수) 표시.

영상 경로:
  파일 업로드(st.file_uploader)는 대용량 영상에 부적합하고 평문 영상 비영속 원칙과도
  결이 다르므로, **경로 지정** 방식을 기본으로 한다 — config.VIDEOS_DIR 안의 영상을
  고르거나 전체 경로를 직접 입력한다(한글 경로 안전 — pathlib).

엔진 부재(모델 미조달) 시 처리 불가 — 친절한 한국어로 안내한다(ctx.engine_error).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import streamlit as st

from app.services import processing


_SERVICE_TYPES = ["주일1부", "주일2부", "주일3부", "수요예배", "금요예배", "기타"]
_VIDEO_SUFFIXES = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".m4v"}


def _list_videos(ctx):
    """config.VIDEOS_DIR 안의 영상 파일을 [Path] 로 반환한다(한글 파일명 안전)."""
    vdir = Path(ctx.config.VIDEOS_DIR)
    if not vdir.exists():
        return []
    return sorted(
        p for p in vdir.iterdir()
        if p.is_file() and p.suffix.lower() in _VIDEO_SUFFIXES
    )


def render(ctx) -> None:
    """영상 처리 화면을 그린다(예배 등록 → 처리 → 요약)."""
    st.title("🎬 영상 처리")
    st.caption(
        "예배 영상을 처리해 출석을 자동 인식합니다. 처리가 끝나면 자동으로 확정하지 "
        "못한 인원은 ‘검수’ 화면으로 넘어갑니다."
    )

    if ctx.engine is None:
        st.error(
            "얼굴 인식 모델이 준비되지 않아 영상을 처리할 수 없습니다.\n"
            + (ctx.engine_error or "모델 파일을 확인해 주세요.")
        )
        return

    st.subheader("1) 예배 등록")
    c1, c2 = st.columns(2)
    svc_date = c1.date_input("예배 날짜", date.today(), key="proc_date")
    svc_type = c2.selectbox("예배 구분", _SERVICE_TYPES, key="proc_type")

    # 영상 경로 선택(VIDEOS_DIR 목록 또는 직접 입력).
    videos = _list_videos(ctx)
    video_labels = [str(p) for p in videos]
    choice = st.selectbox(
        "영상 선택(없으면 아래에 경로 직접 입력)",
        ["(직접 입력)"] + video_labels,
        key="proc_video_sel",
    )
    if choice == "(직접 입력)":
        video_path = st.text_input(
            "영상 파일 전체 경로",
            placeholder="예: /Users/.../data/videos/2026-06-14_1부.mp4",
            key="proc_video_path",
        ).strip()
    else:
        video_path = choice

    interval = st.number_input(
        "표본 추출 간격(초) — 몇 초마다 한 장면을 볼지",
        min_value=0.1, max_value=10.0, value=1.0, step=0.1,
        key="proc_interval",
        help="값이 작을수록 더 촘촘히 보지만 처리 시간이 늘어납니다(1초 권장).",
    )

    st.subheader("2) 처리 실행")
    if st.button("영상 처리 시작", key="proc_run_btn", type="primary"):
        if not video_path:
            st.warning("처리할 영상 경로를 지정해 주세요.")
            return
        if not Path(video_path).exists():
            st.error(
                f"영상 파일을 찾을 수 없습니다: {video_path}\n경로를 다시 확인해 주세요."
            )
            return

        try:
            service_id = ctx.repo.create_service(
                ctx.conn,
                svc_date.isoformat(),
                svc_type,
                video_path,
                float(interval),
                "opencv_sface",
            )
        except Exception as exc:
            st.error(f"예배 등록에 실패했습니다(기술 정보: {exc}).")
            return

        try:
            with st.spinner(
                "영상을 분석하고 있습니다 — 영상 길이에 따라 몇 분 걸릴 수 있습니다…"
            ):
                result = processing.process_service(
                    service_id,
                    conn=ctx.conn,
                    repo=ctx.repo,
                    engine=ctx.engine,
                    crypto=ctx.crypto,
                    audit=ctx.audit,
                    config=ctx.config,
                )
        except (ValueError, FileNotFoundError) as exc:
            st.error(str(exc))
            return
        except Exception as exc:
            st.error(f"영상 처리 중 문제가 발생했습니다(기술 정보: {exc}).")
            return

        # ── 결과 요약(ProcessResult — 비식별 수치만) ─────────────────────────
        auto = sum(1 for c in result.summary if c.status == "auto")
        pending = sum(1 for c in result.summary if c.status == "pending")
        unknown = len(result.unknowns)

        st.success(f"처리 완료(예배 #{service_id}).")
        m1, m2, m3 = st.columns(3)
        m1.metric("자동 확정", auto)
        m2.metric("검수 대기", pending)
        m3.metric("미동의 검출", unknown)

        if pending or unknown:
            st.info(
                "자동으로 확정하지 못한 인원·미동의 검출이 있습니다 — ‘검수’ 화면에서 "
                "확인해 출석부를 완성하세요."
            )
        else:
            st.info("모든 인원이 자동 확정되었습니다 — ‘출석부’ 화면에서 확인하세요.")
