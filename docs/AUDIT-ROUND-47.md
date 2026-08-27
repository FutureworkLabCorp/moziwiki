# 전수조사 47차 감사 보고서

47차는 24개 유닛을 훑어 원시 발견 145건을 냈다. 전부 검증했고, 살아남은 것은 전부 고쳤다. **미해결은 없다.**

> **[48차 정정] "고쳤다"는 그 시점의 상태다.** 48차가 이 라운드의 수정들을 감사 대상으로 다시 훑어 **다섯 건이 그대로 남지 않았음**을 찾아냈다(커밋 `1b4c2c3` 본문에 열거). 그중 이 보고서가 처방을 글로 적어 둔 두 건 — `_extract_block`의 블록 경계, `.srcs` walk 가지치기 — 은 해당 항목 밑에 `[48차 정정]`으로 달았다. **이 보고서를 지금 코드의 사양으로 읽지 말 것**: 여기 적힌 처방과 코드가 어긋나면 코드와 그 옆 주석이 나중이다.

| 원시 발견 145건의 처리 | 건수 |
|---|---|
| **수정 완료** | **133** |
| 기각 (사실이 아님) | 7 |
| STALE (다른 수정이 이미 해결) | 5 |
| 미해결 | **0** |

여기에 **감사 도중 새로 발견돼 함께 고친 것 2건**이 더 있다 — 각주 정의 안의 위키링크, 그리고 `write_page`/`move_page`가 컴포지션 쌍둥이를 만드는 건(아래 §남은 것). 후자는 이 맥에서 재현되지 않아 처음엔 미착수로 적었으나, **컨테이너가 리눅스 파일시스템이라는 지적을 받고** 재현·수정·검증까지 마쳤다.

수정은 13개 커밋에 나눠 들어갔다(`git log --oneline d2727a1..3472446` — 끝점을 `HEAD`로 적었던 것을 고정 커밋으로 고쳤다. 이 라운드 이후의 커밋이 쌓이면서 `..HEAD`는 앞의 숫자와 맞지 않게 됐고, 재현하라고 적어둔 명령이 다른 수를 뱉는 것은 이 보고서가 세는 바로 그 종류의 거짓 주장이다). **그 시점의** 최종 스위트는 **1677 passed, 6 skipped**(skip은 전부 컴포지션 보존 파일시스템이 필요한 것), `ruff` clean.

## 검증 방법과 그 한계

세 단계를 거쳤고, **결과는 이 라운드를 시작할 때의 예상과 반대였다.** 그 사실 자체가 다음 라운드에 가장 쓸모 있는 정보다.

| 단계 | 방식 | 기각 |
|---|---|---|
| 1차 (41건) | 발견 하나당 **독립 검증자 2~3명**, 각자 다른 렌즈(실제 재현 / 기존 가드 탐색 / 주장 진위 / 호출 경로 도달성), 전원 기본 판정 REFUTED | **0건** (분할 2건, 투표 78표 중 반박 2표 = 3%) |
| 2차 (104건) | 파일 그룹당 **검증자 1명**이 여러 건을 한꺼번에 판정 | 7건 (7%) |
| 3차 (114건) | **고치기로 검증** — 먼저 재현하고, 재현되지 않으면 아무것도 바꾸지 말 것. 동작 변경에는 "수정을 되돌리면 실패하는" 회귀 테스트 필수 | 2건 (둘 다 STALE) |

**2차의 배치 판정이 1차의 독립 다중 검증보다 더 많이 기각했다.** 이 보고서의 초안은 그 반대를 전제로 "2차는 적대적 압력이 약해 신뢰할 수 없다"고 적었고, 그 문장이 인용한 "1차 기각률 63%"는 실측이 아니라 지어낸 값이었다 — 이 저장소가 버그로 취급하는 바로 그 거짓 주장을, 거짓 주장을 세는 보고서가 저지른 것이다. 실제 로그를 세어 정정했다.

그래서 실제로 배운 것은 **검증 단계 수가 아니라 산출물이 강도를 만든다**는 쪽이다. 세 단계 중 유일하게 검증 가능한 증거를 남긴 것은 3차다: 28+13건이 회귀 테스트를 달았고, `render.py`·`views.py`·`local.py`·`snapshot_status.py`·`markup.py`를 수정 전으로 되돌려 해당 테스트가 실제로 빨간색이 됨을 확인했다(파일별 건수로 기록된 숫자는 4·3·3·2·7·10, 합 29건). **이 문장은 원래 그 숫자들을 파일 목록에 `각각`으로 붙여 놨는데, 파일은 다섯이고 숫자는 여섯이라 1:1 대응이 성립하지 않는다** — 여섯 번째 파일이 목록에서 빠진 것인지 숫자 하나가 남는 것인지는 이 보고서에도 커밋 로그에도 남아 있지 않아 복원할 수 없다. 그래서 대응을 주장하지 않는 형태로 정정한다: 되돌려 빨개진 것은 저 다섯 파일이고, 숫자는 기록된 그대로 둔다. 판정은 의견이지만, 되돌리면 실패하는 테스트는 사실이다.

**다음 라운드가 가져갈 것:** 검증자를 늘리는 것보다, 발견마다 "수정을 되돌리면 실패하는 테스트"를 요구하는 편이 싸고 강하다.

## 남은 것

원시 발견 145건은 **전부 처리됐다.** 미해결로 남았던 둘은 다음과 같이 닫혔다.

**1. `shortest_link_target()`의 마지막 폴백 — 판정 완료, 동작은 정상이고 문서가 거짓이었다.** 1차에서 1:2 분할로 결론이 안 났던 건이다. 판사 3명에게 양측 논거를 주고 **직접 재현해서** 판정하게 한 결과 **만장일치로 "동작 버그가 아니라 거짓 주장"**이었다. 근거: 루프가 빠지는 건 특이 입력이 아니라 평범한 경우이고(중첩 볼트 경로의 약 17.7%, 랜덤 2만 세트 측정, 왕복 실패 0건), 그때 전체 경로는 정확히 옳다 — `resolve_target_path()`의 "전체경로 정확일치가 접미사 매치를 이긴다"가 받쳐주기 때문이다. 유일하게 약속을 못 지키는 NFC/NFD 쌍둥이 경우에는 **어떤 반환값도 못 지킨다**(네 가지 철자 전부 인덱스 순서상 앞선 쪽으로 해석됨). 검사를 넣으면 `raise`밖에 못 하고, `_rewrite_backlinks()`가 페이지마다 `ValueError`를 삼키므로 백링크가 사라진 이름에 그대로 남는다 — 보이지 않는 오배치를 확실한 깨진 링크로 바꾸는 것이다. **그래서 검사를 넣지 않고 독스트링과 SPEC §4.9를 고쳤다.**

**2. 각주 정의 안의 위키링크 — 수정 완료.** 라운드 44가 정의 구간을 통째로 비운 데는 실제 이유가 있으므로 마스킹을 없애지 않고 **정의 구간을 한 번 더 스캔하는 패스를 덧댔다.** 정의 안의 코드 스팬·`%%comment%%`·이스케이프는 여전히 죽어 있고, 스팬은 빈 줄을 넘지 못하며, `retarget_wikilinks`의 오프셋은 정확히 유지된다. merge-join으로 선형을 지켰다 — 순진한 중첩 루프는 기존 가드가 쓰는 2만 각주 문서에서 48초가 걸린다.

이 수정이 다른 파일의 주석 3곳(`storage/local.py`의 고아 리포트 노트, 그 임베드를 고정하는 테스트, SPEC §4.8의 "마스킹이 그래프에서는 옳다")을 거짓으로 만들었고, **다음 라운드에 넘기지 않고 같은 커밋에서 정정했다.**

### 이번에 새로 나온 것 — 고침

**`move_page`/`write_page`가 컴포지션 쌍둥이를 *만들었다*.** 위 1번을 판정하던 판사가 짚은 것이다. `shortest_link_target`은 쌍둥이가 생긴 뒤엔 손쓸 수 없다는 게 판정 결론이었으므로, 막을 곳은 **생성 지점**이다.

**이 맥에서는 재현되지 않는다 — APFS가 유니코드 컴포지션을 접기 때문이다.** 47라운드를 이 머신에서 감사하는 동안 살아남은 이유가 그것이다. 그런데 **이 프로젝트의 컨테이너는 접지 않는다**(overlayfs, 배포 대상 ext4와 같다). 거기서 재현하고 거기서 검증했다:

    docker run --rm -v <script>:/r.py:ro simplercs-wiki python /r.py

| 시나리오 | 수정 전 | 수정 후 |
|---|---|---|
| `write_page(NFD)` → `write_page(NFC)` | 2페이지 | **거부** |
| `write_page(NFD)` → `move_page(다른 페이지 → NFC)` | 2페이지 | **거부** |
| `write_page("노트(NFD)/a")` → `write_page("노트(NFC)/b")` | 폴더 2개 | **거부** |
| `move_page(NFD → NFC)` 같은 페이지 자기 정규화 | 정상 | **정상 유지** |
| 이미 쌍둥이가 있는 Vault | — | **모든 페이지 쓰기 가능** |

검사는 `_lock_for()`가 이미 쓰는 것과 **같은 NFC 폴드**를 쓴다. 그래서 두 스레드가 두 철자로 경쟁해도 같은 락에서 직렬화되고, 진 쪽이 이긴 쪽 파일을 보게 된다 — 폴드 규칙이 락과 달랐다면 탐지와 직렬화가 어긋났을 것이다. 생성 때만 돌고 갱신 때는 돌지 않는다.

**빠른 경로에서 설계안 하나가 실측으로 뒤집혔다.** "ASCII 이름은 정규화 동치류가 하나뿐이니 건너뛰어도 된다"가 거짓이다 — U+212A KELVIN SIGN, U+037E GREEK QUESTION MARK, U+1FEF가 각각 `K`, `;`, `` ` ``로 정규화되므로 `K.md`는 실제로 `K.md`와 쌍둥이가 된다. 이 셋을 `unicodedata`에서 다시 유도하는 테스트를 뒀다. 유니코드 데이터가 올라가면 구멍이 조용히 열리는 대신 스위트가 빨개진다.

**디렉터리 세그먼트**는 아직 존재하지 않는 첫 조상에서만 막는다. 이미 있는 쌍둥이 폴더 안으로 쓰는 것은 계속 허용된다 — 그게 "이미 쌍둥이가 있는 Vault도 쓸 수 있다"를 지키는 조건이다. **감수한 트레이드는** 폴더를 페이지 하나씩 옮겨 정규화하는 방식이 이제 거부된다는 것이고, 대안은 디스크에서 디렉터리를 직접 rename하는 것이다(`<root>/<dir>/`와 `<root>/.srcs/<dir>/` 양쪽) — 히스토리까지 한 번에 옮겨가고 쌍둥이가 존재하는 창이 없다.

**닫지 않은 것:** 밖에서 들어오는 쌍둥이는 그대로다. Dropbox/JuiceFS, 맥의 옵시디언, rsync, `git checkout`, 임포터 — 전부 여전히 디스크에 쌍둥이를 놓을 수 있고, SPEC §4.9는 맥에서 쓴 한글 Vault를 리눅스로 동기화하는 것을 이 배포의 정상 사례로 본다. **닫힌 것은 "이 앱이 쌍둥이의 발생원이 되는 것"뿐이다.** `ambiguous_targets()`는 여전히 탐지 surface이고 그대로 있어야 한다 — "쌍둥이 문제 해결됨"이라고 적으면 그게 거짓 주장이 된다.

**적대적 리뷰 3렌즈가 붙었고 리프 게이트는 아무도 못 뚫었다**(변형 9가지 전부 테스트가 잡음). 리뷰가 찾아낸 것은 위의 디렉터리 케이스, `move_page` 게이트 위치를 지키는 가드 부재(`SimpleRCS` 생성 뒤로 옮기면 거부된 이동이 소스에 좀비 `.srcs`를 남기는데 그 변형이 스위트를 통과했다), 그리고 **이름값을 못 하는 새 테스트 하나**였다 — 47차가 12건 잡아낸 부류를 고치면서 새로 하나 만들 뻔한 것으로, 전부 같은 커밋에서 닫았다.

**테스트는 두 겹이다.** 개발 머신이 이 상태를 만들 수 없으므로, 이식 가능한 쪽은 디렉터리 리스팅 seam을 갈아끼워 진짜 쓰기 경로를 구동하고, 실물 파일시스템 쪽은 **플랫폼 문자열이 아니라 실측 프로브**로 skip한다. macOS에서 전제가 불가능해 통과하는 테스트는 가드가 아니다.

---

## 고친 발견

### A. 조용히 틀린 답을 내놓았다 (동작 버그)

#### `wiki_api/markup.py:3283` — 사용 중인 첨부가 삭제 목록에 오른다
**medium · correctness.** `for candidate in (path, unquote(path)):` 다음 줄이 `rest = unquote(candidate[len(_ASSET_URL_PREFIX):])` 이라, 두 번째 후보는 이미 디코드된 문자열을 한 번 더 디코드한다 — ASGI 서버가 하는 것보다 한 번 많다.

- **실패:** 실제로 재현했다. 첨부 `report%20final.png` 하나만 있는 볼트에서 `![r](/assets%2Freport%2520final.png)`를 쓴 페이지를 렌더하면 `<img src="/assets%2Freport%2520final.png">`가 나가는데, `orphaned_assets()`는 `OrphanReport(orphans=['report%20final.png'], assets=1, scanned=1, complete=True)`를 돌려준다. 볼트의 유일한 첨부, 화면에 실제로 표시되고 있는 파일을 "지워도 된다"고 이름 붙인 것이다. 첨부에는 히스토리가 없다.
- **수정:** 정확히 한 번만 디코드한다. 원본 경로에서 접두사를 떼고 그 나머지를 `unquote`하고, 이미 디코드된 후보는 접두사만 떼고 다시 unquote하지 않는다(예: `((path, True), (unquote(path), False))`로 순회하며 플래그가 참일 때만 unquote).

#### `wiki_api/storage/local.py:3562` — 볼트 walk가 예약된 `.srcs` 트리로 내려간다
**medium · correctness.** `_list_vault_paths()`의 `self.root.walk(...)`에는 디렉터리 가지치기가 없고, `.srcs` 아래에서 찾은 항목은 전부 3633줄의 `if self.history_dirname in segments: continue`로 사후 폐기된다. 스캔 자체는 이미 들어갔다 나온 뒤다.

- **실패:** `chmod 0300 $ROOT/.srcs` 상태에서 직접 재현했다. `check_usable()`는 통과하고 `read_page('Doc.md')`도 `'hello\n'`을 정상 반환하는데, `list_page_paths` · `list_asset_paths` · `list_history_paths`가 **셋 다** `StorageAccessError`를 낸다(`permission/OS error scanning the wiki tree at '.../.srcs'`). errors.py가 500으로 매핑하므로 `/pages`, `/recent-changes`, `/graph`, backlinks, `/orphan-assets`, `/check-links`, 그리고 모든 HTML 화면의 사이드바가 함께 죽는다. 덤으로 `list_asset_paths()`의 docstring(local.py:2615-2621)이 명시한 보장 — "`list_page_paths()`와 달리 히스토리 트리가 멀쩡할 것을 요구하지 않는다" — 이 정면으로 깨진다.
- **수정:** walk 루프에서 `dir_path == self.root`일 때 `dirnames`에서 `self.history_dirname`을 제자리 제거한다. 기존 `history_dirname in segments` 필터는 방어용으로 남긴다.
- **[48차 정정] 이 수정은 한 디렉터리 모자랐다.** 루트의 `.srcs` 하나만 쳐내면 `<root>/.obsidian`(모든 옵시디언 볼트에 있다 — 이 프로젝트의 전제다), `<root>/.git`, 중첩된 `<root>/notes/.srcs`에서 같은 500이 그대로 남는다. 이 저장소가 서비스하는 볼트에 그 셋이 루트에 나란히 있다. 지금 구현은 깊이와 무관하게 `history_dirname`과 모든 점-이름을 쳐낸다(`wiki_api/storage/local.py:4190`, 근거는 4176-4189). 좁히지 말 것.

#### `wiki_api/snapshot_status.py:116` — UTF-8이 아닌 상태 파일 하나가 `GET /health`를 500으로 만든다
**medium · correctness.** docstring 109줄은 `Never raises.`인데, 117줄 `raw = path.read_text(encoding="utf-8")`를 감싸는 것은 `except FileNotFoundError`와 `except OSError` 둘뿐이다. `UnicodeDecodeError`는 `ValueError`의 하위라 둘 다 잡지 못하고, 아래쪽 `except ValueError`는 `json.loads`만 감싼다.

- **실패:** 직접 재현했다. `.vault-snapshot-status.json`에 `0xff` 바이트를 넣고 `read_snapshot_status(dir, stale_after_hours=48)`를 호출하면 `UnicodeDecodeError: 'utf-8' codec can't decode byte 0xff`가 그대로 튀어나온다. main.py:242가 이 함수를 무조건 부르므로 `/health`가 500이 된다. 47차의 OSError 브랜치 수정은 `str(exc)`를 `exc.strerror`로 바꿨을 뿐 catch 범위를 넓히지 않았다. 배너 쪽은 `templating.snapshot_banner()`의 자체 `except Exception` 덕에 살아남는다. 기존 "손상된 파일" 테스트 두 개는 둘 다 `write_text(..., encoding="utf-8")`로 본문을 쓰므로 유효하지 않은 바이트를 만들 수 없다.
- **수정:** `except (OSError, UnicodeDecodeError) as exc:`로 넓혀 기존 `unreadable` 상태를 반환하고, `write_bytes`로 진짜 잘못된 바이트를 쓰는 테스트를 추가한다.

