# 사용법

[English](USAGE.md) | **한국어**

CLI, GUI, 설정, 헬스 체크. 설치 후 필요한 모든 것.

## 앱 실행

```bash
winpodx app run word              # Word 실행
winpodx app run word ~/doc.docx   # 파일 열기
winpodx app run desktop           # 전체 Windows 데스크톱
```

또는 그냥 애플리케이션 메뉴에서 앱 아이콘 클릭 — WinPodX 가 pod 첫 부팅 시 발견된 모든 Windows 앱을 `.desktop` 엔트리로 등록함.

런처 동작을 지원하는 데스크톱에서는 Windows 앱의 런처나 작업 표시줄의 그룹 아이콘을 우클릭한 뒤 **Windows 데스크톱**을 선택해 전체 데스크톱을 열 수 있습니다. 이 항목은 바로가기이며 Windows 앱의 점프 목록을 가져오거나 Linux 창 메뉴를 대체하지 않습니다. 기존 런처를 갱신하려면 `winpodx app install-all`을 실행하세요.

### 전체 데스크톱 다시 열기

CLI, 트레이, GUI에서 **Full Desktop**을 다시 실행하면 추적 중인 FreeRDP 클라이언트를 재사용합니다. WinPodX는 선택적 도구인 `wmctrl` 또는 `xdotool`을 호출하여 해당 클라이언트 PID가 소유한 X11/XWayland 창의 활성화를 요청합니다. 제목이나 클래스가 비슷한 다른 창을 선택하지 않습니다. 이 도구들은 자동으로 설치하지 않으며 데스크톱 실행의 필수 조건도 아닙니다.

도구로 활성화를 요청하지 못하면 경고 로그와 *데스크톱 세션이 이미 실행 중이지만 해당 창을 활성화하지 못했습니다. 기존 FreeRDP 창으로 전환하세요.* 알림을 표시합니다. 실행 중인 세션의 추적을 유지하고 중복 클라이언트를 시작하지 않습니다. 특히 Wayland에서는 도구가 성공을 반환해도 컴포지터가 활성화 요청을 무시할 수 있습니다. 이 경우 기존 창으로 직접 전환하세요.

### 시작 메뉴 또는 작업 표시줄 검색이 계속 로딩될 때

먼저 같은 Windows 계정의 다른 세션이 열려 있는지 확인하세요. Windows 명령 프롬프트에서 `quser`를 실행하면 연결이 끊긴 세션도 표시됩니다. 작업을 저장한 뒤 웹 뷰어와 해당 계정의 모든 RDP 세션(검색에 실패한 전체 데스크톱 세션 포함)에서 **로그아웃**하세요. 창만 닫으면 세션은 로그인된 상태로 남습니다. 그런 다음 새 전체 데스크톱 세션을 열어 검색을 다시 시도하세요. 여러 세션을 계속 사용해야 한다면 **시작 → 모든 앱** 또는 **Win+R**로 검색 없이 앱을 실행할 수 있습니다.

