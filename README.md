# MoziWiki

마크다운 파일이 든 폴더를 그대로 여는 위키다. 문서는 평범한 파일로 남고, DB는 없다. GitHub 위키와 옵시디언의 문법을 읽는다.

이력은 **git, RCS, [SimpleRCS](https://github.com/wkpark/SimpleRCS) 가운데 하나**로 남긴다. RCS 엔진은 둘이다. `rcs`는 [모니위키](https://github.com/wkpark/moniwiki)처럼 GNU RCS 명령을 쓰고, `rcslite`는 따로 설치할 것이 없다.

## 내력과 이름

mingi가 [SimpleRCS](https://github.com/wkpark/SimpleRCS)를 가지고 만든 위키에서 시작했다. 위키가 완성된 뒤 커밋 이력과 함께 이 저장소로 나왔고, 이름은 그 뒤에 `simplercs-wiki`에서 지금의 것으로 바꿨다.

`moziwiki`는 모니위키(MoniWiki)의 이름을 빌려, 우리말 "모지?"에서 따왔다. `moni`의 N을 옆으로 눕히면 Z가 되기도 한다.

## 핵심 원칙

1. **이력은 git, RCS, SimpleRCS 중 하나로만 남긴다.** `WIKI_ENGINE`으로 고르고, 정하지 않으면 폴더에 이미 있는 것을 따른다([이력 저장 방식](https://github.com/FutureworkLabCorp/moziwiki/wiki/History-Engines)). 별도 DB나 로그 포맷을 새로 들여오지 않는다.
2. **최대한 가볍게.** 빌드 스텝 없음, JS 프레임워크 없음, 별도 DB/캐시 서버 없음. 서버 렌더 HTML + 바닐라 JS(에디터 저장 버튼)뿐 — 예외는 JS 라이브러리 셋이다: 그래프 뷰의 Cytoscape.js(근거는 스펙 문서 §4.4 "결정 변경")와 다이어그램 렌더링의 mermaid(§5.3.3)는 CDN이 아니라 자체 서빙하고(`moziwiki/static/vendor/`), 수식 렌더링의 KaTeX(§5.3.2 Tier 3)는 CDN에서 받아온다.

   그래서 "외부 서비스 없음"은 정확히는 **서버 프로세스**의 성질이다 — 서버는 외부에 아무 요청도 하지 않는다. KaTeX 하나가 의도적 예외로, 수식이 있는 페이지를 열 때 **뷰어의 브라우저**가 버전 고정 + SRI 해시가 박힌 태그로 cdn.jsdelivr.net에서 스크립트를 받는다(`moziwiki/templates/katex_head.html`). 수식이 없는 페이지는 요청 자체가 안 나가지만, 이그레스가 막힌 망에 배포하면 수식만 스타일 없이 보인다 — 스펙 문서 §6이 기록한 그 예외다.

   HTML은 Jinja2 템플릿(`moziwiki/templates/`)으로 렌더한다. 원래는 f-string이었는데, 문제는 장황함이 아니라 **기본값**이었다 — f-string 보간은 그 자리에서 `html.escape()`를 부르는 걸 잊는 순간 조용히 XSS가 되고, 이 프로젝트는 실제로 그 버그를 한 번 낸 적이 있다(`templating.json_for_script` docstring 참고). Jinja2는 기본이 이스케이프고, 진짜 raw HTML이 필요한 자리(서버가 렌더한 마크다운, 자체 서빙 그래프 스크립트)는 명시적으로 표시해야 한다 — 리뷰가 봐야 할 곳이 정확히 그 자리다. 빌드 스텝도, JS 프레임워크도, 런타임 서비스도 늘지 않는다. 자세한 근거는 스펙 문서 §5.3.1 "결정 변경" 참고.

자세한 설계 근거는 [`docs/SPEC.md`](docs/SPEC.md) 참고.

## 기능

- 페이지 CRUD, 버전 히스토리, 버전 간 diff, **옛 버전으로 되돌리기**(버전 화면의 "이 버전으로 편집" — 옛 내용이 든 편집기가 열리고, 저장하면 **새 버전으로 덧붙는다**. 히스토리는 지워지지도 다시 쓰이지도 않는다)
- **이력 저장 방식 네 가지** — `git`, `rcs`, `rcslite`, `srcs`. 같은 화면과 API로 쓴다([이력 저장 방식](https://github.com/FutureworkLabCorp/moziwiki/wiki/History-Engines))
- **GitHub Wiki 저장소를 변환 없이 그대로 연다** — `[글자](페이지)`, `[글자](페이지#헤딩)`, `[[글자|페이지]]`, `-`와 공백을 같게 보는 페이지명, `![그림](images/x.png)`, 칸 수가 어긋난 표 (스펙 문서 §4.14)
- 옵시디언 마크다운: `[[위키링크]]`(프론트매터 `aliases:`로 선언한 별칭으로도 해석 — 스펙 문서 §8), `[[페이지#헤딩]]`, `[[#헤딩]]`(같은 문서), `![[임베드]]`(실제 트랜스클루전), `#태그`, `%%코멘트%%`, `<!-- 주석 -->`, YAML 프론트매터, `> [!type]` 콜아웃(`-`로 기본 접힘), `^블록참조`, 인라인/블록 수식(KaTeX), ` ```mermaid ` 다이어그램
- **매크로와 플러그인** — `<<TitleIndex()>>`(첫 글자별 문서 목록), `<<RecentChanges(10)>>` 등. 파이썬 파일 하나로 직접 만들 수 있다([플러그인](https://github.com/FutureworkLabCorp/moziwiki/wiki/Plugins))
- 첨부: `![[diagram.png]]` 임베드(이미지·PDF·비디오·오디오), 그리고 **`![[report.xlsx]]` / `![[report.docx]]`는 클릭하면 파일 내용을 보여주는 다이얼로그가 열린다** — 다운로드 버튼과 함께. 미리보기는 서버가 표준 라이브러리만으로 읽고(`moziwiki/office.py`, 새 의존성 0개) 무엇이 빠졌는지 스스로 말한다. 못 읽는 파일이어도 다운로드는 언제나 된다 (스펙 문서 §4.10 D5 개정)
- 백링크, 최근 변경, 태그 인덱스, 링크 그래프 뷰, **전문 검색** — 전부 인덱스 없이 온더플라이로 계산 (설계 근거는 스펙 문서 §4 참고)
- **첨부 업로드** — 편집 화면에 파일을 **드래그**하거나 **붙여넣거나**(스크린샷) 📎 버튼으로 고르면 `attachments/`에 저장되고 `![[이름]]`이 커서 자리에 들어간다. **절대 덮어쓰지 않는다** — 첨부는 버전관리 대상이 아니라(스펙 문서 §4.10 D10) 덮어쓰기가 곧 파괴이므로, 이름이 겹치면 `report-1.xlsx`로 저장하고 그렇게 알려준다. 허용 확장자는 서빙 허용목록과 같은 목록이고 상한은 25MB. **인증이 없는 배포에서는 `WIKI_ALLOW_UPLOAD=false`로 끈다** (스펙 문서 §4.10 D11 뒤집음)
- **마크다운 에디터** — 서식 툴바(굵게/기울임/헤딩/목록/표/콜아웃), 단축키(`Ctrl+B/I/K/S`), 목록 자동 이어쓰기, `[[` 입력 시 실제 페이지·첨부 이름 자동완성, 그리고 **좌우 분할 실시간 미리보기**. 미리보기는 `POST /preview`가 **이 앱 자신의 렌더러**로 그린다 — 브라우저 쪽 마크다운 라이브러리는 이 Vault의 위키링크·트랜스클루전·콜아웃·블록참조·태그를 하나도 모르므로, 저장할 문서와 다른 것을 보여주게 된다. textarea는 그대로 두고 그 위에 얹었다(빌드 스텝·JS 프레임워크 0개, 스펙 문서 §5.3 결정 변경)
- **편집 화면이 누가 쓰는지 묻는다** — 툴바에 이름 칸 하나. 비워두면 기본 사용자(`WIKI_DEFAULT_AUTHOR`, 기본값 `anonymous`)로 남고(막지 않는다), 브라우저는 마지막에 쓴 이름을 기억해 **칸에 미리 채우지만 요청에 몰래 붙이지는 않는다** — 안 했을 수도 있는 편집에 사람 이름을 붙이지 않는다는 게 `(external edit)` 캡처와 같은 규칙이다(스펙 문서 §4.5). 자기신고이고 인증이 아니다(GPC-188).
- **저장 전 링크 검사** — 편집기가 저장 직전에 `POST /check-links`로 해석 안 되는 `[[링크]]`를 확인하고 경고한다(막지는 않음)
- **이름 변경/이동에 히스토리가 따라온다** — `POST /pages/{path}/move`. 옛 경로엔 `[moved to ...]` 툼스톤이 남고, `rewrite_links`로 `[[링크]]`까지 같이 옮길 수 있다 ([문서 옮기기](https://github.com/FutureworkLabCorp/moziwiki/wiki/Moving-and-External-Edits))
- **위키 밖에서 한 편집도 히스토리에 남는다** — 옵시디언/에디터/동기화로 직접 고친 내용을 별도 버전(`(external edit)`)으로 캡처한다. 쓰기·삭제 시 자동으로, 그 외에는 `POST /reconcile` 스윕으로 ([위키 밖 편집](https://github.com/FutureworkLabCorp/moziwiki/wiki/Moving-and-External-Edits#위키-밖에서-편집했을-때))
- 서버렌더 HTML UI: 페이지 목록/보기/**검색**/편집/히스토리+diff/그래프

## 설치해서 띄우기

```bash
uvx moziwiki ./my-wiki        # 또는 pip install moziwiki 뒤 moziwiki ./my-wiki
# http://localhost:8000
```

포트와 주소는 `--port`, `--host`로 바꾼다. 기본은 이 PC에서만 열린다. 나머지 설정은 [`.env`](https://github.com/FutureworkLabCorp/moziwiki/wiki/Configuration)로 한다.

## 로컬에서 띄우기

이 저장소를 고치면서 볼 때다.

```bash
uv sync
WIKI_ROOT=./wiki_data uv run python -m uvicorn moziwiki.main:app --reload
# http://localhost:8000
```

## 이력 저장 방식

`WIKI_ENGINE`으로 고른다. 정하지 않으면 폴더에 이미 있는 이력을 따르고, 없으면 `srcs`를 쓴다.

| `WIKI_ENGINE` | 이력이 남는 곳 | 필요한 것 |
|---|---|---|
| `git` | 저장할 때마다 커밋 하나. GitHub Wiki를 그대로 연다 | git. 폴더가 저장소의 맨 위여야 한다(새 폴더면 `git init` 먼저) |
| `rcs` | `폴더/RCS/문서.md,v`. GNU RCS의 `ci`와 `co`로 쓰고 읽는다 | GNU RCS |
| `rcslite` | `rcs`와 같은 파일. 순수 Python으로 쓰고 읽는다 | 없음 |
| `srcs` | `.srcs/폴더/문서.md.srcs`. SimpleRCS 파일 | 없음 |

## AI 에이전트와 함께 쓰기

`WIKI_MCP_TOKEN`에 `openssl rand -hex 32`로 만든 값을 넣으면 `/mcp/`에 MCP 서버가 열린다([붙이는 방법](https://github.com/FutureworkLabCorp/moziwiki/wiki/MCP)).

툴: `search_wiki` / `read_page` / `list_pages` / `get_backlinks` / `get_recent_changes` / `check_links` / `orphan_assets` / `ambiguous_targets` / `external_changes` / `reconcile` / `create_page` / `update_page` / `move_page`.

## 도커로 띄우기

```bash
cp .env.example .env
docker compose up -d --build
# http://localhost:8000
```

`./wiki_data`의 문서를 보여 준다. 소유권과 프록시 설정은 [위키](https://github.com/FutureworkLabCorp/moziwiki/wiki/Docker)에 있다.

## 더 알아보기

자세한 설명은 [위키](https://github.com/FutureworkLabCorp/moziwiki/wiki)에 있다.

| 문서 | 내용 |
|---|---|
| [이력 저장 방식](https://github.com/FutureworkLabCorp/moziwiki/wiki/History-Engines) | 엔진 고르기, GitHub 위키 열기, 이력째 옮기기 |
| [설정](https://github.com/FutureworkLabCorp/moziwiki/wiki/Configuration) | `.env`, 덮어쓰기 보호 |
| [플러그인](https://github.com/FutureworkLabCorp/moziwiki/wiki/Plugins) | 매크로와 액션 만들기 |
| [테마](https://github.com/FutureworkLabCorp/moziwiki/wiki/Themes) | 색과 화면 틀 바꾸기 |
| [문서 옮기기와 위키 밖 편집](https://github.com/FutureworkLabCorp/moziwiki/wiki/Moving-and-External-Edits) | 이름 바꾸기, 옵시디언으로 고쳤을 때 |
| [백업](https://github.com/FutureworkLabCorp/moziwiki/wiki/Backup) | 두 번째 사본 두기 |

## 테스트

```bash
uv run pytest tests/ -v
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

## 아키텍처 한눈에

이 문서의 `moziwiki/…` 경로는 모두 `src/moziwiki/` 아래다.

```
src/moziwiki/moziwiki/
  __main__.py              # `moziwiki` 명령 — 폴더·주소·포트를 받아 uvicorn으로 main.py를 띄운다
  main.py                  # FastAPI 앱 엔트리포인트와 /health — get_settings() 즉시 호출(WIKI_* 설정 오류를 기동 시점에 fail-fast)
  config.py                 # Settings(WIKI_* 환경변수) — root/history_dirname/mcp_token 검증
  mcp_server.py              # AI 에이전트용 MCP 서버 — WIKI_MCP_TOKEN 있을 때만 /mcp 에 마운트
  dependencies.py            # get_storage/get_author 등 FastAPI 의존성
  errors.py                   # 스토리지 계층 예외 → HTTP 응답 매핑 (한 곳에 집중)
  converters.py                # 커스텀 Starlette path 컨버터(버전 문자열 등)
  routing.py                    # HeadAsGetMiddleware — 모든 GET 라우트에 HTTP HEAD 지원 (ASGI 계층)
  schemas.py                    # Pydantic 요청/응답 모델
  markup.py                      # 프론트매터/위키링크/태그 추출 — 순수 함수(렌더 파이프라인 없음; mistune 패턴 상수는 가져다 쓴다)
  office.py                       # .xlsx/.docx를 '데이터'로 읽는다 (표준 라이브러리만) — HTML은 매크로가 만든다
  render.py                       # mistune 파이프라인 조립 (위키링크/태그/콜아웃/블록참조/수식 플러그인)
  plugins.py, plugin/*.py          # 매크로와 코드 블록 플러그인 — 읽어 오는 곳과 기본 제공 플러그인
  titles.py                        # 이름으로 페이지 찾기 — 한글 초성과 덜 친 글자도 맞춘다
  callout.py, blockref.py          # 옵시디언 콜아웃 / 블록 참조 — mistune 커스텀 그래머 플러그인
  templating.py                     # 테마(WIKI_THEME_DIR)와 Jinja2 환경 + 필터/전역 (autoescape=on, StrictUndefined)
  templates/                         # Jinja2 템플릿 — 화면당 1개 + base.html/_macros.html
    search.html                       # 검색 화면 (/search-page) — JSON은 이름이 /titles, 본문이 /search
    office.css                        # 오피스 미리보기 전용 시트 — 이 앱이 인라인하는 유일한 시트,
                                      #  view_page.html이 {% if needs_office %} 게이트에서만 인라인
    office_preview.html               # /assets/{path}/preview 응답 — 페이지가 아니라 조각(fragment)
    js/color_scheme.js, js/edit_save.js, js/editor.js, js/page_url.js, # 인라인 <script> 본문 — 보간 없는 순수 JS
      js/graph.js, js/mermaid_init.js,
      js/sidebar.js, js/find_page.js, js/office_preview.js,
      js/backlinks.js, js/title_search.js
  storage/
    base.py                          # WikiStorage 추상 인터페이스
    local.py                          # SimpleRCS 기반 로컬 파일시스템 구현
    git.py, rcs.py                     # local.py를 물려받아 이력만 git / RCS 파일로 바꾼 것
    exceptions.py                      # 스토리지 계층 예외 타입 (웹 프레임워크 비의존 — errors.py가 매핑)
  routers/
    pages.py                            # JSON API (/pages)
    wiki.py                              # 위키 전역 JSON (/recent-changes, /graph, /titles, /search, /check-links,
                                         #  /preview, /sections, /orphan-assets, /ambiguous-targets,
                                         #  /external-changes, /reconcile)
    views.py                              # 서버렌더 HTML 뷰 (/ → /wiki 리다이렉트, /wiki/*, /search-page,
                                          #  /all-pages, /graph-page, /recent-changes-page, /tags/{tag})
    assets.py                              # /assets/* — WIKI_ROOT 아래 첨부 서빙(이미지·PDF·비디오·오디오·오피스),
                                           #  /assets/{path}/preview — .xlsx/.docx 내용 미리보기(HTML 조각)
  static/                                 # main.py가 /static에 마운트 (templating.STATIC_DIR)
    wiki.css                                 # 전역 스타일시트 — base.html이 /static/wiki.css?v=<콘텐츠 해시>로 <link>
    vendor/cytoscape.min.js                  # 그래프 뷰용, self-host
    vendor/mermaid.min.js                    # ```mermaid 다이어그램용, self-host — 3.5MB라 다이어그램 있는 페이지에서만 로드
```

`scripts/`에는 한 번 쓰고 마는 것을, `tools/`에는 계속 쓰는 것을 둔다. 둘 다 엔진이 아니라서 PyPI 패키지와 도커 이미지에는 들어가지 않는다.

`scripts/export_rcs.py`와 `scripts/export_srcs.py`는 git 위키를 RCS 또는 SimpleRCS 이력의 폴더로 옮긴다([쓰는 법](https://github.com/FutureworkLabCorp/moziwiki/wiki/History-Engines)).

`scripts/import-linkbrain-wiki/`는 위키 엔진이 아니라 linkBrain-server의 GitHub Wiki를 이 위키로 옮기는 일회성 변환기다 — 그 디렉토리의 README 참고.

`tools/vault-snapshot/`도 엔진이 아니라 그 옆에서 도는 백업 잡이다 — Vault를 자기 자신의 git 저장소로 스냅샷한다([백업](https://github.com/FutureworkLabCorp/moziwiki/wiki/Backup)).

SimpleRCS로 이력을 읽고 쓰는 곳은 `moziwiki/storage/local.py`의 `_open_history()` 하나다. 이 결합이 최소한이라 원래 저장소에서 분리하기 쉬웠고, 나중에 Linkbrain-server가 이 위키를 통합할 때도 같은 방식(패키지 의존성)으로 붙이면 된다.

## 라이선스

Apache 2.0 ([`LICENSE`](LICENSE)) — 의존하는 SimpleRCS와 동일.
