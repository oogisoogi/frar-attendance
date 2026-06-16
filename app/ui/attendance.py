"""attendance.py — 출석 대시보드 (I9, 운영자 검토 대상 화면).

운영자가 직접 검토하여 **최종 출석부 양식을 지정할** 화면이다(state.yaml redesign:
출석부를 대시보드 형태로). 따라서 풍부하게 — 예배별 출석표, 부서/구역 필터, 기간
격자(매트릭스), 통계 카드, 그리고 엑셀 내려받기를 모두 제공한다.

표시만 한다(절대원칙 6):
  · 예배 출석표 = report.service_attendance(부서/구역 필터·검수완료율·pending 강조).
  · 기간 격자  = report.attendance_matrix(교인 × 예배 출석률).
  · 통계       = report.attendance_stats.
  · 엑셀       = report.export_service_attendance_xlsx / export_attendance_matrix_xlsx
                 → 임시파일로 만든 뒤 bytes 로 읽어 st.download_button(평문 사진/얼굴
                 이미지 없음 — 출석부는 텍스트·표만. 출석부는 교회 내부 문서라 실명
                 포함, audit 만 가명).

이 화면은 얼굴 이미지/crop 을 다루지 않는다(텍스트·수치만 — D-13 무관).
"""

from __future__ import annotations

import tempfile
from datetime import date, timedelta
from pathlib import Path

import streamlit as st

from app.services import persons, report

# 라벨링 인라인 편집 조작 주체(세션 역할 — 실명 아님, D-15 가명 원칙).
_BY = "교역자"


def _service_options(ctx):
    """선택용 예배 목록을 [(label, id)] 로 반환한다(최신순)."""
    rows = report._services_in_range(ctx.conn, "0001-01-01", "9999-12-31")
    opts = []
    for sid, sdate, stype, _status, _rd in reversed(rows):
        opts.append((f"{sdate} · {stype} (#{sid})", sid))
    return opts


def _distinct_filters(ctx):
    """부서/구역 선택지를 교인 목록에서 수집한다(표시용 — repo 경유)."""
    members = ctx.repo.list_members(ctx.conn)
    depts = sorted({m.department for m in members if m.department})
    dists = sorted({m.district for m in members if m.district})
    return depts, dists


def _status_emoji(status: str) -> str:
    return {
        "auto": "🟢",
        "pending": "🟡",
        "manual_confirmed": "✅",
        "manual_rejected": "❌",
    }.get(status, "")