[Microsoft에서 문서화한 Windows 검색 제한 사항](https://jpwinsup.github.io/blog/2026/12/08/Shell/Search/SearchNotWorkingInMultipleRDPSessionsWithSameUser/)에 따르면 일부 멀티세션 빌드에서 먼저 시작한 세션이 공유 검색 데이터를 사용하고 있으면 같은 계정의 후속 세션에서 검색이 계속 로딩될 수 있습니다. `WSearch`가 실행 중이어도 콘솔 세션(웹 뷰어)과 RDP 세션 사이에 발생할 수 있습니다. 세션이 하나일 때도 재현되면 Windows 빌드(`winver`), 웹 뷰어에서의 재현 여부, 사용자 이름을 가린 `quser` 세션 상태를 제보에 포함해 주세요.

## 기존 Windows PC 사용 (manual RDP 백엔드)

`manual` 백엔드를 사용하면 로컬 VM을 만들거나 관리하지 않고 기존 Windows PC의 전체 데스크톱을 열 수 있습니다. Linux에 FreeRDP 3 이상을 설치하세요. Windows Pro, Enterprise, Education 또는 Server에서 **설정 → 시스템 → 원격 데스크톱**을 켜고 계정의 접속을 허용하세요. Windows Home은 RDP 호스트로 사용할 수 없습니다. 네트워크 수준 인증(NLA)은 켜 두고, 신뢰하는 LAN이나 VPN에서만 RDP 포트 접근을 허용하세요.

`${XDG_CONFIG_HOME:-$HOME/.config}/winpodx/winpodx.toml`에 아래 키를 추가하거나 수정하세요. PC 주소, Windows 계정 비밀번호(PIN 아님), 미리 만들어 둔 Linux 전용 공유 폴더 경로를 사용하세요. 필요하면 `rdp.domain`도 지정하세요. 자격증명이 들어 있는 설정 파일은 `chmod 600`으로 보호하세요.

```toml
[pod]
backend = "manual"
home_share = "/home/you/winpodx-share"

[rdp]
ip = "192.168.1.50"
port = 3389  # 로컬 VM 기본값 3390이 아닌 Windows 표준 RDP 포트.
user = "Alice"
password = "your-windows-password"
media_drive_enabled = false
```

`winpodx app run desktop`을 실행하세요. `manual` 백엔드는 FreeRDP가 PC의 RDP 보안 정책에 맞춰 연결하도록 하므로 NLA를 끌 필요가 없습니다. 위 예시는 홈 드라이브 공유를 지정한 폴더로 제한하고 이동식 미디어 공유를 끕니다. `home_share`를 지정하지 않으면 Linux 홈 폴더 전체가 기본 공유되며, 클립보드 리디렉션도 켜져 있습니다.

WinPodX는 이 PC를 프로비저닝하거나 제어하지 않습니다. 원격 데스크톱을 켠 것만으로 개별 RemoteApp 창, WinPodX 앱 검색, reverse-open을 사용할 수 있는 것은 아닙니다. Windows 클라이언트 에디션은 RDP 연결 중 로컬 화면이 잠길 수 있습니다.

### 프로비저닝 제한

기존 PC나 VM에 사용할 수 있는 `winpodx guest setup` 명령은 아직 없습니다. `winpodx provision`, `winpodx guest sync`, `winpodx guest recover-oem`은 manual 백엔드용 설치 명령이 아닙니다. 기존 Windows에 번들에 포함된 `config/oem/install.bat`를 실행하지 마세요. 이 스크립트는 관리형 VM의 첫 로그온을 전제로 하며 시스템 전체 설정을 바꾸고 Windows를 재시작할 수 있습니다.

현재는 위에 설명한 RDP 데스크톱 연결을 사용하세요. WinPodX는 해당 컴퓨터에 게스트 에이전트를 설치하거나, reverse-open과 파일 연결을 등록하거나, Defender 제외 항목을 추가하거나, RemoteApp 또는 다중 세션을 설정하지 않습니다. 우회 방법으로 관리형 VM의 암호화되지 않은 HTTP 에이전트 포트를 LAN이나 인터넷에 공개하지 마세요. 이 기능들이 필요하면 WinPodX가 관리하는 Windows VM을 사용하세요. 기존 게스트의 프로비저닝 지원은 [#431](https://github.com/kernalix7/winpodx/issues/431)에서 추적합니다.

## CLI 레퍼런스

```bash
# 앱
winpodx app list                  # 사용 가능한 앱 목록
winpodx app run word              # Word 실행 (첫 실행 시 자동 프로비저닝)
winpodx app run word ~/doc.docx   # Word 에서 파일 열기
winpodx app run desktop           # 전체 Windows 데스크톱 세션
winpodx app install-all           # 모든 앱을 desktop 메뉴에 등록
winpodx app sessions              # 활성 세션 표시
winpodx app kill word             # 활성 세션 종료
winpodx app refresh               # 게스트 재스캔 후 앱 목록 재구성

# Pod 라이프사이클 (컨테이너 상태만 — 게스트 작업은 `guest`, 디스크/설치는 `install`)
winpodx pod start --wait          # 시작 후 RDP 준비 대기
winpodx pod stop                  # 중지 (활성 세션 있으면 경고)
winpodx pod status                # 상태 + 세션 수
winpodx pod restart
winpodx pod recreate              # stop + remove + start (깨끗한 컨테이너)
winpodx pod wait-ready --logs     # Windows 첫 부팅 대기 + 진행 + 컨테이너 로그 (느린 ISO 다운로드 시 자동 연장)

# 게스트 작업 (0.6.0 에서 `pod <x>` → `guest <x>` 로 개명, 기존 이름도 0.6.x 동안 deprecation 경고 + 동작)
winpodx guest apply-fixes         # Windows 측 런타임 fix 재적용 (idempotent)
winpodx guest sync                # host 업데이트(agent / urlacl / rdprrap / 픽스)를 guest 에 푸시 — 재설치 없이
winpodx guest sync --force        # guest 버전 stamp 가 일치해도 재sync
winpodx guest sync-password       # 비밀번호 drift 복구 (cfg ↔ Windows)
winpodx guest multi-session on    # bundled rdprrap 멀티세션 RDP 토글
winpodx guest multi-session status
winpodx guest recover-oem         # dockur 첫 부팅 OEM 복사 실패 시 install.bat 를 수동 실행하는 noVNC PowerShell 단계 출력 (#287)

# 설치 / 디스크 작업 (0.6.0 에서 `pod install-* / pod grow-disk / pod disk-usage` → `install <x>` 로 개명)
winpodx install status            # 설치 진행 / 보류 단계 (#271 agent-first 설치)
winpodx install resume            # 미뤄진 설치 단계 재개
winpodx install disk-usage        # Windows C: 크기 / 여유 / 사용% + 자동확장 상태 (#318)
winpodx install grow-disk         # 자동확장 increment(기본 32G) 만큼 디스크 확장 + C: extend (#318)
winpodx install grow-disk 128G    # 절대 크기로 확장
winpodx install grow-disk --extend-only   # 기존 미할당 공간으로 C: 만 확장
winpodx install compact-disk      # 디스크 크기를 바꾸지 않고 C:의 미사용 블록을 반환하도록 요청

# 전원 관리
winpodx power --suspend           # 컨테이너 pause (CPU 해제, 메모리 유지)
winpodx power --resume            # pause 된 컨테이너 resume

# 호스트 장치 패스스루 (USB / PCI → Windows 게스트, #286)
winpodx device list               # 호스트 USB / PCI 장치 + attach 상태 목록
winpodx device attach <id>        # 호스트 장치를 게스트에 attach (USB 는 live hot-plug; PCI 는 부팅 시 추가)
winpodx device detach <id>        # 게스트에서 장치 detach
winpodx device attach <id> --force   # PCI 장치의 게스트 재시작 안전 확인 건너뛰기

# 보안
winpodx rotate-password           # Windows RDP 비밀번호 회전 (host config + Windows guest 계정 둘 다)

# Reverse-open (host listener / guest sync)
winpodx host-open status          # listener daemon + manifest 상태
winpodx host-open list            # 발견된 호스트 앱 목록 (live 또는 --cached)
winpodx host-open refresh         # 호스트 재스캔 + 게스트로 manifest push
winpodx host-open enable          # reverse-open 켜기
winpodx host-open disable         # reverse-open 끄기
winpodx host-open add <slug>      # allowlist 에 앱 추가
winpodx host-open remove <slug>   # allowlist 에서 제거 (또는 --deny)
winpodx host-open start-listener
winpodx host-open stop-listener
winpodx host-open daemon-status

# 유지보수
winpodx cleanup                   # Office lock 파일 제거 (~$*.*)
winpodx timesync                  # Windows 시간 강제 동기화
winpodx debloat                   # 텔레메트리, 광고, bloat 비활성화
winpodx uninstall                 # winpodx 파일 제거 (컨테이너 유지)
winpodx uninstall --purge         # config 포함 전부 제거

# 시스템
winpodx setup                     # full 셋업: config + 컨테이너 + wait-ready + discovery + reverse-open
winpodx setup --customize         # 마법사: 백엔드 / VM 설정 / 저장 디렉터리 / 선택적 로컬 Windows ISO
winpodx setup-host                # 호스트 준비 wizard (kvm 그룹, /etc/subuid, kvm 모듈) pkexec 한 번 — AppImage 사용자
winpodx provision                 # pod 기동 후 체인 (wait-ready → apply-fixes → discovery → reverse-open) — install.sh / setup / migrate / GUI 가 모두 호출하는 단일 SoT (0.6.0 item B)
winpodx provision --retries N     # discovery 재시도 횟수 재정의 (기본 5 — 느린 첫 부팅 게스트용)
winpodx provision --require-agent # 게스트 agent 강제 게이트 (신규 설치용, #271)
winpodx migrate                   # 기존 guest in-place 업그레이드 (agent.ps1 / 스크립트 갱신, 픽스 재적용, 재discovery, reverse-open 갱신)
winpodx doctor                    # read-only 헬스 진단 + per-check fix 힌트 (deps / pod / RDP / agent / disk / config / install 상태)
winpodx doctor --json             # 같은 체크, machine-readable JSON Finding 배열
winpodx doctor --quick            # slow probe(컨테이너 헬스 / guest exec) 생략 — 가벼운 로컬 체크만 (< 1 s)
winpodx doctor --fix              # warn/fail finding 중 fixer 가진 것을 idempotent 자동 복구 (dead agent / stale lock / 누락 desktop entry / OEM 버전 drift)
winpodx autostart on|off|status   # 로그인 시 Windows pod 자동시작 (opt-in; 기본 꺼짐)
winpodx language                  # 현재 UI 언어 표시
winpodx language ko               # UI 언어 설정: auto | en | ko | zh | ja | de | fr | it (auto = 호스트 로케일)
# `winpodx info` 와 `winpodx check` 는 `winpodx doctor` 의 deprecated alias — 여전히 동작하며 stderr 에 한 줄의 deprecation 경고를 출력합니다.
winpodx gui                       # Qt6 메인 윈도 실행 (Dashboard / Applications / Settings / Tools / Terminal / Info / Devices / License)
winpodx tray                      # Qt 시스템 트레이 아이콘 실행
winpodx config show               # 현재 config 표시
winpodx config set rdp.scale 140  # config 값 변경
winpodx config import             # 기존 winapps.conf import
```

`winpodx setup --customize`는 에디션과 언어를 고른 뒤 저장 디렉터리와 선택 사항인 읽을 수 있는 로컬 Windows ISO를 묻고, pod 생성 전에 두 값을 검토합니다. Enter를 누르면 기본 저장 디렉터리와 Microsoft ISO 다운로드를 사용합니다. 새 저장 경로는 안전하고 쓰기 가능하며 비어 있어야 합니다. 같은 선택을 비대화형으로 전달하려면 `winpodx setup --storage-path /path/to/storage --win-iso /path/to/windows.iso`를 사용하세요. 기존 설정이나 named volume 저장소는 이 마법사로 이동하거나 교체되지 않습니다. 다른 저장소를 선택하면 `winpodx setup --migrate-storage` 안내와 함께 거부합니다. ISO 선택은 신규 Windows 설치에만 적용됩니다.

`winpodx gui` 첫 실행은 Welcome, Configuration, Prerequisites, Review, Install, Finish 여섯 페이지입니다. Prerequisites는 방금 고른 백엔드, RAM, 디스크, 저장 위치, 선택적 ISO를 검사합니다. Tools의 재설치는 백엔드, 저장 위치, 설치 미디어를 고정하고, 파괴적 확인은 검토 뒤에만 합니다. 로컬 ISO를 골랐다고 완전 오프라인 설치가 되지는 않습니다.

### 이동식 저장 장치에서 기존 VM을 오프라인으로 실행

설치된 Linux를 복제해서 만든 경우에도 Linux 라이브 ISO만으로 WinPodX VM을
실행할 수는 없습니다. Linux 호스트에는 KVM과 컨테이너 엔진이 필요하고, 엔진에는
로컬 dockur 이미지가, Windows에는 쓰기 가능한 VM 디스크가 필요합니다.
바탕 화면 바로 가기는 이런 구성 요소를 제공하지 않습니다.

오프라인 사용에는 쓰기 가능한 외장 드라이브에 Linux를 일반 설치하는 방식을
권장합니다. 라이브 환경이라면 시스템 변경 사항이 유지되는 오버레이를 사용하거나,
호스트 도구와 WinPodX 실행기가 미리 설치된 라이브 이미지를 사용하세요. XDG
디렉터리만 보존해서는 부족합니다. 컨테이너 엔진, FreeRDP 등의 시스템 패키지,
WinPodX와 실행기(스크립트 설치 경로는 `~/.local/bin/winpodx-app`,
`~/.local/bin/winpodx-run`, 그리고 이를 가리키는 `~/.local/bin/winpodx` 심볼릭
링크), 데스크톱 항목도 보존하세요. 엔진의 이미지 저장소,
WinPodX 설정과 데이터, VM 디스크도 유지해야 합니다. 백엔드가 지원하는 Linux
파일 시스템과 충분한 여유 공간을 사용하고, 매번 같은 경로에 마운트하세요.

FreeRDP가 기본으로 Windows에 공유할 수 있는 `/media`와 `/run/media` 아래에는
VM 저장소를 두지 마세요. 그곳에 저장해야 한다면 접속 전에
`rdp.media_drive_enabled = false`로 설정해 게스트가 `\\tsclient\media`를 통해
VM 이미지에 접근하지 못하도록 하세요.

인터넷에 연결된 상태에서 Windows 설치를 마친 뒤 Windows 앱을 설치하고 실행을
확인하세요. Linux 자체가 Hyper-V에서 실행된다면 중첩 가상화로 Linux에 `/dev/kvm`이
노출되는지 확인하세요. 실제 하드웨어에서 라이브 부팅할 때는 펌웨어의 가상화 기능을
활성화해야 합니다.

인터넷 연결을 끊은 상태로 같은 환경을 다시 부팅한 뒤 `winpodx doctor --quick`,
`winpodx pod start --wait`를 실행하고 바로 가기를 테스트하세요. 로컬 RDP에는
인터넷이 필요하지 않지만, 온라인 서비스나 라이선스 확인이 필요한 Windows 앱은
연결이 필요할 수 있습니다. Windows 데이터, 인증 정보 또는 WinPodX 에이전트
토큰이 들어 있는 복제 ISO는 배포하지 마세요.

### 디스크 공간 회수

관리 게스트와 WinPodX 에이전트가 실행 중일 때 필요 없는 파일을 삭제하고
`winpodx install compact-disk`를 실행하세요.
Windows가 C:의 미사용 블록을 반환하도록 요청합니다. 가상 디스크의 용량과 파티션은
변경되지 않습니다. 게스트 드라이버, 이미지, 호스트 파일 시스템이 discard를 지원하면
호스트에서 이미지가 차지하는 공간이 줄어들 수 있습니다. 바인드 마운트된 raw 이미지의
실제 사용량은 작업 전후에 `du -h /path/to/storage/data.img`로 비교하세요.
`ls -lh`는 변경되지 않은 논리적 크기를 표시합니다.

명령은 경과 시간을 표시하며 기본적으로 최대 900초 동안 기다립니다.
`--timeout SECONDS`로 대기 시간을 최대 21600초(6시간)까지 변경할 수 있습니다.
종료 코드 `2`는 작업이 대기 중이거나 실행 중일 수 있다는 뜻입니다.
`winpodx install compact-disk`를 다시 실행하면 같은 작업의 결과를 확인할 수 있습니다
(성공 `0`, 오류 `1`).
기록된 결과에는 기록 시각이 표시되며 같은 컨테이너가 일시 정지 또는 종료된
상태에서도 확인할 수 있습니다. 컨테이너가 삭제되거나 다시 시작되면 이전
작업의 결과를 확인할 수 없습니다.

WinPodX는 작업을 처음 시작한 시점부터 최대 6시간 동안 자동 일시 정지, 자동 종료,
디스크 자동 확장을 차단합니다. 다시 실행해도 이 제한 시간은 늘어나지 않습니다.
제한 시간이 지나면 명령은 자동 작업을 차단하지 않고 상태를 한 번만 확인합니다.
사용자가 직접 pod를 종료하면 WinPodX가 다음 컨테이너 확인 시 제한을 해제합니다.

## Qt6 GUI 둘러보기

`winpodx gui`로 실행합니다. Qt6 데스크톱 앱은 Fluent 라이트 및 다크 스타일을 갖춘 Windows 11 설정 스타일 NavigationView를 사용합니다. 시스템 색상 방식을 따르며, 실행 전에 `WINPODX_COLOR_SCHEME=light` 또는 `WINPODX_COLOR_SCHEME=dark`를 지정하면 해당 프로세스에만 적용할 수 있습니다. 글꼴은 Segoe UI Variable, Segoe UI, 번들 Selawik, 데스크톱 기본 글꼴 순으로 선택합니다. Selawik은 WinPodX에 포함되어 있으므로 시스템 글꼴 패키지가 필요하지 않습니다.

일반 너비에서는 탐색 창이 320px입니다. 1100px 아래에서는 48px 아이콘 레일로 접힙니다. 햄버거 버튼으로 창을 펼칠 수 있고, 펼친 창은 페이지 위에 겹쳐 표시되며 페이지를 선택하거나 바깥을 클릭하면 닫힙니다. 사용자 지정 제목 표시줄은 최소화, 최대화, 닫기, 끌기, 더블 클릭 최대화를 제공합니다. 실행 전에 `WINPODX_NATIVE_TITLEBAR=1`을 지정하면 창 관리자의 기본 장식을 사용합니다.

페이지 구성:

| 페이지 | 동작 |
|------|------|
| **Dashboard** | pod 상태 히어로와 시작, 중지, RAM·CPU·디스크 링, 빠른 작업, 실행 중인 앱, 고정 타일, reverse-open 토글 |
| **Applications** | 시작 메뉴 앱 타일, 범주별 개수, 검색, 격자 또는 목록 표시, 컨텍스트 작업 |
| **Settings** | RDP Connection, Hardware, Windows Update, Integration, Localization, Danger zone SettingsCard 그룹. 편집하면 헤더의 Save 버튼에 변경 점이 표시됨 |
| **Tools** | Pod Management와 시스템 작업 행. pod가 멈췄을 때는 이유와 함께 비활성화되며 RDP Sessions도 제공 |
| **Terminal / Logs** | 기존의 안전한 명령 제어가 있는 명령 및 로그 화면 |
| **Info** | About, Copy diagnostics, Health |
| **Devices** | 검색된 장치와 할당 장치 수, 필터, 위험 PCI 표시가 있는 USB·PCI 그룹. PCI 변경은 여전히 게스트 재시작과 확인이 필요 |
| **License** | 라이선스 전문과 고지 |

`winpodx launch`는 Windows 앱용 간결한 시작 메뉴 스타일 플라이아웃을 엽니다. 시스템 트레이(`winpodx tray`)는 pod 제어, 최신 앱 실행기, USB 전환, 유지보수, 실행 중인 RDP 세션을 위한 가벼운 대안입니다.

### Tray 자동 spawn + UNRESPONSIVE 자동 회복 (v0.5.5)

v0.5.5 부터 tray 가 GUI 창과 pod 를 건드리는 모든 CLI 서브커맨드 (`setup` / `gui` / `tray` 제외) 에서 자동 spawn — `winpodx app run` 만 쓰는 사용자도 시스템 트레이 아이콘 + UNRESPONSIVE 자동 회복 드라이버 활용 가능. `$XDG_RUNTIME_DIR/winpodx/tray.lock` flock 으로 중복 인스턴스 차단.

트레이 컨텍스트 메뉴는 **Open Dashboard**(메인 GUI 창 원클릭)로 시작합니다. 앱 항목, **Full Desktop**, 트레이 아이콘 더블클릭은 CLI 앱 실행과 동일한 준비 단계를 거칩니다. 정지된 pod를 시작하고 RDP 준비를 기다린 뒤 세션을 엽니다. 이 작업은 백그라운드에서 수행하며 알림은 Qt 스레드로 전달되고, 실패는 조용히 막히지 않고 로그에 기록됩니다.

**Quit WinPodX**는 먼저 확인을 받은 뒤 새 실행 요청을 받지 않고, GUI를 멈추지 않은 채 진행 중인 준비·pod 작업이 끝나기를 기다립니다. 그 다음에 pod와 reverse-open 리스너를 중지하고 대시보드 프로세스를 닫은 뒤 종료합니다. 따라서 이미 준비를 기다리던 실행이 Quit 이후 pod를 다시 시작하지 않습니다.

매 로그인 시 tray 자동 실행하려면 GUI → Settings → **"Launch WinPodX tray at login (system tray icon + idle-stall auto-recovery)"** 체크. 토글이 XDG autostart 스펙 통해 `~/.config/autostart/winpodx-tray.desktop` 작성/삭제; KDE / GNOME / XFCE / Cinnamon 모두 portable. 파일이 source of truth — GUI 안 띄우고 손으로 떼서 opt out 가능. 토글 즉시 적용, Save Settings 클릭 불필요.

tray 가 pod 상태 30초 주기로 감시. `RUNNING → UNRESPONSIVE` 전이 시 (컨테이너가 fresh boot 와 헷갈릴 수 없을 만큼 오래 살아있는데 RDP 포트 miss) 데스크톱 알림 발사 + 백그라운드 worker 가 agent 에게 Windows `TermService` cycle 요청. 회복 시 "Pod recovered" 알림; 실패 시 "needs manual restart" 알림이 `winpodx pod restart` 안내. `install.sh` 의 `[3/4]` / `[4/4]` Sysprep + OEM 재부팅 단계 진행 중에는 marker 파일 `~/.config/winpodx/.install_in_progress` 가 회복 경로 억제 — install 단계의 정당한 RDP 공백에 spurious 알림 발사 안 함.

## 관리 Windows VM 백업

WinPodX는 로컬 VM 한 대를 관리합니다. 아직 아카이브 가져오기나 스냅샷 명령은
없습니다. VM을 중지한 상태에서 백업하려면 다음과 같이 하세요.

1. Windows 앱을 닫으세요. `winpodx pod stop`을 실행한 뒤 `winpodx pod status`로
   게스트가 중지됐는지 확인하고 WinPodX GUI와 트레이를 종료하세요. 복사 중에는
   앱 실행, 자동 시작 또는 다른 컨테이너가 VM을 시작하지 않도록 하세요.
2. 주 디스크 이미지만이 아니라 WinPodX 설정 및 데이터 디렉터리 전체를
   복사하세요. 기본 경로는 `~/.config/winpodx`와 `~/.local/share/winpodx`이며,
   XDG 경로를 지정했다면 해당 위치를 사용하세요. `pod.storage_path`가 데이터
   디렉터리 밖을 가리키면 그 디렉터리 전체도 별도로 복사하세요. VM 디스크,
   펌웨어 상태 및 추가 게스트 디스크가 들어 있습니다. 이전 설치가 Podman
   이름 있는 볼륨을 사용한다면 `winpodx setup --migrate-storage`로 먼저
   이전한 뒤 VM을 다시 중지할 수 있습니다. Docker 이름 있는 볼륨은 아래의
   중지 상태 백업 절차를 사용하세요.
3. 스파스 파일을 지원하는 파일 시스템의 비공개 백업 위치에 `rsync -aS` 또는
   GNU `cp -a --sparse=always`로 복사하세요. Windows 데이터, 인증 정보 및 에이전트
   토큰이 포함되므로 백업을 암호화하거나 접근을 제한하세요.
   백업이 끝났다고 판단하기 전에 주 디스크 이미지(보통 `data.img` 또는
   `data.qcow2`)가 백업에 들어 있는지 확인하고, VM을 중지한 상태에서
   `cmp` 등으로 원본과 비교하세요.

같은 호스트에서 복원하려면 게스트를 중지하고 GUI와 트레이를 다시 종료하세요.
기존 디렉터리는 따로 보관하고 백업을 원래 위치에 복원해 Compose 마운트와
인증 정보를 일치시키세요. Btrfs라면 저장소가 데이터 디렉터리 아래에 있더라도
빈 저장소 디렉터리를 다시 만들고, 이미지를 복사하기 **전에**
`chattr +C /path/to/storage`를 실행하세요. NoCoW 디렉터리 안에서 이미지 파일을
새로 만들어야 하며, 복사 후에 플래그를 설정해도 기존 데이터에는 적용되지 않습니다.
이전 사본을 삭제하기 전에 게스트와 앱이 정상 동작하는지 확인하세요. 다른 호스트로
옮길 때는 백엔드, 이미지 아키텍처, 경로가 맞아야 하고 호스트별 데스크톱 항목을
다시 만들어야 합니다.

### 이전 Docker 이름 있는 볼륨

복사하는 동안 게스트와 해당 볼륨을 사용하는 다른 컨테이너를 모두 중지하세요.
로컬 Docker 호스트에서 `/storage`에 마운트된 실제 볼륨을 확인하세요.

```bash
docker inspect --format '{{range .Mounts}}{{if eq .Destination "/storage"}}{{.Type}} {{.Name}}{{end}}{{end}}' winpodx-windows
docker volume inspect --format '{{.Mountpoint}}' VOLUME_NAME
```

컨테이너 이름을 바꿨다면 설정한 이름을 사용하세요. 첫 명령은 `volume`과
볼륨 이름을 표시해야 합니다. `bind` 마운트라면 위의 디렉터리 절차를 따르세요.
이 방법은 Docker 데몬 호스트에서 마운트 지점에 접근할 수 있는 일반 로컬
볼륨에 적용됩니다. 마운트 지점을 읽고 소유권을 보존할 수 있는 권한으로
`rsync -aS`를 사용해 전체 내용을 별도의 비공개 백업 디렉터리에 복사하세요
(원본 마운트 경로 끝에 `/`를 붙이세요). 위에서 설명한 대로 백업에 디스크가
들어 있는지 확인하세요. WinPodX XDG 디렉터리만 복사하면 이 디스크는 빠집니다.

복원하기 전에 기존 데이터를 백업해 두세요. 복원한 Compose 설정이 기대하는
이름의 볼륨을 사용하세요(없다면 `docker volume create VOLUME_NAME`). 마운트
지점을 다시 확인하고, 검증한 백업의 내용을 소유권을 보존하며 **빈** 마운트
지점에 복사하세요. Btrfs라면 복사 전에 빈 마운트 지점에 `chattr +C`를
적용하세요. 데이터가 있는 볼륨에 백업을 덮어 합치거나, 복사가 끝나기 전에
VM을 시작하지 마세요.

## 호스트 장치 패스스루

호스트 USB 또는 (GPU 가 아닌) PCI 장치를 Windows 게스트로 패스스루 (#286). 세 가지 표면이 같은 백엔드를 구동:

* **CLI** — `winpodx device list` 가 각 호스트 장치 + attach 상태 표시; `winpodx device attach <id>` / `winpodx device detach <id>` 로 하나씩 넣고 뺌.
* **GUI Devices 페이지** — 필터, 할당 상태, 연결 또는 해제 작업이 있는 USB·PCI 장치 그룹.
* **시스템 트레이** — 호스트 USB 장치 원클릭 attach / detach 용 USB 스위처 서브메뉴 (#300).

USB 장치는 usbredir로 실시간 리디렉션하므로 재시작이 필요 없으며, 호스트 도우미가 장치를 열기 위한 권한 확인이 나타날 수 있습니다. PCI 장치는 부팅 시 추가되어 게스트 재시작 후에만 보이므로 attach 시 안전 확인을 받습니다. CLI에서 `--force`를 전달하거나 GUI 대화 상자에서 확인하세요. 기존 `pod.usb_live` 키는 계속 지원하지만 usbredir의 동작 여부를 결정하지 않습니다.

PCI 카드를 할당하기 전에 호스트 IOMMU를 활성화하고 Linux에서 분리해도 안전한
장치를 준비하세요. WinPodX가 호스트의 PCI 장치를 `vfio-pci`에 바인딩하지는
않습니다. 진행하기 전에 IOMMU 그룹의 모든 장치를 확인하세요. 명시적으로 할당한
장치만 Windows에 추가되지만, 그룹 내 다른 장치도 호스트 드라이버에서 분리해야
할 수 있습니다. 부팅 디스크 컨트롤러, 사용 중인 네트워크 어댑터 또는 현재
데스크톱을 구동하는 GPU가 포함된 그룹은 사용하지 마세요.

`pod.usb_live = true`는 선택적인 `/dev/bus/usb` 원시 버스 바인드 마운트를 활성화합니다. Incus/LXC 컨테이너처럼 해당 디렉터리가 없는 환경에서는 compose 생성 시 마운트를 생략하고 stderr와 로그에 경고를 남깁니다. KVM·TUN 접근 등 다른 필수 조건을 충족하면 Windows VM 설치를 계속할 수 있습니다. 기본값은 `true`로 유지하며, `false`이면 경고 없이 마운트를 비활성화합니다. PCI 패스스루의 장치 노드와 필요한 SELinux 설정은 유지합니다. 이 검사는 compose를 다시 생성할 때 적용하며, 호스트 패키지 업그레이드만으로 기존 compose 파일을 다시 쓰지는 않습니다.

## bare-metal 호환 모드 (하이퍼바이저 숨김)

일부 소프트웨어는 하이퍼바이저가 감지되면 실행을 거부합니다 — 대표적으로 Nvidia 소비자 GPU 드라이버(KVM 감지 시 **code 43**, GPU 패스스루의 흔한 차단 원인)와 런치게이트 VM 체크가 있는 앱들. `cfg.pod.disguise_level` (#246) 이 KVM/QEMU 시그니처를 게스트에서 숨겨 물리 PC 처럼 보이게 합니다. **3단계, 기본값 `balanced`**:

| 레벨 | 동작 | 성능 |
|------|------|------|
| `off` | 숨김 없음 — 정직한 VM | 최고(호환성도) |
| `balanced` (기본) | CPUID 하이퍼바이저 비트 + KVM 시그니처 제거, 호스트 SMBIOS/DMI 미러링, 합성 센서 디스크립터, 물리 PC 같은 디스크 크기 광고 | 손실 없음 |
| `max` | `balanced` + **에뮬레이트 가상 하드웨어** — 디스크 → SATA(AHCI), 네트워크 → e1000(`MTU=1500`), GPU → std VGA, virtio-rng 제거 — 그리고 `HV=N`. virtio(`VEN_1AF4`)/QXL(`VEN_1B36`) PCI ID와 `vioscsi`/`viostor`/`netkvm` 드라이버 제거. (`MTU=1500`은 dockur가 e1000이 거부하는 `host_mtu=`를 안 붙이게 하려고 필수.) **wipe+재설치 필요**(부팅 디스크 컨트롤러가 바뀌어 기존 설치 부팅 불가) → max 전환 시 강력 확인 후 Windows 처음부터 재설치. | **대폭 느려짐** — 에뮬레이트 디스크+NIC는 virtio보다 throughput 훨씬 낮음, Hyper-V enlightenment도 꺼짐 |

```bash
winpodx config set pod.disguise_level off        # 정직한 VM
winpodx config set pod.disguise_level balanced   # 기본 — 무손실 숨김, 자동 적용
winpodx config set pod.disguise_level max        # 최대 숨김 (에뮬레이트 HW, 느려짐)
# off <-> balanced 는 자동 적용됨. max 전환은 가상 하드웨어가 바뀌어 파괴적 재설치 필요:
winpodx pod recreate --wipe-storage              # Windows 초기화 후 새 하드웨어로 재설치
```

GUI에서도 선택 가능: **Settings → Bare-metal compatibility**. 어느 쪽이든 `winpodx pod recreate` 후 적용됨 (QEMU `-cpu` 라인 + `HV` env + 디스크 크기를 바꾸므로; recreate는 Windows 디스크 유지).

**고급 — 패치된 QEMU 이미지 (`winpodx disguise build-image`):** 일부 VM 마커(ACPI OEM `BOCHS`, 디스크 모델 `QEMU HARDDISK`)는 QEMU에 컴파일된 문자열이라 커맨드라인 인자로 못 바꿉니다. `winpodx disguise build-image` 를 실행하면 그 문자열을 **호스트의 실제 벤더 + 디스크 모델**로 패치한 커스텀 dockur 이미지를 빌드하고 `cfg.pod.disguise_image` 를 설정해 `max`에서 사용합니다. 호스트 값은 `/sys`에서 root 없이 읽고 어디에도 커밋하지 않으며, 빌드는 약 20–40분 걸리고 이미지는 로컬에만 남습니다. winpodx는 `packaging/qemu-disguise/`의 패치 레시피만 배포(패치된 바이너리 없음). PCI 벤더 ID는 일부러 안 건드림(스푸핑하면 dockur virtio-serial이 깨짐). 그 디렉터리 README 참고.

**안티치트 우회 아님.** 캐주얼 탐지기와 VM 거부 앱(code 43, DRM/런치게이트)용 시그니처 레벨 숨김입니다. 커널 안티치트(EAC/BattlEye/Vanguard)는 **못 피합니다** — 하드웨어 attestation(TPM + Secure Boot)과 게스트가 위조 못 하는 VM-exit 타이밍에 의존하며, 온라인 게임 안티치트 우회는 게임 ToS 위반입니다.

디스크 확대는 게이트됨: dockur 디스크는 sparse 라 광고 크기를 키워도 호스트 공간을 즉시 먹지 않지만, 호스트 여유 공간이 충분할 때만(10 GiB / 10 % 예약 유지) 올립니다. 작은 호스트에선 그대로 두고 경고만 출력. 구버전 `disguise_hypervisor = false` 키도 계속 작동 — `off` 로 매핑됩니다.

> **안티치트 우회가 아닙니다.** 시그니처 레벨만이며 커널모드 안티치트(EAC / BattlEye / Vanguard)는 못 뚫습니다. 온라인 게임 안티치트 우회는 ToS 위반이고 밴 위험 — winpodx 는 그 용도를 지원하지 않습니다.

## 멀티모니터

SDL3 FreeRDP를 사용하는 네이티브 Wayland RemoteApp은 연결된 모니터를 개별적으로 자동 전달합니다. `rdp.multimon` 설정:

| `cfg.rdp.multimon` | 효과 |
|---|---|
| `span` (기본) | SDL3 Wayland는 모니터 배치를 자동 전달하고, 기존 경로는 `/span` 요청 |
| `multimon` | FreeRDP의 `/multimon` 모드를 명시적으로 요청 |
| `off` | 기존 경로에서 멀티모니터 플래그를 생략. SDL3는 기본적으로 모든 출력을 전달 |

### RemoteApp에서 모니터 하나만 사용하기

X11/XWayland 클라이언트에서 `/span`은 여러 디스플레이를 하나의 넓은 모니터로 Windows에 전달합니다. 특정 앱에서 모니터 하나만 사용하려면 해당 앱의 프로필에서 `multimon = "off"`를 지정하세요. 전역 설정은 바꿀 필요가 없습니다.

앱 실행에 사용하는 FreeRDP 클라이언트로 모니터 ID를 확인하세요.

- 네이티브: `xfreerdp /list:monitor` 또는 `xfreerdp3 /list:monitor`.
- Flatpak: `flatpak run --command=xfreerdp com.freerdp.FreeRDP /list:monitor`.

`${XDG_DATA_HOME:-$HOME/.local/share}/winpodx/discovered/<app>/`에 있는 해당 앱의 `app.toml`에 `[rdp]` 섹션을 추가하거나 수정하세요. 우선 적용되는 사용자 프로필이 있다면 `winpodx/apps/<app>/`에 있는 파일을 수정하세요.

```toml
[rdp]
multimon = "off"
extra_flags = "/monitors:1"
```

Linux 디스플레이 설정의 번호가 아니라 클라이언트 목록에 표시된 ID 하나를 사용하세요. Wayland에서 `off`는 이 앱을 기존 클라이언트로 실행하므로 XWayland가 정상 작동해야 합니다. 설정을 적용하려면 RemoteApp을 다시 여세요. 이 설정은 RDP 세션을 모니터 하나로 제한하지만 Linux 창 관리자가 로컬 창을 어디에 배치할지 보장하지는 않습니다.

두 모니터를 모두 사용하면서 한 화면에서만 최대화하려면 X11에서 `multimon`을 시도하세요. 주 모니터의 왼쪽이나 위에 화면이 있을 때 마우스 입력 위치가 어긋나면 주 모니터를 맨 왼쪽 위에 놓고 확인하세요. FreeRDP에서 [이러한 배치의 RAIL 입력 문제](https://github.com/FreeRDP/FreeRDP/issues/10373)가 보고된 적이 있습니다. 한 모니터만 사용하는 대안은 `off`입니다.

이 설정은 RemoteApp용이며 전체 데스크톱의 모니터 배치를 변경하지 않습니다.

## 헬스 체크

`winpodx doctor` 가 GUI Health 카드가 쓰는 모든 프로브를 실행하고 각각 한 줄 결과 출력:

```
=== WinPodX doctor ===

  [OK  ] compose_provider   podman-compose  (2ms)
  [OK  ] pod_running        running (ip=127.0.0.1)  (58ms)
  [OK  ] host_ports         RDP/agent/SMB ports free  (4ms)
  [OK  ] rdp_port           127.0.0.1:3390 reachable  (0ms)
  [OK  ] agent_health       version=0.2.2-rev4  (63ms)
  [OK  ] agent_auth_ready   bearer token available  (1ms)
  [OK  ] oem_version        bundle=24  (3ms)
  [OK  ] password_age       7d remaining (max_age=7d)  (0ms)
  [OK  ] apps_discovered    41 app(s) in /home/.../discovered  (3ms)
  [OK  ] disk_free          401.0/3725 GiB free  (0ms)

Overall: OK
```

상태 범례: `OK` (녹색) / `WARN` (노랑 — 정보성, exit 0) / `FAIL` (빨강 — exit 1) / `SKIP` (회색 — config 로 비활성). machine-readable output 은 `--json`.

## Windows 비밀번호 변경

`winpodx rotate-password` 를 쓰세요 — 절대로 `winpodx setup` 으로 비밀번호 바꾸지 마세요. 이미 실행 중인 설치에 대해 두 명령의 효과는 완전히 다릅니다:

| 명령 | Host config (`winpodx.toml`) | Windows guest 계정 |
|---|---|---|
| `winpodx rotate-password` | 원자적 업데이트 (실패 시 rollback) | Windows-side 비밀번호 변경 메커니즘 통해 변경 |
| `winpodx setup` (재실행) | 그대로 보존 (v0.5.5 이상) | 변경 안 함 |
| `winpodx setup` (신규 설치, 기존 config 없음) | 생성/입력 받음 | 첫 부팅 시 dockur `USERNAME`/`PASSWORD` env var 로 적용 |

수동·자동 비밀번호 회전은 같은 로컬 계정에 자동 로그인이 이미 활성화돼 있을 때만 Windows 자동 로그인 암호를 갱신합니다. 자동 로그인을 새로 켜거나 `AutoLogonCount`를 바꾸지 않습니다. 동기화가 실패하면 VM을 켜 둔 채 오류를 해결한 뒤 재부팅하세요. 다음 앱 실행이 암호를 저장하기 전에 동기화를 다시 시도할 수 있도록 회전 대기 상태를 유지합니다.

cores / RAM / `win_version` 만 바꾸려고 `winpodx setup` 재실행은 안전, 자격증명 건드리지 않음. v0.5.5 이전 릴리스에서는 wizard 가 매번 비밀번호를 reprompt 하고 `winpodx.toml` 을 조용히 덮어썼습니다 — 하지만 dockur 는 첫 부팅에만 password env var 를 적용하므로 호스트 config 와 Windows guest 계정이 desync 되어 다음 RDP launch 가 `LOGON_FAILED_BAD_PASSWORD` 로 실패했습니다.

### desync 된 비밀번호에서 복구 (v0.5.5 이전 lockout)

이전 릴리스에서 `winpodx setup` 돌리고 로그인 불가 상태라면:

1. **옛 비밀번호가 남아있다면 복원** (`winpodx.toml` 백업, 패스워드 매니저, shell history 등):
   ```bash
   winpodx config set rdp.password '<old-password>'
   winpodx pod start
   winpodx rotate-password
   ```
2. **그렇지 않으면** `winpodx uninstall --purge` + 재설치가 유일한 길. Windows 안의 모든 상태 (설치된 앱, 문서, 설정) 손실. 재설치 후 첫 단계로 `winpodx setup` 한 번 돌리고, 이후 비밀번호 변경은 절대 `setup` 으로 하지 말고 `rotate-password` 만 사용하세요.

## 성능 튜닝 프로파일

`pod.tuning_profile`의 기본값은 `"auto"`이며, 관리형 pod의 Windows-on-KVM 튜닝을 제어합니다. `winpodx setup`이나 `winpodx info`의 `[Tuning]` 또는 GUI의 **설정 → 성능 튜닝 → 감지 요약 (이 호스트)**에서 확인할 수 있습니다. 요약은 감지한 호스트 기능과 선택한 프로파일을 표시할 뿐 실행 중인 QEMU를 검사하지 않습니다. 따라서 `yes`가 게스트에 실제로 적용됐다는 뜻은 아닙니다.

```
[Tuning]
  invtsc:        yes   (intel)
  io_uring:      yes   (kernel 6.18, need >= 5.6)
  hugepages:     no    (sysctl vm.nr_hugepages)
  dedicated:     yes
  nested_kvm:    yes   (/sys/module/kvm_*/parameters/nested)

  Profile: auto
    +invtsc:        yes
    io_uring aio:   yes
    hugepages:      no
    CPU pinning:    yes
    platform_tick:  yes
    no balloon:     yes
    hv-* + no-hpet: yes
    virtio-rng:     yes
    nested virt:    yes
    hv-evmcs:       yes
```

프로파일:

| `tuning_profile` | 동작 |
|---|---|
| `auto` (기본) | 호스트가 지원하는 WinPodX 튜닝을 선택합니다. 중첩 가상화는 호스트가 지원할 때 요청하고, CPU 고정과 메모리 벌루닝 비활성화는 `dedicated_host` 조건을 충족할 때만 권장합니다. |
| `performance` | `auto`와 같지만 `dedicated_host` 결과와 무관하게 CPU 고정과 메모리 벌루닝 비활성화를 권장합니다. 두 설정을 실제로 적용하거나 호스트 기능 검사를 건너뛰지는 않습니다. |
| `safe` | 지원되는 경우 `+invtsc`와 Windows `platform_tick` 등 보수적인 게스트 설정을 선택합니다. 중첩 가상화는 요청하지 않습니다. |
| `off` | WinPodX의 선택적 프로파일 설정을 끕니다. 별도의 호환성 보호 조치와 기반 이미지의 기본값은 유지됩니다. 튜닝 문제를 진단할 때 사용하세요. |
| `manual` | `safe` 와 동일 shape; 향후 개별 knob override 용 예약. |

### 각 튜닝 설명

* **`+invtsc`** — invariant TSC 노출, Windows 가 HPET 대신 TSC 를 clock source 로 사용 (IRQ overhead 감소).
* **`hv-*` enlightenments + `-no-hpet`** (#245) — Windows 에게 paravirtualised hypervisor 환경임을 알림. spinlock / VM-exit overhead 모든 워크로드에서 감소; multi-vCPU 게스트에서 효과 큼. `hv-spinlocks=0x1fff` 은 upstream 권장 retry 한도.
* **`virtio-rng-pci` (`/dev/urandom` backed)** (#245) — Windows 엔트로피 풀 빠르게 채움, 첫 부팅 시 CryptoAPI / TLS handshake stall 방지.
* **`+vmx` / `+svm` nested virt** (#245) — `/sys/module/kvm_intel/parameters/nested` 또는 `kvm_amd` 가 `Y` 일때 자동 활성화. Windows 게스트 안에서 Hyper-V / WSL2 / Docker Desktop 실행 필수. 호스트 kernel 미 opt-in 시 무영향.
* **`hv-evmcs`** (#245) — Intel 전용 nested-VMCS 최적화, `+vmx` 와 페어. nested VM 미실행 시 overhead zero.
* **`io_uring` AIO** — kernel ≥ 5.6 디스크 I/O backend; 기존 thread 보다 latency 낮음.
* **Hugepages** — QEMU 메모리를 2 MB 페이지로 backing. 호스트 `vm.nr_hugepages` 예약 필요 (WinPodX 자동 예약 없음).
* **CPU 고정, 명시적 Hugepage 메모리, `io_uring`** — 프로파일에 감지 결과나 권장 여부가 표시되지만 WinPodX는 이 항목을 `compose.yaml`에서 선택하지 않습니다. 디스크 I/O는 기반 이미지가 자체적으로 선택하며, WinPodX는 모든 프로파일에서 `BALLOONING=N`을 요청합니다.

고정된 x86_64 기반 이미지는 기본으로 [가상 CPU 소켓 하나](https://github.com/qemus/qemu/blob/v7.48/src/config.sh#L14)를 설정하며, Windows 레거시 부팅 모드가 아닐 때 지원되는 [virtio 블록 및 SCSI 장치에 IOThread](https://github.com/qemus/qemu/blob/v7.48/src/disk.sh#L697-L711)를 사용합니다. 이는 기반 이미지의 기본값이며 `performance`를 선택한 결과가 아닙니다.

### 기존 pod의 프로파일 변경

`winpodx config set pod.tuning_profile performance`로 원하는 프로파일을 저장하세요. 이 명령이 관리형 pod의 compose 파일을 다시 생성하고, pod가 실행 중이면 바로 다시 만듭니다(Windows 디스크 유지). 중지된 pod는 다음 시작 때 새 파일을 사용합니다. `winpodx pod start --tuning performance`는 `winpodx.toml`이나 기존 `compose.yaml`을 바꾸지 않습니다. compose 파일이 없을 때만 새 파일 생성에 이 옵션이 반영되며, 생성한 파일은 실행이 끝난 뒤에도 남습니다.

### 호스트 사전 설정 필요 항목 (자동 적용 안 됨)

* **Hugepage.** WinPodX는 예약된 페이지를 감지하지만 페이지를 직접 예약하거나 QEMU가 이를 사용하도록 설정하지는 않습니다. 페이지만 예약해도 pod가 이를 명시적으로 사용하게 되는 것은 아닙니다.
* **CPU 고정.** `dedicated`는 호스트의 유휴 CPU 수가 설정한 vCPU 수의 두 배 이상이고, 전체 RAM(`MemTotal`)이 설정한 VM 메모리의 두 배 이상인지 확인합니다. 현재 가용 RAM이나 QEMU의 CPU 고정 여부를 검사하지 않으며 WinPodX는 호스트 스케줄링을 변경하지 않습니다.
* **VFIO GPU passthrough.** RDP 기반 WinPodX 아키텍처에 scope 밖. (GPU 가 아닌 USB / PCI 장치 패스스루는 지원됨 — 아래 "호스트 장치 패스스루" 참고.) 베어메탈 GPU 성능 필요 시 직접 GPU 패스스루 Windows VM (예: libvirt / virt-manager) 을 띄우고 `manual` 백엔드로 그 RDP 엔드포인트에 WinPodX 를 연결.

## 설정

설정 파일: `~/.config/winpodx/winpodx.toml` (자동 생성, `0600` 권한)

```toml
[rdp]
user = "User"
password = ""                # 자동 생성 랜덤 비밀번호
password_updated = ""        # ISO 8601 timestamp
password_max_age = 7         # 자동 회전까지 일수 (0 = 비활성)
ip = "127.0.0.1"
port = 3390
scale = 100                  # DE 에서 자동 감지
dpi = 0                      # Windows DPI % (0 = 자동)
multimon = "span"            # 멀티모니터 RAIL: span | multimon | off
freerdp_source = "auto"      # Wayland RemoteApp에서 SDL3 우선; native | flatpak으로 변경 가능
media_drive_enabled = true    # false = 호스트 이동식 미디어를 \\tsclient\media로 공유 안 함
extra_flags = ""             # 추가 FreeRDP 플래그 (allowlist); 예:
                             #   "+multitouch" — 터치스크린 / 스타일러스 / 펜을
                             #   Windows 앱에 패스스루 (#623)
                             #   "-gfx" — 레거시 GDI 경로 (RAIL 렌더 워크어라운드)

[pod]
backend = "podman"
win_version = "11"                               # 11 | 10 | ltsc11 | ltsc10 | iot11 | tiny11 | tiny10 | 2025 | 2022 | 2019 | 2016 — 커스텀 ISO 는 ARCHITECTURE.md 참고
keyboard = ""                                    # 비어있으면 호스트에서 자동 감지; FreeRDP 세션 레이아웃(/kbd:layout)으로도 매핑
cpu_cores = 4
ram_gb = 6
tuning_profile = "auto"                          # auto | performance | safe | off | manual
vnc_port = 8007
auto_start = false                               # opt-in 로그인 자동시작: 로그인 시 트레이가 pod 시작 (`winpodx autostart on|off|status` 로 토글)
idle_timeout = 0                                 # 자동 suspend 까지 초 (0 = 비활성)
idle_action = "pause"                            # idle timeout 동작: pause | stop
boot_timeout = 300                               # 첫 부팅 unattended 설치 대기 초
image = "ghcr.io/dockur/windows@sha256:..."      # release pin 된 공식 이미지 (에어갭 미러용 override)
usb_live = true                                  # 레거시 호환 키; live USB 는 usbredir 사용 — `winpodx device` 참고
home_share = ""                                  # 비어있으면 Home 전체; 절대 경로를 지정하면 그 디렉터리만 \\tsclient\home 으로 공유 (#758)
# disguise_level = "balanced"                    # bare-metal 모드: off | balanced(기본, 무손실 숨김) | max(Hyper-V 끔, 느려짐) — Nvidia code-43 / VM 거부 앱; 안티치트 우회 아님 (#246)
disk_size = "64G"                                # dockur 에 전달하는 가상 디스크 크기 (`install grow-disk` 로 확장)
disk_autogrow = true                             # C: 가 임계 넘으면 자동 확장 (idle 일 때만)
disk_autogrow_threshold_pct = 80                 # 자동 확장 트리거 사용% (50-99)
disk_autogrow_target_free_pct = 30               # 확장 후 회복할 여유 비율 (고정 step 아님)
disk_autogrow_increment = "32G"                  # 확장 granularity / 최소 step
disk_max_size = ""                               # 선택적 상한; 빈값 = host 여유공간만이 한계
guest_autosync = true                            # host 업데이트 후 guest 아티팩트 자동 푸시 (재설치 없이)
max_sessions = 25                                # 동시 RemoteApp 세션 수 (1-50)

[ui]
language = "auto"                                # UI 언어: auto | en | ko | zh | ja | de | fr | it (auto = 호스트 로케일, 영어로 폴백; `winpodx language` 또는 GUI 설정으로 변경)

[desktop]
mime_associations = true                         # 탐지된 앱이 파일 관리자 "다른 프로그램으로 열기"에 실제 파일 타입 제공 (#545); 기본 핸들러로 설정 안 함
mime_icons = false                               # 등록된 파일 형식에 Windows 문서 아이콘 사용(선택 사항). 기본 앱은 바꾸지 않음
full_app_scan = false                            # false = 시작메뉴 전용 검출(깨끗한 메뉴, 폴더 그룹화); true = 레지스트리 App Paths / Chocolatey / Scoop / 전체 UWP 도 스캔 (#581) — 시작메뉴 항목 없는 포터블 앱용

[reverse_open]
enabled = true                                   # v0.5.0 부터 기본 활성
allowlist = []                                   # 비어있으면 발견된 모든 앱
denylist = []                                    # manifest 에서 제외할 앱

[logging]
level = "INFO"                                   # DEBUG | INFO | WARNING | ERROR | CRITICAL | RAW — RAW = DEBUG + pod 로그 (podman logs -f) 를 GUI Terminal 에 interleave
```

`winpodx config set <key> <value>` 또는 에디터로 직접 수정 — TOML 은 3.11+ 에서 stdlib (`tomli` on 3.10) 로 파싱.

`rdp.media_drive_enabled` 기본값은 호환성을 위해 `true`입니다. `false`로 설정하면 FreeRDP의 `/drive:media,...` 매핑을 생략하여 호스트에 마운트된 이동식 저장장치가 게스트의 `\\tsclient\media`에 나타나지 않습니다. 원시 USB 장치 패스스루 설정은 변경하지 않습니다.

신규 aarch64 설정은 대응하는 `ghcr.io/dockur/windows-arm@sha256:...` 패키지를 사용합니다. Docker Hub pin 및 사설 미러를 포함한 비어 있지 않은 `pod.image` 값은 업그레이드 중 그대로 유지됩니다. 최신 공식 GHCR 이미지로 명시적으로 갱신할 때만 `winpodx setup --update-image`를 실행하세요.