#### `wiki_api/storage/base.py:868` — `unresolved_links()`가 자기 docstring이 약속한 NFC 정규화를 건너뛴다
**medium · correctness.** 868-869줄은 `if markup.resolve_target_path(...) is None: normalized = markup.normalize_wikilink_target(link.target)` — `unicodedata.normalize`가 없다. docstring 845-847줄은 "matching what the graph view's `unresolved` already does"라고 쓰여 있다.

- **실패:** 형제 두 곳은 정규화한다. `get_link_graph()`는 local.py:6582에서 `markup.normalize_wikilink_target(unicodedata.normalize("NFC", link.target))`, `unresolved_assets()`는 local.py:2678에서 `unicodedata.normalize("NFC", link.target)`. 그래서 한 한글 페이지의 두 유니코드 조합형이 `/check-links`에서는 깨진 링크 **두 개**로, `/graph`에서는 **하나**로 보고된다 — 같은 `POST /check-links` 응답 안에서.
- **수정:** unresolved 브랜치에서 `markup.normalize_wikilink_target(unicodedata.normalize("NFC", link.target))`로 감싼다.

#### `wiki_api/storage/local.py:4560` — no-op 쓰기가 호출자의 message로 기존 커밋을 덧칠한다
**medium · correctness.** `message=meta.get("log") or message`가 커밋 브랜치와 no-op 브랜치에서 공유된다. no-op 브랜치에서 `meta`는 기존 HEAD이므로, 저장된 로그가 빈 문자열이면 `or`가 호출자 값으로 넘어간다. `read_page`는 같은 자리에서 `meta.get("log") or ""`를 쓴다(local.py:3813).

- **실패:** 스토리지 계층에서 직접 재현했다. message 없이 `write_page("Doc.md","hello\n")` → `1.0`, 저장된 message `''`. 이어서 같은 내용을 `message="I definitely changed something"`으로 쓰면 반환값이 `1.0 / 'I definitely changed something'`인데 `get_history()`는 `[('1.0', '')]`이다. base.py:571-574의 계약("the returned `PageContent` reports the existing version, author, date and message **unchanged**")과 어긋나고, PUT 200 본문이 존재하지 않는 커밋을 서술한다. 기존 가드 둘(`tests/test_local_storage.py:4477`, `tests/test_pages.py:1437`)은 모두 비어 있지 **않은** 이전 message를 심어두므로 — message 없이 쓰는 기본 경로 — 빈 쪽 절반이 무방비다.
- **수정:** no-op 브랜치에서는 `meta.get("log") or ""`를 쓰고, `or message`는 커밋 브랜치에만 남긴다.

#### `wiki_api/render.py:1497` — `before="paragraph"`가 무동작이라 `![[Note|Alias]]`가 트랜스클루드되지 않는다
**medium · correctness.** `md.block.register("wikiembed_block", ..., before="paragraph")` — mistune의 `insert_rule`은 `rules.index(before)`가 `ValueError`면 조용히 `append`한다.

- **실패:** 실행해 확인했다. 살아있는 `build_markdown([])`의 `md.block.rules` 끝은 `[..., 'table', 'nptable', 'wikiembed_block']`이고 `'paragraph' in rules`는 `False`다. 결과: `![[Target]]`은 `<div class="wiki-embed">...`로 전사되지만 `![[Target|Alias]]`는 `<p><span class="wiki-embed-note">↳ embeds <a href="/wiki/Target.md">Alias</a></span></p>` — 인라인 라벨 링크로 떨어진다. `![[Target#Sec|Alias]]`도 같다. SPEC §5.3.5는 "줄 전체가 임베드일 때만 블록 트랜스클루전"이라고만 쓰여 있고 별칭 예외는 어디에도 없다.
- **수정:** `before="table"`로 등록한다(`table`은 `_GFM_PLUGINS`에 있고 `embed_block_plugin`보다 먼저 적용되므로 이름이 해석된다). 1494줄 주석도 함께 고친다.

#### `wiki_api/render.py:1401` — `_extract_block`이 블록이 아니라 **한 줄**을 잘라낸다
**medium · correctness.** docstring은 "The single block carrying a trailing `^block-id` marker"인데 구현은 `for line in body.splitlines()` … `return line[: m.start()].rstrip()`이다.

- **실패:** 실행해 확인했다. 본문 `# T\n\nFirst line of the paragraph\nsecond line of the same paragraph. ^blk\n`은 `<p id="blk">First line of the paragraph\nsecond line of the same paragraph.</p>`로 렌더되는데, `_extract_block(body,'blk')`는 `'second line of the same paragraph.'`만 돌려준다. `![[Target#^blk]]`는 첫 줄이 통째로 사라진 채, 아무 통지도 없이 전사된다. 기존 핀 `tests/test_render.py:1698`은 한 줄짜리 문단을 쓴다.
- **수정:** 빈 줄로 나뉜 블록 단위로 묶어 마커가 있는 블록 전체를 반환하고 `^id` 마커만 떼어낸다. 기존 NFC 비교는 유지.
- **[48차 정정] 이 수정은 그대로 남지 않았다.** "빈 줄로 나뉜 블록"이 틀린 경계였다 — ATX 제목, setext 제목, GFM 표, 구분선은 빈 줄 없이 문단에 붙으므로 그 규칙은 `^id`가 없는 블록까지 함께 전사했다(setext 제목이면 원본 페이지의 `<h1>`까지). 지금 구현의 경계는 `markup.block_start_at()`이고 마커는 펜스를 가린 사본에서 찾는다(`wiki_api/render.py:1494-1502`, 1531). 되돌리지 말 것.

#### `wiki_api/render.py:1402` — 블록 id 정규식이 결합문자 범위를 빠뜨렸다
**medium · correctness.** `re.search(r"(?:^|\s)\^([^\W_][\w-]*)[ \t]*$", line)` 인데, blockref.py:117의 `_BLOCK_ID_RE`는 `[^\W_][\w` + `COMBINING_MARK_CHAR_CLASS_RANGES` + `-]*`이다. 같은 문법의 사본 두 개가 서로 다르다.

- **실패:** 실행해 확인했다. NFD 정규화한 `Some important note. ^café`는 blockref가 `<p id="café">`를 붙여주고 `[[Target#^café]]`도 `href="/wiki/Target.md#caf%C3%A9"`로 도달하는데, `_extract_block(body,'café')`는 NFC/NFD 두 철자 모두 `None`이고 `![[Target#^café]]`는 `No such block`을 그린다. 히브리어 니쿠드·태국어/데바나가리 결합문자도 같다.
- **수정:** blockref.py와 같은 문자 클래스를 쓴다. 이상적으로는 `_BLOCK_ID_RE`의 소스를 한 곳에 두어 두 반쪽이 다시 갈라질 수 없게 한다.

#### `wiki_api/routers/views.py:344` — 전사된 페이지의 `<h1>`이 호스트 페이지의 대체 제목을 지운다
**medium · correctness.** `_ContainerAwareH1Finder._is_container()`의 div/details 분기는 `return "callout" in class_attr.split()`뿐이라 `<div class="wiki-embed">`(render.py:911)를 컨테이너로 보지 않는다.

- **실패:** HTTP로 끝까지 재현했다. `inner.md = "# Inner Title\n\nbody\n"`, `host.md = "Some intro prose.\n\n![[inner]]\n"`로 두고 `GET /wiki/host.md` 하면 `h1s: ['Inner Title']` — 문서에 남은 단 하나의 h1이 **다른 페이지의 제목**이다. 전사된 h1이 최상위로 세어져 `needs_fallback_h1=False`가 되고 view_page.html:38의 `<h1>{{ path }}</h1>`가 건너뛰어진다. 이 클래스의 docstring이 24/38/40 라운드에서 닫았다고 적은 바로 그 결함이다.
- **수정:** `classes = class_attr.split(); return "callout" in classes or "wiki-embed" in classes`.

#### `wiki_api/routers/views.py:1263` — NFD 파일명 페이지는 `?focus=`가 조용히 무시된다
**medium · correctness.** 들어오는 `focus`만 NFC 정규화하고, 비교 대상인 `graph.nodes`(= `list_page_paths()`의 `relative_to(root).as_posix()`, 정규화 없음)는 그대로 둔다.

- **실패:** 앱의 HTTP 표면으로 재현했다. NFD `café.md`를 `PUT` → 201, `GET /wiki/<NFD>` → 200, 그 페이지의 Local graph 링크는 `page.path`에서 만들어져 NFD인데, 그 링크를 따라가면 `GRAPH_DATA`의 `"focus": null` — 오류도 배너도 없이 위키 전체 그래프가 나온다. 기존 가드 `tests/test_wiki_views.py:2161`은 NFC로 쓰고 NFD로 요청하는 반대 방향만 덮는다.
- **수정:** 양쪽 모두 조합 무관하게 비교한다. `{unicodedata.normalize("NFC", n): n for n in graph.nodes | graph.unresolved}` 맵에서 찾고(정확 일치 우선, NFC 폴백) 저장된 철자를 그대로 쓴다.

#### `wiki_api/storage/local.py:5888` — `get_backlinks`가 자기 대상 페이지를 집계 예산 **밖에서** 읽는다
**medium · guard-gap.** `also=lambda: self._own_content_for_alias_index(rel_path)`가 넘기는 헬퍼(5689-5701)는 `return [(rel_path, self.read_page(rel_path).content)]`가 전부다. `_stat_size_or_none()` 게이트도, `total_bytes_read` 전달도 없다. 스캔 루프의 self-skip 때문에 그쪽에서도 예산 검사를 받지 않는다.

- **실패:** 재현했다. `_MAX_AGGREGATE_SCAN_BYTES`를 1000으로 낮추고 `aliases: [Foo]`를 선언한 400KB `huge.md`에 대해 `get_backlinks('huge.md')`를 호출하면 read_page 스파이가 `('huge.md', 400024)` — 예산의 400배 — 를 기록하고 예산 로그는 한 줄도 나오지 않는다. 같은 볼트에서 `get_link_graph()`는 예산 초과를 로깅하고 `edges: [normal.md → Foo.md]`(별칭 미해결)를 낸다. 즉 한 요청의 최대 사용량이 예산 + 대상 파일 전체이고, 예산 소진 시 두 API가 같은 링크를 **다르게** 해석한다. 43차가 스캔 루프에, 46차가 `_embed_source_for_scan`에 닫은 것과 동일한 모양이다.
- **수정:** `_own_content_for_alias_index`에 같은 `_stat_size_or_none()` 대 잔여 예산 검사를 주고(`total_bytes_read`를 `also=` 클로저로 전달), 초과하면 `[]`를 반환해 읽을 수 없는 페이지와 똑같이 degrade시킨다.

#### `pyproject.toml:23` — `mistune>=3.0` 하한이 거짓이다
**medium · false-claim.** 코드는 mistune의 private 심볼 두 개를 몽키패치한다: `render.py:1226`의 `_inline_parser_module._get_rule_start_chars`(`build_markdown()`에서 무조건 호출되므로 모든 렌더가 지난다)와 `callout.py:283`의 `list_parser._get_list_break_rules`.

- **실패:** PyPI 휠을 직접 받아 확인했다. **3.0.0과 3.2.1에는 두 이름이 모두 없고, 3.3.0부터 있다.** 즉 `>=3.0`은 3.0.0–3.2.1(12개 릴리스)을 허용하고 그 위에서는 모든 페이지 렌더가 `AttributeError`로 500 난다. `uv.lock`이 3.3.4를 고정하므로 `uv sync --frozen`과 Dockerfile은 무사하지만, 락파일 없는 `pip install .`은 정확히 pyproject의 starlette 주석이 "이 하한이 존재하는 이유"라고 적은 위험에 노출된다.
- **수정:** `mistune>=3.3`으로 올리고, 이 하한이 3.x 메이저가 아니라 render.py/callout.py가 몽키패치하는 두 private API를 추적한다는 것을 주석에 남긴다.

#### `wiki_api/templates/js/mermaid_init.js:41` + `wiki_api/templates/wiki.css:509` — mermaid 실패 블록의 동작이 두 곳에서 정반대로 적혀 있다 (한 뿌리)
**medium · false-claim.** 두 주석은 같은 전제를 공유한다: "실패한 다이어그램은 원본 소스를 코드블록 모양 그대로 유지한다". 번들이 하는 일은 다르다.

- **실패:** 벤더 번들 `wiki_api/static/vendor/mermaid.min.js`를 직접 읽어 확인했다. 루프 본문은 `...getAttribute("data-processed"))continue;u.setAttribute("data-processed","true"); ... let d=Zt.detectInit(s); ... try{...await ize(h,s,u)...}catch(f){...}` 이다. 두 가지가 따라온다. (1) `Zt.detectInit(s)`는 **try 바깥**이므로 `%%{init:...}%%` 지시자가 붙은 인식 불가 타입은 여기서 throw하고 루프를 끝낸다 — `suppressErrors: true`는 그 throw를 삼켜 `run()`을 조용히 resolve시키므로, 뒤에 오는 멀쩡한 다이어그램들이 전부 렌더되지 않은 채 남고 아무 오류도 남지 않는다. mermaid_init.js:41-44의 "one malformed diagram must not abort the loop"는 거짓이다. (2) `data-processed="true"`는 **시도 전에** 찍히므로 실패한 블록에도 붙는다 → wiki.css:526-528의 `pre.mermaid[data-processed="true"]{background:none;border:none;padding:0;...}`가 그 블록에도 걸려, 505-518줄이 "malformed일 때 의도적으로 유지한다"고 적은 코드블록 chrome이 정확히 벗겨진다. 게다가 일반 파싱 오류 경로는 `mermaidAPI.render` 첫 줄에서 `r.innerHTML=""`로 원본을 지우고 "Syntax error in text" 그래픽을 그린다 — 소스는 보존되지 않는다.
- **수정:** mermaid_init.js 주석은 `suppressErrors`가 실제로 사는 것(노드별 렌더 실패에서 `run()`이 reject 대신 resolve)만 말하고 "소스가 남는다"는 문장을 지운다. 약속한 보장을 진짜 원하면 노드별로 `mermaid.run({nodes:[n],suppressErrors:true})`를 돌려 detectInit throw가 나머지를 건너뛰지 못하게 한다. wiki.css 쪽은 속성이 시도 **전에** 찍힌다고 고치고, 실패 블록에 코드블록 외관을 정말 원한다면 `pre.mermaid:has(svg)`로 키를 바꾼다.

#### `wiki_api/main.py:73` — Host 허용목록을 `allowed_origins`로 재사용해 Origin 헤더가 붙은 MCP 요청이 전부 403이 된다
**low · correctness.** `TransportSecuritySettings(enable_dns_rebinding_protection=bool(hosts), allowed_hosts=hosts, allowed_origins=hosts)`.

