"""persons.py — 인물(라벨링) 화면 (P-E, §7.1 "이름 붙이기").

비개발자 교역자가 **사진만 보고** 잠정 인물의 신원을 다듬는 화면이다. 조립·표시만
한다(절대원칙 4 — 서비스 계층만 호출):
  · 카드 격자 = persons.build_person_board(triage·전체보기·휴면 구획).
  · 병합 제안 띠 = persons.suggest_merges(최근접 이웃 — 두 대표 사진 나란히).
  · 액션 = persons.name_person / merge_persons / split_person / optout_person.
  · 동명 검색 = repository.list_members(이름 일치 — 정식 교인 중복 회수 보조).

D-13 평문 crop 비영속(절대원칙 3):
  PersonCard.rep_crop_png·MergeSuggestion.crop_*_png·[자세히]의 exemplar crop 은
  모두 복호 평문 PNG bytes 다. 이를 **st.image(bytes)로 화면에만** 그리고, 디스크에
  저장하거나 외부로 전송하지 않는다(메모리에서만 — 표시 후 폐기). board·suggestions·
  exemplar 목록은 **매 렌더 재구성**하며 세션(st.session_state)에 영속하지 않는다.
  세션에는 확인 다이얼로그용 *비식별 플래그*(member_id 정수)만 둔다 — crop bytes 0.

조작 주체(by)는 세션 역할 문자열을 쓴다(실명 아님 — audit user·D-15 가명 원칙).
"""

from __future__ import annotations

import streamlit as st

from app.services import persons


# 조작 주체 역할(세션) — 실명 아님(audit user, D-15 가명 원칙 정합).
_BY = "교역자"


# ═════════════════════════════════════════════════════════════════════════════
# 동명 정식 교인 검색(이름 부여 보조 — §4.7 중복 창설 회수)
# ═════════════════════════════════════════════════════════════════════════════
def _same_name_members(ctx, name: str) -> list:
    """입력 이름과 같은 이름의 **정식 교인**을 찾는다(표시만 — repo 경유).

    정식 교인 중복 창설(같은 사람이 잠정 인물로 또 잡힘)을 사람이 알아채도록, 부여하려는
    이름과 동명인 정식 교인을 보여 준다. 직접 SQL 금지 — list_members 후 파이썬 필터.
    """
    name = (name or "").strip()
    if not name:
        return []
    try:
        members = ctx.repo.list_members(ctx.conn)
    except Exception:
        return []
    return [
        m for m in members
        if not getattr(m, "is_provisional", 0) and (m.name or "").strip() == name
    ]


# ═════════════════════════════════════════════════════════════════════════════
# 카드 1장 렌더(대표 crop·이름칸·출석·[자세히])
# ═════════════════════════════════════════════════════════════════════════════
def _render_card(ctx, card, *, selectable: bool) -> None:
    """잠정 인물 카드 1장을 그린다(§7.1 — 대표 사진·이름칸·출석·저품질·[자세히]).

    Args:
        card: persons.PersonCard(rep_crop_png 는 표시 시점 복호 평문 — 표시 후 폐기).
        selectable: 병합 다중선택 체크박스를 노출할지(휴면·triage 카드만 True 권장).
    """
    mid = card.member_id
    with st.container(border=True):
        # ── 대표 사진(D-13: st.image(bytes) — 화면에만, 디스크 0) ──────────────
        if card.dormant:
            st.caption("🗂️ 보존기한 경과로 사진이 삭제됨")
        elif card.rep_crop_png is not None:
            st.image(card.rep_crop_png, width=140)
        else:
            st.caption("사진 없음")

        # ── 라벨 + 출석 + 배지 ────────────────────────────────────────────────
        badge = " · ⚠️저품질" if card.low_quality and not card.dormant else ""
        last = f" · 최근 {card.last_seen_date}" if card.last_seen_date else ""
        st.markdown(f"**{card.label}** — 출석 {card.attendance_count}회{last}{badge}")

        # ── 병합 다중선택 체크박스(선택) ──────────────────────────────────────
        if selectable and not card.dormant:
            st.checkbox(
                "합치기 선택", key=f"pm_pick_{mid}",
                help="2명 이상 선택하면 아래에서 한 번에 합칠 수 있습니다.",
            )

        # ── 이름칸(입력 → name_person) + 동명 정식 교인 검색 표시 ──────────────
        ncol, bcol = st.columns([3, 1])
        new_name = ncol.text_input(
            "이름", value="", key=f"pn_name_{mid}",
            placeholder="실명을 입력하고 ‘이름 저장’",
            label_visibility="collapsed",
        )
        same = _same_name_members(ctx, new_name)
        if same:
            names = ", ".join(
                f"{m.name}({m.church_number or m.id})" for m in same[:5]
            )
            st.warning(
                f"같은 이름의 등록 교인이 있습니다 — {names}. 같은 분이면 ‘합치기’로 "
                "이어 주세요(중복 등록 방지)."
            )
        if bcol.button("이름 저장", key=f"pn_save_{mid}"):
            if not (new_name or "").strip():
                st.error("이름을 입력해 주세요.")
            else:
                try:
                    persons.name_person(
                        mid, new_name.strip(),
                        conn=ctx.conn, repo=ctx.repo, audit=ctx.audit, by=_BY,
                    )
                    st.success(f"이름을 ‘{new_name.strip()}’ 로 저장했습니다.")
                    st.rerun()
                except ValueError as exc:
                    st.warning(str(exc))
                except Exception as exc:
                    st.error(f"이름 저장에 실패했습니다(기술 정보: {exc}).")

        # ── [자세히] 토글(exemplar 전부 + 분리 + 삭제) ────────────────────────
        if st.toggle("자세히", key=f"pn_detail_{mid}"):
            _render_detail(ctx, card)


