# EC2 운영 로그와 배포 이미지 보관

운영 배포는 앱 컨테이너를 교체하기 전에 `sudo bash ops/host-retention/install.sh`를 실행한다. 설치 대상은 Docker Engine, Docker Compose, systemd, logrotate가 설치된 Ubuntu 운영 호스트다. 새 EC2에도 기존 배포와 같은 앱 환경 파일과 비공개 R2 접근 권한이 필요하다.

| 대상 | 보관 정책 |
| --- | --- |
| 컨테이너 표준 출력·오류 | Docker `json-file`, 컨테이너별 10MB × 3개 |
| 시스템 저널 및 파일 로그 | 영구 저널 최대 512MB, 파일시스템 여유 1GB 목표. logrotate가 매시간 rsyslog·nginx·PostgreSQL의 32MB 기준 확인 |
| Loki와 Prometheus | Loki 7일. Prometheus 7일 또는 1GB 중 먼저 도달하는 기준 |
| 장애 요약 | 완료된 UTC 날짜별 오류 횟수·최초/마지막 관측 시각과 수집 시점 CPU·디스크·inode 표본을 비공개 R2에 보관. 로컬 업로드 재시도 7일, 원격 보관 45일 |
| 배포 이미지 | 현재 실행 버전과 확인된 직전 버전을 보관. 매시간 미사용 백엔드 릴리스 태그를 정리하며, 직전 버전을 확인할 수 없으면 다음 전환까지 정리를 보류 |

R2 경로는 `ops/host-diagnostics/gifgloo-backend/v1/YYYY-MM-DD.json`이다. 수집기는 앱 컨테이너의 기존 R2 연결 설정을 사용하고 요청 본문이나 원본 로그를 업로드하지 않는다. 요약의 오류 횟수는 읽기 상한이 있는 표본이며, 각 항목의 `sample` 필드에 수집 성공·제한·누락 여부가 기록된다.

운영 상태는 아래 명령으로 확인할 수 있다.

```sh
systemctl list-timers 'gifgloo-*' logrotate.timer
systemctl status gifgloo-image-observer.service
journalctl -u gifgloo-host-diagnostics.service -n 10
sudo python3 /opt/gifgloo-host-diagnostics/collect.py readback YYYY-MM-DD
sudo python3 /usr/local/libexec/gifgloo-retention/observe-backend-images.py preview
```
