"""review.py — 검수 (I9).

자동으로 확정하지 못한 출석(검수대기)과 미동의 검출(unknown)을 교역자가 빠르게
확정/부정/회수/무시하는 화면이다. 조립·표시만 한다(절대원칙 6):
  · 큐 구성 = review.build_review_queue(엔진·암호화 주입).
  · pending 출석 = 1클릭 확정(confirm_attendance)/부정(reject_attendance).
  · unknown 카드 = crop 표시 + 후보 버튼으로 회수(resolve_unknown_as_member)/무시
    (ignore_unknown).

D-13 평문 crop 비영속(절대원칙 5):
  ReviewQueue.unknowns[*].crop_png 는 복호 평문 PNG bytes 다. 이를 **st.image(bytes)
  로 화면에만** 그리고, 디스크에 저장하거나 외부로 전송하지 않는다(메모리에서만 —
  표시 후 폐기). 큐 객체 자체도 세션에 영속하지 않는다(매 렌더 재구성).

검수자(verified_by)는 세션 역할 문자열을 쓴다(실명 아님 — audit user·verified_by).
"""

from __future__ import annotations

import streamlit as st

from app.services import enrollment, naming_suggest, persons, report, review


# 검수자 역할(세션) — 실명 아님(audit user·verified_by, D-15 가명 원칙 정합).
_DEFAULT_REVIEWER = "교역자"


def _service_options(ctx):
    """선택용 예배 목록을 [(label, id)] 로 반환한다(최신순)."""
    rows = report._services_in_range(ctx.conn, "0001-01-01", "9999-12-31")
    return [
        (f"{sdate} · {stype} (#{sid})", sid)
        for sid, sdate, stype, _status, _rd in reversed(rows)
    ]


def _member_name(ctx, member_id):
    """가명 member_id 를 표시용 이름으로 푼다(없으면 번호 표시 — 표시만)."""
    if member_id is None:
        return "(미상)"
    try:
        m = ctx.repo.get_member(ctx.conn, member_id)
        if m is not None:
            return f"{m.name} ({m.church_number or member_id})"
    except Exception:
        pass
    return f"교인 #{member_id}"


def _provisional_rep_crop(ctx, member_id):
    """잠정 인물 pending 행의 대표 crop 을 표시 시점 복호해 PNG bytes 로 반환한다(§7.3).

    잠정 인물은 이름이 없어(라벨뿐) 사진이 신원 단서다 — pending 행에 대표 얼굴을 붙여
    교역자가 사진으로 확정/제외하게 돕는다. 정식 교인이거나 대표 부재·복호 실패·휴면이면
    None(사진 표시 생략). ReviewItem 은 무변경 — UI 가 crop 을 **별도 조회**한다.

    D-13: 반환 bytes 는 호출부가 st.image 로 화면에만 그리고 폐기(디스크 0·세션 캐시 0).
    """
    if member_id is None:
        return None
    try:
        m = ctx.repo.get_member(ctx.conn, member_id)
        if m is None or not getattr(m, "is_provisional", 0):
            return None  # 정식 교인은 사진 결합 불필요(이름이 단서).
        rep = ctx.repo.get_representative_face(ctx.conn, member_id)
        if rep is None or rep.crop_enc is None:
            return None
        return ctx.crypto.decrypt_image(rep.crop_enc)
    except Exception:
        return None


# ═════════════════════════════════════════════════════════════════════════════
# 비교 검수(②·2026-06-16): 영상 캡처 ↔ 교적 갤러리 후보 나란히 → 1클릭 귀속
# ═════════════════════════════════════════════════════════════════════════════
# 진단#1: 갤러리 확대로 마진게이트(best−2nd)가 자동귀속의 관문이 됨 → 교역자가 영상과
# 교적사진을 비교해 1클릭 귀속하는 것이 현실적 회복. 거짓확정0: 낮은 임계(0.363~)는 *후보
# 제시*에만·실 귀속은 교역자 명시 1클릭(자동확정 0). 생체경계: crop·교적사진=st.image 화면만·
# 디스크/세션 0·★노션 미전송. 재사용: _provisional_rep_crop·naming_suggest·promote_returning.
_COMPARE_TOP_N = 3  # R-2