def _render_detail(ctx, card) -> None:
    """[자세히] — exemplar crop 전부 표시 + 분리(체크) + 삭제(거부) 확인 다이얼로그.

    exemplar crop 은 표시 시점 복호(crypto.decrypt_image)해 st.image 로만 그린다(D-13 —
    디스크 0·세션 캐시 0·매 렌더 재구성). 휴면 인물은 exemplar 가 없으므로 안내만 한다.
    """
    mid = card.member_id

    if card.dormant:
        st.caption("이 인물은 보존기한이 지나 얼굴 사진이 삭제되었습니다(이름·출석만 남음).")
    else:
        # ── exemplar crop 전부(표시 시점 복호 — 표시 후 폐기, D-13) ────────────
        try:
            faces = ctx.repo.list_person_faces(ctx.conn, mid)
        except Exception as exc:
            st.error(f"얼굴 사진 목록을 불러오지 못했습니다(기술 정보: {exc}).")
            faces = []

        st.caption("이 인물의 얼굴 사진 — 다른 사람이 섞였으면 체크 후 ‘분리’하세요.")
        split_ids: list[int] = []
        if faces:
            cols = st.columns(min(len(faces), 5))
            for i, f in enumerate(faces):
                col = cols[i % len(cols)]
                png = None
                if f.crop_enc is not None:
                    try:
                        # 표시 시점 복호 — 표시 후 폐기(메모리에서만).
                        png = ctx.crypto.decrypt_image(f.crop_enc)
                    except Exception:
                        png = None
                if png is not None:
                    col.image(png, width=110)
                else:
                    col.caption("(사진 없음)")
                if col.checkbox("다른 사람", key=f"pn_split_{mid}_{f.id}"):
                    split_ids.append(f.id)
        else:
            st.caption("표시할 얼굴 사진이 없습니다.")

        # ── 분리(split_person) ────────────────────────────────────────────────
        if st.button("✂️ 선택한 사진을 다른 사람으로 분리", key=f"pn_dosplit_{mid}"):
            if not split_ids:
                st.error("분리할 사진을 한 장 이상 체크해 주세요.")
            else:
                try:
                    new_id = persons.split_person(
                        mid, split_ids,
                        conn=ctx.conn, repo=ctx.repo, audit=ctx.audit, by=_BY,
                    )
                    st.success(
                        f"선택한 {len(split_ids)}장을 새 인물(미확인-{new_id:04d})로 "
                        "분리했습니다."
                    )
                    st.rerun()
                except ValueError as exc:
                    st.warning(str(exc))
                except Exception as exc:
                    st.error(f"분리에 실패했습니다(기술 정보: {exc}).")

    # ── 삭제(거부) — 확인 다이얼로그(2단계) ──────────────────────────────────
    confirm_key = f"pn_optout_confirm_{mid}"
    if not st.session_state.get(confirm_key):
        if st.button("🗑️ 이 사람 삭제(방문자·본인 거부)", key=f"pn_optout_{mid}"):
            st.session_state[confirm_key] = True
            st.rerun()
    else:
        st.error(
            "이 인물의 얼굴 데이터와 기록이 **완전히 삭제**됩니다(되돌릴 수 없습니다). "
            "정말 삭제하시겠습니까?"
        )
        c1, c2 = st.columns(2)
        if c1.button("예, 완전 삭제", key=f"pn_optout_yes_{mid}"):
            try:
                res = persons.optout_person(
                    mid, conn=ctx.conn, repo=ctx.repo, audit=ctx.audit, by=_BY,
                )
                st.session_state.pop(confirm_key, None)
                st.success(
                    f"완전히 삭제했습니다(얼굴 {res['faces_deleted']}장·검출 "
                    f"{res['unknowns_deleted']}건 삭제)."
                )
                st.rerun()
            except Exception as exc:
                st.error(f"삭제에 실패했습니다(기술 정보: {exc}).")
        if c2.button("취소", key=f"pn_optout_no_{mid}"):
            st.session_state.pop(confirm_key, None)
            st.rerun()


