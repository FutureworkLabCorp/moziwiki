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
- 프론트매터(title/lang/source/aliases) + 인라인 태그 줄. 태그는 Home.md의 목차 표를 파싱해 **저자들이 실제로 분류한 섹션**을 쓴다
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

## 알려진 격차

지금 남은 것은 없다. 하나 있던 항목은 닫혔다:

~~프론트매터 `aliases:`가 이 위키의 링크 해석에 쓰이지 않는다.~~ → **해결(2026-08-14, `docs/SPEC.md` §8).** `resolve_target_path()`가 파일명 → 경로 접미사 → `aliases:` 지연 폴백 순으로 해석하고, 페이지 렌더(`routers/views.py`)·`GET /pages/{path}`의 `links`·`check_links`가 모두 그 인덱스를 넘긴다. 실측: `[[System Overview]]`는 인덱스 없이는 `None`, 넘기면 `System-Overview.md`로 해석된다.

그래서 `collect_aliases()`가 쓰는 `aliases:` 블록은 **Obsidian 전용 장식이 아니라 이 위키에서도 링크 해석에 쓰인다.** 재임포트하면서 지우면 원저자 표기(`[[System Overview]]`)로 쓴 링크가 빨간 링크로 돌아간다. (감사 47라운드에서 이 문단이 아직 '쓰이지 않는다 / 미착수'라고 적혀 있는 것을 잡았다.)