def _formal_photo_png(ctx, member_id):
    """정식 교인의 교적사진(photos.image_enc) 첫 장을 표시 시점 복호해 PNG bytes 로 반환.

    D-13: 반환 bytes 는 호출부가 st.image 로 화면에만 그리고 폐기(디스크/세션 0·노션 0).
    없거나 복호 실패면 None(사진 생략).
    """
    try:
        ps = ctx.repo.list_photos_for_member(ctx.conn, member_id)
        if ps:
            return ctx.crypto.decrypt_image(bytes(ps[0].image_enc))
    except Exception:
        return None
    return None


def _do_compare_promote(ctx, prov_id, target_id, reviewer) -> None:
    """교역자 1클릭 귀속 — promote_person_returning(잠정→교적) + 그 출석을 교역자 확정(O).

    거짓확정0: 자동 아님(교역자 명시 클릭). promote 는 ADD-only·출석 재배선(merge_attendance
    는 pending 유지)이므로, 식별된 출석을 manual_confirmed(교역자 확정·verified_by)로 올린다.
    """
    from datetime import datetime
    try:
        target = ctx.repo.get_member(ctx.conn, target_id)
        res = persons.promote_person_returning(
            prov_id, target_id, conn=ctx.conn, repo=ctx.repo, crypto=ctx.crypto,
            audit=ctx.audit, by=reviewer,
        )
        # 재배선된 출석(pending) → 교역자 확정(manual_confirmed·O). 가명 추적은 promote audit.
        now = datetime.now().isoformat()
        ctx.conn.execute(
            "UPDATE attendance SET status='manual_confirmed', verified_by=?, verified_at=? "
            "WHERE member_id=? AND status='pending'",
            (reviewer, now, target_id),
        )
        nm = getattr(target, "name", None) or f"교인 #{target_id}"
        st.success(f"‘{nm}’으로 귀속·출석 확정했습니다(사진 {res['faces_copied']}장 추가·기존 인식 유지).")
        st.rerun()
    except Exception as exc:  # noqa: BLE001
        st.error(f"귀속에 실패했습니다(기술 정보: {exc}).")


def _render_one_compare(ctx, prov_id, suggestion, reviewer, floor) -> None:
    """잠정 1명 — 영상 캡처(크게) ↔ 교적 후보(나란히·점수·교구·교적사진) + 1클릭/검색."""
    with st.container(border=True):
        left, right = st.columns([1, 3])
        with left:
            crop = _provisional_rep_crop(ctx, prov_id)
            if crop is not None:
                # ① 크게(여백 확대=육안용). ★인식은 alignCrop 별도라 표시 크기·여백과 무관.
                st.image(crop, width=200, caption=f"잠정 #{prov_id} · 영상 캡처")
            else:
                st.caption(f"잠정 #{prov_id} · 사진 없음")
        with right:
            cands = list(suggestion.top_candidates) if suggestion else []
            shown = [c for c in cands if c.score >= floor][:_COMPARE_TOP_N]
            if not shown:
                st.info("교적 명단과 닮은 후보가 없습니다(새신자 가능성) — 아래 ‘명단에서 직접 찾기’ "
                        "또는 ‘인물’ 화면에서 새 교인 등록을 검토하세요.")
            for c in shown:
                cc1, cc2, cc3 = st.columns([1, 2, 1])
                photo = _formal_photo_png(ctx, c.member_id)
                if photo is not None:
                    cc1.image(photo, width=110)
                else:
                    cc1.caption("교적사진 없음")
                m = ctx.repo.get_member(ctx.conn, c.member_id)
                cc2.write(f"**{c.name or f'교인 #{c.member_id}'}**")
                cc2.caption(f"닮음 점수 {c.score:.3f} · {getattr(m, 'department', '') or ''} (추정·육안 확인)")
                if cc3.button("✅ 이 사람", key=f"cmp_go_{prov_id}_{c.member_id}"):
                    _do_compare_promote(ctx, prov_id, c.member_id, reviewer)
            with st.expander("🔎 명단에서 직접 찾기(후보에 없을 때)"):
                nm = st.text_input("이름", key=f"cmp_search_{prov_id}", placeholder="예: 홍길동")
                if nm and st.button("이 이름으로 귀속", key=f"cmp_searchgo_{prov_id}"):
                    found, status = enrollment.resolve_member_by_name(ctx.conn, ctx.repo, nm.strip())
                    if status == "ok":
                        _do_compare_promote(ctx, prov_id, found, reviewer)
                    elif status == "ambiguous":
                        st.warning("동명 정식 교인이 여러 명입니다 — ‘인물’ 화면에서 구분해 주세요.")
                    else:
                        st.warning("그 이름의 정식 교인을 찾지 못했습니다(철자·등록 확인).")