# ═════════════════════════════════════════════════════════════════════════════
# 병합 제안 띠(suggest_merges — 두 대표 사진 나란히)
# ═════════════════════════════════════════════════════════════════════════════
def _render_merge_suggestions(ctx) -> None:
    """상단 병합 제안 띠 — 최근접 이웃 쌍을 두 대표 사진 나란히 + [합치기]/[다른 사람].

    suggest_merges 는 엔진이 필요하다(없으면 안내만). 동시 등장 기록이 있는 쌍은
    차단하지 않고 확인 후 override 병합한다(§5.5.2 — 프로젝션·반사 거짓 전제 대비).
    crop 은 표시 시점 복호 평문(suggest_merges 내부) — st.image 로만, 표시 후 폐기.
    """
    if ctx.engine is None:
        return
    try:
        suggestions = persons.suggest_merges(
            conn=ctx.conn, repo=ctx.repo, crypto=ctx.crypto,
            engine=ctx.engine, config=ctx.config,
        )
    except Exception as exc:
        st.caption(f"병합 제안을 계산하지 못했습니다(기술 정보: {exc}).")
        return

    if not suggestions:
        return

    st.subheader(f"🔗 합칠 만한 인물 제안 ({len(suggestions)}쌍)")
    st.caption(
        "닮은 잠정 인물 쌍입니다 — 같은 분이면 ‘합치기’, 다른 분이면 ‘다른 사람’을 "
        "누르세요. 같은 화면에 동시에 나온 기록이 있으면 한 번 더 확인합니다."
    )
    # 한 화면 과밀 방지 — 상위 일부만(나머지는 합쳐지면서 자연 감소).
    for sug in suggestions[:8]:
        _render_one_suggestion(ctx, sug)


def _render_one_suggestion(ctx, sug) -> None:
    """병합 제안 1쌍을 그린다(두 대표 사진 + 유사도 + [합치기]/[다른 사람])."""
    a, b = sug.member_a, sug.member_b
    pair_key = f"{a}_{b}"
    with st.container(border=True):
        ca, cb, cact = st.columns([1, 1, 2])
        if sug.crop_a_png is not None:
            ca.image(sug.crop_a_png, caption=f"미확인-{a:04d}", width=110)
        else:
            ca.caption(f"미확인-{a:04d}(사진 없음)")
        if sug.crop_b_png is not None:
            cb.image(sug.crop_b_png, caption=f"미확인-{b:04d}", width=110)
        else:
            cb.caption(f"미확인-{b:04d}(사진 없음)")

        cact.markdown(f"유사도 **{sug.score:.3f}**")
        if sug.co_appearance:
            cact.warning("같은 화면에 동시 등장한 기록이 있습니다.")

        dismiss_key = f"pm_dismiss_{pair_key}"
        if st.session_state.get(dismiss_key):
            cact.caption("다른 사람으로 표시함(이번 화면에서 숨김).")
            return

        if cact.button("합치기", key=f"pm_merge_{pair_key}"):
            _do_merge(ctx, a, b, override=False)
        if cact.button("다른 사람", key=f"pm_other_{pair_key}"):
            st.session_state[dismiss_key] = True
            st.rerun()

        # 동시 등장 확인 다이얼로그(merge 가 blocked 를 돌려준 경우 — override 재호출).
        confirm_key = f"pm_override_{pair_key}"
        if st.session_state.get(confirm_key):
            st.warning(st.session_state[confirm_key])
            o1, o2 = st.columns(2)
            if o1.button("그래도 합치기", key=f"pm_ovr_yes_{pair_key}"):
                _do_merge(ctx, a, b, override=True)
            if o2.button("취소", key=f"pm_ovr_no_{pair_key}"):
                st.session_state.pop(confirm_key, None)
                st.rerun()


