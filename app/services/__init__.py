"""services 패키지 — 영상→출석 후보 처리(I5 processing)·검수 큐(I6 review).

이 패키지는 엔진(I3)·repository(I4)·crypto/audit(I2)를 오케스트레이션하는 상위
서비스 계층이다. 하위 모듈은 DB·엔진·암호화를 *직접 호출하지 않고* 주입받은 의존성
(repo/engine/crypto/audit)으로만 다룬다(절대원칙 6 — 엔진/DB 추상화 준수).

로컬 전용(절대원칙 1): 이 패키지의 어떤 모듈도 네트워크 호출을 하지 않는다.
"""