- **실패:** SDK 소스(`mcp/server/transport_security.py:65-85`)를 읽어 확인했다. `_validate_origin`은 raw Origin 헤더를 정확 문자열 비교하거나 `allowed.endswith(":*")`일 때 `origin.startswith(base + ":")`만 본다. RFC 6454 Origin은 `scheme://host[:port]`이므로 맨 host 값은 두 분기 어느 쪽에도 걸릴 수 없다. 즉 `WIKI_MCP_ALLOWED_HOSTS`를 문서대로 설정하는 순간, 제대로 된 Origin 헤더를 실은 모든 요청이 403이다. `Settings.mcp_allowed_hosts`(config.py:334-360)는 Host 매칭과 `:*` 포트 와일드카드만 설명하고 origin 정책은 코드베이스 어디에도 없다. (허용목록에 `http://host`를 추가로 넣으면 통과하는, 문서화되지 않은 우회로는 존재한다.)
- **수정:** 세 번째 인자를 빼거나(빈 `allowed_origins`는 비어 있을 때 아무것도 거부하지 않는다) hosts에서 scheme을 붙인 origin을 파생시킨다. 어느 쪽이든 `Settings.mcp_allowed_hosts`에 적는다.

#### `wiki_api/errors.py:438` — 이름이 `path`인 요청 필드가 422 detail에서 지워진다
**low · correctness.** `field = ".".join(... for part in first.get("loc", ()) if part not in _VALIDATION_LOC_KINDS) or "request"`. 멤버십 필터는 위치와 무관하게 일치하는 원소를 **전부** 지운다.

- **실패:** 재현했다. `CheckLinksRequest.path`(schemas.py:283-292) 때문에 `loc = ("body","path")`가 되고 둘 다 걸러진다. `POST /check-links {"content":"x","path":123}` → `{'detail': 'request: Input should be a valid string'}`. 대조군 `{"content":5,...}` → `{'detail': 'content: Input should be a valid string'}`. 두 줄 위 주석이 약속한 "every field the same clean `<field>: <message>` shape"가 정확히 이 필드에서 깨진다.
- **수정:** 튜플 전체를 거르지 말고 선두 위치 태그만 뗀다 — `loc and loc[0] in _VALIDATION_LOC_KINDS`일 때 index 0만 버리고 나머지를 join.

#### `wiki_api/storage/base.py:820` — `search()`가 배포 수준 장애를 삼킨다
**low · correctness.** `except WikiStorageError:` 이고 `StorageMisconfiguredError`는 그 하위다. docstring 802-804줄은 "Same reasoning as `alias_index()`'s own skip"이라고 하지만, `alias_index()`의 skip은 `except PAGE_LEVEL_READ_ERRORS:`(base.py:1075)이고 exceptions.py:228-234는 그 튜플의 요지가 바로 "`StorageMisconfiguredError`가 여기 없다는 것 — 배포 수준 장애는 전파되어야지 삼켜지면 안 된다"라고 못 박는다.

- **실패:** 경로 목록화 이후에 배포가 깨지면(동기화 클라이언트/관리자 시나리오 — 이 모듈이 일상으로 취급하는 것) 단일 페이지 라우트는 500을 주는 상황에서 검색만 정상 200으로 답한다. 정적 케이스는 `list_page_paths()`가 `_check_history_dir_is_usable()`을 부르고 전파하므로 이미 막혀 있어 low.
- **수정:** base.py:820을 `except PAGE_LEVEL_READ_ERRORS:`로 좁힌다. 그러면 docstring의 parity 주장이 참이 된다.

#### `wiki_api/routers/views.py:190` — NFD 파일명 페이지는 사이드바 활성 표시와 `aria-current`를 못 받는다
**low · correctness.** `_sidebar_model()`은 `current_path`만 NFC 정규화하고, `_macros.html:96`의 `{% if path == current %}`가 비교하는 `path`는 `list_page_paths()`가 준 저장된 그대로(정규화 없음)다.

- **실패:** 재현했다. NFD `café.md`를 PUT하고 같은 NFD로 `GET /wiki/<NFD>` 하면 200이지만 렌더된 사이드바에 `aria-current="page"`도 `class="active"`도 없다. 21차 가드(`tests/test_wiki_views.py:2181`)는 NFC로 쓰고 NFD로 요청하는 반대 조합만 본다. 페이지 자체는 멀쩡하므로 low.
- **수정:** 한쪽만 정규화하지 말고 매크로/모델에서 `unicodedata.normalize("NFC", path) == unicodedata.normalize("NFC", current)`로 비교한다(정확 `==` 우선). href는 저장된 철자를 그대로 쓴다.

---

### B. 가드가 이름값을 못 했다

#### `tests/test_wiki_views.py:2579, 2581, 2604, 2629, 2667` — WCAG 대비 가드 5곳이 `}}`로 규칙을 자르는데 스타일시트에 `}}`가 없다
**medium · guard-gap.** (원시 발견 2건이 같은 줄을 가리켰다 — 한 번의 수정으로 둘 다 닫힌다.)

- **실패:** `grep -c '}}' wiki_api/templates/wiki.css` → **0**. `templating.py:86`의 `_CSS`는 f-string이 아니라 파일 원본이다. 따라서 `_CSS.split("a.wikitag {",1)[1].split("}}",1)[0]`은 선택자 이후 스타일시트 **전체**를 돌려준다 — 즉 각 assert는 "해당 토큰이 이 규칙 안에 있다"가 아니라 "파일 뒤쪽 어딘가에 있다"만 검사한다. `}}`는 f-string 시절의 잔재다. 16/21/22/27차가 각각 닫은 대비 회귀를 되돌려도 이 다섯 줄은 전부 통과한다.
- **수정:** 다섯 곳 모두 `.split("}", 1)[0]`으로 바꾼다.

#### `tests/test_wiki_views.py:2120` — 태그 NFC 가드가 아무것도 매치하지 않아도 통과한다
**medium · guard-gap.** 유일한 매치 단언이 `assert "hello.md" in resp.text`인데, 이 앱의 모든 화면에 붙는 사이드바가 `<a href="/wiki/hello.md">hello.md</a>`를 항상 포함한다.

- **실패:** 같은 파일의 태그 테스트 8개는 `_page_list_html(resp.text)`(헬퍼 700줄, docstring: "a plain 'X not in resp.text' check would false-positive on ... the sidebar")로 범위를 좁히는데 이 하나만 raw `resp.text`를 본다. tag_view에서 20차의 `unicodedata.normalize("NFC", tag)`를 지워도 페이지는 `No pages tagged.` 빈 상태를 그리고 테스트는 초록으로 남는다.
- **수정:** `assert "hello.md" in _page_list_html(resp.text)`.

#### `tests/test_main.py:183` — 업로드 금지 가드가 HTML 라우터 전체를 못 본다
**medium · guard-gap.** `schema = client.app.openapi()`를 열고 `schema["paths"]`만 순회하는데, `wiki_api/routers/views.py:75`는 `router = APIRouter(include_in_schema=False)`다.

- **실패:** 서버 렌더 화면 9개 — 이 테스트 자신의 docstring이 "this HTTP surface has no authentication at all, so an upload route on it is an unauthenticated byte sink"라고 말하는 바로 그 표면 — 가 스키마에 아예 들어오지 않는다. 즉 views.py에 살아있는 multipart 업로드 핸들러를 붙여도 두 단언이 모두 통과한다. 이것은 47차 커밋 `4cf547b`가 옆집 가드에서 방금 제거한 것과 같은 맹점이며, 그 커밋 메시지가 직접 그 이유를 적었다.
- **수정:** 스키마 대신 라우트 테이블을 걷는다. `test_every_http_route_is_named_in_the_readme`가 이제 갖고 있는 `paths()` 헬퍼(tests/test_main.py:262-274)를 재사용하고, OpenAPI `requestBody` 대신 각 라우트의 `dependant`/`body_field`(또는 엔드포인트 시그니처의 `UploadFile`/`File`)를 본다. `/assets` 읽기 전용 단언도 같은 순회에 얹는다.

#### `tests/test_render.py:515` — 제목이 말하는 성질을 검사할 수 없다
**medium · guard-gap.** 본문은 `assert "/assets/" not in html` 다음 `assert "diagram.png.md" in html or "diagram.png" in html`이다.

- **실패:** `"diagram.png.md"`는 `"diagram.png"`를 포함하므로 이 논리합은 `"diagram.png" in html`로 붕괴한다. `[[diagram.png]]`가 링크가 아니라 리터럴 텍스트(`<p>[[diagram.png]]</p>`)로 떨어져도 만족된다 — 즉 §4.8의 비대칭("bang 없는 `[[diagram.png]]`는 진짜 `diagram.png.md` 페이지를 뜻한다")을 지키는 단언은 이 스위트 어디에도 없다. 음의 절반("첨부로 해석되지 않았다")만 실제 가드다.
- **수정:** 논리합을 버리고 앵커 자체를 단언한다 — `assert '<a class="wikilink wikilink-new" href="/wiki/diagram.png.md"' in html` (기존 `/assets/` 줄은 유지).

#### `tests/test_markup.py:967` — 리스트 재청크 가드가 리스트 마커 없이도 통과한다
**medium · guard-gap.** 본문 content는 `"See [[ this note for details\n\n## Unrelated heading\n\n- some list item\n- another one]] more text\n"`이고 단언은 `== []`다.

- **실패:** 직접 확인했다. 마커를 다 지운 `content.replace('- ','')`도 `[]`다 — 빈 줄과 ATX 헤딩이 이미 청크를 닫는다. 34차가 확립한 구분되는 성질(블록쿼트는 연속 마커에서 재청크하지 **않고**, 리스트는 **한다**)을 실제로 건드리는 모양은 `'- [[Pa\n- ge]] link\n'` 같은 것인데, 스위트에 그런 케이스가 없다(`grep -n '\- \[\[' tests/test_markup.py`는 무관한 3021줄 한 건).
- **수정:** 연속 마커만으로 된 케이스를 추가한다 — `assert extract_wikilinks('- [[Pa\n- ge]] link\n') == []`.

#### `tests/test_main.py:209` + `AGENTS.md:30` — Markup 신뢰 경계 불변식이 `|safe`를 덮지 않는다 (한 뿌리)
**medium · false-claim / guard-gap.** 테스트 docstring은 "`Markup(...)` is the one way to put a string into a template WITHOUT escaping it", AGENTS.md:30은 "`Markup` is the one way a string reaches a template unescaped ... Enforced by `test_every_markup_call_is_a_declared_trust_boundary`".

- **실패:** `|safe`가 두 번째 통로다. `view_page.html:39`의 `{{ content_html|safe }}`와 `:75`의 `{{ item.text|safe }}` — 둘 다 값이 순수 `str`이다(`render.render_page_html(...) -> str` 확인, `item.text`는 views.py:371에서 정규식 치환으로 만들어진 `str`). 그리고 가드 자체는 `for source in sorted(root.rglob("*.py"))`로 파이썬 파일만 열고 리터럴 `Markup(`만 찾는다. `grep -rn '|safe' tests/`는 0건이고 어떤 테스트도 `wiki_api/templates/`를 훑지 않는다(ruff의 S704는 Jinja를 보지 않는다). 오늘 두 곳은 각각 템플릿 안에 근거 주석을 달고 있어 안전하지만, 세 번째 `{{ x|safe }}`는 무증상으로 통과한다. 47차가 라우트 목록 가드에서 고친 것과 같은 모양이다.
- **수정:** 루프를 `root.rglob("*.html")`로도 돌려 `|safe` 각 출현이 근거 주석을 단 템플릿 안에 있을 것을 요구하고(또는 알려진 두 곳의 명시 허용목록), docstring과 AGENTS.md:30을 "두 가지 형태 — templating.py의 `Markup(...)`과 view_page.html의 `|safe`"로 고쳐 완전성 주장을 거둔다.

#### `tests/test_local_storage.py:492` — docstring이 이 테스트가 지나지 않는 코드 경로를 서술한다
**medium · false-claim.** "This specific collision trips write_page's SECOND `except OSError` branch ... the history commit for 'foo.md/bar.md' already succeeded by the time this fails".

- **실패:** 로거 핸들러를 붙여 실행했다. `wiki_api.storage.local` 로그 출력은 **빈 문자열** — 두 `except OSError` 분기의 `logger.error` 어느 것도 발화하지 않았다. 실제로 나오는 예외는 `_check_no_directory_collision()`의 명시적 raise(`Invalid page path 'foo.md/bar.md': path collides with an existing page at 'foo.md'`)이고, 이는 SimpleRCS를 열기 전에 호출된다(local.py:3932). `(root/'.srcs'/'foo.md'/'bar.md.srcs').exists()`도 `False`라 "히스토리 커밋은 이미 성공했다"는 절이 거짓이다(33차 테스트 `test_write_page_directory_collision_forward_does_not_phantom_commit_history`가 정확히 이것을 핀으로 박았다). 같은 docstring이 "아래 형제 테스트가 FIRST 브랜치를 본다"고 가리키는 것도 거짓이다.
- **수정:** 33차 팬텀 커밋 테스트를 가리키며 "커밋 이전에 `_check_no_directory_collision()`이 거절한다"로 다시 쓰고, 어느 `except OSError` 분기도 여기서 커버되지 않는다고 적는다.

#### `tests/test_local_storage.py:508` — 40차가 셋업을 무동작으로 만들었고 대상 분기는 도달 불가다
**medium · false-claim.** docstring은 이 테스트가 "write_page's FIRST `except OSError` branch -- ... `SimpleRCS(str(history_path))`"를 커버한다고 주장한다.

- **실패:** 같은 방식으로 실행했다. 로그는 비어 있고 예외는 40차의 구조적 검사 `_check_no_history_directory_collision()`(local.py:1652~, 3939줄에서 호출)이 낸 `Invalid page path 'foo.md.srcs/bar.md': path must not contain a segment ending in '.srcs'`다. `foo.md` 셋업을 아예 하지 않은 새 스토리지에서도 예외 타입과 메시지가 바이트 단위로 같다 — 518줄의 셋업 쓰기가 아무 기여도 하지 않는다는 뜻이다. local.py:4055의 FIRST 브랜치는 테스트 커버리지가 0인 살아있는 코드다.
- **수정:** docstring을 40차의 구조적 거절을 핀으로 박는다고 고치고, 무동작인 `foo.md` 셋업 쓰기를 지우고, FIRST 브랜치 커버리지 주장을 거둔다.

#### `tests/test_local_storage.py:3183` — 이름과 docstring이 "umask 유래 모드"라 하지만 38차가 하드코딩 0o644로 만들었다
**low · false-claim.** 테스트 이름 `..._gets_the_normal_umask_derived_mode`, docstring "it should still get the ordinary, umask-derived mode new files always get, **not some unrelated fixed value**".

- **실패:** 측정했다. `os.umask(0o077)` 아래에서 새 페이지 모드는 `0o644`다. local.py:2540의 주석이 그렇게 하라고 명시한다("This deliberately does NOT try to reproduce the caller process's actual umask"). 즉 결과의 어느 부분도 umask 유래가 아니고, docstring이 금지한 바로 그 "무관한 고정값"이다. 단언 `st_mode & 0o600 == 0o600`은 차이를 볼 수 없어서 이 문구가 살아남았다. 12줄 아래 38차 형제 테스트(3253줄)는 `mode == 0o644`를 "the conventional default file mode"라고 부르며 정면으로 모순된다.
- **수정:** 테스트 이름을 실제로 지키는 것(새 페이지가 0이나 임시파일의 0o600으로 남지 않는다)으로 바꾸고, docstring의 "umask-derived mode"를 관례적 기본값 0o644로 교체하며 38차 형제 테스트를 상호참조한다.

#### `tests/test_wiki_views.py:1532` — "모든 화면" 사이드바 가드가 9개 중 8개만 센다
**low · guard-gap.** 주석은 `# Every _sidebar_html(...) call site in views.py, not just a sample --`인데 1537-1545줄 튜플에는 URL이 8개, `/search-page`가 없다.

- **실패:** views.py에는 `@router.get`이 9개(483, 515, 591, 742, 784, 920, 1064, **1085**, 1208)이고 `search_view`(1085)는 1106줄에서 자기 `try` 안에 `_sidebar_model(storage)`를 만들어 1124줄에서 `sidebar=sidebar`로 넘긴다. 즉 그 한 줄을 지우면 검색 화면이 좌측 내비와 collapse 스크립트를 통째로 잃는데 스위트는 초록이다. 같은 URL 목록을 쓰는 collapse-state 테스트도 동일하다.
- **수정:** 두 테스트(그리고 `test_storage_misconfigured_renders_html_not_json_in_every_view`)의 URL 튜플에 `"/search-page"`와 `"/search-page?q=hello"`를 추가한다.

#### `tests/test_wiki_views.py:798, 808, 819` — `assert "empty" in resp.text`는 인라인 스타일시트가 항상 만족시킨다
**low · guard-gap.** 세 줄이 각각 그대로 `assert "empty" in resp.text`다.