def _render_service_tab(ctx) -> None:
    """예배 1건 출석부(표 + 필터 + 통계 + 엑셀)."""
    opts = _service_options(ctx)
    if not opts:
        st.info("처리한 예배가 없습니다 — ‘영상 처리’ 화면에서 먼저 영상을 처리하세요.")
        return

    labels = [o[0] for o in opts]
    sel = st.selectbox("예배 선택", labels, key="att_svc_sel")
    service_id = dict((o[0], o[1]) for o in opts)[sel]

    depts, dists = _distinct_filters(ctx)
    f1, f2 = st.columns(2)
    dept = f1.selectbox("부서/교구 필터", ["(전체)"] + depts, key="att_svc_dept")
    dist = f2.selectbox("구역 필터", ["(전체)"] + dists, key="att_svc_dist")
    dept_v = None if dept == "(전체)" else dept
    dist_v = None if dist == "(전체)" else dist

    try:
        sa = report.service_attendance(
            service_id, conn=ctx.conn, repo=ctx.repo,
            department=dept_v, district=dist_v,
        )
    except LookupError as exc:
        st.error(str(exc))
        return
    except Exception as exc:
        st.error(f"출석부를 불러오지 못했습니다(기술 정보: {exc}).")
        return

    s = sa.summary
    st.markdown(f"### {sa.date} · {sa.type}")
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("출석(연인원)", s.present)
    c2.metric("검수대기", s.pending)
    c3.metric("검수완료율", f"{s.review_complete_ratio * 100:.0f}%")
    c4.metric("미동의 검출", s.unknown_count)
    # 미식별 포함 추정 총원(카운트 전용 — 인물 식별과 별개의 '몇 명쯤' 지표).
    est = ctx.repo.get_service_estimate(ctx.conn, service_id)
    c5.metric("추정 총원", f"약 {est[0]}명" if est else "—",
              help="영상에서 구별되는 사람 수 추정치(이름 식별과 무관한 집계 전용 — "
                   "화질 한계로 식별 불가한 분들까지 포함한 근사값입니다).")

    if s.pending > 0:
        st.warning(
            f"이 예배에 검수대기 {s.pending}명이 있습니다(아래 표에 🟡로 표시) — "
            "‘검수’ 화면에서 확인하면 출석부가 확정됩니다."
        )

    # ── 출석 표(pending 강조) ─────────────────────────────────────────────────
    table_rows = []
    for r in sa.rows:
        table_rows.append(
            {
                "": _status_emoji(r.status),
                "이름": r.name,
                "교번": r.church_number or "",
                "부서": r.department or "",
                "구역": r.district or "",
                "상태": r.status_label,
                "검출횟수": r.detection_count,
                "최고유사도": round(r.max_score, 3) if r.max_score is not None else "",
                "평균유사도": round(r.avg_score, 3) if r.avg_score is not None else "",
                "검수자": r.verified_by or "",
            }
        )
    if table_rows:
        st.dataframe(table_rows, use_container_width=True, hide_index=True)
    else:
        st.info("이 조건에 해당하는 출석 기록이 없습니다.")

    # ── 엑셀 내려받기(기본 양식 — 운영자 검토 후 최종양식 지정 대상) ────────────
    st.caption(
        "아래 엑셀은 **검증용 기본 양식**입니다 — 최종 출석부 양식은 이 대시보드를 "
        "검토하신 뒤 지정해 주세요."
    )
    if st.button("📥 이 예배 출석부 엑셀 만들기", key="att_svc_xlsx_btn"):
        try:
            data = _export_to_bytes(
                lambda out: report.export_service_attendance_xlsx(
                    service_id, out, conn=ctx.conn, repo=ctx.repo,
                    department=dept_v, district=dist_v,
                )
            )
            st.download_button(
                "엑셀 파일 내려받기",
                data=data,
                file_name=f"출석부_{sa.date}_{sa.type}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="att_svc_xlsx_dl",
            )
        except Exception as exc:
            st.error(f"엑셀을 만들지 못했습니다(기술 정보: {exc}).")


def _render_matrix_tab(ctx) -> None:
    """기간 출석 매트릭스(교인 × 예배 격자 + 출석률 + 엑셀)."""
    today = date.today()
    c1, c2 = st.columns(2)
    date_from = c1.date_input("시작일", today - timedelta(days=60), key="att_mx_from")
    date_to = c2.date_input("종료일", today, key="att_mx_to")

    depts, dists = _distinct_filters(ctx)
    f1, f2 = st.columns(2)
    dept = f1.selectbox("부서/교구 필터", ["(전체)"] + depts, key="att_mx_dept")
    dist = f2.selectbox("구역 필터", ["(전체)"] + dists, key="att_mx_dist")
    dept_v = None if dept == "(전체)" else dept
    dist_v = None if dist == "(전체)" else dist

    df_s, dt_s = date_from.isoformat(), date_to.isoformat()
    try:
        mx = report.attendance_matrix(
            df_s, dt_s, conn=ctx.conn, repo=ctx.repo,
            department=dept_v, district=dist_v,
        )
    except Exception as exc:
        st.error(f"출석 격자를 만들지 못했습니다(기술 정보: {exc}).")
        return

    st.metric("전체 출석률", f"{mx.overall_ratio * 100:.0f}%")

    if not mx.services:
        st.info("이 기간에 처리한 예배가 없습니다 — 기간을 넓혀 보세요.")
        return

    # ── R2 순 총 출석(1·2부 중복 제외) — '누락>중복' 정책: 단일 숫자로 은폐 금지 ──
    try:
        net = report.net_attendance(
            df_s, dt_s, conn=ctx.conn, repo=ctx.repo,
            department=dept_v, district=dist_v,
        )
        nc = st.columns(3)
        nc[0].metric("확정 출석(순인원)", f"{net.confirmed_total}명",
                     help=f"정식 {net.formal_confirmed} + 잠정 확정 {net.provisional_confirmed}. "
                          "1·2부 동일인은 1명으로 셈(strict 확정만).")
        nc[1].metric("1·2부 중복 의심", f"{net.cross_service_pending}건",
                     help="여러 예배에 나온 인물의 미확정(pending) 재매칭 — 교역자가 "
                          "'인물(라벨링)' 화면에서 동일인 확인/분리. 자동 병합하지 않습니다.")
        if net.pending_only:
            nc[2].metric("출석 미확정", f"{net.pending_only}명",
                         help="검수 대기(출석 여부 자체 미확정).")
        est_txt = " · ".join(f"{t} 약 {e}명" for _, t, e in net.estimated_per_service if e)
        if est_txt:
            st.caption(f"미식별 추정 인원(참고 — 출석 아님): {est_txt}")
    except Exception:
        pass  # 보조 요약 — 실패해도 격자는 표시

    headers = [f"{c.date}\n{c.type}" for c in mx.services]
    table_rows = []
    for mr in mx.rows:
        row = {
            "이름": mr.name,
            "교번": mr.church_number or "",
            "부서": mr.department or "",
        }
        for h, cell in zip(headers, mr.cells):
            row[h] = cell.status_label if cell.present else ""
        row["출석률"] = f"{mr.attendance_ratio * 100:.0f}%"
        table_rows.append(row)

    if table_rows:
        st.dataframe(table_rows, use_container_width=True, hide_index=True)
    else:
        st.info("이 조건에 해당하는 교인이 없습니다.")

    if st.button("📥 기간 출석 매트릭스 엑셀 만들기", key="att_mx_xlsx_btn"):
        try:
            data = _export_to_bytes(
                lambda out: report.export_attendance_matrix_xlsx(
                    df_s, dt_s, out, conn=ctx.conn, repo=ctx.repo,
                    department=dept_v, district=dist_v,
                )
            )
            st.download_button(
                "엑셀 파일 내려받기",
                data=data,
                file_name=f"출석매트릭스_{df_s}_{dt_s}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="att_mx_xlsx_dl",
            )
        except Exception as exc:
            st.error(f"엑셀을 만들지 못했습니다(기술 정보: {exc}).")


