# vault-snapshot — Vault의 두 번째 사본

위키 Vault(`WIKI_ROOT`)를 **자기 자신의 git 저장소**로 스냅샷하는 타이머 작업이다.
위키 엔진의 일부가 아니라 그 옆에서 도는 백업 잡이고, 앱이 꺼져 있어도 돈다.

## 왜 `.srcs`가 있는데 또 필요한가

SimpleRCS는 **페이지 안에서만** 시간을 안다. 그래서 이것들을 못 한다.

- 위키 전체의 "어제 상태" — 삭제되거나 이동된 페이지가 복구되지 않는다
- 옵시디언에서 그냥 지운 페이지 — 툼스톤조차 안 남는다 (SPEC §9.3 G3)
- **`.srcs` 자체의 손상 또는 소실** — 백업 대상 안에 백업 메커니즘이 들어 있다

마지막 항목이 핵심이다. `.srcs`는 `WIKI_ROOT` **안에** 있으므로 `rm -rf wiki_data` 한 번,
혹은 디스크 하나로 라이브 내용과 전체 히스토리가 함께 사라진다. 그리고 `.md`는 사람 머릿속이나
원본 저장소에 남아 있을 수 있지만 **과거는 재생성할 수 없다** — `.srcs`야말로 백업 1순위다.

## 지켜야 하는 불변식

> **Vault의 정본은 언제나 한 곳이다. git은 거기서 나가는 단방향 복제다.**

git을 양방향 동기화로 쓰면 언젠가 한 페이지의 두 편집이 머지되는데, `.srcs`는 델타 체인이라
**델타 본문 안의 라인 단위 머지가 그 페이지의 히스토리 전체를 조용히 파괴한다.**
그래서 `.gitattributes`가 `*.srcs -merge`로 자동 머지를 거부하고, 이 스크립트는 커밋과 push만
할 뿐 pull도 checkout도 하지 않는다.

## 설치

```bash
# 1. Vault를 git 저장소로 + 규칙 파일 설치 (저장소 본체는 Vault 밖에 둔다)
./tools/vault-snapshot/init-vault-repo.sh            # [VAULT_ROOT] [GIT_DIR] 인자로 경로 지정 가능

# 2. 한 번 손으로 돌려서 무슨 일이 일어나는지 본다
./tools/vault-snapshot/snapshot.sh

# 3. 15분 타이머 등록 (macOS launchd)
./tools/vault-snapshot/install-launchd.sh
```

**`git init`을 손으로 하지 말 것.** 규칙 파일(`.gitattributes`/`.gitignore`)이 같이 들어가야 하는데,
이것들은 Vault 안에 사는 파일이고 `WIKI_ROOT`는 프로젝트 저장소에서 gitignore 대상이라
**프로젝트를 clone해도 따라오지 않는다.** 그래서 원본을 `vault.gitattributes`/`vault.gitignore`로
여기 두고 `init-vault-repo.sh`가 설치한다. 규칙 없이 만든 Vault는 몇 달간 멀쩡해 보이다가
**복구하는 순간** 문제를 드러내므로(아래 참고), `snapshot.sh`가 매 실행마다 `* -text` 유무를 확인해
빠져 있으면 경고한다.

해제는 `./install-launchd.sh --uninstall` — 타이머만 지우고 저장소와 스냅샷은 그대로 둔다.

### 왜 `.git`을 Vault 밖에 두나

`--separate-git-dir`를 쓰면 Vault에는 저장소 본체를 가리키는 `.git` **파일** 하나만 남는다.

- **`rm -rf wiki_data`에서 살아남는다.** 가장 흔한 사고인데, `.git`이 안에 있으면 백업이
  백업 대상과 함께 죽는다 — `.srcs`가 지금 겪는 문제를 그대로 반복하는 셈이다
- 옵시디언·동기화 도구가 저장소 내부를 만질 일이 없다
- 대가: Vault 디렉토리를 다른 곳으로 **복사**하면 이 링크가 끊긴다(이동은 괜찮다)

## 원격 (선택)

원격이 없어도 동작한다. 그 상태는 **사고에는 강하고 재해에는 무방비**다 — 실수로 지운 건
되돌리지만 디스크가 죽으면 같이 죽는다.

```bash
git -C wiki_data remote add backup /Volumes/외장/wiki-vault.git   # 또는 GitHub private
```

붙이는 순간 **그동안 쌓인 스냅샷 전부가 소급해서** 올라간다. 로컬로 시작한 것에 매몰비용이 없다.

브랜치는 `snapshot/<hostname>`으로 머신마다 갈린다. 서버 이관 시점에 두 머신이 겹쳐 도는 창이
반드시 생기는데, 같은 브랜치면 non-fast-forward로 실패하거나 force로 다른 쪽 사본을 지운다.
`main`은 두지 않는다 — 백업 저장소에 "진짜 브랜치"라는 개념이 있으면 그게 곧 혼동의 원인이다.

## 동작 순서 (순서가 곧 이유다)

1. **`POST /reconcile`** — Vault 밖에서 들어온 편집을 히스토리에 캡처(SPEC §4.6). 실패해도 계속한다.
   위키가 안 떠 있는 건 옵시디언만 쓰는 머신에서 **정상**이고, 그때도 파일 스냅샷은 여전히 가치가 있다
2. **`git add -A` + commit** — 변경이 없으면 빈 커밋을 만들지 않는다
3. **push** — 원격이 있을 때만. 커밋할 게 없어도 시도한다(지난 틱의 push 실패를 재시도)

**1이 2보다 먼저인 게 중요하다.** 반대면 라이브 `.md`와 `.srcs`가 어긋난 상태가 스냅샷에 박제되고,
그걸 복구하면 **어떤 버전도 기록하지 않은 내용이 되살아난다.**

