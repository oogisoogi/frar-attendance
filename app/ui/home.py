"""home.py — 메인 대시보드 (⑥ 정제·운영자 비전·2026-06-15).

"보는 화면" — 운영자 4핵심지표를 한눈에 본다(기존 report 함수 재사용·신규 계산 0):
  ③ 전체 순출석(net·1·2부 dedup) · ② 1/2부 예배 출석 인원 · ④ 새신자 가능성(교적 최선
  매칭 저점=명단 부재 가능성·추정) · ① 주차별 출석부 요약(교구 집계).
운영지표(자동확정률·검수완료율·미동의·키백업·무결성)는 **삭제 0 — 하단 "운영 상세(접기)"**
로 이동·보존(K-1). 작업 기능(검수·라벨링·처리·등록)은 사이드바 【작업】 그룹(K-2).

표시만(절대원칙 6)·얼굴 이미지 0(텍스트·수치만·D-13 무관)·church.db 읽기 전용·거짓확정0
(O = auto+manual_confirmed 만, 검수대기/새신자 가능성은 추정 라벨·자동확정 0).
"""

from __future__ import annotations

import streamlit as st

from app.services import report
from app.services.attendance_matrix import iso_to_label

# ④ 새신자 가능성 저점 임계 — 교적 최선매칭이 인식 하한 미만이면 '명단 부재 가능성'(보수·
#   운영자 조정 가능).
_NEWCOMER_FALLBACK_THRESHOLD = 0.363


def _service_dates(ctx) -> list[str]:
    """처리된 예배의 distinct 날짜(최신순)."""
    rows = ctx.conn.execute(
        "SELECT DISTINCT date FROM services ORDER BY date DESC"
    ).fetchall()
    return [r[0] for r in rows]


def _confirmed_per_service(ctx, date_from: str, date_to: str) -> list[tuple]:
    """② 예배별 **확정 O**(auto+manual_confirmed) distinct 인원(거짓확정0 — 검수대기 제외)."""
    rows = ctx.conn.execute(
        "SELECT s.date, s.type, COUNT(DISTINCT a.member_id) "
        "FROM attendance a JOIN services s ON a.service_id = s.id "
        "WHERE s.date BETWEEN ? AND ? AND a.status IN ('auto','manual_confirmed') "
        "GROUP BY s.id ORDER BY s.date, s.type",
        (date_from, date_to),
    ).fetchall()
    return [(r[0], r[1], int(r[2])) for r in rows]


def _dept_summary(ctx, date_from: str, date_to: str) -> list[tuple]:
    """① 주차별 출석부 요약 — 교구별 확정 O distinct(읽기 전용·집계만·K-5)."""
    rows = ctx.conn.execute(
        "SELECT COALESCE(m.department, '(미상)') AS dept, COUNT(DISTINCT a.member_id) "
        "FROM attendance a JOIN members m ON a.member_id = m.id "
        "JOIN services s ON a.service_id = s.id "
        "WHERE s.date BETWEEN ? AND ? AND a.status IN ('auto','manual_confirmed') "
        "AND m.is_provisional = 0 GROUP BY dept ORDER BY dept",
        (date_from, date_to),
    ).fetchall()
    return [(r[0], int(r[1])) for r in rows]


def _newcomer_count(ctx):
    """④ 새신자 가능성 — 교적 최선매칭 저점(< 임계) 잠정 수(추정·거짓확정0). 엔진 없으면 None.

    naming_suggest(읽기 전용·제안만) 재사용 — top1 점수가 임계 미만이거나 후보가 없으면
    '명단 부재 가능성'(새신자 후보). 확정 아님(검수 유도용).
    """
    if getattr(ctx, "engine", None) is None:
        return None
    try:
        from app.services import naming_suggest
        thr = float(getattr(ctx.config, "MATCH_THRESHOLD", _NEWCOMER_FALLBACK_THRESHOLD))
        sugg = naming_suggest.suggest_names_for_provisionals(
            conn=ctx.conn, repo=ctx.repo, crypto=ctx.crypto, engine=ctx.engine,
            config=ctx.config, top_k=1,
        )
        n = sum(
            1 for s in sugg
            if not s.top_candidates or s.top_candidates[0].score < thr
        )
        return n, len(sugg), thr
    except Exception:
        return None


