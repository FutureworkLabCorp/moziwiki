# SimpleRCS Wiki

파일시스템 기반 Obsidian 스타일 위키. 버전 관리를 별도 DB나 로그 포맷 없이 [SimpleRCS](https://github.com/FutureworkLabCorp/SimpleRCS)(리버스-델타 버전관리 라이브러리) 하나로 해결한다 — 페이지 히스토리도, 위키 전역 "최근 변경"도, 전부 SimpleRCS의 `commit`/`log`/`diff`를 그대로 재사용.

원래 [FutureworkLabCorp/SimpleRCS](https://github.com/FutureworkLabCorp/SimpleRCS)의 `poc/gpc-188-wiki-api` 브랜치에서 GPC-188 POC로 시작해서, 위키 자체가 완성된 뒤 독립 프로젝트로 분리됨(커밋 히스토리는 그대로 가져옴 — `git log` 참고). SimpleRCS는 이제 git 의존성으로 참조만 한다.

## 핵심 원칙

1. **버전관리는 SimpleRCS만 쓴다.** 별도 DB/로그 포맷을 새로 들여오지 않는다.
2. **최대한 가볍게.** 빌드 스텝 없음, JS 프레임워크 없음, 별도 DB/캐시 서버 없음. 서버 렌더 HTML + 바닐라 JS(에디터 저장 버튼)뿐 — 예외는 자체 서빙(`wiki_api/static/vendor/`)하는 JS 라이브러리 둘뿐이다: 그래프 뷰의 Cytoscape.js(근거는 스펙 문서 §4.4 "결정 변경")와 다이어그램 렌더링의 mermaid(§5.3.3). 둘 다 CDN이 아니라 self-host라 "외부 서비스 없음" 원칙은 유지된다.

   HTML은 Jinja2 템플릿(`wiki_api/templates/`)으로 렌더한다. 원래는 f-string이었는데, 문제는 장황함이 아니라 **기본값**이었다 — f-string 보간은 그 자리에서 `html.escape()`를 부르는 걸 잊는 순간 조용히 XSS가 되고, 이 프로젝트는 실제로 그 버그를 한 번 낸 적이 있다(`templating.json_for_script` docstring 참고). Jinja2는 기본이 이스케이프고, 진짜 raw HTML이 필요한 자리(서버가 렌더한 마크다운, 자체 서빙 그래프 스크립트)는 명시적으로 표시해야 한다 — 리뷰가 봐야 할 곳이 정확히 그 자리다. 빌드 스텝도, JS 프레임워크도, 런타임 서비스도 늘지 않는다. 자세한 근거는 스펙 문서 §5.3.1 "결정 변경" 참고.

자세한 설계 근거는 [`docs/SPEC.md`](docs/SPEC.md) 참고.

## 기능

- 페이지 CRUD, 버전 히스토리, 버전 간 diff — 전부 SimpleRCS 위에서
- 옵시디언 마크다운: `[[위키링크]]`, `[[페이지#헤딩]]`, `[[#헤딩]]`(같은 문서), `![[임베드]]`(실제 트랜스클루전), `#태그`, `%%코멘트%%`, YAML 프론트매터, `> [!type]` 콜아웃(`-`로 기본 접힘), `^블록참조`, 인라인/블록 수식(KaTeX), ` ```mermaid ` 다이어그램
- 백링크, 최근 변경, 태그 인덱스, 링크 그래프 뷰 — 전부 인덱스 없이 온더플라이로 계산 (설계 근거는 스펙 문서 §4 참고)
- 서버렌더 HTML UI: 페이지 목록/보기/편집/히스토리+diff/그래프

## 로컬에서 띄우기

```bash
uv sync
WIKI_ROOT=./wiki_data uv run python -m uvicorn wiki_api.main:app --reload
# http://localhost:8000/wiki
```

## 테스트

```bash
uv run pytest tests/ -v
uv run ruff check .
uv run ruff format --check .
```

## 아키텍처 한눈에

```
wiki_api/
  main.py                  # FastAPI 앱 엔트리포인트 — get_settings() 즉시 호출(WIKI_* 설정 오류를 기동 시점에 fail-fast)
  config.py                 # Settings(WIKI_* 환경변수) — root/history_dirname 검증
  dependencies.py            # get_storage/get_author 등 FastAPI 의존성
  errors.py                   # 스토리지 계층 예외 → HTTP 응답 매핑 (한 곳에 집중)
  converters.py                # 커스텀 Starlette path 컨버터(버전 문자열 등)
  schemas.py                    # Pydantic 요청/응답 모델
  markup.py                      # 프론트매터/위키링크/태그 추출 — 순수 함수, mistune 비의존
  render.py                       # mistune 파이프라인 조립 (위키링크/태그/콜아웃/블록참조/수식 플러그인)
  callout.py, blockref.py          # 옵시디언 콜아웃 / 블록 참조 — mistune 커스텀 그래머 플러그인
  templating.py                     # Jinja2 환경 + 필터/전역 (autoescape=on, StrictUndefined)
  templates/                         # Jinja2 템플릿 — 화면당 1개 + base.html/_macros.html
    wiki.css                          # 전체 스타일시트 (base.html이 <style>로 인라인)
    js/edit_save.js, js/graph.js,      # 인라인 <script> 본문 — 보간 없는 순수 JS
      js/mermaid_init.js
  storage/
    base.py                          # WikiStorage 추상 인터페이스
    local.py                          # SimpleRCS 기반 로컬 파일시스템 구현
    exceptions.py                      # 스토리지 계층 예외 타입 (웹 프레임워크 비의존 — errors.py가 매핑)
  routers/
    pages.py                            # JSON API (/pages)
    wiki.py                              # 위키 전역 JSON (/recent-changes, /graph)
    views.py                              # 서버렌더 HTML 뷰 (/wiki/*)
    assets.py                              # /assets/* — WIKI_ROOT 아래 위키 임베드 이미지 서빙
  static/vendor/
    cytoscape.min.js                        # 그래프 뷰용, self-host (main.py가 /static에 마운트)
    mermaid.min.js                           # ```mermaid 다이어그램용, self-host — 3.5MB라 다이어그램 있는 페이지에서만 로드
```

`tools/import-linkbrain-wiki/`는 위키 엔진이 아니라 linkBrain-server의 GitHub Wiki를 이 위키로 옮기는 일회성 변환기다 — 그 디렉토리의 README 참고.

`wiki_api/storage/local.py`가 SimpleRCS를 참조하는 유일한 지점 — `from simple_rcs.simple_rcs import SimpleRCS` 한 줄. 이 결합이 최소한이라 원래 저장소에서 분리하기 쉬웠고, 나중에 Linkbrain-server가 이 위키를 통합할 때도 같은 방식(git 의존성)으로 붙이면 된다.

## 저장소 레이아웃 (`WIKI_ROOT`)

`LocalFileStorage`(`wiki_api/storage/local.py`)는 페이지 본문과 버전 히스토리를 분리된 트리로 관리한다(GPC-185 — tentative):

```
<root>/foo/bar.md                          # 라이브 페이지 본문 — 평범한 파일
<root>/<history_dirname>/foo/bar.md.srcs   # 해당 페이지의 SimpleRCS 히스토리
```

히스토리 트리는 페이지 트리를 숨김 디렉토리(기본값 `.srcs`) 하나 아래 그대로 미러링한다 — 페이지 파일 옆에 `bar.md.srcs`를 나란히 두는 co-located 방식 대신 이렇게 분리해 둔 이유는, `root`를 `.md` 파일만 있는 깨끗한 디렉토리로 유지해서 에디터로 직접 열거나 Dropbox/JuiceFS 같은 동기화 도구로 다루기 쉽게 하기 위함이다. 아직 팀과 확정된 결정은 아니다(GPC-185).

## 라이선스

Apache 2.0 ([`LICENSE`](LICENSE)) — 의존하는 SimpleRCS와 동일.