def _render_compare_review(ctx, service_id, reviewer) -> None:
    """이 예배의 pending 잠정 인물 → 영상 ↔ 교적 후보 비교 검수(거짓확정0·생체 화면만)."""
    rows = ctx.conn.execute(
        "SELECT DISTINCT a.member_id FROM attendance a JOIN members m ON a.member_id = m.id "
        "WHERE a.service_id = ? AND a.status = 'pending' AND m.is_provisional = 1 "
        "ORDER BY a.member_id",
        (service_id,),
    ).fetchall()
    prov_ids = [int(r[0]) for r in rows]
    if not prov_ids:
        return
    st.subheader(f"🪪 이름 확정 — 영상 ↔ 교적 후보 비교 ({len(prov_ids)}명)")
    st.caption(
        "영상 캡처와 교적사진을 **눈으로 비교**해 같은 사람이면 [✅ 이 사람] 1클릭으로 귀속·"
        "출석 확정합니다(자동 확정 안 함·거짓확정0). 사진은 화면에만 표시(저장·외부 전송 0)."
    )
    try:
        floor = float(getattr(ctx.config, "MATCH_THRESHOLD", 0.363))  # R-3 검수용 표시 하한
        sugg = {
            s.person_id: s
            for s in naming_suggest.suggest_names_for_provisionals(
                conn=ctx.conn, repo=ctx.repo, crypto=ctx.crypto, engine=ctx.engine,
                config=ctx.config, only_member_ids=prov_ids, top_k=_COMPARE_TOP_N,
            )
        }
    except Exception as exc:  # noqa: BLE001
        st.caption(f"교적 후보를 계산하지 못했습니다(기술 정보: {exc}).")
        sugg = {}
    for pid in prov_ids:
        _render_one_compare(ctx, pid, sugg.get(pid), reviewer, floor)


def _render_pending(ctx, queue, service_id, reviewer) -> None:
    """검수대기 출석 — 1클릭 확정/부정."""
    st.subheader(f"검수대기 출석 ({len(queue.pending)}명)")
    if not queue.pending:
        st.caption("검수대기 출석이 없습니다.")
        return

    for item in queue.pending:
        name = _member_name(ctx, item.member_id)
        # §7.3: 잠정 인물(이름 없음)은 대표 crop 을 별도 조회해 사진으로 단서 제공.
        #   D-13 — st.image(bytes) 로 화면에만, 디스크/세션 영속 0(표시 후 폐기).
        crop = _provisional_rep_crop(ctx, item.member_id)
        if crop is not None:
            cimg, c1, c2, c3 = st.columns([1, 3, 1, 1])
            cimg.image(crop, width=88)
        else:
            c1, c2, c3 = st.columns([4, 1, 1])
        c1.markdown(
            f"**{name}** — 검출 {item.detection_count}회 · 최고유사도 "
            f"{item.max_score:.3f} · 평균 {item.avg_score:.3f}"
        )
        if c2.button("✅ 확정", key=f"rv_conf_{service_id}_{item.member_id}"):
            try:
                review.confirm_attendance(
                    service_id, item.member_id,
                    conn=ctx.conn, repo=ctx.repo, audit=ctx.audit,
                    verified_by=reviewer,
                )
                st.success(f"{name} 출석을 확정했습니다.")
                st.rerun()
            except Exception as exc:
                st.error(f"확정에 실패했습니다(기술 정보: {exc}).")
        if c3.button("❌ 제외", key=f"rv_rej_{service_id}_{item.member_id}"):
            try:
                review.reject_attendance(
                    service_id, item.member_id,
                    conn=ctx.conn, repo=ctx.repo, audit=ctx.audit,
                    verified_by=reviewer,
                )
                st.success(f"{name} 을(를) 출석에서 제외했습니다.")
                st.rerun()
            except Exception as exc:
                st.error(f"제외 처리에 실패했습니다(기술 정보: {exc}).")


