# 개발 로드맵 (ROADMAP)

> Claude Code는 각 작업을 완료할 때 `[ ]` → `[x]`로 갱신한다.
> 현재 위치: **Phase 0 완료 → Phase 0 실측 대기 / Phase 1 준비**

---

## Phase 0 — 환경 검증 ✅ (코드 완료, 실측 대기)
- [x] FaceEngine 추상화 + OpenCV YuNet/SFace 구현 (`phase0/face_engine.py`)
- [x] 모델 다운로드 스크립트 (`phase0/download_models.py`)
- [x] 벤치마크 스크립트 — 검출률/얼굴크기/속도 (`phase0/benchmark.py`)
- [x] 자원자 매칭 예비 테스트 (`phase0/match_test.py`)
- [x] Mac/Windows 설치 가이드 (`phase0/README.md`)
- [ ] **(사용자) 이번 주일 예배 영상으로 벤치마크 실행**
- [ ] **(사용자) "인식 가능 비율(48px+)" 확인 → 카메라 진행 가능 여부 판정**
- [ ] (사용자) 1교구 자원자 5~10명 match_test (선택)

### Phase 0 게이트
- 48px+ 비율 ≥ 60% → Phase 1 진행
- 30~60% → 진행하되 검수 비중 상향 + 카메라 개선 병행
- < 30% → 카메라 환경 개선 후 재측정

---

## Phase 1 — 코어 엔진 (3~4일)
- [ ] `app/engine/face_engine.py` — phase0 코드 이관 + 갤러리 행렬 비교 최적화
- [ ] `config.py` — 임계값 상수 (TECHNICAL_DESIGN 4.3)
- [ ] 갤러리 일괄 비교: 1:1 반복 → numpy 코사인 일괄 계산
- [ ] 종합 판정 로직 (4.2) 함수화 + 단위 테스트
- [ ] CLI로 "영상 → 출석 후보 목록" 검증 (UI 전)

## Phase 2 — 데이터 계층 (2일)
- [ ] `app/db/schema.sql` — TECHNICAL_DESIGN 3장 그대로
- [ ] `app/db/models.py` — 데이터클래스
- [ ] `app/db/repository.py` — CRUD
- [ ] `app/security/crypto.py` — Fernet 임베딩 암호화
- [ ] `app/security/audit.py` — 감사 로그
- [ ] DB 초기화/마이그레이션 스크립트

## Phase 3 — 등록 + 교적 시스템 연동 (3~4일)
- [ ] `app/services/enrollment.py` — 사진 → 검출 → 임베딩 → 암호화 저장
- [ ] 교적 시스템 엑셀 명단 import (컬럼 매핑)
- [ ] 일괄 등록 (엑셀 + 사진 폴더), 실패/품질경고 리포트
- [ ] **(사용자) 교적 시스템 사진 일괄 내보내기 가능 여부 확인** (02-393-7133)
- [ ] 동의 철회 → 삭제 경로

## Phase 4 — 처리 + 검수 서비스 (3~4일)
- [ ] `app/services/processing.py` — 영상 처리 파이프라인 + 백그라운드 실행
- [ ] `app/services/review.py` — 검수 큐 구성, 확정/거부/수정
- [ ] unknowns 처리 (신규등록/방문자/무시)

## Phase 5 — Streamlit UI (5~7일)
- [ ] `app/ui/home.py` — 랜딩 (요약)
- [ ] `app/ui/enroll.py` — 등록 화면
- [ ] `app/ui/process.py` — 영상 업로드/처리
- [ ] `app/ui/review.py` — 검수 화면 (좌:캡처 / 우:후보3, 키보드 단축키)
- [ ] `app/ui/attendance.py` — 출석부 조회/필터
- [ ] `run.py` — 진입점, localhost 바인딩

## Phase 6 — 출석부 출력 (1~2일)
- [ ] `app/services/report.py` — Excel(openpyxl) 출석부
- [ ] 부서/구역/날짜 필터, 확정/잠정 구분 표시

## Phase 7 — 시범 운영 (~연말 2026-12-31, 사용자 주도)
> **기간 — 운영자 결정 2026-06-12(D-17):** 시범 검증 기간을 3개월 → **연말(2026-12-31)까지 연장**.
> dev 모드(`CONSENT_ENFORCEMENT=False`)가 시간 기반 자동파기를 보류하므로 데이터는 무기한 보존되어
> 연장 기간을 자동 커버한다(코드 변경 불요 — D-17). 동의 절차는 품질 검증 완료 후 법률 검토와 함께 적용.
- [x] **Day 1 (2026-06-07 1·2부) 첫 실처리 완료** — 정식 12명 R3 GT 100% 재현(auto 11/11·거짓확정 0)·잠정 인물 85명 부트스트랩·2부 unknown −93%.
- [ ] 1교구 등록 완료 (영상 부트스트랩 — 미등록 얼굴은 잠정 인물 자동 등록, Phase II)
- [ ] 매주 영상 처리 + 검수 + 라벨링(이름 부여) + Ground Truth 기록 (~연말)
- [ ] 주차별 Precision/Recall 측정
- [ ] 임계값 튜닝 (config.py — 군집 0.45·exemplar·pending 큐·창설 저화질 비율 실측, P6 §10)
- [ ] 종단 정확도 ≥ 95% 확인
- [ ] **품질 검증 완료 → 동의 방식(A/B/C) 법률 검토·D-16 동의서 확정·`CONSENT_ENFORCEMENT=True` 전환·promote/record_consent 증분 빌드**

### 시범 게이트 → 전체 도입
- 종단 ≥ 95%, 검수 시간 허용 범위 → 전 교구 확장
- SFace 부족 판정 시 → facenet-pytorch 엔진 교체 (≤2일)

---

## v2 백로그 (도입 후)
- [ ] 로그인/권한 관리
- [ ] 대시보드 (주/월/연 추이)
- [ ] 결석 N주 자동 알림 (심방 케어)
- [ ] PDF 출석부
- [ ] 실시간 스트리밍 처리
- [ ] 새가족 자동 분류
