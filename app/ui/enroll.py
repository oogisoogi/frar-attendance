"""enroll.py — 등록 (I9).

교인 명단 import(교적 시스템 엑셀), 교인 목록, 생체 동의 받기, 얼굴 사진 등록(개별/폴더
일괄), 동의 철회(완전삭제), 재확인 목록을 다룬다. 조립·표시만 한다(절대원칙 6) —
전부 enrollment 서비스 함수를 호출한다.

평문 사진 비영속(절대원칙 5 · D-11/D-13):
  · 엑셀 업로드 = st.file_uploader 가 준 bytes 를 한글경로 안전 임시파일에 잠깐 쓴 뒤
    import 후 즉시 삭제(openpyxl 은 파일 경로를 요구). 임시파일은 명단 메타(텍스트)만
    담고 얼굴 이미지가 아니다.
  · 사진 업로드 = st.file_uploader 가 준 **bytes 를 메모리 그대로** enroll_member_face
    에 넘긴다(평문 사진 디스크 저장 0 — 암호문 BLOB 만 영속).

동의 없는 생체저장 금지(D-1): 사진 등록 전에 생체 동의가 있어야 한다 — 서비스가
PermissionError 로 막고, UI 는 그 전에 친절히 동의 받기 흐름을 안내한다.
"""

from __future__ import annotations

import re
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

import streamlit as st

from app.services import enrollment


def _dept_hint_from_name(filename: str | None) -> str | None:
    """업로드 파일명에서 교구('X교구')를 자동 판정한다(예 '1교구목록_260615.xls')."""
    m = re.search(r"([가-힣]+교구)", filename or "")
    return m.group(1) if m else None


def _import_one(ctx, up, *, dry_run: bool):
    """업로드 파일 1개를 교적 시스템 HTML 어댑터로 처리한다(임시파일 경유 후 즉시 삭제).

    파일명에서 교구를 자동 판정해 department_hint 로 넘긴다(목장 셀 패턴 실패 시
    fallback). 명단(텍스트 메타)만 담긴 파일 — 한글경로 안전 임시파일을 잠깐 쓴 뒤
    TemporaryDirectory 종료와 함께 삭제한다. 반환: (교구힌트, ImportReport).
    """
    hint = _dept_hint_from_name(up.name)
    with tempfile.TemporaryDirectory() as td:
        # 원본 파일명 보존(교구 fallback·진단). 한글 파일명 안전(pathlib).
        path = Path(td) / (up.name or "roster.xls")
        path.write_bytes(up.getvalue())
        rep = enrollment.import_members_from_roster_html(
            path, conn=ctx.conn, repo=ctx.repo,
            department_hint=hint, audit=ctx.audit, dry_run=dry_run,
        )
    return hint, rep


