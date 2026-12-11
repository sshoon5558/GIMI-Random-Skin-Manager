# Random Skin Manager

원신의 GIMI `Mods` 폴더에 있는 스킨을 관리하는 Windows 프로그램입니다. 게임 중에 단축키로 현재 캐릭터나 파티의 스킨을 바꾸고, 팝업에서 스킨을 미리 볼 수 있습니다.

## 사용 모습

**[스킨 패키지로 즉시 스킨 전환]**

[![스킨 패키지로 즉시 스킨을 전환하는 장면](assets/demo-skin-package.jpg)](https://github.com/user-attachments/assets/d186463a-0260-48f9-b9dc-2782f31c4b6e)  

스킨 패키지는 같은 캐릭터의 호환 스킨을 하나로 묶어, 처음 로드한 뒤에는 F10 없이 바로 전환할 수 있게 해주는 기능입니다.

<br>

**[단축키로 스킨 바꾸기]**

[![게임 중 스킨이 바뀌는 장면](assets/demo-hotkey.jpg)](https://github.com/user-attachments/assets/1cfafef9-e560-4d54-93f2-12f401cbc38f)

<br>

**[미리보기에서 스킨 고르기]**

[![미리보기를 보며 스킨을 고르는 장면](assets/demo-preview.jpg)](https://github.com/user-attachments/assets/0a66efc0-4825-43f2-a7f4-680375878d57)

## 시작하기

Windows x64와 GIMI가 설정된 원신이 필요합니다.

1. [Releases](https://github.com/sshoon5558/RandomSkinManager/releases)에서 Windows x64 실행용 ZIP을 받아 전체를 압축 해제합니다.
2. Random Skin Manager 폴더 안에서 `Random Skin Manager.exe`를 실행합니다.
3. **설정 → 트래킹 경로**에서 GIMI의 `Mods` 폴더를 선택합니다.

## 단축키

| 단축키 | 동작 |
| --- | --- |
| `F9` | 현재 조작 중인 캐릭터의 스킨을 랜덤으로 변경 |
| `F11` | 마지막으로 확인한 파티의 스킨을 랜덤으로 변경 |
| `F10` / `Alt + R` | 준비한 스킨 변경을 게임에 적용. `Alt + R`은 Alt를 떼면 적용 |
| 백틱 (`` ` ``) | 열린 팝업에서 **창 전환**과 **캐릭터 전환** 상태를 바꿈 |
| `Alt` + 백틱 | RSM 팝업에 포커스를 주고 캐릭터 전환 상태로 변경 |
| `Alt + Q` / `Alt + E` | 창 전환 상태에서는 이전·다음 창으로 이동. 캐릭터 전환 상태에서는 파티 보기의 캐릭터 또는 스킨 보기의 스킨을 이전·다음으로 이동 |
| 방향키 | 파티 보기에서는 좌우로 캐릭터, 상하로 스킨 선택. 스킨 보기에서는 상하로 캐릭터, 좌우로 스킨 선택 |

팝업이 숨겨져 있으면 백틱이나 `Alt + Q/E`로 다시 엽니다.

파티 구성을 바꿨다면 **파티 편성 → ↻**로 갱신하세요. 파티 인식은 한국어 게임 화면을 기준으로 합니다.

## 캐릭터 SD 초상화

Windows에서 `Win + R`을 누르고 `%LOCALAPPDATA%`를 입력한 뒤 Enter를 누르면 파일 탐색기에서 열립니다.

파티 카드에 SD 초상화를 표시하려면 아래 폴더를 만들고, 별도로 준비한 DDS 파일을 넣은 뒤 RSM을 다시 실행하세요. `Lumine.dds`처럼 캐릭터 이름으로 저장합니다. 캐릭터당 128×128 또는 256×256 이미지 한 장이면 됩니다.

```text
%LOCALAPPDATA%\GIMI Random Skin Manager\character_portraits
```

## 소스에서 빌드

Windows x64에서 Python 3.10 이상을 준비하고 [빌드 안내](BUILD_KO.txt)에 따라 `build_windows.cmd`를 실행합니다. 자세한 조작과 설정은 [사용 안내](USER_README_KO.txt)를 참고하세요.

## 라이선스

Random Skin Manager 소스 코드는 [MIT 라이선스](LICENSE)로 배포합니다.

© 2026 아브4(abbb4)