- **실패:** `templating.py:206`이 `env.globals["CSS"] = Markup(_CSS)`로 wiki.css 전문을 모든 응답에 인라인하고, wiki.css는 96줄 `"this is empty page"`, 445줄 `a silently empty gap`, 611줄 `.empty-state`를 갖는다. 따라서 빈 세그먼트 400의 detail 문구를 무엇으로 바꾸든 세 단언은 통과한다. 바로 위 형제(772줄)는 `assert "tag must not be empty" in resp.text`로 제대로 한다.
- **수정:** 세 곳 모두 실제 메시지를 단언한다(예: `assert "must not contain an empty" in resp.text`).

#### `tests/test_pages.py:465` · `tests/test_wiki_views.py:511` — 두 번째 PUT이 428이라 두 번째 버전이 만들어지지 않는다
**low · guard-gap.** 두 테스트 모두 조건부 헤더 없이 `client.put`을 두 번 하고 `versions/1.0`을 검사한다.

- **실패:** 재현했다. `client` 픽스처는 `require_write_preconditions` 기본값(True)을 쓰므로 첫 PUT 201, 두 번째 PUT **428**, `history: ['1.0']`, `versions/1.0` 내용은 라이브 페이지와 동일한 `"v1\n"`이다. 즉 "요청한 과거 버전을 준다"와 "현재 내용을 준다"를 구분할 수 없다 — 각 테스트가 이름 붙인 바로 그 성질이다. 바로 아래 형제(472줄)는 두 번째 PUT에 `If-Match: "*"`를 넣어 실제로 두 버전을 만들므로 low.
- **수정:** 두 테스트의 두 번째 `client.put`에 `headers={"If-Match": "*"}`를 넣고 음의 단언(`"v2" not in resp.text` / `!= "v2\n"`)도 추가한다.

#### `tests/test_mcp_server.py:83` + `AGENTS.md:54` — "분류되지 않은 새 쓰기 툴이 나타나면 실패하는 테스트"는 그렇게 동작하지 않는다
**low · false-claim.** AGENTS.md:54는 "`tests/test_mcp_server.py` has a test that fails if a new write tool appears without being classified"라고 무조건으로 말한다.

- **실패:** 가드는 89줄에서 이름으로만 후보를 뽑는다 — `write_tools = {name for name in tools if "page" in name and name not in {"read_page","list_pages"}}` — 그리고 네 개(reconcile, external_changes, ambiguous_targets, orphan_assets)를 손으로 분류한다. 전체 툴 집합을 열거하는 곳은 없다. 즉 이름에 "page"가 없는 새 쓰기 툴(`apply_rename`, `import_vault` 등)은 분류 없이 통과한다. 코드베이스 자신이 이 필터의 불충분함을 증명한다: `reconcile`은 쓰기인데 `"page" in name`에 걸리지 않아 손 분류가 필요했다. 어떤 새 툴에도 반응하는 유일한 테스트(747줄 `test_every_tool_is_listed_in_the_readme`)는 README의 `툴:` 줄에 이름만 추가하면 만족되고 쓰기 의미론은 전혀 보지 않는다.
- **수정:** 가드에서 완전한 툴 인벤토리를 단언한다 — `{t.name for t in mcp.list_tools()}`를 "write-with-precondition / create-only / read-only" 세 부류를 명시한 집합과 비교. 또는 AGENTS.md 문장을 실제 이름 필터에 맞게 낮춘다.

---

### C. 다음 에이전트를 잘못 이끌던 문서

#### `README.md:87` — 세 절이 모두 오늘 거짓이다 (원시 발견 3건이 같은 문단)
**medium · false-claim.** "`PUT /pages/{path}`는 여전히 `If-Match` 없는 쓰기를 받으므로, MCP 대신 curl을 쓰는 에이전트는 그냥 우회한다. 전역으로 만들려면 HTTP 계층에서 강제해야 하고, 그건 별도 API 결정이다."

- **실패:** 실행해 확인했다. 신규 생성 201, 기존 페이지에 무조건부 PUT → **428** (`'existing.md' already exists -- this write would discard its current content...`), 무조건부 DELETE → **428**. `wiki_api/config.py:311`은 `require_write_preconditions: bool = True`이고 routers/pages.py:544와 :623이 그 값을 write_page/delete_page에 넘긴다. 같은 파일 30줄 위(README.md:50-59 "## 덮어쓰기 보호 (428)")가 428 매트릭스를 그대로 문서화하고 있어 파일이 자기모순이다. `mcp_server.py:29-33`은 이미 반대로 고쳐졌다("It now holds wiki-wide").
- **수정:** 문단을 mcp_server.py:29-36의 한국어 대응으로 교체한다 — no-silent-clobber는 이제 위키 전역이고(428, `Settings.require_write_preconditions` 기본 켜짐, README §'덮어쓰기 보호 (428)' 상호참조), 이 표면이 여전히 더하는 것은 "헤더를 뺄 툴 자체가 없어서 보장이 회피 불가"라는 점이다.

#### `README.md:130` + `compose.yaml:70` — 없는 `./wiki_data`가 fail-fast한다는 주장 (한 뿌리)
**medium · false-claim.** README는 "없으면 기동 시점에 fail-fast한다(빈 위키를 조용히 서빙하지 않는다)", compose.yaml:71-73은 "It has to exist before `up`; the app fail-fasts at startup on an unusable WIKI_ROOT (main.py) rather than quietly serving an empty wiki."

- **실패:** 앱 쪽을 직접 확인했다. `WIKI_ROOT=/tmp/definitely-not-here-xyz-123`로 임포트가 성공하고 `/health` 200 `{'status':'ok','snapshot':'absent'}`, `/pages` 200 `[]`, 그리고 그 디렉터리는 여전히 만들어지지 않은 채다. 코드가 의도적으로 정반대다 — `_check_dir_is_usable` docstring(local.py:868-872): "Doesn't require `path` to already exist -- a fresh directory that doesn't exist *yet* is a normal, supported state"; 쓰기 가능 검사는 `if exists:`(local.py:962)로 감싸여 있다. `main.py:189-191`이 임포트 시 `check_usable()`을 부르긴 하지만 그냥 통과한다. `tests/test_main.py:101`이 이 비실패를 핀으로 박아뒀다. 즉 코드가 아니라 이 두 문장이 거짓이다.
- **수정:** 두 곳을 같이 고친다 — 존재하지 않는 root는 지원되는 첫 실행 상태이고, fail-fast는 root가 존재하되 잘못된 종류일 때(파일, 끊긴 심볼릭 링크, 쓰기/traverse 불가)만 일어난다.

#### `README.md:10` — 자체 서빙 JS 라이브러리가 "둘뿐"이고 "외부 서비스 없음"이 유지된다는 주장
**medium · false-claim.** "예외는 자체 서빙(`wiki_api/static/vendor/`)하는 JS 라이브러리 둘뿐이다: ... 둘 다 CDN이 아니라 self-host라 \"외부 서비스 없음\" 원칙은 유지된다."

- **실패:** 세 번째 클라이언트 JS 라이브러리가 있고 CDN에서 온다. `wiki_api/templates/katex_head.html:50/52/55`가 `https://cdn.jsdelivr.net/npm/katex@0.18.1/...` 세 개(SRI 고정)를 싣고, `view_page.html:14`의 `{% if needs_katex %}`로 수식 있는 페이지마다 삽입된다. `ls wiki_api/static/vendor/`는 cytoscape.min.js와 mermaid.min.js 둘뿐이다. `docs/SPEC.md` §5.3.2와 §6은 이것을 "§1의 '외부 서비스 없음' 원칙에 대한 유일한 의도적 예외"로 이미 기록하고 있으므로, README:10이 SPEC이 문서화한 예외를 부정하는 꼴이다. 덤으로 README.md:164-165의 아키텍처 트리는 `js/sidebar.js`를 빠뜨린다(실제로 로드된다 — templating.py:98, _macros.html:74).
- **수정:** README.md:10에 KaTeX를 세 번째로 명시하고 SPEC §6의 정확한 스코핑을 그대로 옮긴다 — **서버 프로세스**는 외부에 아무것도 요청하지 않지만 수식 있는 페이지에서는 **뷰어의 브라우저**가 버전 고정·SRI 검증된 KaTeX를 CDN에서 받는다(유일한 의도적 예외). 겸사겸사 트리에 `js/sidebar.js`를 추가한다.

#### `AGENTS.md:142` — 4스페이스 들여쓰기 코드 블록이 마스킹되지 **않는다**는 서술 (원시 발견 2건이 같은 줄)
**medium · false-claim.** "Indented 4-space code blocks are deliberately NOT masked: telling one from list continuation needs block context this module doesn't have, and guessing wrong drops a real link, which is worse."

- **실패:** 마스킹된다. `markup.py:1765`가 `masked = _mask_indented_code_blocks(mask_fenced_blocks(...), source=text)`이고, `_mask_code()`의 docstring(markup.py:1718)이 이 문단을 명시적으로 철회한다("This paragraph used to say they deliberately were not"). 실행: `extract_wikilinks('para\n\n    [[Target]]\n')` → `[]`, `extract_tags('para\n\n    #atag\n')` → `set()`, 대조군 `extract_wikilinks('para\n\n[[Target]]\n')` → `[WikiLink(target='Target', ...)]`. `docs/SPEC.md:546`이 2026-08-15 변경을 기록했고 markup.py·SPEC·테스트는 갱신됐는데 AGENTS.md만 폐기된 문단을 들고 있다.
- **수정:** 마지막 문장을 markup.py `_mask_code()`의 표현대로 바꾼다 — 4스페이스 블록도 `_mask_indented_code_blocks()`가 마스킹하며, 그 함수는 CommonMark보다 **덜** 마스킹하도록(열린 리스트 안에서는 절대 안 함, 앞선 빈 줄 없이는 안 함) 쓰여 있어 오류가 나도 진짜 링크를 지우는 대신 유령을 남기는 방향이다.

#### `AGENTS.md:27` (+ `README.md:157`) — "markup.py: No mistune dependency — keep it that way"
**medium · false-claim.** markup.py:31-32는 `try`/`TYPE_CHECKING` 밖의 무조건 모듈 스코프 임포트다: `from mistune.block_parser import BLOCK_TAGS, PRE_TAGS`, `from mistune.plugins.math import INLINE_MATH_PATTERN`.

- **실패:** 확인했다. 이 심볼들은 markup.py:134의 `_MATH_RE = re.compile(INLINE_MATH_PATTERN)`과 HTML 블록 마스킹에 쓰이므로 mistune 없이는 `import wiki_api.markup` 자체가 실패한다. 게다가 이 의존은 32차에 **의도적으로** 도입됐고 모듈 자신이 길게 논증한다(markup.py:103-105: "`mistune.plugins.math`'s OWN pattern string, imported rather than hand-duplicated"). 즉 AGENTS.md의 "keep it that way"는 의도적 수정을 되돌리라고 지시한다. README.md:157도 같은 문구("순수 함수, mistune 비의존")를 반복한다.
- **수정:** 두 곳을 코드가 실제로 지키는 규칙으로 교체한다 — markup.py는 mistune 파이프라인을 만들지도 렌더하지도 않지만, 렌더러와 추출기가 갈라지지 않도록 mistune의 공개 패턴 상수는 손으로 베끼지 않고 임포트한다.

#### `AGENTS.md:77` + `wiki_api/mcp_server.py:113` — tight list 격차를 모든 불릿으로 과일반화 (한 뿌리)
**medium · false-claim.** AGENTS.md:77 "A `^block-id` at the end of a bullet point renders as literal visible text." / mcp_server.py:113-114 "It does not work on a list item -- it renders as literal visible text there."

- **실패:** 실행해 확인했다. tight list `'- one ^a\n'` → `<li>one ^a</li>` (문서대로 리터럴). 하지만 loose list `'- one\n\n- two ^b\n'` → `<li><p id="b">two</p></li>` 이고 `[[#^b]]`가 그 id로 해석된다. 두 파일이 가리키는 `blockref.py:6-8`이 정확히 이렇게 적혀 있다("including a paragraph that is a loose list item's content")고, `docs/SPEC.md:509`도 "**범위는 문단만**: tight list(빈 줄 없는 리스트)의 아이템은 ... block_text 토큰이 되어 id 붙일 자리가 없음"으로 정밀하다. AGENTS.md:38은 INSTRUCTIONS를 §5.3.2와 동기화하라고 요구한다 — 드리프트한 쪽은 INSTRUCTIONS와 AGENTS.md다.
- **수정:** 양쪽 문장에 *tight* 한정어를 넣는다: 마커는 문단 끝에서 동작하며 loose list 아이템의 문단도 포함, tight list 아이템(불릿 사이 빈 줄 없음)에서만 리터럴로 렌더된다.

#### `wiki_api/mcp_server.py:599` — 이 표면에 없는 툴 `delete_page`를 에이전트에게 시킨다
**medium · false-claim.** "a `deleted` wants `delete_page` so a real tombstone is recorded, and a `renamed` wants `move_page` so the history follows its page".

- **실패:** `@mcp.tool` 등록은 13개이고 `grep -n delete_page wiki_api/mcp_server.py`는 이 600줄 한 곳만 맞춘다 — 즉 `delete_page`라는 툴은 없다. 같은 문장 안의 `move_page`는 실재하는 툴이라, 병렬 구조상 독자는 둘 다 툴 이름으로 읽는다. HTTP 쪽 쌍둥이 문장(schemas.py:401)은 올바르다("a delete wants `DELETE /pages/{path}`"). 이 모듈 자신의 기준(모듈 docstring 1항, `test_every_tool_is_documented`)은 이 설명문을 에이전트의 유일한 계약으로 취급한다.
- **수정:** schemas.py:401을 그대로 옮긴다 — 여기엔 삭제 툴이 없고, `deleted`는 사람이 `DELETE /pages/{path}`를 실행해 tombstone을 남겨야 하며 `renamed`는 `move_page`다.

#### `wiki_api/schemas.py:587` — 412 본문을 낼 수 있는 라우트가 "정확히 둘"이라고 못 박는다
**medium · false-claim.** "Used only to correct the OpenAPI schema for `PUT`/`DELETE /pages/{path}` -- ... the two routes actually built around RFC 7232 conditional-request semantics, and therefore the only ones that can ever return this shape."

- **실패:** 셋이다. `routers/pages.py:370`이 `POST /{path:path}/move` 데코레이터 안에서 `412: {"model": ConflictErrorDetail, "description": "The If-Match precondition on the SOURCE page failed."}`를 선언하고, 그 라우트는 `If-Match` 헤더를 받아 `storage.move_page(..., if_match=...)`에 넘긴다. 즉 문장의 두 절("only to correct ... PUT/DELETE"와 "the only ones that can ever return this shape")이 모두 거짓이다.
- **수정:** 세 라우트(PUT, DELETE, 그리고 If-Match가 **소스** 페이지에 적용되는 `POST /pages/{path}/move`)를 모두 이름 붙이고 "정확히 둘"이라는 단정을 뺀다.

#### `wiki_api/routers/pages.py:78` (+ `:280`) — 과거 버전 라우트가 ETag를 "현재 버전"으로 문서화한다
**medium · false-claim.** `_ETAG_RESPONSE_HEADER`는 헤더를 "This page's **current** version ... pass it back as `If-Match` on a subsequent PUT/DELETE"로 설명하는데, 그 상수가 280줄에서 버전 라우트에도 그대로 붙는다. 그 라우트 본문(303줄)은 `storage.get_version(path, version)`의 값을 ETag로 넣는다.

- **실패:** 이 동작 자체는 의도적이고 테스트로 박혀 있다(`tests/test_pages.py:489-491`: "The ETag must reflect the REQUESTED historical version (1.0), not the live page's current version (1.1)"). 그래서 문제는 부정확이 아니라 **모순**이다: 이 라우트의 발행된 OpenAPI 200 응답이 시키는 대로 하면 HEAD보다 오래된 모든 버전에 대해 412가 난다. `/openapi.json`의 `paths['/pages/{path}/versions/{version}']['get']['responses']['200']['headers']['ETag']['description']`이 그 문장 그대로다.
- **수정:** `get_version`에 자체 헤더 선언을 준다 — 값은 **요청된** 버전의 entity-tag이며 조건부 PUT/DELETE에는 여전히 라이브 페이지의 ETag가 필요하다고 적고, 라우트 주석(pages.py:297-302)의 "without a SEPARATE read_page() call" 문장을 정정하거나 지운다.