def _do_merge(ctx, into_id: int, from_id: int, *, override: bool) -> None:
    """두 인물을 합친다(merge_persons). co_appearance blocked 면 확인 플래그 세팅 후 재유도.

    into = 작은 id(대표·이름 보유 권장 측을 결정적으로 — member_a). 동시 등장으로 막히면
    세션에 *경고 문구만* 담아(crop bytes 0) 확인 다이얼로그를 띄운다.
    """
    pair_key = f"{min(into_id, from_id)}_{max(into_id, from_id)}"
    into, frm = min(into_id, from_id), max(into_id, from_id)
    try:
        res = persons.merge_persons(
            into, frm,
            conn=ctx.conn, repo=ctx.repo, crypto=ctx.crypto, audit=ctx.audit,
            by=_BY, override_cannot_link=override,
        )
    except ValueError as exc:
        st.warning(str(exc))
        return
    except Exception as exc:
        st.error(f"합치기에 실패했습니다(기술 정보: {exc}).")
        return

    if res.get("blocked"):
        # 동시 등장 경고 — 확인 다이얼로그용 문구만 세션에 저장(비식별 텍스트).
        st.session_state[f"pm_override_{pair_key}"] = res.get(
            "message", "같은 화면에 동시 등장한 기록이 있습니다. 그래도 합치시겠습니까?"
        )
        st.rerun()
    else:
        st.session_state.pop(f"pm_override_{pair_key}", None)
        st.success(f"두 인물을 합쳤습니다(얼굴 {res.get('faces_moved', 0)}장 이동).")
        st.rerun()


# ═════════════════════════════════════════════════════════════════════════════
# 병합 다중선택(카드 2+ 선택 → 합치기)
# ═════════════════════════════════════════════════════════════════════════════
def _render_multi_merge(ctx, board) -> None:
    """카드 체크박스로 2명 이상 선택했을 때 한 번에 합치는 도구(§7.1 다중선택)."""
    picked: list[int] = []
    for grp in (board.triage, board.hidden, board.dormant):
        for c in grp:
            if st.session_state.get(f"pm_pick_{c.member_id}"):
                picked.append(c.member_id)
    picked = sorted(set(picked))
    if len(picked) < 2:
        return

    st.info(
        f"{len(picked)}명 선택됨: "
        + ", ".join(f"미확인-{p:04d}" for p in picked)
        + " — 모두 한 사람으로 합칩니다(가장 작은 번호로 모음)."
    )
    into = picked[0]

    # 1차: cannot-link 경고를 **존중**하며 합친다(override 안 함 — 안전 불변식 보존, P2E-1).
    #      단일 합치기와 동일하게, 같은 화면에 동시 등장한 쌍은 경고로 막고 별도 확인을 받는다.
    if st.button("✅ 선택한 인물 모두 합치기", key="pm_multi_merge"):
        ok = 0
        blocked: list[int] = []
        for frm in picked[1:]:
            try:
                res = persons.merge_persons(
                    into, frm,
                    conn=ctx.conn, repo=ctx.repo, crypto=ctx.crypto,
                    audit=ctx.audit, by=_BY, override_cannot_link=False,
                )
                if res.get("blocked"):
                    blocked.append(frm)        # 동시 등장 — 강제 병합 금지(확인 후에만)
                else:
                    ok += 1
            except Exception as exc:
                st.error(f"미확인-{frm:04d} 합치기 실패(기술 정보: {exc}).")
        if ok:
            st.success(f"{ok}명을 미확인-{into:04d} 로 합쳤습니다.")
        # 동시 등장으로 막힌 쌍은 세션에 담아 명시적 확인을 받는다(은밀한 override 금지).
        if blocked:
            st.session_state["pm_multi_blocked"] = {"into": into, "frm": blocked}
        st.rerun()

    # 2차: 동시 등장 경고가 있던 쌍만 — 사실을 보여주고 **명시적 확인** 후에만 override.
    pending = st.session_state.get("pm_multi_blocked")
    if pending and pending.get("into") == into:
        blk = pending.get("frm", [])
        st.warning(
            "다음 인물은 같은 화면에 동시 등장한 기록이 있어 자동으로 합치지 않았습니다: "
            + ", ".join(f"미확인-{p:04d}" for p in blk)
            + " — 같은 사람이 거울·화면에 비쳐 두 번 잡힌 경우가 아니라면 다른 사람일 수 있습니다."
        )
        b1, b2 = st.columns(2)
        if b1.button("그래도 합치기", key="pm_multi_ovr_yes"):
            ok2 = 0
            for frm in blk:
                try:
                    res = persons.merge_persons(
                        into, frm,
                        conn=ctx.conn, repo=ctx.repo, crypto=ctx.crypto,
                        audit=ctx.audit, by=_BY, override_cannot_link=True,
                    )
                    if not res.get("blocked"):
                        ok2 += 1
                except Exception as exc:
                    st.error(f"미확인-{frm:04d} 합치기 실패(기술 정보: {exc}).")
            st.session_state.pop("pm_multi_blocked", None)
            st.success(f"{ok2}명을 미확인-{into:04d} 로 합쳤습니다(동시 등장 경고 무시).")
            st.rerun()
        if b2.button("취소", key="pm_multi_ovr_no"):
            st.session_state.pop("pm_multi_blocked", None)
            st.rerun()