def _render_operations_detail(ctx) -> None:
    """▸ 운영 상세(접기) — 운영지표·안전 배너·키 백업·무결성(K-1 이동·삭제 0)."""
    with st.expander("▸ 운영 상세 (자동확정률·검수·안전·무결성)", expanded=False):
        # 안전 배너(미백업·스윕) — 보존(이동).
        _render_backup_banner(ctx)
        _render_sweep_banner(ctx)
        try:
            stats = report.attendance_stats(conn=ctx.conn, repo=ctx.repo)
        except Exception as exc:
            st.error(f"운영 통계를 불러오지 못했습니다(기술 정보: {exc}).")
            stats = None
        if stats is not None:
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("예배 수", f"{stats.services_count}")
            c2.metric("총 출석(연인원)", f"{stats.present_total}")
            c3.metric("자동 확정률", f"{stats.auto_confirm_ratio * 100:.0f}%")
            c4.metric("검수 완료율", f"{stats.review_complete_ratio * 100:.0f}%")
            c5, c6, c7, c8 = st.columns(4)
            c5.metric("자동확정", f"{stats.auto}")
            c6.metric("검수대기", f"{stats.pending}")
            c7.metric("확정/제외", f"{stats.manual_confirmed} / {stats.manual_rejected}")
            c8.metric("미동의 검출", f"{stats.unknown_count}")
        _render_integrity(ctx)


def _recent_services(ctx, limit: int = 8):
    rows = report._services_in_range(ctx.conn, "0001-01-01", "9999-12-31")
    return list(reversed(rows))[:limit]


def _render_backup_banner(ctx) -> None:
    try:
        backed_up = ctx.km.is_backed_up()
    except Exception as exc:
        st.warning(f"키 백업 상태를 확인하지 못했습니다(기술 정보: {exc}).")
        return
    if backed_up:
        st.success("🔐 암호화 키가 백업되어 있습니다(안전).")
        return
    st.error(
        "⚠️ **암호화 키가 아직 백업되지 않았습니다.** 이 키가 없으면 저장된 얼굴 "
        "데이터를 영영 복구할 수 없습니다 — 지금 백업해 주세요(외장 USB 등 별도 보관·D-12)."
    )
    with st.expander("🔑 지금 키 백업하기", expanded=True):
        passphrase = st.text_input("백업 비밀 문구", type="password", key="home_backup_pass")
        passphrase2 = st.text_input("비밀 문구 다시 입력", type="password", key="home_backup_pass2")
        if st.button("키 백업 실행", key="home_backup_btn"):
            if not passphrase:
                st.warning("비밀 문구를 입력해 주세요.")
            elif passphrase != passphrase2:
                st.warning("두 비밀 문구가 일치하지 않습니다 — 다시 입력해 주세요.")
            else:
                try:
                    out_path = ctx.km.backup(passphrase)
                    st.success(f"키를 백업했습니다: {out_path}\n이 PC 바깥(외장 USB 등)에 보관해 주세요.")
                except Exception as exc:
                    st.error(f"키 백업에 실패했습니다(기술 정보: {exc}).")


def _render_sweep_banner(ctx) -> None:
    res = ctx.sweep_result
    if not res:
        return
    if res.get("error"):
        st.warning(
            "시작 시 만료 데이터 자동 정리를 완료하지 못했습니다 — 다음 실행 시 자동 "
            f"재시도합니다(기술 정보: {res['error']})."
        )
    else:
        u = res.get("unknowns_purged", 0); v = res.get("videos_purged", 0)
        if u or v:
            st.info(f"시작 시 자동 정리: 미동의 검출 {u}건·검수 끝난 영상 {v}건 파기(D-13/D-14).")


def _render_integrity(ctx) -> None:
    try:
        result = ctx.audit.verify_chain(ctx.conn)
    except Exception as exc:
        st.warning(f"감사 로그 무결성을 확인하지 못했습니다(기술 정보: {exc}).")
        return
    if bool(result):
        st.caption(f"✅ 감사 로그 무결성 정상 — {getattr(result, 'message', '')}")
    else:
        st.error(f"🚨 감사 로그 무결성 경고 — {getattr(result, 'message', '기록 변조 가능성.')}")


