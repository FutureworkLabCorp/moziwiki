# linkBrain-server 위키 임포터

[linkBrain-server](https://github.com/FutureworkLabCorp/linkBrain-server)의 아키텍처 문서(GitHub Wiki, 106편)를 이 위키로 가져오는 일회성 도구.

**위키 엔진 코드가 아니다.** `wiki_api/`는 범용 위키이고, 이 디렉토리는 특정 프로젝트 문서를 옮기기 위한 변환기다. 위키 기능을 고칠 때 여기를 볼 일은 없다.

## 원본은 별도 저장소다

linkBrain-server 코드 저장소에는 아키텍처 문서가 없다. GitHub Wiki가 그 자체로 별개의 git 저장소이고, 코드 저장소의 `AGENTS.md`가 그쪽을 가리킨다.

```bash
git clone git@github.com:FutureworkLabCorp/linkBrain-server.wiki.git
```

## 실행

```bash
# 0) 무엇이 깨질지 먼저 본다 (선택이지만 권장)
uv run python tools/import-linkbrain-wiki/analyze_links.py <위키_체크아웃>

# 1) 변환 — 원본은 건드리지 않고 출력 디렉토리에 쓴다
uv run python tools/import-linkbrain-wiki/convert_wiki.py <위키_체크아웃> /tmp/converted

# 2) 적재 — 실행 중인 위키에 PUT (히스토리가 남는다)
WIKI_ROOT=./wiki_data uv run python -m uvicorn wiki_api.main:app &
uv run python tools/import-linkbrain-wiki/load_wiki.py /tmp/converted

# 3) 검증 — 위키 자신의 링크 그래프로 확인한다
curl -s localhost:8000/graph | python -c "import json,sys; g=json.load(sys.stdin); print(len(g['nodes']),'pages',len(g['edges']),'links',len(g['unresolved']),'unresolved')"
```

변환은 멱등하다. 원본이 갱신되면 그냥 다시 돌리면 된다 — 같은 입력이면 바이트 단위로 같은 결과가 나온다.

## 왜 그냥 복사하면 안 되는가

**GitHub Wiki는 페이지명에서 `-`와 공백을 같은 문자로 취급한다.** `[[System Overview]]`와 `[[System-Overview]]`가 같은 파일을 열고, 원저자들은 두 표기를 섞어 썼다. 이 위키(및 Obsidian)는 **파일명 정확 매칭**이라, 그대로 넣으면 링크 550개가 조용히 빨간 링크가 된다. 파일명은 페이지의 정체성이라 그대로 두고 링크 표기만 고친다.

## 변환 규칙

1패스 (파일별):

- 위키링크 표기를 실제 파일명으로 정규화
- 마크다운 상대링크 → 위키링크. **단, 실제 페이지로 해석될 때만** — 본문에 `[a-z0-9](-?[a-z0-9])` 같은 정규식 조각이 링크와 똑같이 생겨서 그대로 변환하면 망가진다
- 배너 blockquote → 콜아웃. 명시적으로 인식한 패턴만(`**Tier: Decision.**`, `Current-system page.`, `⚠️` 등). 나머지 ~170개는 일반 강조라 그대로 둔다. 변환은 가산적이라 원문 줄은 전부 보존된다
- 프론트매터(title/lang/source/aliases) + 인라인 태그 줄. 태그는 Home.md의 목차 표를 파싱해 **저자들이 실제로 분류한 섹션**을 쓴다. 인라인 줄은 **렌더된 페이지에서 태그를 보이고 눌리게** 하는 쪽이지 태그 인덱스를 먹이는 쪽이 아니다 — `markup.extract_tags()`가 프론트매터 `tags:`를 본문 스캔과 합치므로 둘 중 하나만 있어도 색인은 된다(변환기 주석은 라운드 51까지 그 반대로 적혀 있었다)
- `aliases:`는 소스가 실제로 쓴 표기만 수집한다 (하이픈을 기계적으로 공백으로 바꾸지 않는다)

2패스 (전체 코퍼스가 필요한 것):

- 산문의 `§N`·`Dn` 참조 → `[[Page#Heading]]` / `[[#Heading]]` 앵커 링크
- Decision 배너 18개를 기본 접힘(`[!abstract]-`)으로
- Home.md의 `(*미작성*)` 항목 → 실제 위키링크 (빨간 링크 = 생성 진입점)

## 앵커 결합 규칙을 좁게 잡은 이유

**"가장 가까운 앞 링크에 붙인다"는 틀린다.** 코퍼스에 이런 문장이 실재한다:

> `` `Decision-Tenancy-Design`은 이미 **이 페이지** §3②를 인용한다 ``

여기 §3②는 앞에 있는 페이지가 아니라 *이 페이지*를 가리킨다. 느슨한 규칙이면 독자를 엉뚱한 문서로 보낸다. 그래서 세 형태만 변환한다:

1. 링크 바로 뒤 (≤4자, 사이에 공백/조사만)
2. 요약줄 — `- [[Page]] — D3(...)·D4(...)` 처럼 링크로 시작하고 링크가 하나뿐인 목록/표 행
3. 자기참조 — 라인에 앞선 링크가 **아예 없고**, 현재 페이지가 그 번호 헤딩을 **실제로 소유**할 때

**빠뜨린 변환은 원문 그대로 남지만, 잘못된 변환은 거짓말하는 링크다.** 모호하면 안 건드린다. 실제로 71개를 그렇게 남겼다.

여기에 더해 **아예 후보가 아닌 두 자리**가 있다. 세 규칙 모두 "참조 앞에 뭐가 있나"만 묻는데, 무언가의 *안에* 있는 참조는 앞에 아무것도 없다:

- **코드** — 펜스 블록과 백틱 스팬. 렌더러가 코드로 다루는 것을 변환기가 산문으로 다루면 안 된다(`markup._mask_code()`가 엔진 쪽에 있는 것과 같은 이유). 이걸 안 지켜서 ```mermaid 다이어그램 안의 `§4`가 `[[#4. …|§4]]`로 바뀌어 **노드 라벨에 위키링크 문법이 그대로 보이는** 페이지가 7편 나왔다.

  **그 수정은 2패스에만 들어갔고, 1패스에는 같은 모양이 둘 더 있었다 (라운드 51 실측).** `H1_RE`가 ```sh 펜스 안의 `# Deploy the thing` 주석을 페이지 H1으로 잡아 **프론트매터 `title:`을 코드 주석에서 가져오고 태그 줄을 셸 스크립트 한가운데에 끼워 넣었고**(H1이 없는 페이지는 GitHub Wiki에서 정상이다 — 제목이 파일명이니까), `build_heading_index()`는 ```markdown 펜스 안에 예시로 적힌 `## 4. …`를 색인에 넣어 규칙 3의 "이 페이지가 그 번호의 헤딩을 실제로 갖고 있는가" 가드를 통과시켰다 — 렌더러가 id를 만들지 않는 헤딩이라 **아무 데도 안 가는 앵커**가 산문에 박혔다. 지금은 모든 패스가 `_fenced_line_flags()` 하나를 공유한다. "코드가 어디인가"를 패스마다 따로 알고 있던 것이 첫 수정에서 둘째가 살아남은 이유다.
- **이미 있는 위키링크 안** — `[[Other-Page|D10]]`의 별칭, `[[D10-Something]]`의 스템(`-`가 단어 경계라 `\bD[0-9]+\b`가 걸린다). 앞에서 *끝난* 링크가 없으니 규칙 3이 발동해 링크 안에 링크를 겹쳐 넣는다(`[[Other-Page|[[#D10. …|D10]]]]`). mistune이 안쪽 대괄호를 먼저 잡아 바깥 링크가 부서진다.

## 알려진 격차

**이미 적재된 출력에 위 코드-펜스 버그의 흔적이 남아 있다.** 변환기는 고쳤지만 `wiki_data/linkbrain/`의 7편(`ACL-and-RBAC`, `LLM-Routing-and-Onprem`, `OCR-Review-Queue-and-Reindex`, `Project-Goal`과 각각의 `-en` 중 셋)에는 mermaid 펜스 안에 주입된 앵커 링크가 **13개**(실측) 남아 있다. 렌더는 되지만 다이어그램 노드 라벨에 `[[#…|§3]]` 문법이 그대로 보인다. 원본 체크아웃으로 위 3단계를 다시 돌리면 사라진다 — 변환은 멱등하고, 그게 재변환이 값싼 이유다.

하나 있던 항목은 닫혔다:

~~프론트매터 `aliases:`가 이 위키의 링크 해석에 쓰이지 않는다.~~ → **해결(2026-08-14, `docs/SPEC.md` §8).** `resolve_target_path()`가 파일명 → 경로 접미사 → `aliases:` 지연 폴백 순으로 해석하고, 페이지 렌더(`routers/views.py`)·`GET /pages/{path}`의 `links`·`check_links`가 모두 그 인덱스를 넘긴다. 실측: `[[System Overview]]`는 인덱스 없이는 `None`, 넘기면 `System-Overview.md`로 해석된다.

그래서 `collect_aliases()`가 쓰는 `aliases:` 블록은 **Obsidian 전용 장식이 아니라 이 위키에서도 링크 해석에 쓰인다.** 재임포트하면서 지우면 원저자 표기(`[[System Overview]]`)로 쓴 링크가 빨간 링크로 돌아간다. (감사 47라운드에서 이 문단이 아직 '쓰이지 않는다 / 미착수'라고 적혀 있는 것을 잡았다.)