#### `wiki_api/config.py:247` — `snapshot_stale_after_hours=0`이 보고를 끄지 않는다
**medium · false-claim.** docstring은 "`0` turns the report off"와 "All this setting governs is whether the wiki READS the status file ... and reports on it"라고 한다.

- **실패:** 둘 다 거짓이다. `read_snapshot_status()`는 main.py:242와 templating.py:232에서 **무조건** 호출되고 — 어떤 호출부도 이 값으로 게이트되지 않는다 — 함수 안에서 이 파라미터가 쓰이는 곳은 snapshot_status.py:176 단 한 줄(`if stale_after_hours > 0 and (now - last_success)...`)이다. 즉 `failing`, "한 번도 성공 기록 없음"인 `stale`, `unverified` 세 분기는 값과 무관하게 전부 alarming 상태로 남고, `/health`도 붉은 배너도 계속 나온다. 끄는 값은 존재하지 않는다. 같은 문장이 `.env.example:38-42`와 SPEC 9.6("`0`이면 끔")에도 전파돼 있다.
- **수정:** docstring(및 .env.example, SPEC 9.6)을 "0은 나이 기반 staleness 경고만 끈다; 진행 중인 실패·한 번도 성공하지 않은 스냅샷·복원 검증 실패는 그대로 보고된다"로 고친다. 반대로 0이 전부를 침묵시키게 만들지는 말 것 — SPEC 9.6은 파일이 생긴 뒤의 침묵을 의도적으로 문제로 취급한다.

#### `tools/import-linkbrain-wiki/convert_wiki.py:231` — docstring이 자기가 구현한 규칙과 존재하는 위키 기능을 둘 다 부정한다
**medium · false-claim.** 231줄 "Two binding rules, both deliberately narrow", 244-247줄 "Self-page references are out of scope entirely: this wiki does not support Obsidian's same-page `[[#Heading]]` form (verified -- it renders as literal text)".

- **실패:** 실행해 확인했다. 본문에는 세 번째 규칙이 있다 — 287줄 주석 `# RULE 3 -- same-page reference.`, `f"[[#{own}|{ref}]]"` 반환, 카운터 `anchor_linked_self`. 호출: `link_anchors('아래 §3에서 다룬다.\n','MyPage',{'MyPage':{'3':'3. Some Section'}},Counter())` → `'아래 [[#3. Some Section|§3]]에서 다룬다.\n'`, `{'anchor_linked_self': 1}`. 그리고 위키는 그 형태를 지원한다: `render_page_html('## Some Section\n\n[[#Some Section]]\n', [])` → `<a class="wikilink" href="#some-section">#Some Section</a>`. 도구 자신의 `README.md:64`도 "3. 자기참조"를 이미 문서화하고 있어, docstring이 코드·위키·자기 README 셋 모두와 어긋난다.
- **수정:** "Two"를 셋으로 바꾸고, "out of scope entirely" 문단을 README:64의 규칙 3 설명으로 교체하며, 이 위키가 `[[#Heading]]`을 실제 인페이지 앵커로 렌더한다는 점을 적는다.

#### `tools/import-linkbrain-wiki/README.md:70` + `convert_wiki.py:361` — 별칭이 링크 해석에 안 쓰인다는 주장 (한 뿌리)
**medium · false-claim.** README:70 "프론트매터 `aliases:`가 이 위키의 링크 해석에 쓰이지 않는다 ... 근거와 미착수 사유는 `docs/SPEC.md` §8에 있다." / convert_wiki.py:362 "(This wiki itself ignores `aliases`; nothing here depends on it.)"

- **실패:** 측정했다. `resolve_target_path('System Overview', build_target_index(['System-Overview.md']))` → `None`이지만, `build_alias_index([...aliases: ["System Overview"]...])`를 thunk로 넘기면 `'System-Overview.md'`로 해석된다. `routers/views.py:873`이 페이지 렌더 경로에 `alias_index=storage.alias_index()`를 넘긴다. 그리고 `docs/SPEC.md:657`은 그 항목을 취소선으로 지우고 "**해결 (2026-08-14).**"로 표시한다 — README가 가리키는 "미착수 사유"는 SPEC에 더 이상 없다.
- **수정:** README의 해당 문단을 별칭 폴백이 착지했다는 서술로 교체하고 "미착수 사유" 포인터를 지운다. convert_wiki.py의 괄호는 "이 위키는 파일명 → 경로 접미사 다음 단계로 `aliases:`를 지연 폴백으로 해석하므로 이 블록들은 여기서도 load-bearing"으로 바꾼다.

#### `tools/vault-snapshot/snapshot.sh:108` — 없는 상태 "unknown"을 근거로 조기 return을 정당화한다
**low · false-claim.** "No python: skip ... The wiki then reports \"unknown\", which is the honest answer -- we cannot prove the backup ran." 뒤에 `[ -n "$python_bin" ] || return 0`.

- **실패:** `wiki_api/snapshot_status.py:47`의 `State = Literal["absent","unreadable","failing","unverified","stale","ok"]`에 "unknown"은 없다. 빈 디렉터리에 대해 실행하면 `absent / 'No vault snapshot configured.' / alarming=False`다. `templating.py:236`은 `return status if status.alarming else None`이므로 배너가 아예 안 나오고, `/health`는 `{"snapshot":"absent","snapshot_detail":"No vault snapshot configured."}`를 낸다. 즉 위키는 "증명할 수 없다"가 아니라 "이 도구는 설정돼 있지 않다"고 **적극적으로 단언**하며, 그것도 조용히 한다. SPEC §9.6이 `absent`를 비경고로 두는 결정 자체는 유효하지만, 그 결정은 "설치된 도구는 항상 파일을 쓴다"를 전제한다 — 이 조기 return이 그 전제를 깨는 유일한 경로다.
- **수정:** 주석을 실제 결과(상태 파일이 아예 쓰이지 않으므로 위키는 `absent`를 보고하고 침묵한다)로 고친다. 그 결과가 용납되지 않는다면 최소 변경은 이 경로에서 `printf`로 고정 모양의 최소 JSON을 쓰는 것이다 — 보간되는 오류 텍스트가 없으니 이스케이프 문제도 없고, 파일이 존재하게 되어 위키가 `stale`로 갈 수 있다.

#### `docs/SPEC.md:479` — 신뢰 선언 지점이 "4곳"이라고 적혀 있다
**low · false-claim.** "결과적으로 이 코드베이스 전체에서 \"신뢰한다\"고 선언하는 지점이 4곳(`Markup(...)`)으로 줄었고, 전부 `# noqa: S704` + 근거 주석이 붙어 있다."

- **실패:** 6곳이다 — `wiki_api/templating.py:148, 206, 207, 208, 209, 210`. 문장의 후반부(전부 `# noqa: S704` + 근거)는 참이고 숫자만 거짓이다. 47차 커밋 `51da543`가 AGENTS.md의 동일한 문장을 고치면서 커밋 메시지에 그대로 적었다("described six ... `SIDEBAR_JS` is the one that drifted past it"). SPEC에는 전파되지 않았다.
- **수정:** 숫자를 AGENTS.md가 지금 쓰는 성질로 바꾼다 — 모든 `Markup(...)`은 `wiki_api/templating.py`에 있고 각각 근거가 달린 `# noqa: S704`를 갖는다, 이는 숫자가 아니라 `tests/test_main.py::test_every_markup_call_is_a_declared_trust_boundary`가 강제한다.

#### `docs/SPEC.md:617` — 의존성 순증가가 mistune 하나라고 적혀 있다
**low · false-claim.** "의존성 순증가: `mistune` 1개뿐 (§5.3.1)."

- **실패:** `pyproject.toml`의 `dependencies`에는 `jinja2>=3.1`과 `mcp>=2.0.0`도 있다. jinja2는 §5.3.1이 결정 변경으로 다루지만 §6 총계로 되먹임되지 않았고 — 게다가 두 줄이 서로를 보증한다(§5.3.1:475 "의존성 순증가는 여전히 `mistune` 1개뿐 (§6 그대로 유효)") — MCP SDK는 SPEC 어디에도 의존성 결정으로 기록돼 있지 않다(`grep -n 'MCP' docs/SPEC.md`는 기능 언급뿐). starlette는 반례가 아니다: pyproject 자체 주석이 fastapi가 이미 끌어오는 의존성의 명시적 하한(순설치 0)이라고 문서화한다.
- **수정:** §6 항목에 세 개(mistune, jinja2 §5.3.1 결정 변경, MCP SDK)를 다 적거나, 숫자를 버리고 `pyproject.toml`의 `dependencies`를 권위로 가리킨다 — AGENTS.md가 Markup 카운트를 성질로 바꾼 것과 같은 수.

#### `Dockerfile:92` — `/health`가 스토리지 접근을 하지 않는다는 주장
**low · false-claim.** "`/health` is a plain 200 with no storage access, so this reports \"the process is serving\", not \"the wiki is healthy\"".

- **실패:** `main.py:242`의 health 핸들러가 `read_snapshot_status(settings.root, ...)`를 부르고, `snapshot_status.py:110-117`은 `path = root / STATUS_FILENAME` / `raw = path.read_text(encoding="utf-8")`이다. 즉 HEALTHCHECK(같은 줄의 `--interval=30s`) 프로브마다 bind mount된 볼트의 파일을 한 번씩 연다. 이 전제에서 끌어낸 결론(스냅샷 보고가 상태 코드를 바꾸지 않는다)은 여전히 참이므로 — health()의 docstring이 그것을 의도적으로 못 박는다 — 피해는 프로브 비용이나 느린/네트워크 마운트에서 프로브가 무엇을 관측할 수 있는지를 추론하는 독자에게 국한된다.
- **수정:** "a plain 200 with no storage access"를 사실로 바꾼다 — /health는 항상 200이지만 `<WIKI_ROOT>/.vault-snapshot-status.json`을 읽는다(비치명적 읽기 하나; `read_snapshot_status`는 예외를 내지 않고 상태 코드도 바꾸지 않는다). 기존 결론 문장은 그대로 유효하다.

#### `wiki_api/storage/__init__.py:6` — 새 백엔드가 라우터/의존성 배선을 안 건드린다는 주장
**low · false-claim.** "only needs to satisfy the same interface — routers and dependency wiring stay unchanged."

- **실패:** `dependencies.py:20-22`의 `_local_storage`가 `LocalFileStorage(root=..., history_dirname=...)`를 하드 생성하고 `get_storage`가 무조건 그것을 반환한다. `grep -n backend wiki_api/config.py`는 0건 — 선택 훅이 없으므로 두 번째 백엔드는 dependencies.py 편집을 강제한다. 그리고 구체 클래스로 분기하는 곳이 7군데다(routers/assets.py:158, routers/views.py:424, routers/wiki.py:243·280, mcp_server.py:509·614, main.py:190), 그중 셋은 hard 501을 낸다. 이 501 설계는 의도적이고 base.py:905-921이 그렇게 적는다 — 틀린 것은 이 docstring뿐이다.
- **수정:** 마지막 문장을 base.py의 문서화된 설계에 맞춘다 — 페이지/버전 표면은 백엔드 무관이고, 파일시스템 고유 능력은 `LocalFileStorage`에 살며 그 소비자는 501을 반환한다, 그리고 새 백엔드를 배선하려면 `dependencies.py`를 고쳐야 한다.

---

### D. 코드 주석이 코드와 어긋났다 (국소)

이 절의 항목들은 전부 동작이 아니라 서술의 문제이고 심각도는 low다. 다만 이 저장소는 거짓 주석을 코드 버그와 같은 등급으로 다루므로, 하나씩 다 적는다.

#### `wiki_api/storage/local.py:5205` — `entries[:limit]`가 `rcs.log(limit=limit)`와 동등하지 않다
`.venv`의 SimpleRCS `log()` 1332줄은 `if limit and len(history) >= limit: break`다. 3버전 페이지에서 `limit=0`이면 슬라이스는 `[]`, `rcs.log(0)`은 전체를 준다. `limit=-1`이면 슬라이스는 가장 오래된 하나를 떨어뜨리고 `rcs.log(-1)`은 정확히 하나를 준다. `base.py:673`의 `get_history(self, path, limit=None)`에는 docstring이 없어 스토리지 계층에서 `limit>=1`로 좁히는 것은 없다 — `routers/pages.py`의 `Query(ge=1)`뿐인데 그건 HTTP 표면이다. **수정:** `limit >= 1`에 한해 동등하다고 한정하고, 0/음수는 rcs.log 자신의 falsy/`len >= limit` 처리와 갈라진다고 적는다.

#### `wiki_api/storage/local.py:1821` — "Every caller of this method invokes it from an unguarded `finally:`" — 그런 호출자가 없다
호출부는 셋이다: 1897(`_close_in_finally` 안, `try`/`except StorageAccessError`로 감쌈), 1959(`_remove_stray_zero_commit_history_file` 안, try/except로 감싸고 애초에 `finally:` 안이 아님), 2279(`_head_meta`의 `finally:` 안이지만 자체 `try`/`except StorageAccessError`로 감쌈). 같은 docstring이 열 줄 뒤에 스스로 반박한다("Callers should generally go through `_close_in_finally()` below instead"). **수정:** 그 문장을 과거형/역사적 동기(24차)로 다시 쓰고, 이를 대체한 하우스 패턴으로 `_close_in_finally()`를 가리킨다.

#### `wiki_api/storage/local.py:5840` — "`rel_path` is never read as content in this method" — 48줄 아래에서 읽는다
`index_paths` 주석이 "there's no \"read\" moment to revalidate against"라고 적는데, 5888줄이 `alias_index = _alias_index_thunk(page_content, also=lambda: self._own_content_for_alias_index(rel_path))`이고 그 헬퍼(5698)는 `self.read_page(rel_path).content`다. 실제로 `get_backlinks('huge.md')` 실행 중 read_page 스파이가 `('huge.md', 400024)`를 찍었다. 같은 메서드의 `also=` 주석(5884-5887)이 그 사실을 명시하고 있어 파일이 자기모순이다. **수정:** 존재하지 않는 "읽기 없음"을 근거로 들지 말고 실제 이유를 적는다 — 여기서 `rel_path`를 읽는 유일한 지점은 지연 별칭 읽기이고, 모든 링크가 파일명으로 해석되면 아예 건너뛰므로 신뢰할 revalidation 지점이 못 된다.

#### `wiki_api/storage/local.py:5680` — 두 호출자 중 하나에 대해 "OSError는 이후 read에 맡긴다"가 성립하지 않는다
`_embed_source_for_scan`(2736-2740)은 `None` 크기가 `self.read_page(path)`로 흘러가 실제로 raise한다. 하지만 `_read_page_content_within_aggregate_budget`은 5644-5645줄에서 `if file_size is None: return None, total_bytes_read, False`로 돌아가므로 5648줄의 `read_text(...)`가 도달 불가이고 아무것도 raise하지 않는다. 영향은 문서에 국한된다(그 호출자 자신의 OSError 핸들러가 어차피 동일한 `(None, total, False)`를 냈을 것). **수정:** 문장을 호출자별로 쪼갠다 — degrade 경로가 있는 쪽은 기존 unreadable 결과에 접히고, 없는 쪽은 이후 `read_page()`가 분류한다.

#### `wiki_api/storage/local.py:3690` — 가드가 말하는 트리거가 40차 walk 전환 이후 도달 불가다
주석은 여전히 "`rglob(\"*.md\")` matches directories too ... a directory literally named e.g. \"foo.md\""로 시작하는데, 수집 루프(3562)는 `for dir_path, _dirnames, filenames in self.root.walk(...)`로 `_dirnames`를 버린다. 실제 트리 실험에서 `Path.walk()`가 낸 filenames는 `['dangling.md','foo.md/bar.md','linkdir.md','real.md']` — `foo.md` 디렉터리 자신은 나타나지 않는다. 가드는 여전히 필요하다(`dangling.md`, `linkdir.md`에 대해 `is_file()`이 False). 메커니즘과 트리거만 낡았다. **수정:** 오늘의 트리거(끊긴 `*.md` 심볼릭 링크, 디렉터리를 가리키는 심볼릭 링크, `*.md` 이름의 FIFO/디바이스)를 적고 디렉터리 케이스는 rglob 시절의 역사적 동기로 기록한다.