# ═════════════════════════════════════════════════════════════════════════════
# 화면 본체
# ═════════════════════════════════════════════════════════════════════════════
def _render_grid(ctx, cards, *, selectable: bool, cols_n: int = 3) -> None:
    """카드 목록을 격자로 그린다(열 수 cols_n)."""
    if not cards:
        st.caption("표시할 인물이 없습니다.")
        return
    for i in range(0, len(cards), cols_n):
        row = cards[i : i + cols_n]
        cols = st.columns(cols_n)
        for col, card in zip(cols, row):
            with col:
                _render_card(ctx, card, selectable=selectable)


_CLASS_LABELS = {
    "unclassified": "미분류",
    "returning": "기신자(오랜만)",
    "newcomer": "새신자",
    "visitor": "방문자",
}


def _render_classify_queue(ctx, board) -> None:
    """신규 인식 얼굴 분류 큐(R3) — 아직 분류 안 된 잠정 인물을 교역자가 기신자/새신자/
    방문자로 판정한다. 분류는 행정 라벨(매칭·출석 판정 무관 — 거짓확정 0).

    큐 대상 = 활성 잠정 인물 중 person_class='unclassified'(triage·hidden 합집합).
    분류 후 출석부에 배지로 표기되고, 큐에서 빠진다. 사진을 보고 1클릭 판정한다.
    """
    cards = [
        c for c in (list(board.triage) + list(board.hidden))
        if (c.person_class or "unclassified") == "unclassified"
    ]
    if not cards:
        return
    with st.expander(f"🆕 신규 인식 분류 큐 ({len(cards)}명) — 기신자/새신자/방문자 판정", expanded=False):
        st.caption(
            "새로 인식된 얼굴입니다. 사진을 보고 ‘오랜만에 온 기존 교인(기신자)’, "
            "‘처음 보는 새신자’, ‘방문자’ 중 하나로 분류하세요. 분류는 출석부 표기·"
            "관리용이며 인식 정확도에는 영향이 없습니다."
        )
        # 출석수 많은 순(자주 오는 사람 먼저 — 회수 효율). 상위 일부만 노출(과부하 방지).
        cards = sorted(cards, key=lambda c: (-c.attendance_count, c.member_id))[:12]
        for c in cards:
            cc = st.columns([1, 2, 3])
            with cc[0]:
                if c.rep_crop_png:
                    st.image(c.rep_crop_png, width=72)
                else:
                    st.caption("사진 없음")
            cc[1].markdown(f"**{c.label}**\n\n출석 {c.attendance_count}회")
            with cc[2]:
                b = st.columns(3)
                for lbl, cls, col in [("기신자", "returning", b[0]),
                                      ("새신자", "newcomer", b[1]),
                                      ("방문자", "visitor", b[2])]:
                    if col.button(lbl, key=f"cls_{cls}_{c.member_id}"):
                        try:
                            persons.classify_person(
                                c.member_id, cls, conn=ctx.conn, repo=ctx.repo,
                                audit=ctx.audit, by=_BY,
                            )
                            st.success(f"{c.label} → {_CLASS_LABELS[cls]} 분류 완료.")
                            st.rerun()
                        except Exception as exc:
                            st.error(f"분류 실패(기술 정보: {exc}).")
        st.divider()