커밋 작성자는 `vault-snapshot`이다. 사람이 한 편집이 아니므로 사람 이름을 붙이지 않는다 —
위키가 `(external edit)`를 쓰는 것과 같은 이유다.

## 복구

복구해본 적 없는 백업은 백업이 아니다. 절차는 clone이 전부다.

```bash
git clone /path/to/simplercs-wiki-vault.git /tmp/restore        # 최신
git -C /tmp/restore checkout <커밋>                              # 특정 시점
WIKI_ROOT=/tmp/restore uv run uvicorn wiki_api.main:app         # 띄워서 확인
```

검증 포인트:

- **`git status`가 깨끗해야 한다.** 안 깨끗하면 `.gitattributes`의 `* -text`가 빠진 것이고,
  개행이 바뀐 페이지들이 다음 reconcile에서 **아무도 하지 않은 `(external edit)` 버전**을 받는다
- 페이지 수와 `.srcs` 수가 원본과 같은지
- `.obsidian/workspace.json`은 없는 게 정상이다(추적하지 않는다 — 커서 위치까지 바뀌어서
  모든 스냅샷이 편집처럼 보이게 만든다). 나머지 `.obsidian/`은 복구된다

## 알려진 한계

**스냅샷은 돌아가는 위키를 멈추지 않는다.** `write_page()`는 `.srcs`를 먼저 커밋하고 그 다음
`.md`를 rename으로 바꿔 쓰는데(SPEC §4.6), 그 사이 몇 밀리초에 `git add -A`가 걸리면 `.srcs`는
새 버전이고 `.md`는 이전 내용인 스냅샷이 만들어진다. 그 스냅샷을 복구하면 다음 reconcile이
이전 내용을 `(external edit)`로 캡처한다 — **내용이 사라지지는 않지만**(새 버전은 히스토리에
그대로 있다) 페이지가 한 번 되돌아갔다 오는 것처럼 보인다.

창이 밀리초 단위이고 스냅샷은 15분에 한 번이라 확률은 낮다. 닫으려면 스냅샷이 위키의 페이지 락을
잡아야 하는데 그건 크로스 프로세스 락(GPC-189)이고, 백업 잡이 위키를 멈출 이유로는 약하다.

**스냅샷 사이의 편집은 사고 시 유실된다.** 최대 15분. 줄이려면 `launchd.plist.template`의
`StartInterval`을 줄이면 된다 — 비용은 reconcile 스윕(110페이지 35ms) + 작은 커밋뿐이다.

## 운용 메모

- **락은 Vault 단위다.** 한 머신이 Vault를 둘 이상 들고 있어도(테스트 사본, 서버 이관 중 겹치는
  구간) 서로의 스냅샷을 잡아먹지 않는다. 같은 Vault에 대한 중복 실행만 막힌다
- **락은 60분이 지나면 깨진다.** pid가 살아 있는지 보는 것만으로는 부족하다 — mkdir과 pid 기록
  사이에 죽은 실행은 검사할 pid를 남기지 않고, 그 pid를 다른 프로세스가 물려받으면 영원히
  "살아 있음"으로 보인다. 둘 다 타이머를 **영구히** 멈추면서 "another snapshot is running"이라는
  그럴듯한 메시지를 남긴다. 스냅샷이 한 시간 걸릴 일은 없으므로 나이로 판정한다
- **죽은 실행이 남긴 `index.lock`은 스스로 치운다.** 60분 넘은 것만 — 그보다 최근이면 사람이
  Vault에서 git을 쓰고 있을 수 있으므로 건드리지 않고 다음 틱으로 미룬다. 이게 없으면 재부팅
  한 번에 백업이 **조용히 영원히** 멈춘다
- **로그는 자동 회전되지 않는다.** `~/Library/Logs/simplercs-wiki-vault-snapshot.log`에 15분마다
  3줄 정도(연 3~4MB). 신경 쓰이면 주기적으로 비우면 된다 — 스냅샷 자체는 git에 남는다
- **뭐가 언제 스냅샷됐는지**는 `git -C wiki_data log`가 전부 말해준다. reconcile이 그 틱에 캡처한
  외부 편집도 커밋 메시지 본문에 들어 있다

## 서버로 옮길 때

Vault를 소유하는 건 언제나 호스트 파일시스템이다(`compose.yaml`이 `./wiki_data`를 바인드 마운트한다).
그래서 이 스크립트는 컨테이너가 아니라 **호스트에서** 돌고, 서버로 가도 타이머 종류만 바뀐다
(launchd → systemd timer). 스크립트 본문은 동일하다.

**리눅스 서버에서는 소유권을 먼저 맞춰야 한다.** 컨테이너가 UID 10001로 돌기 때문에
`compose.yaml`의 안내대로 `sudo chown -R 10001:10001 wiki_data`를 하면, 배포 사용자로 도는
타이머는 git의 소유권 검사에 걸린다(`detected dubious ownership in repository`). 스냅샷이
**배포 첫날부터** 조용히 실패한다. 둘 중 하나로 푼다.

```bash
git config --global --add safe.directory /path/to/wiki_data   # 타이머 사용자에게
# 또는 systemd 유닛의 User= 를 볼륨 소유자와 맞춘다
```

이관 자체도 `git clone`이면 된다 — rsync와 달리 무결성 검증과 "무엇을 옮겼는지의 기록"이 함께 온다.
이관이 끝나면 **옛 머신의 타이머를 반드시 끈다.** 정본이 두 곳이 되는 순간 이 도구의 전제가 깨진다.