#### `wiki_api/storage/local.py:2698` — 인접한 두 문장이 정반대를 주장한다
"Once the budget is spent this returns `None` and the renderer shows an in-place notice" 바로 다음이 "Exhaustion RAISES rather than returning `None`"다. 코드(2735-2739)는 명확하다: `if budget[0] <= 0: raise _EmbedBudgetSpent`. 첫 문장은 46차 이전의 잔재다. **수정:** 낡은 문장을 지우고 RAISES 문장만 남긴다(또는 기각된 대안임을 명시).

#### `wiki_api/storage/local.py:282` — `_ScanContext.listed_sorted`가 모든 스캔 렌더에 실려 가지만 읽히지 않는다
`_render_for_scan`(2861-2862)이 `asset_paths=ctx.listed_sorted`와 `prebuilt_indexes=(ctx.page_index, ctx.asset_index)`를 함께 넘기는데, `build_markdown`(render.py:1475-1478)에서 둘은 배타적이다 — `path_index, asset_index = prebuilt_indexes or (...)` 이고 2-튜플은 항상 truthy이므로 `asset_paths`는 소비되지 않는다. render.py의 나머지 등장(909, 1599, 1645)도 `prebuilt_indexes`와 함께 다시 전달되므로 재귀 임베드 렌더도 무시한다. `_ScanContext` docstring(260-272)은 렌더 경로가 관측할 수 없는 값에 대해 aliasing 안전성과 46차 sort-once 최적화를 길게 논증한다. **수정:** `listed_sorted`를 `_ScanContext`에서 빼고 `_render_for_scan`이 `asset_paths`를 넘기지 않게 한다(첨부 해석은 이미 `ctx.asset_index`에서 온다). docstring의 해당 문단도 제거.

#### `wiki_api/storage/local.py:481` — "this app has no conditional-GET support" — `/assets`가 304를 낸다
`routers/assets.py:285-302`가 `if-none-match`/`if-modified-since`를 읽고 `Response(status_code=304, ...)`를 반환하며, `assets.py:155`에 `responses={304: {...}}`가 선언돼 있고 그 주석은 "round 44, alongside the conditional-GET fix below"라고 부른다. `assets.py:86`은 바로 이 `_if_none_match_satisfied()`/`_unquote_etag()`를 "의도적으로 재사용하지 않은 코드"로 가리키고 있어, 두 파일이 거짓 문장을 사이에 두고 마주 본다. **수정:** 괄호를 "조건부 GET은 routers/assets.py에 있고(자체 `_if_none_match_matches`, 이 모듈 private 헬퍼를 의도적으로 공유하지 않음), 이 헬퍼는 조건부 **쓰기**만 다룬다"로 바꾼다.

#### `wiki_api/render.py:541` — `wl_target`이 `+`를 쓴다는 주장(패턴은 `*`)
538-565줄의 가드 문단이 "`wl_target`'s own character class deliberately uses `+` (one-or-more), not `*`"라고 현재형으로 주장하는데, 197줄 패턴은 `[^\]|#\[]*`다. 그리고 그 문단이 참조하라고 가리키는 주석(180-181줄)은 정반대를 말한다("`wl_target` is `*` (zero-or-more), not the `+` it used to be"). 20줄 아래의 교정 문장("Since the target group became `*`, this branch also catches a genuinely empty `[[]]`")은 블록을 자기모순으로 만들 뿐 앞 문장을 참으로 만들지 않는다. **수정:** 그 문단을 과거형(30차에 `+`였을 때 추가된 가드)으로 다시 쓰고 상호참조 절을 뺀다.

#### `wiki_api/render.py:299` — `id="page-content"`의 출처를 `routers/views.py`로 지목한다
`grep -rn "page-content" wiki_api/`는 render.py 자신, `templates/view_page.html:7,39`(`<article id="page-content">{{ content_html|safe }}</article>`), `templates/js/mermaid_init.js`, `templates/katex_head.html`을 낸다 — `wiki_api/routers/` 아래는 0건. 같은 문장의 앞 절이 파일명(`templates/base.html`)을 대는 병렬 구조라 이 괄호는 위치 포인터로 읽히고, AGENTS.md:31은 뷰가 파이썬에서 태그를 만들지 않는다고 못 박는다. 같은 잘못된 포인터가 render.py:1531-1533에서 반복된다. **수정:** 두 곳 모두 `templates/view_page.html`로 바꾼다(원하면 "rendered by routers/views.py's `view_page`" 부기).

#### `wiki_api/render.py:1091` (+ `:1294`) — SPEC 절 번호가 틀렸고, 근거가 이미 충족된 것이다
두 줄 모두 "docs/SPEC.md §5.1's Tier 2 note on embeds"를 가리키는데, §5.1(447-455줄)은 "위키링크 API"이고 tier도 임베드도 없다. Tier 2 임베드 유보 문단은 §5.3.2(485-500줄)에 있다. 그리고 1090-1093줄은 인라인 임베드를 전사하지 않는 이유로 여전히 "needs cycle detection across the whole embed graph, which is real, non-trivial scope"를 현재형으로 대는데, 같은 파일 1293-1297줄이 "that reason is exactly what `_EmbedContext.stack` below provides"라고 적고 SPEC §5.3.5도 "그 가드가 이번에 들어갔다"고 쓴다. 실행 확인: 줄 전체 `![[Target]]`은 전사되고 상호 `![[#Sec]]`는 "Circular embed skipped"를 낸다. **수정:** 두 인용을 §5.3.2로 고치고, 1090-1093줄은 아직 성립하는 이유(이 렌더러는 인라인 파서에 등록돼 있어 인라인 안전 마크업만 낼 수 있다)만 남긴다. **1113-1116줄의 "keeping one behaviour for both forms" 문장은 건드리지 말 것** — 아래 §기각된 주장 참고.

#### `wiki_api/config.py:677` — 460줄 위의 `model_config`와 모순된다
677-689줄이 이 클래스에 대해 현재형으로 "`model_config` has no `extra=\"forbid\"` (or any `extra=` at all)"와 "that setting only affects a *dotenv-file* source (`DotEnvSettingsSource`), which this app doesn't even configure"라고 적는다. 같은 파일 193줄이 `env_file=os.environ.get("WIKI_ENV_FILE", ".env") or None`, 214줄이 `extra="ignore"`이고, 후자 위에는 그것이 "REQUIRED, not a preference"인 이유를 설명하는 17줄 주석(198-213)이 붙어 있다. 검증기 자신이 126줄 아래 812줄에서 그 dotenv 소스를 읽는다. `tests/test_config.py:591`이 `extra="ignore"` 요건을 가드한다. **수정:** 두 절을 현재 사실로 고치되(`extra="ignore"`가 설정돼 있고 198-213 블록이 이유, `env_file`도 설정돼 있음), 살아남는 논점 — pydantic-settings는 `extra=`가 무엇이든 매칭되지 않은 프로세스 env var를 검증기에 노출하지 않는다, 그래서 이 검증기가 존재한다 — 은 유지한다.

#### `wiki_api/config.py:713` (+ `:767`) — 명시 kwargs 스킵 분기가 주석이 지목한 conftest 픽스처에 대해 발화하지 않는다
두 주석 블록 모두 conftest 픽스처를 "the exact explicit-kwargs pattern this branch exists to protect"라고 이름 붙인다. 803줄의 게이트는 `if known <= {(prefix + name).upper() for name in _explicit_init_fields.get()}:`이고 `known`은 선언된 필드 전부를 덮는다. `Settings.model_fields`는 지금 일곱 개다(root, history_dirname, reconcile_on_startup, snapshot_stale_after_hours, require_write_preconditions, mcp_allowed_hosts, mcp_token). `tests/conftest.py`는 각각 2, 3, 2개를 넘긴다. 즉 픽스처는 여전히 os.environ 스캔으로 떨어져 헛된 typo 경고를 낸다. 저장소 전체에서 이 분기를 만족하는 유일한 생성은 `tests/test_config.py:386`인데, 그 docstring 자신이 "EVERY field `Settings` declares has to be passed here"라고 인정한다. **수정:** 두 주석 블록(및 `tests/test_config.py:209`의 docstring)을 "모든 필드를 덮는 생성에서만 발화한다 — conftest 픽스처가 아니라 tests/test_config.py:386"으로 고치거나, 게이트를 "넘긴 필드가 그 env var가 오타일 수 있는 유일한 대상일 때 스킵"으로 넓힌다.

#### `wiki_api/config.py:56` — "there's no path-rename operation" — 네 계층에 존재한다
`move_page`는 `storage/base.py:702`(계약: "Renames or moves a page, carrying its history with it"), `storage/local.py:5949`, 라우트 `"/{path:path}/move"`(`routers/pages.py:358`), MCP 툴(`mcp_server.py:373`)에 있다. 이 주장이 쓰였을 당시엔 참이었고 기능이 나오면서 썩었다. **수정:** 그 절을 지운다. permanence 논점을 살리려면 진짜 이유에 근거를 둔다 — `_normalize_rel_path()`(local.py:1131)가 move_page의 소스 경로를 포함해 모든 진입점에서 이 코드포인트가 든 경로를 거절하므로 API로도 이름을 바꿀 수 없다.

#### `wiki_api/config.py:234` — "above"인데 77줄 **아래**다
`reconcile_on_startup`은 225줄, `require_write_preconditions`는 311줄이다. 234줄의 "Default OFF, unlike `require_write_preconditions` above"를 따라 위로 스크롤하는 독자는 model_config, root, history_dirname을 지나 아무것도 못 찾는다. **수정:** "above"를 "below"로 바꾼다(또는 필드를 옮긴다).

#### `wiki_api/storage/base.py:1003` (+ `:1011`) — 존재하지 않는 이름 `_outcome`을 두 번 가리킨다
`grep -rn "_outcome"`은 저장소 전체에서 정확히 이 두 docstring 문장만 맞춘다. 문장이 서술하는 상태는 1034-1035줄의 클로저 쌍 `_index`/`_error`이고, 1030줄 구현 주석이 그것을 이름으로 부른다("`_index`/`_error` hold whichever happens FIRST"). **수정:** 두 참조를 `_index`/`_error`(또는 "the `build()` closure below")로 바꾼다.

#### `wiki_api/storage/base.py:505` — `AmbiguousTargetReport`는 frozen이 아니라서 인용한 이유가 성립하지 않는다
477줄은 `@dataclass(eq=False)`이고 frozen이 아니다. 505줄은 "`eq=False` for the same reason `LinkGraph` documents."인데, LinkGraph가 문서화한 이유(177-182줄)는 frozen 조건부다 — "`@dataclass(frozen=True)` generates by default would make instances *look* hashable (frozen usually implies it) while actually raising `TypeError: unhashable type: 'list'`". frozen이 아닌 dataclass에서는 기본 `eq=True`가 `__hash__ = None`을 세우므로 그 함정 자체가 생길 수 없고, 여기서 `eq=False`는 가짜 hashability를 없애는 게 아니라 identity 해싱을 보존한다. 이 클래스를 변형하는 코드도 없다(976줄에서 한 번 만들고 읽기만). **수정:** 형제들(MoveResult/ReconcileReport/OrphanReport)처럼 `@dataclass(frozen=True, eq=False)`로 바꿔 인용한 이유가 실제로 적용되게 하거나, 505줄을 non-frozen 근거로 다시 쓴다.

#### `wiki_api/storage/exceptions.py:172` — DELETE의 428 본문이 라우트가 무시하는 헤더를 보내라고 한다
172-175줄은 동사만 파라미터화한다: `f"{path!r} already exists -- this {operation} would discard its current content. Send If-Match with the version you read (or If-None-Match to create only)."` 이것이 `operation="delete"`로도 발생한다. `routers/pages.py`의 `delete_page`는 `if_match`만 선언하고, 그 자신의 주석(599-601)이 "If-None-Match isn't meaningful here ... so only If-Match is added"라고 적는다. 실행: 전제조건 없는 DELETE → 428, `If-None-Match: *`를 실은 DELETE → **동일한 428**, `If-Match: *` → 204. 라우트의 428 OpenAPI 설명(pages.py:579-584)은 올바르게 If-Match만 말한다. **수정:** 처방 문장을 `operation`에 따라 분기시켜 delete에는 "Send If-Match with the version you read."만 내보내고, delete 본문이 If-None-Match를 언급하지 않음을 단언하는 가드를 추가한다.

#### `wiki_api/routers/pages.py:268` — `ge=1` 주석이 더 이상 caller의 limit을 받지 않는 `SimpleRCS.log()`를 탓한다
그 `break`는 실재하지만, `LocalFileStorage.get_history`는 `entries = rcs.log()`를 limit 없이 부르고(local.py:5104, 34차 주석 "Always the FULL, unlimited log here") 5209-5210줄에서 `entries[:limit]` 한다. 4커밋짜리 페이지로 측정: `limit=0` → `[]`(주석은 unlimited라 예측), `limit=-1` → 가장 오래된 하나가 빠진 셋(주석은 최신 하나라 예측). `routers/wiki.py:42-51`은 `/recent-changes`의 같은 가드를 슬라이스 용어로 올바르게 서술하고 이쪽을 가리키므로 지금 둘이 모순된다. `ge=1` 가드 자체는 유지할 값어치가 있고 서술된 메커니즘만 틀렸다. **수정:** 주석을 `entries[:limit]` 슬라이스와 그 실제 놀라움(0 → 빈 히스토리, 음수 → 가장 오래된 |limit|개 탈락)으로 다시 쓴다.

#### `wiki_api/routers/pages.py:193` — 마크다운 렌더가 `routers/wiki.py`에서 일어난다는 주장
`grep -n render wiki_api/routers/wiki.py`는 **0건** — 그 모듈은 APIRouter/Depends/HTTPException/Query, schemas, storage만 임포트하고 위키 전역 JSON 리포트를 낸다. 렌더러는 `routers/views.py`에 있다(`render` 임포트 후 869줄 `render.render_page_html(`). AGENTS.md의 레이아웃 표도 같은 말을 한다. **수정:** `_page_read` docstring의 괄호를 `wiki_api/routers/views.py`로 바꾼다.

#### `wiki_api/routers/pages.py:444` (+ `:457`) — 핸들러가 더 이상 하지 않는 일을 인용한다
444줄 "see `response.status_code = 200 if existed else 201` below" — `grep -n existed`는 444줄만 맞춘다. 실제 구문은 565줄 `response.status_code = 200 if not page.created else 201`이고, 그 바로 위 주석(546)이 39차에 사전 검사를 의도적으로 없앴다고 설명한다. 457-459줄 "this route also inherits the read side's own possible failures via `storage.page_exists()` above" — `grep -rn page_exists wiki_api/routers/`는 이 두 주석 줄만 맞춘다(메서드는 base.py:530/local.py:3818에 있지만 어떤 라우터도 부르지 않는다). 39차가 한 주석은 갱신하고 방금 지운 코드를 가리키는 다른 하나는 남겼다. **수정:** 두 문장을 `page.created`와 `storage.write_page()`의 out-of-band 콘텐츠 캡처로 다시 쓴다.

#### `wiki_api/errors.py:490` — `ExceptionMiddleware`가 이것을 잡는다는 주장
490-495줄은 "Registering a handler here means `ExceptionMiddleware` (which sits BELOW `HeadAsGetMiddleware`) now catches the exception first"라고 적는다. 살아있는 스택을 `app.build_middleware_stack()`으로 조사했다: 0번이 `starlette.middleware.errors.ServerErrorMiddleware`이고 그 `handler`가 바로 `register_exception_handlers.<locals>._handle_unmapped_exception`, 1번이 `wiki_api.routing.HeadAsGetMiddleware`, 2번이 `starlette.middleware.exceptions.ExceptionMiddleware`(핸들러 dict에 `Exception` 키 없음)다. Starlette `applications.py:62-66`이 이유다 — `Exception`/500 핸들러는 dict에서 빼내 `ServerErrorMiddleware`로 올린다. 즉 이 핸들러의 응답은 `strip_body`를 절대 지나지 않고, HEAD 계약 위반을 실제로 닫는 것은 `routing.py:149-161`의 자체 `except Exception`이다(같은 저장소의 `routing.py` docstring과 `tests/test_routing.py:61-65`가 이미 올바른 사실을 적고 있다). **수정:** 마지막 두 문장을 다시 쓴다 — 이 핸들러는 500 본문을 Starlette의 맨 텍스트에서 이 앱의 `{"detail": ...}` JSON으로 올려줄 뿐이고, HEAD 본문 제거는 `HeadAsGetMiddleware` 자신의 `except Exception` 폴백이 닫는다.