def _formal_member_options(ctx) -> list:
    """편입 대상 정식 교인 목록(returning promote 타깃 선택용 — 표시만)."""
    try:
        members = ctx.repo.list_members(ctx.conn)
    except Exception:
        return []
    return [m for m in members if not getattr(m, "is_provisional", 0)]


def _render_promote_queue(ctx, board) -> None:
    """정식 전환(promote) 큐 — 분류된 잠정 인물을 교역자가 **명시 1클릭**으로 갤러리에
    편입한다(D-16 dev 해제·운영자 승인 2026-06-13). 자동 promote 절대 금지.

    큐 대상 = 활성 잠정 인물 중 person_class ∈ {returning, newcomer}(아직 미편입 —
    편입되면 정식 전환/흡수되어 잠정 목록에서 사라진다).
      · 기신자(returning) → 기존 정식 교인 X 선택 후 "편입 확정"(X 갤러리에 ADD-only).
      · 새신자(newcomer) → 이름 입력 후 "새 교인 등록"(잠정→정식 승격·dev 동의 생성).
    편입은 인식 정확도를 키우는 선순환이며, 기존 임베딩은 손상되지 않는다(ADD-only).
    """
    cards = [
        c for c in (list(board.triage) + list(board.hidden))
        if (c.person_class or "unclassified") in ("returning", "newcomer")
    ]
    if not cards:
        return
    with st.expander(
        f"⬆️ 갤러리 편입 큐 ({len(cards)}명) — 분류된 인물을 인식 갤러리에 반영",
        expanded=False,
    ):
        st.caption(
            "분류된 잠정 인물을 인식 갤러리에 편입하면 다음 영상부터 자동 인식이 "
            "개선됩니다. 기존 교인은 그 교인 갤러리에 사진이 추가되고(기존 인식은 그대로 "
            "유지), 새신자는 새 교인으로 등록됩니다. 편입은 한 번 누른 뒤에만 반영됩니다."
        )
        formal = _formal_member_options(ctx)
        cards = sorted(cards, key=lambda c: (-c.attendance_count, c.member_id))[:12]
        for c in cards:
            st.divider()
            cc = st.columns([1, 3])
            with cc[0]:
                if c.rep_crop_png:
                    st.image(c.rep_crop_png, width=72)
                else:
                    st.caption("사진 없음")
            with cc[1]:
                cls_label = _CLASS_LABELS.get(c.person_class, c.person_class)
                st.markdown(f"**{c.label}** · {cls_label} · 출석 {c.attendance_count}회")
                if c.person_class == "returning":
                    _render_promote_returning(ctx, c, formal)
                else:  # newcomer
                    _render_promote_newcomer(ctx, c)
        st.divider()


def _render_promote_returning(ctx, card, formal) -> None:
    """기신자 편입 컨트롤 — 기존 정식 교인 선택 + 편입 확정 버튼."""
    mid = card.member_id
    if not formal:
        st.caption("편입할 정식 교인이 없습니다 — 먼저 ‘등록’ 화면에서 교인을 등록하세요.")
        return
    def _fmt(m):
        bits = [m.name or f"교인-{m.id}"]
        if getattr(m, "church_number", None):
            bits.append(f"교번 {m.church_number}")
        if getattr(m, "department", None):
            bits.append(m.department)
        return " · ".join(bits)
    choice = st.selectbox(
        "이 분과 동일한 기존 교인", formal, format_func=_fmt,
        key=f"promo_ret_sel_{mid}", index=None, placeholder="기존 교인 선택…",
    )
    disabled = choice is None
    if st.button("✅ 이 교인으로 편입 확정", key=f"promo_ret_go_{mid}", disabled=disabled):
        try:
            res = persons.promote_person_returning(
                mid, choice.id, conn=ctx.conn, repo=ctx.repo, crypto=ctx.crypto,
                audit=ctx.audit, by=_BY,
            )
            st.success(
                f"‘{choice.name}’ 갤러리에 편입했습니다(사진 {res['faces_copied']}장 "
                "추가 — 기존 인식은 그대로 유지)."
            )
            st.rerun()
        except Exception as exc:
            st.error(f"편입에 실패했습니다(기술 정보: {exc}).")