def _rep_thumb(ctx, member_id: int):
    """대표 crop 을 표시 시점 복호해 PNG bytes 로 반환한다(없으면 None — D-13).

    get_representative_face(암호문) → crypto.decrypt_image(표시 시점 복호). 반환 bytes
    는 호출부가 st.image 로 화면에만 그리고 폐기한다(디스크 0·세션 캐시 0). 휴면 인물·
    복호 실패는 None(사진 없음 표지).
    """
    try:
        rep = ctx.repo.get_representative_face(ctx.conn, member_id)
    except Exception:
        return None
    if rep is None or rep.crop_enc is None:
        return None
    try:
        return ctx.crypto.decrypt_image(rep.crop_enc)
    except Exception:
        return None


def _render_photo_board_tab(ctx) -> None:
    """사진 우선 출석부(§7.2) — 대표 썸네일 + 격자 + 잠정 인물 이름칸 인라인 편집.

    report.attendance_matrix(include_provisional=True)로 텍스트 격자를 받고(D-13 —
    report 는 사진 비취급), 행 머리의 대표 crop 썸네일은 UI 가 표시 시점 복호로
    *결합*한다. 잠정 인물 행은 이름칸이 편집 가능(입력 즉시 persons.name_person —
    라벨링 화면과 동일 동작의 인라인판). 정렬은 report 가 정식(이름순)→잠정(출석수 desc).
    """
    today = date.today()
    c1, c2 = st.columns(2)
    date_from = c1.date_input("시작일", today - timedelta(days=60), key="att_pb_from")
    date_to = c2.date_input("종료일", today, key="att_pb_to")
    df_s, dt_s = date_from.isoformat(), date_to.isoformat()

    try:
        mx = report.attendance_matrix(
            df_s, dt_s, conn=ctx.conn, repo=ctx.repo, include_provisional=True,
        )
    except Exception as exc:
        st.error(f"사진 출석부를 만들지 못했습니다(기술 정보: {exc}).")
        return

    st.metric("전체 출석률", f"{mx.overall_ratio * 100:.0f}%")
    if not mx.services:
        st.info("이 기간에 처리한 예배가 없습니다 — 기간을 넓혀 보세요.")
        return
    if not mx.rows:
        st.info("이 기간에 출석한 인물이 없습니다.")
        return

    st.caption(
        "사진을 보고 잠정 인물(라벨)에 바로 이름을 붙일 수 있습니다. 사진은 화면에만 "
        "잠깐 표시되며 따로 저장되지 않습니다. ●=출석 / ○=결석(노랑 ◐=검수대기)."
    )

    # ── 헤더(예배 열) ─────────────────────────────────────────────────────────
    head = st.columns([1, 2] + [1] * len(mx.services) + [1])
    head[0].markdown("**사진**")
    head[1].markdown("**이름**")
    for i, col in enumerate(mx.services):
        head[2 + i].markdown(f"**{col.date}**\n\n{col.type}")
    head[-1].markdown("**출석률**")

    # ── 행(대표 썸네일 + 이름칸 + 격자 + 출석률) ──────────────────────────────
    for mr in mx.rows:
        cols = st.columns([1, 2] + [1] * len(mx.services) + [1])
        # 대표 썸네일(표시 시점 복호 — 디스크 0, D-13).
        thumb = _rep_thumb(ctx, mr.member_id) if mr.is_provisional else None
        if mr.is_provisional:
            if thumb is not None:
                cols[0].image(thumb, width=72)
            else:
                cols[0].caption("사진 없음")
        else:
            cols[0].caption("—")

        # 이름칸: 잠정은 인라인 편집, 정식은 읽기 전용.
        if mr.is_provisional:
            _inline_name_edit(ctx, mr, cols[1])
        else:
            cols[1].markdown(mr.name)

        # 격자 칸.
        for i, cell in enumerate(mr.cells):
            if cell.present:
                mark = "◐" if cell.is_provisional else "●"
            else:
                mark = "○"
            cols[2 + i].markdown(f"<div style='text-align:center'>{mark}</div>",
                                 unsafe_allow_html=True)
        cols[-1].markdown(f"{mr.attendance_ratio * 100:.0f}%")