#### `wiki_api/errors.py:98` — "HEAD ... never actually contributes a match today"가 거짓이다
`app.routes`를 열거하면 `Route /openapi.json {'GET','HEAD'}`, `/docs`, `/docs/oauth2-redirect`, `/redoc`이 모두 HEAD를 갖는다(FastAPI가 이들을 평범한 Starlette `Route`로 등록하고 `starlette/routing.py:233-234`가 `if "GET" in self.methods: self.methods.add("HEAD")`). 반면 이 앱 자신의 `APIRoute`들은 `{"GET"}`이다. 주석의 세 가지 절대 주장 중 "route.methods for every one of this app's own GET routes is {\"GET\"}"만 참이고, "no route in this app is ever registered with a literal HEAD"와 "even before this round-41 fix, a 405 from a GET-registered route already never listed HEAD" 둘은 거짓이다(후자는 `Route.handle()`의 `headers = {"Allow": ", ".join(self.methods)}`가 반증). **수정:** 참인 절반은 남기고 절대 주장을 사실로 교체한다 — Starlette가 등록한 docs/openapi 라우트 넷은 HEAD를 갖고 `Allow`에 그대로 보고한다.

#### `wiki_api/templating.py:193` + `wiki_api/templates/js/graph.js:27` — `%2F`가 디코드되지 않는다는 주장 (한 뿌리)
templating.py 주석은 "the routes receiving them (`{path:path}`, `{tag:path}`) expect real separators, not `%2F`"라고 하고, graph.js:27-31은 한 걸음 더 나아가 "a %2F the /tags/{tag:path} route ... doesn't decode back into a path separator, so a hierarchical tag node's link ... 404'd"라고 404를 단언한다. 배포되는 서버는 uvicorn이고(`Dockerfile`의 CMD), `uvicorn/protocols/http/h11_impl.py:202`가 라우팅 전에 `path = unquote(raw_path.decode("ascii"))`를 돌린다(httptools_impl.py도 동일, `starlette/testclient.py:262`도 동일). 즉 라우터는 두 형태를 구분할 수 없다. 게다가 `tag_view`(views.py:921-1010)에는 404 분기 자체가 없다 — 디코드하지 않는 서버에서도 200 "No pages tagged."가 나올 뿐이다. 선택 자체(`safe="/"`, 세그먼트별 인코딩)는 멀쩡하고 근거만 틀렸다. **수정:** 이유를 바꾼다 — 슬래시는 URL의 구조적 일부라 읽기 좋고 정규적인 href를 위해 이스케이프하지 않으며, 라우터는 `%2F`를 구분하지 못한다(uvicorn이 매칭 전에 unquote). graph.js:29의 404 주장은 지운다.

#### `wiki_api/blockref.py:135` — `extend_past_combining_marks()` 호출이 증명 가능한 무동작인데 두 주석이 그것을 부정한다
`_BLOCK_ID_RE`(117줄)의 후행 클래스가 `COMBINING_MARK_CHAR_CLASS_RANGES`를 이미 담고 있고 greedy `*`로 끝나며 뒤에 아무것도 없으므로 `m.end()`는 항상 최대 실행 지점이다. `markup.py:2337`의 `while ... unicodedata.category(text[end]) in _COMBINING_MARK_CATEGORIES`는 그 클래스를 파생시킨 것과 **같은** 술어를 쓴다. 전수 확인: Mn/Mc/Me 1076자에 대해 extend가 전진한 경우 **0**. 문제 문장은 markup.py:2322-2329의 "blockref.py's `_strip_block_id()` still needs a post-match extend ... so baking the full range into `_BLOCK_ID_RE` doesn't make this call site redundant"이다 — 실제로는 redundant다. 같은 docstring의 이유 (2)는 render.py 호출부를 정직하게 "a defensive no-op"이라고 부르고 있어, 이유 (1)이 느슨한 표현이 아니라 적극적 거짓 주장임을 드러낸다. **수정:** 호출을 지우고 `m.end() == len(stripped)`를 직접 검사하며, markup.py의 이유 (1)(및 blockref.py:97-101)을 고친다. 호출을 남긴다면 이유 (2)처럼 방어적 무동작이라고 표시한다.

#### `wiki_api/blockref.py:31` (+ `:58`) — render.py가 `mistune.toc.add_toc_hook`을 등록한다는 주장
`grep -rn add_toc_hook wiki_api/`는 산문만 낸다 — 임포트도 호출부도 없다. render.py:1580이 등록하는 것은 `_make_heading_id_hook(...)`이고, 1581-1584줄이 그 구분을 명시한다("add_toc_hook only assigns ids to *top-level* headings, silently skipping any heading nested inside a blockquote/callout/list item"). 이 차이는 실질적이다: `render_page_html('> [!note] T\n> ## Nested\n>\n> x ^nested\n', [])`는 `<h2 id="nested">`와 `<p id="nested_1">`를 내는데, 진짜 add_toc_hook이었다면 중첩 헤딩이 id를 다툴 수 없다. 두 문장이 끌어내는 순서 결론 자체는 여전히 참이므로 이름 오류다. blockref.py:3의 "same extension point" 표현은 참이니 그대로 둔다. **수정:** 31·58줄에서 render.py가 실제로 등록하는 `_make_heading_id_hook`을 이름 붙인다.

#### `wiki_api/callout.py:18` — `type`이 자유 텍스트라는 주장
18-19줄 "`type` is free text (lowercased for the CSS class); unknown types fall back to the generic \"note\" style" (SPEC:503도 동일: "미지정 타입은 `note` 스타일로 폴백(파싱 자체는 자유 텍스트 허용)"). `CALLOUT_MARKER`(94-97줄)는 `\[!(?P<callout_type>[^\W\d_][\w<MARKS>-]*)\]`다. 실행: `> [!2fa] Two-factor` → `<blockquote><p>[!2fa] Two-factor ...` — 콜아웃이 아니고 raw 마커가 노출된다. `[!_internal]`, `[!my note]`, `[!note.v2]`도 같다. 대조군 `[!정책2]` → `<div class="callout callout-note">`이므로 제약은 첫 글자에만 걸린다. 이건 "자유 텍스트 = enum이 아님"이라는 관대한 독해로 넘길 수 없다 — 이 프로젝트 자신의 주석(callout.py:60-67)이 일부 타입 철자를 거절하는 문자 클래스를 SPEC 위반으로 취급한 전례가 있다. 문자 클래스는 의도적이므로 문서가 틀린 쪽이다. **수정:** callout.py:18-19와 SPEC §5.3.2를 실제 계약으로 고친다 — 타입은 유니코드 글자로 시작해야 하고 단어 문자·결합문자·`-`만 포함할 수 있으며, 그 밖은 콜아웃이 아예 아니다.

#### `wiki_api/templates/wiki.css:53` — 재계산했다고 말하면서 재계산 이전 숫자를 보여준다
53-59줄은 "measured only 2.76:1 (add) / 3.86:1 (del) against that composited tint ... (found auditing this in round 11 against --bg; recomputed in round 12 against the real --bg-raised backdrop, the ratios move slightly but the same conclusion holds)"라고 적는다. 이 파일 자신의 값(4줄 `--bg:#FFFFFF; --bg-raised:#F5F5F5`, 20줄 `--add:#28A745; --del:#D73A49; --add-bg/--del-bg: 0.12 알파`)으로 WCAG 대비를 계산하면 `#F5F5F5` 위에서 **2.55 / 3.56**, `#FFFFFF` 위에서 **2.76 / 3.86**이다 — 인쇄된 숫자는 11차의 `--bg` 값이지 문장이 말하는 재계산 값이 아니다. 다크 블록(121-124줄)은 제대로 됐다(6.85/5.48을 계산해 확인, 초과된 11차 값도 그렇다고 라벨링돼 있다). **수정:** 2.76/3.86을 2.55/3.56으로 바꾸고, 다크 블록의 표현을 본떠 2.76/3.86을 초과된 `--bg` 값으로 이름 붙인다.

#### `wiki_api/templates/wiki.css:46, 51, 154, 242, 370, 495, 590, 603, 697, 713, 745` — Jinja 이식이 지운 파이썬 심볼을 가리키는 주석 11곳
`_render_diff_lines`, `_toc_html`, `page_shell`, `KATEX_HEAD`, `_render_sidebar_tree`, `_GRAPH_SCRIPT`, `def _page_link`, `_meta_text`는 `wiki_api/**/*.py`에서 각각 **0건**이고, `wiki_api/templates.py`는 존재하지 않는다. 각 노트의 내용은 여전히 맞고 참조 대상만 끊겼다. 전부 현재형 포인터로 쓰여 있어 — `_macros.html` 헤더가 같은 이름들을 "previously the ... helpers"로 과거화한 것과 대조적으로 — 의도적 결정이 아니다. **수정:** 각 인용을 오늘 그 동작을 담고 있는 곳으로 돌린다: `_diff_pieces` + history.html, `_sidebar_page_tree`/`_macros.html`의 `sidebar_tree`, templating.py 모듈 docstring, `_toc_items` + view_page.html, `templates/katex_head.html`, `_macros.html`의 `page_link`/`meta_text` 매크로, `templates/js/graph.js`(templating._GRAPH_JS).

#### `wiki_api/templates/js/graph.js:318, 330, 367, 394` (+ `:37`) — 존재하지 않는 세 심볼을 인용한다
`_graph_fallback_list_html`, `_GRAPH_SCRIPT`, `def _page_link`은 `wiki_api/**/*.py`에서 0건이다. 폴백 리스트를 실제로 렌더하는 것은 `_macros.html:101`의 `{% macro graph_fallback(pages, unresolved, tags) %}`(`data-node="page:..."` 문자열은 `_macros.html:135`)이고, 데이터는 `routers/views.py:1165`의 `_graph_fallback_rows`가 공급하며, 링크 텍스트는 `page_link` 매크로가, 이 스크립트 자신은 `templating.py:96`의 `_GRAPH_JS`가 노출한다. 37줄의 `_unresolved_page_href()`도 틀렸다 — `render.py:940`은 밑줄 없는 `unresolved_page_href`이고 같은 파일 339줄은 올바르게 쓴다. **수정:** 318/394줄은 `graph_fallback` 매크로(및 `_graph_fallback_rows`)로, 367줄은 `page_link` 매크로로, 330줄은 이 파일 자신(`templating._GRAPH_JS`)으로 돌리고, 37줄의 앞 밑줄을 뗀다.

#### `wiki_api/templates/_macros.html:6` — "Every macro here is written on a single line"이 두 개에 대해 거짓이다
헤더 6-9줄은 매크로 확장에 f-string 시절에 없던 공백이 섞이지 않도록 전부 한 줄로 쓴다고 적는다. 실제 env로 렌더해보면 version_badge/page_link/meta_text/doc_header/graph_fallback/sidebar_nav/sidebar_tree는 개행 0개인데 `search_form`은 **4개**다 — 소스(34-38줄)가 다섯 줄이고 `{%-`/`-%}` 마커가 전혀 없다. 그리고 이것은 `base.html:47`(모든 화면의 사이트 헤더)과 `search.html:11`에서 줄 중간에 보간된다. `sidebar_tree`(84-98)도 소스가 여러 줄이고 `{%-`/`-%}` 마커 덕에만 접힌다 — 헤더가 서술한 것과 다른 메커니즘이다. **수정:** `search_form`을 한 줄로 접거나 스트리핑 마커를 붙여 불변식을 참으로 만들고, 아니면 헤더를 실제 불변식으로 고친다 — 모든 매크로의 **확장**이 한 줄이며, 소스가 여러 줄인 곳은 스트리핑 마커로 강제한다.

#### `wiki_api/templates/katex_head.html:39` — "guarded with `&&`" — 이 파일에 `&&`가 없다
39-43줄은 `document.getElementById(...)`가 `&&`로 가드된다고 결론짓는데, 그것이 서술하는 핸들러는 57줄의 `onload="var el=document.getElementById('page-content'); if (el) { renderMathInElement(el); }"`다. `grep -c '&&' wiki_api/templates/katex_head.html`은 1 — 그 주석 문장 자신뿐이다. 논증하는 안전 성질은 실제로 성립하며, 이름 붙인 메커니즘만 파일에 없다(이식 산물도 아니다: 이식 전 버전도 같은 `&&` 문장 아래 `if (el) { ... }`였다). **수정:** "guarded with `&&`"를 실제 가드로 바꾼다 — "guarded with an `if (el)` before `renderMathInElement`".

#### `tools/vault-snapshot/snapshot.sh:276` — "Unborn branch" 분기가 unborn 브랜치에 대해 도달 불가다
`current=$(git_v symbolic-ref --quiet --short HEAD 2>/dev/null || echo "")` 다음 `if [ -z "$current" ]`이다. git 2.50.1로 측정: `git init -q -b main` 직후 unborn 저장소에서 `git symbolic-ref --quiet --short HEAD`는 `main`을 출력하고 exit 0이며, `git rev-parse --verify HEAD`는 실패한다. 즉 `current`가 비어 있지 않아 이 분기에 들어가지 않는다. detached HEAD에서는 symbolic-ref가 exit 1/빈 출력이라 `current`가 비고, 그 경우 한 줄 위 `die "vault repo HEAD is detached"`로 잡힌다. 이 블록에 도달할 수 있는 유일한 상태는 손상/부재 HEAD로, 주석이 말하는 것이 아니다. 결과적으로 손으로 초기화한 unborn `main` 볼트는 `snapshot/<hostname>` 대신 `main`에 계속 커밋한다(NOTE 로그는 남으므로 low). **수정:** unborn을 symref 쪽이 아니라 커밋 쪽에서 감지한다 — detached 검사는 `current` 비어 있음으로 유지하고, `current`가 비어 있지 않으면서 `git_v rev-parse --verify HEAD`가 실패할 때 `$branch`를 채택한다.

#### `wiki_api/routers/views.py:7` — 인라인 JS가 "두 곳"이라고 적혀 있고 화면 목록에서 검색이 빠졌다
7-9줄 "This uses inline JavaScript in two places, both kept as real `.js` files under templates/js/"에 이어 편집 화면 Save 버튼과 그래프 화면을 든다. `ls wiki_api/templates/js/` → edit_save.js, graph.js, mermaid_init.js, sidebar.js **넷**이고, templating.py:95-98이 넷 다 읽어 207-210에서 Markup 전역으로 노출하며, 넷 다 이 모듈이 렌더하는 템플릿이 인라인한다(base.html:67의 `{% if sidebar %}...{{ SIDEBAR_JS }}` — 사이드바 있는 모든 화면, 즉 여기 아홉 라우트 전부; view_page.html:58; edit_page.html:60; graph.html:65). 부수 논점도 성립한다: docstring의 "extras" 목록("a tag index, a recent-changes page, and a link-graph view")이 `/search-page`(같은 파일 1085줄에 선언)를 빠뜨린다. AGENTS.md:30이 바로 이 썩음 패턴("this line used to say \"the only four\" and there were six")을 이름 붙였다. **수정:** 숫자와 열거를 성질로 바꾼다 — 인라인 스크립트는 templates/js/ 아래의 `.js` 파일들이고 필요한 템플릿이 인라인한다. extras 목록에는 검색 화면을 넣거나 열거를 없앤다.

---

## 라운드 중에 고친 15건

15건, 5개 커밋. 전부 `fix/audit-round-47`.