def _render_promote_newcomer(ctx, card) -> None:
    """새신자 승격 컨트롤 — 이름 입력 + 새 교인 등록 버튼."""
    mid = card.member_id
    name = st.text_input(
        "새 교인 이름(선택 — 나중에 입력 가능)", key=f"promo_new_name_{mid}",
        placeholder="예: 홍길동",
    )
    if st.button("✅ 새 교인으로 등록", key=f"promo_new_go_{mid}"):
        try:
            res = persons.promote_person_newcomer(
                mid, name, conn=ctx.conn, repo=ctx.repo, audit=ctx.audit, by=_BY,
            )
            st.success(
                f"새 교인으로 등록했습니다(사진 {res['faces_copied']}장을 인식 "
                "갤러리에 반영)."
            )
            st.rerun()
        except Exception as exc:
            st.error(f"등록에 실패했습니다(기술 정보: {exc}).")


def render(ctx) -> None:
    """인물(라벨링) 화면을 그린다(§7.1 — 카드 격자·병합 제안·액션 4종)."""
    st.title("👥 인물(라벨링)")
    st.caption(
        "사진을 보고 잠정 인물에 이름을 붙입니다. 같은 사람은 합치고, 다른 사람이 "
        "섞였으면 분리하고, 방문자는 삭제합니다. 모든 사진은 이 화면에만 잠깐 표시되며 "
        "따로 저장되지 않습니다."
    )

    try:
        board = persons.build_person_board(
            conn=ctx.conn, repo=ctx.repo, crypto=ctx.crypto, config=ctx.config,
        )
    except Exception as exc:
        st.error(f"인물 목록을 불러오지 못했습니다(기술 정보: {exc}).")
        return

    total = len(board.triage) + len(board.hidden) + len(board.dormant)
    if total == 0:
        st.info(
            "아직 라벨링할 잠정 인물이 없습니다 — ‘영상 처리’ 화면에서 새 인물 발견"
            "(discovery)을 켜고 영상을 처리하면 여기에 나타납니다."
        )
        return

    # ── 신규 인식 분류 큐(R3) ─────────────────────────────────────────────────
    _render_classify_queue(ctx, board)

    # ── 정식 전환(promote) 큐 — 분류 인물 갤러리 편입(D-16 dev) ────────────────
    _render_promote_queue(ctx, board)

    # ── 병합 제안 띠(상단) ────────────────────────────────────────────────────
    _render_merge_suggestions(ctx)
    st.divider()

    # ── 보기 토글 ─────────────────────────────────────────────────────────────
    show_all = st.toggle(
        "전체 보기(출석 적은 인물 포함)", value=False, key="pn_show_all",
        help="평소엔 자주 오는 인물만 보입니다. 켜면 단발·저출석 인물도 모두 보입니다.",
    )

    # ── 다중선택 합치기 도구 ──────────────────────────────────────────────────
    _render_multi_merge(ctx, board)

    # ── triage(기본) ─────────────────────────────────────────────────────────
    st.subheader(f"이름을 기다리는 인물 ({len(board.triage)}명)")
    _render_grid(ctx, board.triage, selectable=True)

    # ── 전체 보기 시 hidden 구획 ──────────────────────────────────────────────
    if show_all and board.hidden:
        st.divider()
        st.subheader(f"출석이 적은 인물 ({len(board.hidden)}명)")
        _render_grid(ctx, board.hidden, selectable=True)

    # ── 휴면 구획(사진 없음) ──────────────────────────────────────────────────
    if board.dormant:
        st.divider()
        st.subheader(f"휴면 인물 ({len(board.dormant)}명) — 사진 삭제됨")
        st.caption("보존기한이 지나 얼굴 사진은 삭제되었지만 이름·출석은 남아 있습니다.")
        _render_grid(ctx, board.dormant, selectable=False)