def render(ctx) -> None:
    """메인 대시보드(보는 화면) — 핵심 4지표 + 주차별 요약 + 운영 상세(접기)."""
    st.title("🏠 출석 대시보드")
    st.caption("예배 영상 자동 인식 출석을 한눈에 봅니다(자동 + 사람 검수 하이브리드·거짓확정0).")

    # ── 주차 선택(K-4: 최근 주차 기본·기간 토글) ──────────────────────────────
    dates = _service_dates(ctx)
    if not dates:
        st.info("아직 처리한 예배가 없습니다 — ‘영상 처리’ 화면에서 예배를 등록·처리하세요.")
        st.divider(); _render_operations_detail(ctx); return
    options = ["전체 기간"] + dates  # dates=ISO(최신순)·표시는 YYMMDD(노션 라벨 일관)
    pick = st.selectbox(
        "주차 선택", options, index=1, key="home_week",
        format_func=lambda x: "전체 기간" if x == "전체 기간" else iso_to_label(x),
    )  # 기본=최신 주차
    if pick == "전체 기간":
        d_from, d_to, scope = dates[-1], dates[0], "전체 기간"
    else:
        d_from = d_to = pick; scope = iso_to_label(pick)

    # ── 핵심 4지표(기존 report 함수 재사용) ───────────────────────────────────
    try:
        net = report.net_attendance(d_from, d_to, conn=ctx.conn, repo=ctx.repo)
    except Exception as exc:
        st.error(f"순출석을 계산하지 못했습니다(기술 정보: {exc})."); net = None

    nc = _newcomer_count(ctx)
    conf_svc = _confirmed_per_service(ctx, d_from, d_to)  # ② 확정 O per service(거짓확정0)
    c1, c2, c3, c4 = st.columns(4)
    if net is not None:
        c1.metric("③ 순출석(net·중복제외)", f"{net.confirmed_total}",
                  help="확정(자동확정+검수확정) 순인원. 1·2부 동일인 중복 제외.")
        # ② 1/2부 — ★확정 O만(검수대기 제외·거짓확정0)
        bu1 = sum(p for _d, t, p in conf_svc if "1부" in t)
        bu2 = sum(p for _d, t, p in conf_svc if "2부" in t)
        c2.metric("② 1부 확정", f"{bu1}", help="자동확정+검수확정만(검수대기 제외).")
        c3.metric("② 2부 확정", f"{bu2}", help="자동확정+검수확정만(검수대기 제외).")
        if net.cross_service_pending:
            c1.caption(f"+ 중복의심 {net.cross_service_pending}건(검수 대기)")
    if nc is None:
        c4.metric("④ 새신자 가능성", "—", help="엔진 미로드 시 계산 불가")
    else:
        n_new, n_prov, thr = nc
        c4.metric("④ 새신자 가능성", f"{n_new}명",
                  help=f"잠정 {n_prov}명 중 교적 최선매칭 < {thr:.3f}(명단 부재 가능성·추정·검수 유도). 자동등록 0.")

    st.caption(f"※ 표시 기준: {scope} · O = 자동확정+검수확정만(거짓확정0)·검수대기/새신자는 추정.")
    st.divider()

    # ── ① 주차별 출석부 요약(교구 집계·K-5) ───────────────────────────────────
    st.subheader("① 주차별 출석부 요약 (교구별 확정)")
    dept_rows = _dept_summary(ctx, d_from, d_to)
    if dept_rows:
        st.dataframe(
            [{"교구": d, "확정 출석": n} for d, n in dept_rows],
            use_container_width=True, hide_index=True,
        )
        st.caption("상세(목장·인물·엑셀·필터)는 ‘📊 출석부’ 화면에서 보세요.")
    else:
        st.caption("이 주차 확정 출석이 아직 없습니다(검수 진행 시 채워집니다).")

    # ── ② 1/2부 막대(확정 O만·거짓확정0) ──────────────────────────────────────
    if conf_svc:
        st.subheader("② 예배별(1/2부) 확정 출석 인원")
        st.bar_chart({f"{d} {t}": p for (d, t, p) in conf_svc})
        st.caption("확정(자동확정+검수확정)만 — 검수대기는 ‘🔎 검수’에서 확정 시 반영(거짓확정0).")

    # ── ④ 새신자 가능성 큐 안내(→ 검수) ───────────────────────────────────────
    if nc is not None and nc[0] > 0:
        st.subheader("④ 새신자 가능성")
        st.info(
            f"교적 명단과 닮지 않은 잠정 인물 **{nc[0]}명**(검수대기) — 새신자일 수 있습니다. "
            "‘🔎 검수’ 또는 ‘👥 인물(라벨링)’ 화면에서 확인·이름 확정하세요(자동 등록 안 함·거짓확정0)."
        )

    st.divider()

    # ── 최근 예배 ──────────────────────────────────────────────────────────────
    st.subheader("최근 예배")
    services = _recent_services(ctx)
    table_rows = []
    for sid, sdate, stype, sstatus, review_done_at in services:
        try:
            sa = report.service_attendance(sid, conn=ctx.conn, repo=ctx.repo)
            s = sa.summary
            est = ctx.repo.get_service_estimate(ctx.conn, sid)
            table_rows.append({
                "예배번호": sid, "날짜": sdate, "구분": stype, "출석": s.present,
                "추정 총원": f"약 {est[0]}명" if est else "-", "검수대기": s.pending,
                "검수완료": "✔" if review_done_at is not None else "",
            })
        except Exception:
            table_rows.append({"예배번호": sid, "날짜": sdate, "구분": stype,
                               "출석": "-", "추정 총원": "-", "검수대기": "-", "검수완료": ""})
    if table_rows:
        st.dataframe(table_rows, use_container_width=True, hide_index=True)

    st.divider()
    # ── ▸ 운영 상세(접기·K-1 이동·삭제 0) ─────────────────────────────────────
    _render_operations_detail(ctx)