def _render_import(ctx) -> None:
    """교적 시스템 명단(.xls) import — 교구별 여러 파일 일괄 → 자동판정 → 미리보기 → 승인."""
    st.subheader("교인 명단 불러오기(교적 시스템 .xls)")
    st.caption(
        "교적 시스템 '교인명부'에서 내보낸 .xls 파일을 교구별로 여러 개 한꺼번에 올리면 "
        "교인 골격을 만듭니다(사진·동의는 별도). 같은 명단을 다시 올려도 중복 없이 "
        "메타만 갱신합니다."
    )
    ups = st.file_uploader(
        "교적 시스템 명단 파일(.xls — 여러 개 선택 가능)",
        type=["xls"], accept_multiple_files=True, key="enr_import_files",
    )
    if not ups:
        return

    # ── 미리보기(dry_run — 저장 안 함): 교구 자동판정 + 신규/갱신 카운트 ──────
    st.markdown("**미리보기** (아직 저장하지 않았습니다)")
    valid = []
    for up in ups:
        try:
            hint, rep = _import_one(ctx, up, dry_run=True)
        except (FileNotFoundError, ValueError) as exc:
            st.error(f"{up.name}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 — 비개발자용 친절 래핑
            st.error(f"{up.name}: 파일을 읽지 못했습니다(기술 정보: {exc}).")
            continue
        valid.append(up)
        msg = (
            f"- **{up.name}** → 교구 판정: **{hint or '미판정(목장 셀에서 추출)'}** · "
            f"신규 {rep.created}명 · 기존 갱신 {rep.updated}명"
        )
        if rep.skipped:
            msg += f" · 확인필요 {len(rep.skipped)}명"
        st.write(msg)
        if rep.skipped:
            with st.expander(f"{up.name} — 확인필요 {len(rep.skipped)}명(동명 정식 등)"):
                for no, reason in rep.skipped:
                    st.write(f"- {no}번째: {reason}")
        if rep.warnings:
            with st.expander(f"{up.name} — 경고 {len(rep.warnings)}건(교구 미판정 등)"):
                for no, w in rep.warnings:
                    st.write(f"- {no}번째: {w}")

    if not valid:
        return

    # ── 승인 → 실제 반영(dry_run=False) ───────────────────────────────────
    if st.button("위 내용으로 명단 불러오기(확정)", key="enr_import_commit"):
        tot_c = tot_u = 0
        for up in valid:
            try:
                _, rep = _import_one(ctx, up, dry_run=False)
            except Exception as exc:  # noqa: BLE001
                st.error(f"{up.name}: 반영 실패(기술 정보: {exc}).")
                continue
            tot_c += rep.created
            tot_u += rep.updated
        st.success(f"명단 반영 완료 — 새 교인 {tot_c}명 · 기존 갱신 {tot_u}명.")


def _member_select(ctx, key):
    """교인 1명을 고르는 selectbox — (member, member_id) 반환(없으면 (None,None))."""
    members = ctx.repo.list_members(ctx.conn)
    if not members:
        st.info("등록된 교인이 없습니다 — 먼저 명단을 불러오세요.")
        return None, None
    labels = {f"{m.name} ({m.church_number or m.id})": m.id for m in members}
    sel = st.selectbox("교인 선택", list(labels.keys()), key=key)
    mid = labels[sel]
    return ctx.repo.get_member(ctx.conn, mid), mid


def _render_member_list(ctx) -> None:
    """교인 목록 표시(표시만)."""
    st.subheader("교인 목록")
    members = ctx.repo.list_members(ctx.conn)
    if not members:
        st.caption("등록된 교인이 없습니다.")
        return
    rows = [
        {
            "이름": m.name,
            "교번": m.church_number or "",
            "부서": m.department or "",
            "구역": m.district or "",
            "동의": "✔" if m.consent_status == "active" and m.consent_date else "",
            "상태": "철회" if m.consent_status == "withdrawn" else "정상",
        }
        for m in members
    ]
    st.dataframe(rows, use_container_width=True, hide_index=True)
    st.caption(f"총 {len(members)}명.")


def _render_consent(ctx) -> None:
    """생체 동의 받기(grant_biometric_consent) — 사진 등록의 선행 조건(D-11)."""
    st.subheader("생체정보 동의 받기")
    st.caption(
        "얼굴 사진을 등록하려면 먼저 이 동의가 있어야 합니다(D-11). 교인에게 목적을 "
        "설명하고 동의를 받은 뒤 기록하세요."
    )
    member, mid = _member_select(ctx, "enr_consent_member")
    if member is None:
        return
    purpose = st.text_input(
        "수집·이용 목적", value="주일예배 출석 자동기록", key="enr_consent_purpose"
    )
    items = st.text_input(
        "수집 항목", value="얼굴 임베딩·원본사진 장기보존", key="enr_consent_items"
    )
    reaffirm = st.date_input(
        "다음 재확인 기한(연 1회 권장)",
        date.today() + timedelta(days=365),
        key="enr_consent_reaffirm",
    )
    if st.button("동의 기록", key="enr_consent_btn"):
        try:
            enrollment.grant_biometric_consent(
                mid, conn=ctx.conn, repo=ctx.repo,
                purpose=purpose, items=items,
                granted_at=datetime.now().isoformat(),
                reaffirm_due_at=reaffirm.isoformat(),
            )
            st.success(f"{member.name} 의 생체정보 동의를 기록했습니다 — 이제 사진을 등록할 수 있습니다.")
        except ValueError as exc:
            st.error(str(exc))
        except Exception as exc:
            st.error(f"동의 기록에 실패했습니다(기술 정보: {exc}).")


def _render_face_enroll(ctx) -> None:
    """얼굴 사진 등록 — 개별 업로드(메모리 bytes) / 폴더 일괄."""
    st.subheader("얼굴 사진 등록")
    if ctx.engine is None:
        st.error(
            "얼굴 인식 모델이 준비되지 않아 사진을 등록할 수 없습니다.\n"
            + (ctx.engine_error or "모델 파일을 확인해 주세요.")
        )
        return

    tab1, tab2 = st.tabs(["개별 업로드", "폴더 일괄"])

    # ── 개별 업로드(메모리 bytes — 평문 사진 디스크 저장 0) ───────────────────
    with tab1:
        member, mid = _member_select(ctx, "enr_face_member")
        if member is not None:
            up = st.file_uploader(
                "얼굴 사진(JPG·PNG)", type=["jpg", "jpeg", "png", "bmp", "webp"],
                key="enr_face_file",
            )
            if up is not None and st.button("이 사진으로 등록", key="enr_face_btn"):
                try:
                    # bytes 를 메모리 그대로 전달(평문 사진 디스크 경유 0 — 절대원칙 5).
                    result = enrollment.enroll_member_face(
                        mid, up.getvalue(),
                        conn=ctx.conn, repo=ctx.repo, engine=ctx.engine,
                        crypto=ctx.crypto, audit=ctx.audit, config=ctx.config,
                    )
                    st.success(
                        f"{member.name} 의 얼굴을 등록했습니다(품질 {result.quality:.2f})."
                    )
                except PermissionError as exc:
                    st.error(str(exc) + "\n‘생체정보 동의 받기’에서 먼저 동의를 받아 주세요.")
                except ValueError as exc:
                    st.error(str(exc))
                except Exception as exc:
                    st.error(f"등록에 실패했습니다(기술 정보: {exc}).")

    # ── 폴더 일괄(파일명↔교번) ────────────────────────────────────────────────
    with tab2:
        st.caption(
            "사진 파일명을 교번으로 두면(예: C-100.jpg) 폴더 안 사진을 한 번에 "
            "등록합니다. 동의가 없는 교인의 사진은 건너뜁니다(보고됩니다)."
        )
        folder = st.text_input(
            "사진 폴더 경로", placeholder="예: /Users/.../photos", key="enr_folder_path"
        ).strip()
        if folder and st.button("폴더 일괄 등록", key="enr_folder_btn"):
            try:
                with st.spinner("사진을 등록하고 있습니다…"):
                    rep = enrollment.enroll_faces_from_folder(
                        Path(folder),
                        conn=ctx.conn, repo=ctx.repo, engine=ctx.engine,
                        crypto=ctx.crypto, audit=ctx.audit, config=ctx.config,
                    )
                st.success(f"등록 성공 {len(rep.enrolled)}건.")
                if rep.failed:
                    with st.expander(f"건너뛴/실패 {len(rep.failed)}건"):
                        for fname, reason in rep.failed:
                            st.write(f"- {fname}: {reason}")
            except (FileNotFoundError, NotADirectoryError) as exc:
                st.error(str(exc))
            except Exception as exc:
                st.error(f"일괄 등록 중 문제가 발생했습니다(기술 정보: {exc}).")


def _render_withdraw(ctx) -> None:
    """동의 철회 → 완전삭제(확인 후 — I4 withdraw_member 위임)."""
    st.subheader("동의 철회(완전 삭제)")
    st.caption(
        "교인이 동의를 철회하면 얼굴 데이터(임베딩·원본사진)를 **완전히 삭제**합니다. "
        "출석 기록은 익명으로 보존됩니다(되돌릴 수 없습니다)."
    )
    member, mid = _member_select(ctx, "enr_wd_member")
    if member is None:
        return
    confirm = st.checkbox(
        f"‘{member.name}’ 의 얼굴 데이터를 완전히 삭제하는 데 동의합니다(되돌릴 수 없음).",
        key="enr_wd_confirm",
    )
    if st.button("철회·완전삭제 실행", key="enr_wd_btn"):
        if not confirm:
            st.warning("삭제는 되돌릴 수 없습니다 — 위 확인란을 체크해 주세요.")
            return
        try:
            res = enrollment.withdraw_member_enrollment(
                mid, conn=ctx.conn, repo=ctx.repo, audit=ctx.audit,
                audit_user="enrollment",
            )
            st.success(
                f"{member.name} 의 얼굴 데이터를 완전히 삭제했습니다 "
                f"(사진 {res['photos_deleted']}건 · 임베딩 {res['embeddings_deleted']}건 "
                f"· 출석 익명화 {res['attendance_anonymized']}건)."
            )
        except RuntimeError as exc:
            st.error(str(exc))
        except Exception as exc:
            st.error(f"삭제 처리에 실패했습니다(기술 정보: {exc}).")


def _render_reaffirm(ctx) -> None:
    """재확인 도래 목록(D-11 연 1회) — 표시 + 재확인 기록."""
    st.subheader("동의 재확인 대상")
    st.caption("재확인 기한이 지난 동의입니다 — 교인에게 확인 후 기한을 갱신하세요(미갱신 시 다음 회차 인식에서 제외).")
    try:
        due = enrollment.list_reaffirm_due(
            datetime.now().isoformat(), conn=ctx.conn, repo=ctx.repo
        )
    except Exception as exc:
        st.error(f"재확인 목록을 불러오지 못했습니다(기술 정보: {exc}).")
        return
    if not due:
        st.success("재확인할 동의가 없습니다.")
        return
    for consent in due:
        member = ctx.repo.get_member(ctx.conn, consent.member_id)
        name = member.name if member is not None else f"교인 #{consent.member_id}"
        c1, c2 = st.columns([3, 1])
        c1.write(f"**{name}** — 재확인 기한 {consent.reaffirm_due_at}")
        if c2.button("재확인 완료(+1년)", key=f"enr_reaffirm_{consent.member_id}"):
            try:
                enrollment.reaffirm_consent(
                    consent.member_id, conn=ctx.conn, repo=ctx.repo, audit=ctx.audit,
                    new_reaffirm_due_at=(datetime.now() + timedelta(days=365)).isoformat(),
                    verified_by="교역자",
                )
                st.success(f"{name} 의 동의를 재확인했습니다.")
                st.rerun()
            except ValueError as exc:
                st.warning(str(exc))
            except Exception as exc:
                st.error(f"재확인 기록에 실패했습니다(기술 정보: {exc}).")


def render(ctx) -> None:
    """등록 화면을 그린다(명단·목록·동의·사진·철회·재확인 탭)."""
    st.title("👤 등록")
    st.caption("교인 명단을 불러오고, 동의를 받고, 얼굴 사진을 등록합니다.")

    tabs = st.tabs(
        ["명단 불러오기", "교인 목록", "동의 받기", "사진 등록", "재확인", "동의 철회"]
    )
    with tabs[0]:
        _render_import(ctx)
    with tabs[1]:
        _render_member_list(ctx)
    with tabs[2]:
        _render_consent(ctx)
    with tabs[3]:
        _render_face_enroll(ctx)
    with tabs[4]:
        _render_reaffirm(ctx)
    with tabs[5]:
        _render_withdraw(ctx)