def _inline_name_edit(ctx, mr, col) -> None:
    """잠정 인물 행의 이름칸 인라인 편집(입력 → persons.name_person)."""
    mid = mr.member_id
    sub = col.columns([3, 1])
    new_name = sub[0].text_input(
        "이름", value="", key=f"att_pb_name_{mid}",
        placeholder=mr.name, label_visibility="collapsed",
    )
    if sub[1].button("저장", key=f"att_pb_save_{mid}"):
        if not (new_name or "").strip():
            col.error("이름을 입력해 주세요.")
            return
        try:
            persons.name_person(
                mid, new_name.strip(),
                conn=ctx.conn, repo=ctx.repo, audit=ctx.audit, by=_BY,
            )
            col.success(f"‘{new_name.strip()}’ 저장됨")
            st.rerun()
        except ValueError as exc:
            col.warning(str(exc))
        except Exception as exc:
            col.error(f"이름 저장 실패(기술 정보: {exc}).")


def _export_to_bytes(export_fn) -> bytes:
    """export_*_xlsx(out_path)를 임시파일로 호출한 뒤 bytes 로 읽어 반환한다.

    엑셀은 교회 내부 문서(실명 포함·얼굴 이미지 없음 — 텍스트·표만)이므로 디스크
    상시저장 금지 대상이 아니다. 다만 다운로드 버튼에 bytes 로 넘기기 위해 임시파일을
    경유하고 즉시 삭제한다(레포·운영 폴더 무오염). 한글 경로 안전(tempfile·pathlib).
    """
    with tempfile.TemporaryDirectory() as td:
        out_path = Path(td) / "export.xlsx"
        export_fn(out_path)
        return out_path.read_bytes()


def render(ctx) -> None:
    """출석 대시보드 화면을 그린다(예배별 / 기간 격자 탭)."""
    st.title("📊 출석부")
    st.caption(
        "예배별 출석표와 기간 출석 격자를 봅니다. 부서·구역으로 거를 수 있고, 엑셀로 "
        "내려받을 수 있습니다. 검수대기(🟡)는 ‘검수’ 화면에서 확정하면 사라집니다."
    )

    tab1, tab2, tab3 = st.tabs(
        ["예배별 출석부", "기간 출석 격자", "사진 출석부(라벨링)"]
    )
    with tab1:
        _render_service_tab(ctx)
    with tab2:
        _render_matrix_tab(ctx)
    with tab3:
        _render_photo_board_tab(ctx)