def _render_unknowns(ctx, queue, reviewer) -> None:
    """미동의 검출 — crop 표시(메모리만) + 후보 회수 / 무시."""
    st.subheader(f"미동의 검출 ({len(queue.unknowns)}건)")
    if not queue.unknowns:
        st.caption("미동의 검출이 없습니다.")
        return
    st.caption(
        "영상에서 잡혔지만 등록 교인과 자동으로 이어지지 않은 얼굴입니다. 아는 교인이면 "
        "후보 버튼으로 회수하고, 방문자/외부인이면 무시하세요(무시·회수 시 얼굴 이미지는 "
        "즉시 완전 삭제됩니다 — 개인정보 보호)."
    )

    for u in queue.unknowns:
        with st.container(border=True):
            cimg, cinfo = st.columns([1, 3])
            # D-13: crop_png 는 복호 평문 bytes — st.image 로 화면에만 표시(디스크 저장
            # ·외부 전송 0, 메모리에서만). 큐는 세션에 영속하지 않는다(매 렌더 재구성).
            if u.crop_png is not None:
                cimg.image(u.crop_png, caption=f"검출 #{u.unknown_id}", width=120)
            else:
                cimg.caption(f"검출 #{u.unknown_id}(이미지 없음)")

            cinfo.markdown(f"검출 시각 {u.seen_sec:.1f}초 — 후보:")
            if u.top_candidates:
                for cand in u.top_candidates:
                    name = _member_name(ctx, cand.member_id)
                    if cinfo.button(
                        f"↩️ {name} 로 회수 (유사도 {cand.score:.3f})",
                        key=f"rv_resolve_{u.unknown_id}_{cand.member_id}",
                    ):
                        try:
                            review.resolve_unknown_as_member(
                                u.unknown_id, cand.member_id,
                                conn=ctx.conn, repo=ctx.repo, audit=ctx.audit,
                                verified_by=reviewer,
                            )
                            st.success(f"{name} 의 출석으로 회수했습니다.")
                            st.rerun()
                        except ValueError as exc:
                            st.warning(str(exc))
                        except Exception as exc:
                            st.error(f"회수에 실패했습니다(기술 정보: {exc}).")
            else:
                cinfo.caption("닮은 후보를 찾지 못했습니다(등록 교인이 아닐 수 있습니다).")

            if cinfo.button(
                "🚫 방문자/무시(얼굴 즉시 삭제)", key=f"rv_ignore_{u.unknown_id}"
            ):
                try:
                    review.ignore_unknown(
                        u.unknown_id,
                        conn=ctx.conn, repo=ctx.repo, audit=ctx.audit,
                        verified_by=reviewer,
                    )
                    st.success("방문자로 처리하고 얼굴 이미지를 삭제했습니다.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"무시 처리에 실패했습니다(기술 정보: {exc}).")


def _render_blind_audit(ctx, reviewer) -> None:
    """blind audit — 자동확정(auto) 표본 무작위 재검수(CCP-2 · REVIEW C-2).

    auto 는 검수를 생략하므로 틀린 auto 가 조용히 잔류한다. 무작위(결정적·seed) 표본을
    교역자가 ‘맞음/틀림’으로 점검해 **조용한 오확정**을 잡아낸다(틀림→기존 reject 재사용).
    검출 안 된 출석자는 여기서 못 잡는다(그건 외부 수기 GT — 화면 안내).
    """
    from app.services import verification

    cfg = ctx.config
    n = int(getattr(cfg, "BLIND_AUDIT_SAMPLE_SIZE", 15))
    seed = int(getattr(cfg, "BLIND_AUDIT_SEED", 0))
    try:
        sample = verification.sample_auto_for_blind_audit(ctx.conn, n=n, seed=seed)
    except Exception:
        return
    if not sample:
        return
    # 이미 재검수한 (service,member) 는 제외(판정 1회면 충분 — 재노출 방지).
    judged = set()
    for tgt, detail in ctx.conn.execute(
        "SELECT target, detail FROM audit_log WHERE action='blind_audit'"
    ).fetchall():
        if tgt is not None and detail and "service=" in detail:
            try:
                judged.add((int(detail.split("service=")[1].split()[0]), int(tgt)))
            except (ValueError, IndexError):
                pass
    todo = [it for it in sample if (it.service_id, it.member_id) not in judged]

    res = verification.blind_audit_results(ctx.conn)
    with st.expander(
        f"🎲 자동확정 무작위 재검수(blind audit) — 남은 {len(todo)}건 / 누적 "
        f"{res['sampled']}건 점검(오확정 {res['fail']})", expanded=False,
    ):
        st.caption(
            "자동으로 확정된 출석 중 일부를 무작위로 다시 확인합니다. 사진(또는 이름)을 보고 "
            "‘맞음/틀림’을 눌러 주세요. 틀린 자동확정을 찾아내 출석부를 바로잡습니다. "
            "※ 영상에 아예 안 잡힌 분은 여기서 알 수 없습니다(별도 수기 인원 점검 필요)."
        )
        if res["false_positive_rate"] is not None:
            st.metric("표본 오확정률(검출된 auto 한정)", f"{res['false_positive_rate']:.0%}")
        if not todo:
            st.info("이번 표본은 모두 점검했습니다 ✅")
            return
        for it in todo[:n]:
            c = st.columns([1, 2, 1, 1])
            with c[0]:
                crop = _provisional_rep_crop(ctx, it.member_id) if it.is_provisional else None
                if crop:
                    st.image(crop, width=64)
                else:
                    st.caption("사진 없음")
            who = _member_name(ctx, it.member_id)
            sc = f"{it.max_score:.3f}" if it.max_score is not None else "-"
            c[1].markdown(f"**{who}**\n\n{it.service_type} · 점수 {sc} · {it.detection_count}회")
            key = f"{it.service_id}_{it.member_id}"
            if c[2].button("맞음", key=f"ba_pass_{key}"):
                try:
                    review.record_blind_audit(
                        it.service_id, it.member_id, verdict="pass",
                        conn=ctx.conn, repo=ctx.repo, audit=ctx.audit, verified_by=reviewer)
                    st.rerun()
                except Exception as exc:
                    st.error(f"기록 실패(기술 정보: {exc}).")
            if c[3].button("틀림", key=f"ba_fail_{key}"):
                try:
                    review.record_blind_audit(
                        it.service_id, it.member_id, verdict="fail",
                        conn=ctx.conn, repo=ctx.repo, audit=ctx.audit, verified_by=reviewer)
                    st.warning(f"‘{who}’ 자동확정을 틀림으로 정정했습니다.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"기록 실패(기술 정보: {exc}).")


def render(ctx) -> None:
    """검수 화면을 그린다(예배 선택 → 큐 → 확정/부정/회수/무시)."""
    st.title("🔎 검수")
    st.caption(
        "자동으로 확정하지 못한 출석과 미동의 검출을 빠르게 정리합니다. 모두 정리되면 "
        "‘출석부’ 화면의 검수완료율이 100%가 됩니다."
    )

    # blind audit(자동확정 무작위 재검수)는 예배 큐와 직교 — 항상 노출.
    _render_blind_audit(ctx, _DEFAULT_REVIEWER)

    if ctx.engine is None:
        st.error(
            "얼굴 인식 모델이 준비되지 않아 검수(후보 재계산)를 진행할 수 없습니다.\n"
            + (ctx.engine_error or "모델 파일을 확인해 주세요.")
        )
        return

    opts = _service_options(ctx)
    if not opts:
        st.info("처리한 예배가 없습니다 — ‘영상 처리’ 화면에서 먼저 영상을 처리하세요.")
        return

    sel = st.selectbox("검수할 예배 선택", [o[0] for o in opts], key="rv_svc_sel")
    service_id = dict((o[0], o[1]) for o in opts)[sel]
    reviewer = _DEFAULT_REVIEWER

    try:
        queue = review.build_review_queue(
            service_id,
            conn=ctx.conn, repo=ctx.repo, crypto=ctx.crypto,
            engine=ctx.engine, config=ctx.config,
        )
    except ValueError as exc:
        st.error(str(exc))
        return
    except Exception as exc:
        st.error(f"검수 큐를 불러오지 못했습니다(기술 정보: {exc}).")
        return

    if not queue.pending and not queue.unknowns:
        st.success("이 예배는 검수할 항목이 없습니다(검수 완료) ✅")
        return

    # ② 비교 검수(영상 ↔ 교적 후보) — 이름 확정의 주 도구(거짓확정0·생체 화면만).
    _render_compare_review(ctx, service_id, reviewer)
    st.divider()
    _render_pending(ctx, queue, service_id, reviewer)
    st.divider()
    _render_unknowns(ctx, queue, reviewer)