| 파일 | 무엇 | 커밋 |
|---|---|---|
| `wiki_api/markup.py` | `_mask_indented_code_blocks`의 블록쿼트 분기가 `prev_blank`/`list_indent`/`indent_unknown`을 재귀 후 리셋 — 리스트 안 인용 뒤의 4스페이스 줄이 코드로 오인돼 실제 위키링크와 `#tag`가 그래프와 `retarget_wikilinks()`에서 삭제됨 | fix(markup): three masking bugs that dropped real links or killed the graph |
| `wiki_api/markup.py` | `_mask_quoted_run` ↔ `_mask_indented_code_blocks` 상호 재귀에 하강 한계가 없어 한 줄의 `>` 마커 ~497개가 600바이트 파일에서 `RecursionError`를 냄 — 32레벨로 제한 | 〃 |
| `wiki_api/markup.py` | `_mask_code_spans`가 반복마다 남은 세그먼트 전체를 재검색 — 80KB 문단 하나에 59초, `_SCAN_RE` 주석이 막으려던 바로 그 형태가 한 층 아래에서 재현. 0.02초 | 〃 |
| `wiki_api/markup.py` | `split_frontmatter`가 `yaml.YAMLError`만 가드했으나 PyYAML composer는 중첩 flow 컬렉션에서 builtin `RecursionError`를 냄 — 600바이트 페이지 하나가 `/graph`와 모든 `/wiki` 뷰를 위키 전역 500으로 | 〃 |
| `wiki_api/storage/local.py` | SimpleRCS의 reverse delta가 `\r`를 표현하지 못함 — CR 든 페이지의 모든 비-HEAD 버전이 조용히 틀린 내용을 반환(맨 CR의 경우 `checkout('1.0')`이 1.1 내용을 줌). 히스토리 진입 시 LF로 접음 | fix(storage,schemas): make history LF-canonical, and close two path guards |
| `wiki_api/storage/local.py` | `_capture_out_of_band_content`가 universal-newline 모드로 읽어 미변환 HEAD와 비교 — CRLF 페이지는 첫 쓰기 이후 매번 없는 사람의 `(external edit)` 버전을 히스토리와 recent-changes에 영구 날조 | 〃 |
| `wiki_api/storage/local.py` | `_locked_for_write_all`이 raw 문자열로 접두사를 중복 제거하는데 `_lock_for`는 NFC로 키를 잡음 — 한 디렉터리의 두 조합형이 `set()`을 통과해 같은 비재진입 락을 한 스레드에서 두 번 취득. 정렬 키도 같은 변환 필요(NFC는 순서 보존이 아니라 동시 move 두 개가 락을 반대 순서로 잡을 수 있었음) | 〃 |
| `wiki_api/storage/local.py`, `wiki_api/schemas.py` | `_normalize_rel_path`가 해석된 identity에 예약 네임스페이스 검사만 재적용 — 제어문자·길이 검사는 리터럴 문자열만 봐서, 탈출하지 않는 내부 심볼릭 링크가 제어문자를 하류 전체로 세탁. SimpleRCS가 히스토리 경로를 리터럴 내용으로 취급해 `.srcs`를 아예 안 만들고 서버 절대경로가 든 ETag를 반환 | 〃 |
| `wiki_api/render.py` | `_SLUG_WIKILINK_RE` — 13차가 죽인 blowup을 못 받은 네 번째 위키링크 정규식. 모든 헤딩과 전사 본문의 헤딩스러운 줄마다 도는데 두 클래스 모두 `[`를 허용해서, `'# ' + '[['*12000` 24KB 페이지가 `GET /wiki/<page>`를 ~10초로, 볼트 전 페이지를 렌더하는 `/orphan-assets`를 요청마다 그만큼 더 비싸게 만듦. 15.2초 → 0.06초 | fix(render): close the heading-path ReDoS, and stop transclusion cutting inside a fence |
| `wiki_api/render.py` | `_extract_section`이 raw 본문을 스캔해 펜스 안의 `# comment`가 헤딩으로 읽힘 — 절을 거기서 잘라내고, 그 절단이 여는 펜스와 닫는 펜스 사이라 조각이 닫히지 않은 펜스를 호스트 문서로 실어 날라 임베드 이후 전부를 삼킴 | 〃 |
| `wiki_api/mcp_server.py` | `update_page`가 `base_version`을 `if_match`로 그대로 넘기는데 RFC 7232 3.1의 `If-Match: *`는 임의의 현재 표현과 일치 — AGENTS.md가 "무조건부 쓰기 없음"을 하드 룰로 만든 바로 그 표면에서 `base_version="*"`가 last-write-wins 덮어쓰기였음 | fix(mcp,snapshot,docker): close an unconditional write, a path leak, and an unpinned worker count |
| `wiki_api/snapshot_status.py` | `read_snapshot_status`가 배너 detail에 `str(exc)`를 넣는데 OSError는 실패한 파일명과 함께 문자열화 — base.html이 그 detail을 모든 페이지에 렌더하므로 상태 파일 하나가 서버 절대 WIKI_ROOT를 모든 독자에게 200으로 노출 | 〃 |
| `Dockerfile` | uvicorn은 `--workers`가 없으면 `$WEB_CONCURRENCY`를 읽음 — "ONE worker, deliberately"가 이미지가 아니라 compose.yaml의 성질이었고, 맨 `docker run -e WEB_CONCURRENCY=4`는 락 없이 한 WIKI_ROOT를 두고 경합하는 네 프로세스를 띄웠음 | 〃 |
| `tests/test_main.py`, `README.md` | `test_every_http_route_is_named_in_the_readme`가 `app.openapi()`를 걸어 `include_in_schema=True`인 라우트만 봄 — 사람이 실제로 브라우징하는 아홉 화면이 가드의 사각지대였고 그중 셋(`/graph-page`, `/recent-changes-page`, `/tags/{tag}`)은 통과하는 내내 미문서화 상태였음. 이제 라우트 테이블을 걷고, 걷기 자체가 라우터에 도달했는지도 단언 | test(main,readme,storage): make two guards check what their names promise |
| `tests/test_local_storage.py` | `test_delete_page_also_rejects_a_srcs_suffixed_segment_preventively`가 `InvalidPagePathError`와 함께 `PageNotFoundError`도 받아들임 — 페이지가 없으니 그건 정확히 예방 검사를 지웠을 때 나오는 것. 테스트가 지키는 검사를 이름 붙이고 그 부재를 받아들이고 있었음 | 〃 |

---

## 기각된 주장

104건 중 **7건이 REFUTED**로 기각됐다. 다음 라운드가 같은 것을 다시 제기하지 않도록 일곱 건 전부와 기각 사유를 남긴다. 기각 사유가 곧 이 저장소의 판정 기준이므로, 새 발견을 올리기 전에 여기부터 읽을 것.

**1. `wiki_api/mcp_server.py:319` — `list_pages`가 "under `prefix`"라면서 맨 `str.startswith`를 쓴다.** 문장 안의 백틱 토큰은 **파라미터 이름**이고 그 이름이 실제로 `prefix`다. `str.startswith`는 접두사 필터의 정의 그 자체이므로, 이름이 이미 의미를 말하고 있는 파라미터에 대한 느슨한 서술이지 동작에 대한 거짓 진술이 아니다. `prefix="docs/"`는 감사자가 원한 폴더 포함 의미를 그대로 준다. — *부정확하지만 거짓은 아님.*

**2. `wiki_api/mcp_server.py:111` — INSTRUCTIONS가 `%%comment%%`와 `==highlight==`를 빠뜨렸다.** 전제는 맞다(둘 다 렌더된다). 그러나 **거짓인 문장이 하나도 없고**, INSTRUCTIONS는 §5.3.2를 열거한다고 주장한 적이 없다. 자체 제목이 선택 기준을 밝힌다 — "Markup conventions (this wiki, not generic Markdown)". `==text==`는 SPEC에서 **Tier 1 GFM 기본**이고, 같은 규칙으로 표·취소선·체크박스·각주도 다 빠져 있다. — *누락은 거짓 주장이 아니다.*

**3. `wiki_api/routers/views.py:494` — `sidebar=` 생략 사유가 거짓이다(`_sidebar_model()`은 그 예외를 못 낸다).** 전제는 맞으나 **주석은 `_sidebar_model`이 raise한다고 말하지 않는다.** "would raise"의 주어는 `list_page_paths()`이고, 그것은 실제로 다시 raise한다. 생략의 근거는 뒷절인 `error_response()`의 degrade 경로다. — *감사자가 주어를 잘못 읽음.*

**4. `wiki_api/config.py:324` — "MCP 표면은 전제조건 없이 쓸 수 없다"인데 `move_page`의 `base_version`은 선택이다.** 문장은 `require_write_preconditions`의 독스트링 안에 있고, 그 스코프는 첫 줄이 정한다 — "Reject an unconditional PUT/DELETE that would destroy an existing page". 그 안에서는 참이다. `move_page`가 스코프 밖인 것은 `routers/pages.py:399-406`에 **명시적으로 문서화된 결정**이다. — *스코프를 무시한 인용.*

**5. `wiki_api/storage/local.py:5556` — "실제로 읽을 수 있었던 경로로 만든 인덱스"가 두 메서드 모두에서 거짓이다.** 읽기 불가 페이지가 `None`으로 남는다는 지적은 맞다. 그러나 각 문장이 제자리에서 자기 의미를 설명한다 — `get_link_graph` 쪽은 "...a page removed anywhere in this window is simply never added"로 이어져 **필터가 삭제이지 가독성이 아님**을 밝히고, 두 메서드 모두 바로 다음 문단 15~20줄이 "읽기 불가하지만 존재하는 페이지는 인덱스에 남아야 한다"를 명시한다. "readable"은 그 축약어다. — *한 단어를 문맥에서 떼어낸 독해.*

**6. `docs/SPEC.md:500` — §5.3.2가 아직 "임베드는 링크만 렌더한다"고 말한다.** 문단은 실재하고 코드는 트랜스클루드한다. 그러나 **번복이 문서화돼 있다** — 14줄 뒤 §5.3.5(:514)의 첫 본문 줄이 굵은 글씨로 대체 대상을 그대로 지목한다: "**§5.3.2 Tier 2의 \"임베드는 재귀 렌더하지 않고 링크만 렌더한다\"를 대체한다.**" §5.3.5가 §5.3.4·§5.3.3보다 앞에 번호 역순으로 놓인 것도 바로 그 문단 뒤에 붙이려는 의도다. — *번복 표기를 못 보고 제기.*

**7. `tests/test_local_storage.py:5594` — "히스토리 트리가 불량해도 `list_asset_paths`는 답한다"가 거짓이다.** 보고된 **동작 자체는 실재한다**(재현됨). 그러나 독스트링이 말하는 "the one deliberate difference"는 문자 그대로 하나이고 실제로 하나다 — `check_history=True` vs `False`. "usable"은 이 저장소에서 `_check_history_dir_is_usable()`을 가리키는 전문 용어다. **다만 그 동작 결함 자체는 §A의 `local.py:3562`(볼트 walk가 `.srcs`로 내려간다)로 UPHELD돼 있다** — 같은 사실이 테스트 독스트링 탓이 아니라 walk 탓으로 올라간 것이다. — *증상은 진짜, 지목한 원인이 틀림.*

이와 별개로, UPHELD 항목 안에서 **함께 기각된 부분 주장 셋**을 남긴다. 이 셋은 내가 직접 확인했고, 각각 "언뜻 같은 문단에 있으니 같이 틀렸겠지"라는 추론이 실패하는 지점이다.

**1. `wiki_api/render.py:1113-1116`의 "keeping one behaviour for both forms"는 틀리지 않았다.** 같은 주석 블록의 §5.1 인용과 순환 탐지 근거는 둘 다 틀렸지만(위 §C 참고), 이 문장은 **두 인라인 형태** — 같은 노트 `![[#Heading]]`과 교차 노트 `![[Note]]` — 에 스코프된 것이고 둘 다 실제로 라벨 링크로 남는다. 실행 확인: `see ![[#Sec]] here` → `<span class="wiki-embed-note">`, `see ![[Target]] here` → 동일. 이 문장은 건드리지 말 것.

**2. `wiki_api/main.py:73`의 origin 문제에 설정상 우회로가 **있다**.** "어떤 설정으로도 통과시킬 수 없다"는 형태로 제기하면 틀린다. `_validate_origin`은 raw Origin 문자열을 정확 비교하므로 `WIKI_MCP_ALLOWED_HOSTS=test,http://test`처럼 scheme까지 넣으면 그 origin은 통과한다(여전히 목록에 없는 https 형태만 403). 우회로가 문서화돼 있지 않다는 것이 결함이지, 불가능하다는 것이 결함이 아니다.

**3. `compose.yaml:70` / `README.md:130`의 "양쪽 절이 모두 거짓"은 과하다.** 앱은 **진짜로** 사용 불가능한 root에 대해 fail-fast한다 — 파일 모양, 끊긴 심볼릭 링크, 쓰기/traverse 불가. 거짓인 것은 그 문장이 정당화하려는 바로 그 케이스(존재하지 않는 root)뿐이다. 수정 문구를 쓸 때 fail-fast 자체를 없다고 적으면 새 거짓 주장을 만든다.

---

## 이 라운드가 확인하지 못한 것

**재현하지 못하고 소스 독해에만 기댄 것.** `wiki_api/main.py:73`의 403은 실제 MCP 요청을 보내 확인하지 않았다 — SDK의 `_validate_origin`(mcp/server/transport_security.py:65-85)을 읽고 맨 host 값이 `scheme://host[:port]`와 두 분기 어느 쪽으로도 일치할 수 없다는 것만 확인했다. 마찬가지로 `templating.py:193`/`graph.js:27`의 `%2F` 건은 실제 uvicorn 서버를 띄우지 않고 `h11_impl.py:202`의 `unquote(raw_path...)`를 읽어 판단했다. 두 건 다 결론은 소스에서 직접 따라 나오지만, 실측은 아니다.

**Docker 쪽 절반.** `compose.yaml:70` 항목에서 내가 직접 검증한 것은 앱 쪽 — 존재하지 않는 `WIKI_ROOT`로 기동이 성공하고 `/health` 200, `/pages` `[]`를 낸다는 것 — 이다. "Docker 데몬이 없는 bind mount 소스 디렉터리를 비어 있는 상태로 자동 생성한다"는 절반은 이 세션에서 컨테이너를 띄워 확인하지 않았다. 문구를 고칠 때 이 절반은 별도로 확인할 것.

**동작 수정 중 두 건은 소스 독해에 기대 고쳤다.** 위 두 문단의 `main.py` origin 건과 `%2F` 건은 수정 후에도 실제 MCP 클라이언트/uvicorn을 띄워 확인하지 않았다. 회귀 테스트는 붙었지만(`test_naming_allowed_hosts_does_not_reject_every_request`) TestClient 경유이므로, 실제 배포에서 한 번 확인할 가치가 있다.

**의존성 하한을 올렸다.** `pyproject.toml`의 `mistune>=3.0` → `>=3.3`. 이 앱은 private API 두 개(`mistune.inline_parser`, `list_parser._get_list_break_rules`)를 부르고 lock은 3.3.4를 고정하고 있으므로 보수적인 방향의 변경이지만, 3.0~3.2에서 실제로 깨지는지를 그 버전을 설치해 확인하지는 않았다.

**재현율이 높다는 사실 자체를 경계할 것.** 145건 중 기각은 7건(5%)뿐이다. 이것은 스윕 에이전트가 유난히 정확했다는 뜻일 수도 있고, 세 검증 단계가 모두 같은 방향으로 관대했다는 뜻일 수도 있다 — 이 라운드의 데이터만으로는 둘을 가를 수 없다. 가를 수 있는 유일한 증거는 회귀 테스트이고, 그것을 단 것은 41건뿐이다. 나머지 91건(주석·문서 정정)은 "코드를 읽고 문장이 틀렸다고 판단했다"에 머문다.

**커버되지 않은 표면.** 47차는 24개 유닛을 훑었고 그것이 코드베이스 전부는 아니다. 이 보고서는 그 24개에서 나온 것만 담는다. 특히 `wiki_api/storage/local.py`(6599줄)는 이번에 열 건이 나왔지만 파일 크기 대비 전수라고 부를 수 없다.

**결론이 서지 않은 것 하나.** `wiki_api/storage/base.py:505`(`AmbiguousTargetReport`가 `frozen=True` 없이 `eq=False`)는 원 의도가 `frozen=True, eq=False`(형제들과 동일)였는지, 아니면 "리스트 필드가 있으니 값 의미론을 만들지 말자"는 느슨한 의미의 "same reason"이었는지 코드만으로는 정할 수 없다. 인용된 **메커니즘**이 성립하지 않는다는 것만 확실하다. 어느 쪽으로 고칠지는 이 클래스를 쓴 사람의 판단이 필요하다.

**알려진 불안정 테스트 — 그대로 두기로 결정됨.** `tests/test_markup.py`에는 `assert elapsed < 3.0` 형태의 성능 상한이 다수 있다(146, 171, 722, 823, 913, 983, 1068, 1142, 1211, 1283, 1376, 1463, 1691, 1699, 1773, 1903, 1911, 1984, 1992 …). 조용한 머신에서 0.86초로 측정되지만 부하 상태에서 3.20초가 나온 적이 있다 — 즉 이 상한들은 회귀 없이도 실패할 수 있다. 사용자가 이대로 두기로 결정했다. 이 테스트들이 빨간색이면 **먼저 머신 부하를 의심하고**, 회귀로 단정하기 전에 조용한 상태에서 재실행할 것. 상한 자체를 조이거나 느슨하게 하는 변경은 이 결정을 뒤집는 것이므로 별도 합의가 필요하다.