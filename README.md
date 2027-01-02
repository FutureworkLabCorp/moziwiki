# MoziWiki

마크다운 파일이 든 폴더를 그대로 여는 위키. 문서는 평범한 파일로 남고, 이력은 **git, RCS, [SimpleRCS](https://github.com/wkpark/SimpleRCS) 가운데 하나**로 남긴다. RCS는 [모니위키](https://github.com/wkpark/moniwiki)처럼 GNU RCS 명령을 쓰는 엔진(`rcs`)과 설치할 것이 없는 엔진(`rcslite`) 둘을 지원한다. DB는 없다. GitHub Wiki와 옵시디언의 문법을 읽는다.

원래 [FutureworkLabCorp/SimpleRCS](https://github.com/FutureworkLabCorp/SimpleRCS)의 `poc/gpc-188-wiki-api` 브랜치에서 GPC-188 POC로 시작해서, 위키 자체가 완성된 뒤 독립 프로젝트로 분리됨(커밋 히스토리는 그대로 가져옴 — `git log` 참고). SimpleRCS는 이제 PyPI 패키지 `simple-rcs`로 받는다.

## 핵심 원칙

1. **이력은 git, RCS, SimpleRCS 중 하나로만 남긴다.** `WIKI_ENGINE`으로 고르고, 정하지 않으면 폴더에 이미 있는 것을 따른다([이력 저장 방식](#이력-저장-방식)). 별도 DB나 로그 포맷을 새로 들여오지 않는다.
2. **최대한 가볍게.** 빌드 스텝 없음, JS 프레임워크 없음, 별도 DB/캐시 서버 없음. 서버 렌더 HTML + 바닐라 JS(에디터 저장 버튼)뿐 — 예외는 JS 라이브러리 셋이다: 그래프 뷰의 Cytoscape.js(근거는 스펙 문서 §4.4 "결정 변경")와 다이어그램 렌더링의 mermaid(§5.3.3)는 CDN이 아니라 자체 서빙하고(`moziwiki/static/vendor/`), 수식 렌더링의 KaTeX(§5.3.2 Tier 3)는 CDN에서 받아온다.

   그래서 "외부 서비스 없음"은 정확히는 **서버 프로세스**의 성질이다 — 서버는 외부에 아무 요청도 하지 않는다. KaTeX 하나가 의도적 예외로, 수식이 있는 페이지를 열 때 **뷰어의 브라우저**가 버전 고정 + SRI 해시가 박힌 태그로 cdn.jsdelivr.net에서 스크립트를 받는다(`moziwiki/templates/katex_head.html`). 수식이 없는 페이지는 요청 자체가 안 나가지만, 이그레스가 막힌 망에 배포하면 수식만 스타일 없이 보인다 — 스펙 문서 §6이 기록한 그 예외다.

   HTML은 Jinja2 템플릿(`moziwiki/templates/`)으로 렌더한다. 원래는 f-string이었는데, 문제는 장황함이 아니라 **기본값**이었다 — f-string 보간은 그 자리에서 `html.escape()`를 부르는 걸 잊는 순간 조용히 XSS가 되고, 이 프로젝트는 실제로 그 버그를 한 번 낸 적이 있다(`templating.json_for_script` docstring 참고). Jinja2는 기본이 이스케이프고, 진짜 raw HTML이 필요한 자리(서버가 렌더한 마크다운, 자체 서빙 그래프 스크립트)는 명시적으로 표시해야 한다 — 리뷰가 봐야 할 곳이 정확히 그 자리다. 빌드 스텝도, JS 프레임워크도, 런타임 서비스도 늘지 않는다. 자세한 근거는 스펙 문서 §5.3.1 "결정 변경" 참고.

자세한 설계 근거는 [`docs/SPEC.md`](docs/SPEC.md) 참고.

## 기능

- 페이지 CRUD, 버전 히스토리, 버전 간 diff, **옛 버전으로 되돌리기**(버전 화면의 "이 버전으로 편집" — 옛 내용이 든 편집기가 열리고, 저장하면 **새 버전으로 덧붙는다**. 히스토리는 지워지지도 다시 쓰이지도 않는다)
- **이력 저장 방식 네 가지** — `git`, `rcs`, `rcslite`, `srcs`. 같은 화면과 API로 쓴다([이력 저장 방식](#이력-저장-방식))
- **GitHub Wiki 저장소를 변환 없이 그대로 연다** — `[글자](페이지)`, `[글자](페이지#헤딩)`, `[[글자|페이지]]`, `-`와 공백을 같게 보는 페이지명, `![그림](images/x.png)`, 칸 수가 어긋난 표 (스펙 문서 §4.14)
- 옵시디언 마크다운: `[[위키링크]]`(프론트매터 `aliases:`로 선언한 별칭으로도 해석 — 스펙 문서 §8), `[[페이지#헤딩]]`, `[[#헤딩]]`(같은 문서), `![[임베드]]`(실제 트랜스클루전), `#태그`, `%%코멘트%%`, `<!-- 주석 -->`, YAML 프론트매터, `> [!type]` 콜아웃(`-`로 기본 접힘), `^블록참조`, 인라인/블록 수식(KaTeX), ` ```mermaid ` 다이어그램
- **매크로와 플러그인** — `<<TitleIndex()>>`(첫 글자별 문서 목록), `<<RecentChanges(10)>>` 등. 파이썬 파일 하나로 직접 만들 수 있다([플러그인](#플러그인))
- 첨부: `![[diagram.png]]` 임베드(이미지·PDF·비디오·오디오), 그리고 **`![[report.xlsx]]` / `![[report.docx]]`는 클릭하면 파일 내용을 보여주는 다이얼로그가 열린다** — 다운로드 버튼과 함께. 미리보기는 서버가 표준 라이브러리만으로 읽고(`moziwiki/office.py`, 새 의존성 0개) 무엇이 빠졌는지 스스로 말한다. 못 읽는 파일이어도 다운로드는 언제나 된다 (스펙 문서 §4.10 D5 개정)
- 백링크, 최근 변경, 태그 인덱스, 링크 그래프 뷰, **전문 검색** — 전부 인덱스 없이 온더플라이로 계산 (설계 근거는 스펙 문서 §4 참고)
- **첨부 업로드** — 편집 화면에 파일을 **드래그**하거나 **붙여넣거나**(스크린샷) 📎 버튼으로 고르면 `attachments/`에 저장되고 `![[이름]]`이 커서 자리에 들어간다. **절대 덮어쓰지 않는다** — 첨부는 버전관리 대상이 아니라(스펙 문서 §4.10 D10) 덮어쓰기가 곧 파괴이므로, 이름이 겹치면 `report-1.xlsx`로 저장하고 그렇게 알려준다. 허용 확장자는 서빙 허용목록과 같은 목록이고 상한은 25MB. **인증이 없는 배포에서는 `WIKI_ALLOW_UPLOAD=false`로 끈다** (스펙 문서 §4.10 D11 뒤집음)
- **마크다운 에디터** — 서식 툴바(굵게/기울임/헤딩/목록/표/콜아웃), 단축키(`Ctrl+B/I/K/S`), 목록 자동 이어쓰기, `[[` 입력 시 실제 페이지·첨부 이름 자동완성, 그리고 **좌우 분할 실시간 미리보기**. 미리보기는 `POST /preview`가 **이 앱 자신의 렌더러**로 그린다 — 브라우저 쪽 마크다운 라이브러리는 이 Vault의 위키링크·트랜스클루전·콜아웃·블록참조·태그를 하나도 모르므로, 저장할 문서와 다른 것을 보여주게 된다. textarea는 그대로 두고 그 위에 얹었다(빌드 스텝·JS 프레임워크 0개, 스펙 문서 §5.3 결정 변경)
- **편집 화면이 누가 쓰는지 묻는다** — 툴바에 이름 칸 하나. 비워두면 기본 사용자(`WIKI_DEFAULT_AUTHOR`, 기본값 `anonymous`)로 남고(막지 않는다), 브라우저는 마지막에 쓴 이름을 기억해 **칸에 미리 채우지만 요청에 몰래 붙이지는 않는다** — 안 했을 수도 있는 편집에 사람 이름을 붙이지 않는다는 게 `(external edit)` 캡처와 같은 규칙이다(스펙 문서 §4.5). 자기신고이고 인증이 아니다(GPC-188).
- **저장 전 링크 검사** — 편집기가 저장 직전에 `POST /check-links`로 해석 안 되는 `[[링크]]`를 확인하고 경고한다(막지는 않음)
- **이름 변경/이동에 히스토리가 따라온다** — `POST /pages/{path}/move`. 옛 경로엔 `[moved to ...]` 툼스톤이 남고, `rewrite_links`로 `[[링크]]`까지 같이 옮길 수 있다 ([아래](#페이지-이름을-바꾸거나-옮길-때))
- **위키 밖에서 한 편집도 히스토리에 남는다** — 옵시디언/에디터/동기화로 직접 고친 내용을 별도 버전(`(external edit)`)으로 캡처한다. 쓰기·삭제 시 자동으로, 그 외에는 `POST /reconcile` 스윕으로 ([아래](#위키-밖에서-편집했을-때))
- 서버렌더 HTML UI: 페이지 목록/보기/**검색**/편집/히스토리+diff/그래프

## 설치해서 띄우기

```bash
uvx moziwiki ./my-wiki        # 또는 pip install moziwiki 뒤 moziwiki ./my-wiki
# http://localhost:8000
```

포트와 주소는 `--port`, `--host`로 바꾼다. 기본은 이 PC에서만 열린다. 나머지 설정은 [`.env`](#설정-env)로 한다.

## 로컬에서 띄우기

이 저장소를 고치면서 볼 때다.

```bash
uv sync
WIKI_ROOT=./wiki_data uv run python -m uvicorn moziwiki.main:app --reload
# http://localhost:8000
```

### 이력 저장 방식

`WIKI_ENGINE`으로 고른다. 문서는 어느 쪽이든 `폴더/문서.md` 그대로다.

| `WIKI_ENGINE` | 이력이 남는 곳 | 필요한 것 |
|---|---|---|
| `git` | 저장할 때마다 커밋 하나. GitHub Wiki를 그대로 연다 | git. 폴더가 저장소의 맨 위여야 한다(새 폴더면 `git init` 먼저) |
| `rcs` | `폴더/RCS/문서.md,v`. GNU RCS의 `ci`와 `co`로 쓰고 읽는다 | GNU RCS |
| `rcslite` | `rcs`와 같은 파일. 순수 Python으로 쓰고 읽는다 | 없음 |
| `srcs` | `.srcs/폴더/문서.md.srcs`. SimpleRCS 파일 | 없음 |

정하지 않으면(`auto`) 폴더에 있는 이력을 `.srcs`, RCS 파일(`rcslite`로 연다), git 저장소 순서로 찾고, 아무것도 없으면 `srcs`를 쓴다.

**모니위키와의 관계:** 모니위키가 `version_class`로 이력 엔진을 고르는 것과 같다. `rcs`와 `rcslite`는 모니위키의 `RCS`와 `RcsLite`를 따랐다. 이력 파일의 자리와 `WIKI_RCS_DIR`(모니위키의 `rcs_dir`)이 같고, 모니위키가 로그에 적은 `주소;;이름;;메시지`에서 작성자를 읽는다. 새로 적을 때는 RCS의 작성자 칸에 못 넣는 한글이나 공백이 든 이름만 `;;이름;;메시지`로 적는다. 다만 문서 파일은 `.md`여야 하므로, 모니위키의 데이터 폴더를 바로 열 수는 없다.

### GitHub Wiki 띄우기

```bash
git clone git@github.com:<조직>/<저장소>.wiki.git
uvx moziwiki ./<저장소>.wiki
```

변환도 설정도 필요 없다. 저장·삭제·이동·첨부가 각각 커밋 하나가 되고, 버전은 커밋 해시다. 작성자 이름을 `이름 <메일>`로 적으면 커밋에 메일까지 들어가 GitHub 계정과 연결된다. 이름을 비운 저장은 `WIKI_DEFAULT_AUTHOR="이름 <메일>"`로 지정한 기본 사용자로 남는다. **커밋은 로컬에만 쌓인다** — GitHub와 맞추는 `git pull`·`git push`는 운영자가 한다. 자세한 것은 스펙 문서 §4.15.

git 위키를 이력째 SimpleRCS(`.srcs`)로 바꿀 수도 있다. 커밋 하나가 버전 하나가 되고, 원본 저장소는 읽기만 한다.

```bash
uv run python scripts/export_srcs.py ./REPO.wiki ./wiki-srcs    # 두 번째는 새 폴더
```

SimpleRCS가 옛 버전을 틀리게 돌려줄 문서나 UTF-8이 아닌 옛 버전이 있으면 그 문서 이름을 알리고 멈춘다. 그런 위키는 아래의 RCS로 옮긴다. `.srcs`의 날짜에는 시간대가 없으니 위키 서버와 시간대가 다르면 `TZ=UTC`처럼 서버의 시간대를 앞에 붙인다.

### RCS로 이력 남기기

```bash
WIKI_ENGINE=rcslite WIKI_ROOT=./wiki_data uv run python -m uvicorn moziwiki.main:app
```

`폴더/문서.md`의 이력이 `폴더/RCS/문서.md,v`에 쌓인다. `rlog 문서.md`, `rcsdiff 문서.md`, `co -p1.3 문서.md` 같은 RCS 명령이 그 폴더에서 그대로 통한다. 엔진은 둘이고 파일은 같으므로 언제든 바꿔도 된다.

- `rcslite` — 순수 Python. 따로 설치할 것이 없다.
- `rcs` — 저장은 `ci`, 옛 버전 읽기는 `co`가 맡는다. GNU RCS가 설치돼 있어야 한다(`apt install rcs`, 도커 이미지에는 들어 있다).

폴더 이름은 `WIKI_RCS_DIR=.rcs`처럼 바꿀 수 있다. `.`으로 시작하는 이름이면 옵시디언과 파일 탐색기에 보이지 않는다. 문서가 든 폴더의 이름은 쓰지 않는다 — 그 문서들이 목록에서 사라진다. 쓰던 위키라면 이미 있는 `RCS/` 폴더들의 이름도 함께 바꿔야 이력이 이어진다. RCS 명령을 손으로 쓸 때는 `rlog .rcs/문서.md,v`처럼 이력 파일을 적는다.

git으로 관리하던 위키는 이력째 옮길 수 있다. 커밋 하나가 버전 하나가 되고, 원본 저장소는 읽기만 한다.

```bash
uv run python scripts/export_rcs.py ./REPO.wiki ./wiki-rcs    # 두 번째는 새 폴더. 이력 폴더 이름은 --rcs-dir .rcs
```

### 설정 (`.env`)

모든 설정은 `WIKI_` 접두사 환경변수이고, 작업 디렉토리의 `.env`도 읽는다. `.env.example`을 복사해서 쓰면 된다:

```bash
cp .env.example .env
# WIKI_MCP_TOKEN 등을 편집
```

- **`.env`는 gitignore 대상이다** (`.env.example`만 추적). MCP 토큰이 여기 들어가므로 커밋되면 안 된다.
- **실제 환경변수가 `.env`보다 우선한다** — systemd `EnvironmentFile=`이나 컨테이너 `--env-file`이 오래된 로컬 `.env`에 가려지지 않는다.
- `.env`에 이 앱과 무관한 키가 있어도 죽지 않는다(여러 도구가 `.env` 하나를 공유하는 흔한 형태). 다만 `WIKI_`로 시작하는 **오타는 경고로 잡아준다** — 환경변수든 `.env`든 동일하게.
- **`WIKI_ENV_FILE`** 로 다른 경로를 가리킬 수 있다(`/run/secrets/wiki.env` 등). 빈 값이면 파일을 아예 안 읽는다 — 테스트 스위트가 이걸 쓴다. 개발자의 실제 토큰이 테스트에 새어 들어가면 결과가 워킹 디렉토리의 추적되지 않는 파일에 좌우되기 때문이다.

### 플러그인

모니위키처럼 파일 하나가 플러그인 하나이고, 파일 이름으로 부른다. 대소문자는 가리지 않는다.

| 본문에 쓰면 | 보이는 것 |
|---|---|
| `<<TitleIndex()>>`, `<<TitleIndex(가)>>` | 첫 글자(영문, 숫자, 한글 초성)별 문서 목록. 글자를 주면 그 글자만 |
| `<<PageList(Plan)>>` | 이름에 `Plan`이 든 문서. 비우면 전부 |
| `<<RecentChanges(10)>>` | 최근에 바뀐 문서를 날짜별로 |
| `<<LikePages(Plan-B)>>` | 이름의 첫 단어나 끝 단어가 같은 문서 |
| `<<PageCount()>>` | 문서 수 |
| `<<PageTree(20)>>` | 문서를 폴더별로. `Home`이나 `FrontPage`가 맨 위에 온다. 숫자를 적으면 접어 두고 그 수까지만 보여 준다. 화면 오른쪽의 목록이 이것이다. 적지 않으면 모두 펼쳐 보여 준다 |
| ```` ```table ```` 코드 블록 | 쉼표로 나눈 줄을 표로. 첫 줄이 머리글 |

직접 만든 파일은 `WIKI_PLUGIN_DIR` 폴더에 두고 서버를 다시 시작한다. 이름이 같으면 기본 플러그인 대신 쓰인다. `macro`는 `<<Hello(...)>>`에, `processor`는 ```` ```Hello ```` 코드 블록에, `action`은 주소 `/wiki/문서?action=Hello`에 답한다. 한 파일에 여럿을 함께 둘 수 있다.

```python
# Hello.py
def macro(wiki, args):
    return f"안녕하세요 **{args}**, 여기는 [[{wiki.path}]]입니다."


def action(wiki, params):
    return macro(wiki, params.get("value", ""))
```

처음부터 있는 액션은 `?action=LikePages`(지금 문서와 이름이 비슷한 문서)와 `?action=Rss`(최근에 바뀐 문서의 RSS)다.

- 돌려준 글은 마크다운으로 읽는다. HTML을 내려면 `markupsafe.Markup`으로 돌려주고, 값은 `Markup("<b>{}</b>").format(값)`으로 넣는다. 그래야 값이 이스케이프된다.
- `wiki`에는 `pages`(모든 경로), `changes`(최근에 바뀐 순), `path`(지금 문서), `storage`, `link(경로)`가 있다.
- `action`이 돌려준 글은 위키 화면 안에 보인다. `fastapi.Response`를 돌려주면 그대로 보내므로 RSS나 파일도 낼 수 있다. 마크다운 안의 수식, mermaid 그림, 오피스 미리보기는 액션 화면에서 그려지지 않는다.
- 다른 곳에서 읽을 링크에는 위키 주소 `wiki.site`를 붙인다. 요청의 주소에서 얻으므로, 프록시 뒤에 두었으면 프록시가 `Host`와 `X-Forwarded-Proto`를 넘겨야 한다. 위키가 보기에 프록시가 `127.0.0.1`이 아니면 그 주소를 환경 변수 `FORWARDED_ALLOW_IPS`에 적는다. 프록시는 호스트에, 위키는 Docker에 있으면 Docker 네트워크의 게이트웨이(`172.17.0.1` 등)가 그 주소다. 위키가 아니라 uvicorn이 읽으므로, compose가 아니면 `.env`에 적어도 소용없다.
- **`action`은 읽기만 해야 한다.** 링크를 누르거나 검색 로봇이 링크를 따라가기만 해도 실행된다. `recall`, `raw`, `diff`는 위키가 쓰는 이름이다.
- 목록이나 표를 내는 매크로는 한 줄에 혼자 쓴다. 인용문이나 목록 항목 안이면 그 문단에 매크로만 둔다.
- **`WIKI_PLUGIN_DIR`은 `WIKI_ROOT` 밖이어야 한다.** 안에 있으면 위키를 고치거나 push할 수 있는 사람이 서버에서 코드를 실행할 수 있어서, 서버가 시작하지 않는다.

### 테마

`WIKI_THEME_DIR`이 가리키는 폴더로 위키 전체의 모양을 바꾼다. 필요한 파일만 둔다.

```
my-theme/
  static/theme.css     # 기본 CSS 뒤에 붙는다
  static/logo.svg      # static/ 아래는 /theme/logo.svg처럼 열린다
  base.html            # 모든 화면이 쓰는 틀
  view_page.html       # 화면 하나를 통째로 바꿀 때
```

색만 바꾸려면 `theme.css`에서 변수를 다시 정한다. 이름은 `moziwiki/static/wiki.css` 맨 위에 있다. 어두운 화면의 색은 따로 정한다. 읽는 사람이 머리글에서 밝게나 어둡게를 직접 골라도 이 조건이 그대로 맞는다. 다른 사이트에서 불러온 스타일시트 안의 조건은 선택을 따르지 않는다.

```css
:root { --accent: #0B7A53; --accent-solid: #0B7A53; }
@media (prefers-color-scheme: dark) { :root { --accent: #4CC38A; } }
```

틀을 바꾸려면 `base.html`이 기본 틀을 이어받아 바꿀 블록만 적는다. 블록은 `theme_head`(`<head>` 안), `header`, 그 안의 `wordmark`와 `nav`와 `page_tools`(문서를 볼 때만 있는 역링크와 그래프 아이콘)와 `color_scheme`(밝게/어둡게 선택), `sidebar`, `footer`다. `{{ super() }}`는 원래 내용이다.

```jinja
{% extends "default/base.html" %}
{% block wordmark %}<a class="wordmark" href="/wiki"><img src="/theme/logo.svg" alt="우리 위키" height="24"></a>{% endblock %}
{% block nav %}{{ super() }} <a href="/wiki/Help">도움말</a>{% endblock %}
{% block footer %}<footer>사내용</footer>{% endblock %}
```

템플릿에서도 플러그인의 매크로를 부를 수 있다. 본문의 `<<이름(인자)>>`를 `{{ macro("이름", "인자") }}`로 쓴다.

```jinja
{% block sidebar %}<nav class="sidebar" aria-label="문서">
  {{ macro("PageTree", "20") }}
  <h2>최근 변경</h2>{{ macro("RecentChanges", "5") }}
</nav>{% endblock %}
{% block footer %}<footer>문서 {{ macro("PageCount") }}개</footer>{% endblock %}
```

- 틀에 넣은 매크로는 화면을 열 때마다 실행된다. `RecentChanges`는 모든 문서의 이력을 읽고, 매크로가 낸 마크다운에 별칭 링크나 아직 없는 문서로 가는 링크가 있으면 모든 문서를 읽으므로, 문서가 많으면 느려진다.
- 수식, mermaid 그림, 오피스 미리보기는 틀에서 그려진다고 기대하지 않는다. 그리는 스크립트는 본문에 필요할 때만 실린다.
- `TitleIndex`는 한 화면에 한 번만 쓴다. 두 번이면 글자를 눌렀을 때 늘 앞의 목록으로 간다.
- 실패한 매크로는 그 자리에만 안내를 보이고, 없는 이름은 `<<이름()>>` 글자로 보인다.
- 템플릿을 여러 파일로 나눠 매크로를 부르면 `{% import "parts.html" as p with context %}`처럼 `with context`를 붙인다. 없으면 아무것도 나오지 않는다.
- `header`를 통째로 바꾼 테마는 `{{ self.color_scheme() }}`으로 밝게/어둡게 선택을, `{{ self.page_tools() }}`으로 역링크와 그래프 아이콘을 다시 넣는다.
- 문서 목록만 바꾸려면 `WIKI_PLUGIN_DIR`에 `PageTree.py`를 두어도 된다. 페이지와 섹션을 찾는 칸은 기본 `PageTree`에 들어 있다.
- 목록이 든 단을 왼쪽에 두려면 `theme.css`에 `@media (min-width: 900px) { .shell-layout.has-sidebar { flex-direction: row-reverse; } }`를 적는다. 목차도 함께 옮겨 간다.
- 화면 파일의 이름은 `moziwiki/templates/`에 있는 것과 같다. 테마에 있으면 그것을, 없으면 기본 것을 쓰고, 기본 것은 언제나 `default/이름`으로 부를 수 있다.
- 있던 파일을 고치면 새로고침으로 보인다. 템플릿을 새로 추가하거나, 폴더를 바꾸거나, `static/`을 새로 만들었으면 서버를 다시 시작한다.
- 폴더 맨 위의 템플릿에 문법이 틀린 것이 있으면 서버가 시작하지 않는다. 하위 폴더에 둔 템플릿의 오류는 그것을 쓰는 화면에서 드러난다.
- 통째로 바꾼 화면은 위키를 업데이트할 때 기본 화면과 비교해 본다. 블록만 바꾼 틀은 그럴 일이 적다.
- **`WIKI_THEME_DIR`은 `WIKI_ROOT` 밖이어야 한다.** 템플릿도 서버에서 코드를 실행할 수 있다.

## 덮어쓰기 보호 (428)

**이미 존재하는 페이지**를 `If-Match`/`If-None-Match` 없이 PUT하거나 DELETE하면 **428 Precondition Required**(RFC 6585 §3)로 거부된다. 없는 페이지를 새로 만드는 건 그대로다 — 잃을 내용이 없으니까.

```
PUT /pages/new.md                       → 201   (신규 생성, 전제조건 불필요)
PUT /pages/existing.md                  → 428   ← 남의 편집을 조용히 버릴 뻔한 요청
PUT /pages/existing.md  If-Match: "1.0" → 200
PUT /pages/existing.md  If-Match: "9.9" → 412   (전제조건을 말했는데 틀림 — 428과 다름)
```

기본값이 켜짐인 이유는 **이 실패가 조용하기 때문**이다. 잃어버린 갱신은 에러도, 로그도, 히스토리에 두 명이 썼다는 흔적도 남기지 않는다 — 진 쪽은 나중에 자기 작업이 사라진 걸 발견할 뿐 가리킬 대상이 없다. 브라우저 에디터는 round 31부터 전제조건을 보내고 MCP 표면은 전제조건 없이 쓸 수 없으므로, 이 배포에서 기본값 켜짐의 비용은 0이다.

**대량 임포트/마이그레이션에서는 끈다** — blind upsert가 목적이고 잃을 동시 편집자가 없다(이 위키의 linkBrain 임포터가 정확히 그 형태다). 클라이언트가 헤더를 빠뜨려서 결정하는 게 아니라 설정으로 두는 이유가 이것이다:

```bash
WIKI_REQUIRE_WRITE_PRECONDITIONS=false uv run python -m uvicorn moziwiki.main:app
```

## AI 에이전트로 위키 쓰기 (MCP)

에이전트가 이 위키를 읽고 쓸 수 있게 MCP 서버를 같은 프로세스에 얹는다 (`moziwiki/mcp_server.py`). **토큰을 설정해야만 마운트된다** — 안 하면 엔드포인트 자체가 없다(404).

```bash
# .env 에 넣거나 (권장 — 셸 히스토리에 안 남는다)
echo "WIKI_MCP_TOKEN=$(openssl rand -hex 32)" >> .env
uv run python -m uvicorn moziwiki.main:app

# 환경변수로 직접
WIKI_ROOT=./wiki_data WIKI_MCP_TOKEN=$(openssl rand -hex 32) \
  uv run python -m uvicorn moziwiki.main:app
# 엔드포인트: http://localhost:8000/mcp/  (Authorization: Bearer <토큰>)
```

**얇은 어댑터다.** 모든 툴이 `WikiStorage` 메서드(`search()`, `unresolved_links()`, `write_page()`)에 위임하고 로직은 여기 없다. 처음엔 `search`/`check_links`를 MCP 안에 구현했는데, 그러면 **에이전트는 위키를 검색할 수 있고 사람은 못 하는** 상태가 된다(웹 UI에 검색이 없었다). 기능은 스토리지 계층에 있어야 HTML 뷰·JSON API·MCP가 다 쓴다. MCP에 남을 건 모델과 대화하는 데 고유한 것뿐이고, 그건 둘이다.

1. **작성 규약이 서버와 함께 배포된다.** 에이전트가 일반 마크다운이 아니라 *이 위키의* 방언(파일명 정확 매칭 위키링크, `> [!type]` 콜아웃, ` ```mermaid `)으로 쓰게 만드는 건 API가 아니라 프롬프트다. REST는 구조적으로 이걸 못 밀어넣는다 — OpenAPI `description`은 클라이언트가 스키마를 받아야 읽히고, CLAUDE.md는 한 클라이언트에만 통하고 사람마다 복붙해야 한다. **이게 이 모듈이 존재하는 진짜 이유다.**
2. **이 표면에는 조용히 덮어쓸 수 있는 툴이 없다.** `create_page`는 `If-None-Match: *`(이미 있으면 실패), `update_page`는 `read_page`가 준 `version`을 `base_version`으로 요구한다(`If-Match`). 낡은 읽기에 기반한 쓰기는 적용되지 않고 **거부**된다.

   2번의 범위는 정확히 말해두는 게 낫다. 예전엔 이게 **이 표면만의** 성질이었다 — `PUT /pages/{path}`가 `If-Match` 없는 쓰기를 그냥 받아서, MCP 대신 curl을 쓰는 에이전트는 우회할 수 있었다. 지금은 위키 전역이다: 이미 있는 페이지를 파괴할 쓰기·삭제는 428로 거부된다([덮어쓰기 보호 (428)](#덮어쓰기-보호-428), `WIKI_REQUIRE_WRITE_PRECONDITIONS` 기본 켜짐). 이 표면이 그 위에 더하는 건 **여기선 그 보장을 피할 수 없다**는 것이다 — 헤더를 빠뜨릴 툴 자체가 없으니 모델이 428을 받아서 어떻게 할지 궁리할 일이 없다.

툴: `search_wiki` / `read_page` / `list_pages` / `get_backlinks` / `get_recent_changes` / `check_links` / `orphan_assets` / `ambiguous_targets` / `external_changes` / `reconcile` / `create_page` / `update_page` / `move_page`.

### Claude Code에서 붙이기

`.mcp.json`이 저장소에 있다(프로젝트 스코프 = 팀 공유용). **토큰은 파일에 없고** `${WIKI_MCP_TOKEN}`으로 참조만 한다 — 이 파일은 커밋되므로 비밀이 들어가면 안 된다.

```bash
set -a; . ./.env; set +a     # .env 는 셸에 자동으로 export 되지 않는다
claude                        # 첫 실행 때 이 서버를 승인할지 물어본다
```

- 토큰이 없으면 조용히 실패하지 않고 `Missing environment variables: WIKI_MCP_TOKEN`으로 알려준다.
- URL은 `${WIKI_MCP_URL:-http://localhost:8000/mcp/}`라서 기본은 로컬이고, 사내 서버를 볼 때는 `WIKI_MCP_URL`만 내보내면 된다. 파일은 안 고쳐도 된다.
- 프로젝트 스코프 서버는 Claude Code가 **첫 실행 때 승인을 요구**한다. 저장소가 MCP 서버를 몰래 추가하지 못하게 하는 장치라 정상 동작이다.

인증은 공유 베어러 토큰 하나다. 사내망 단일 배포에 OAuth를 들일 이유가 없고, 쓰기 주체 식별은 이미 `author`가 **모든 쓰기 표면에서** per-write로 갖는다(HTTP의 `X-Wiki-Author`와 같은 신뢰 모델 — GPC-188). 토큰이 실제로 막는 건 "포트를 찾은 아무나"다.

**`Host` 검사는 기본으로 꺼져 있다.** MCP SDK는 `streamable_http_app()`을 기본값으로 만들면 DNS 리바인딩 방어를 자동으로 켜고 `127.0.0.1`/`localhost`만 허용한다 — 개발자 노트북용으로는 맞지만, `wiki.example.internal`로 서비스하면 **모든 요청이 421 Misdirected Request**가 된다. 127.0.0.1로 붙는 스모크 테스트로는 안 보이는 종류의 버그라, `tests/test_mcp_server.py`의 end-to-end 테스트가 회귀 가드로 있다.

방어를 다시 켜려면 호스트를 지정한다(포트를 쓰면 포트 붙은 형태도 같이):

```bash
WIKI_MCP_ALLOWED_HOSTS=wiki.example.internal,wiki.example.internal:8000
```

끈 상태가 다운그레이드는 아니다 — DNS 리바인딩은 "브라우저가 응답을 읽지 못하는 요청을 보내게 만드는" 공격인데, 이 엔드포인트는 베어러 토큰 없으면 401이고 크로스 오리진 페이지는 그 토큰을 얻을 방법이 없다. 토큰 검사가 마운트 앞에 있어서 먼저 걸린다.

## 도커로 띄우기

```bash
cp .env.example .env          # WIKI_MCP_TOKEN 등을 채운다
docker compose up -d --build
# http://localhost:8000
```

`compose.yaml`이 `.env`를 읽어 환경변수로 주입한다 — 앱이 직접 `.env`를 읽는 것과 같은 파일이라 실행 방식이 달라져도 토큰 둘 곳은 하나다. **`.env`는 이미지에 안 들어간다**(`.dockerignore`가 화이트리스트 방식).

알아둘 것 몇 가지:

- **워커는 하나다.** `LocalFileStorage`의 페이지별 락 테이블이 프로세스마다 따로 있어서(`dependencies.py`), `--workers N`이나 `replicas`를 쓰면 같은 `WIKI_ROOT`에 대한 동시 쓰기가 락 없이 경합한다. 늘리려면 워커가 아니라 **위키를 따로** 띄워야 한다.
- **`./wiki_data`를 bind mount로 쓴다**(`/data`). 컨테이너가 이미 있는 위키를 그대로 서빙하고, 컨테이너에서 쓴 내용이 호스트 파일에 그대로 남는다. named volume이 아니라 이걸 기본으로 둔 이유는 이 프로젝트가 **앱 밖에서의 편집을 명시적으로 지원**하기 때문이다(옵시디언, 에디터, Dropbox/JuiceFS — `storage/local.py` 참고). named volume이면 컨테이너 안의 사본과 `./wiki_data`가 첫 편집 이후로 갈라지고, 갈라졌다는 걸 아무것도 알려주지 않는다.
  - **`./wiki_data` 경로는 직접 확인할 것.** 없는 `WIKI_ROOT`는 fail-fast 대상이 아니다 — 아직 없는 디렉토리는 정상적인 첫 실행 상태고(첫 쓰기가 `mkdir(parents=True)`로 만든다), bind mount면 도커가 호스트에 그 디렉토리를 대신 만들어 준다. 마운트 경로를 오타 내면 컨테이너는 healthy한 채로 **빈 위키**를 서빙하고, 첫 쓰기가 엉뚱한 자리에 새 트리를 심는다. 기동 시점에 죽는 건 *쓸 수 없는* 루트다: 이미 있는데 디렉토리가 아니거나, 끊어진 심링크거나, 이 프로세스가 쓰기·traverse할 수 없는 경우(`storage/local.py`의 `check_usable()`).
  - 소유권: 이미지는 UID 10001로 돌고 bind mount는 호스트 소유권을 유지한다. Docker Desktop(macOS/Windows)은 파일 공유 계층이 이걸 매핑해줘서 그냥 된다(이 위키 107편으로 확인). Linux는 UID가 실제라 `chown -R 10001:10001 wiki_data` 하거나 `docker compose run --user "$(id -u):$(id -g)" wiki`로 띄운다.
  - 데이터를 도커 안에 두고 싶으면(사본이 생기고 위 divergence를 감수하는 선택) `compose.yaml`의 해당 줄에 시드 명령까지 적어뒀다.
- **호스트에서 `uvicorn`을 같이 띄우지 말 것.** bind mount면 같은 파일에 대한 두 번째 프로세스고, 락은 프로세스 안에서만 유효하다.
- **루트 파일시스템이 read-only다.** 이 앱은 `/data`에만 쓴다. 그 밖에 뭔가 쓰이면 조용히 사라지는 대신 바로 에러가 난다.
- **호스트명으로 서비스하면** `WIKI_MCP_ALLOWED_HOSTS`를 검토할 것 (`compose.yaml`에 주석으로 있다). 비워두는 게 기본이고, 그게 맞다 — SDK 기본값은 localhost로 제한돼서 모든 MCP 요청이 421이 된다.
- **리버스 프록시를 앞에 두면 `Sec-Fetch-*` 요청 헤더를 그대로 통과시킬 것.** 이 앱은 브라우저가 `Sec-Fetch-Site: same-origin`/`none`이 아니라고 보고한 쓰기 요청을 403으로 끊는다(교차 사이트 쓰기 차단, `moziwiki/routing.py`). **설정할 것은 하나도 없다** — 환경변수도, 허용목록도, 켜고 끄는 스위치도 없고 브라우저가 붙이는 헤더만 읽는다. 헤더가 아예 없는 요청은 **통과시킨다**(curl·임포터·MCP 클라이언트가 그렇다). 그래서 요청 헤더를 화이트리스트 방식으로 걸러 넘기는 프록시는 이 방어를 **아무 소리 없이 꺼버린다** — 그 통과 목록에 `Sec-Fetch-Site`를 넣어야 한다. 덤으로 알아둘 것: 거절은 본문을 읽기 전에 일어나므로, 큰 파일을 실은 교차 사이트 업로드는 403이 아니라 연결 리셋으로 끝날 수 있다.

## 테스트

```bash
uv run pytest tests/ -v
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

## PyPI에 배포하기

GitHub에서 릴리스를 만들면 `.github/workflows/publish.yml`이 패키지를 만들고, 설치해서 화면이 나오는지 확인한 뒤 PyPI에 올린다.

1. `src/moziwiki/moziwiki/__init__.py`의 `__version__`을 올려 `main`에 머지한다.
2. 그 버전에 `v`를 붙인 태그로 릴리스를 만든다. 예: `gh release create v0.1.1 --generate-notes`. 태그와 버전이 다르면 올리지 않고 멈춘다.

**한 번 올린 버전은 지워도 다시 올릴 수 없다.** PyPI 소개 글은 `src/moziwiki/README.md`다.

처음 한 번은 PyPI 계정의 [Publishing](https://pypi.org/manage/account/publishing/)에서 이 저장소를 등록해야 한다(pending publisher). 프로젝트 `moziwiki`, 소유자 `FutureworkLabCorp`, 저장소 `moziwiki`, 워크플로 `publish.yml`이고 environment는 비운다. 토큰은 쓰지 않는다.

올리기 전에 직접 확인하려면 `rm -rf dist && uv build && uvx twine check --strict dist/*`를 실행한다.

## 아키텍처 한눈에

이 문서의 `moziwiki/…` 경로는 모두 `src/moziwiki/` 아래다.

```
src/moziwiki/moziwiki/
  __main__.py              # `moziwiki` 명령 — 폴더·주소·포트를 받아 uvicorn으로 main.py를 띄운다
  main.py                  # FastAPI 앱 엔트리포인트 — get_settings() 즉시 호출(WIKI_* 설정 오류를 기동 시점에 fail-fast)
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
  callout.py, blockref.py          # 옵시디언 콜아웃 / 블록 참조 — mistune 커스텀 그래머 플러그인
  templating.py                     # 테마(WIKI_THEME_DIR)와 Jinja2 환경 + 필터/전역 (autoescape=on, StrictUndefined)
  templates/                         # Jinja2 템플릿 — 화면당 1개 + base.html/_macros.html
    search.html                       # 검색 화면 (/search-page) — JSON은 /search
    office.css                        # 오피스 미리보기 전용 시트 — 이 앱이 인라인하는 유일한 시트,
                                      #  view_page.html이 {% if needs_office %} 게이트에서만 인라인
    office_preview.html               # /assets/{path}/preview 응답 — 페이지가 아니라 조각(fragment)
    js/color_scheme.js, js/edit_save.js, js/editor.js, js/page_url.js, # 인라인 <script> 본문 — 보간 없는 순수 JS
      js/graph.js, js/mermaid_init.js,
      js/sidebar.js, js/find_page.js, js/office_preview.js,
      js/backlinks.js
  storage/
    base.py                          # WikiStorage 추상 인터페이스
    local.py                          # SimpleRCS 기반 로컬 파일시스템 구현
    git.py, rcs.py                     # local.py를 물려받아 이력만 git / RCS 파일로 바꾼 것
    exceptions.py                      # 스토리지 계층 예외 타입 (웹 프레임워크 비의존 — errors.py가 매핑)
  routers/
    pages.py                            # JSON API (/pages)
    wiki.py                              # 위키 전역 JSON (/recent-changes, /graph, /search, /check-links,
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

`scripts/export_rcs.py`와 `scripts/export_srcs.py`는 git 위키를 RCS 또는 SimpleRCS 이력의 폴더로 옮긴다(위 "로컬에서 띄우기").

`scripts/import-linkbrain-wiki/`는 위키 엔진이 아니라 linkBrain-server의 GitHub Wiki를 이 위키로 옮기는 일회성 변환기다 — 그 디렉토리의 README 참고.

`tools/vault-snapshot/`도 엔진이 아니라 그 옆에서 도는 백업 잡이다 — Vault를 자기 자신의 git 저장소로 스냅샷한다(아래 "Vault 백업").

SimpleRCS로 이력을 읽고 쓰는 곳은 `moziwiki/storage/local.py`의 `_open_history()` 하나다. 이 결합이 최소한이라 원래 저장소에서 분리하기 쉬웠고, 나중에 Linkbrain-server가 이 위키를 통합할 때도 같은 방식(패키지 의존성)으로 붙이면 된다.

## 저장소 레이아웃 (`WIKI_ROOT`)

SimpleRCS(`srcs`)를 쓸 때의 모습이다. git과 RCS는 [이력 저장 방식](#이력-저장-방식)에 있다.

`LocalFileStorage`(`moziwiki/storage/local.py`)는 페이지 본문과 버전 히스토리를 분리된 트리로 관리한다(GPC-185 — tentative):

```
<root>/foo/bar.md                          # 라이브 페이지 본문 — 평범한 파일
<root>/<history_dirname>/foo/bar.md.srcs   # 해당 페이지의 SimpleRCS 히스토리
```

히스토리 트리는 페이지 트리를 숨김 디렉토리(기본값 `.srcs`) 하나 아래 그대로 미러링한다 — 페이지 파일 옆에 `bar.md.srcs`를 나란히 두는 co-located 방식 대신 이렇게 분리해 둔 이유는, `root`를 `.md` 파일만 있는 깨끗한 디렉토리로 유지해서 에디터로 직접 열거나 Dropbox/JuiceFS 같은 동기화 도구로 다루기 쉽게 하기 위함이다. 아직 팀과 확정된 결정은 아니다(GPC-185).

### 페이지 이름을 바꾸거나 옮길 때

`POST /pages/{path}/move` (MCP `move_page`). **"새 이름으로 만들고 옛 이름 지우기"를 하지 말 것** — 그러면 버전이 1.0부터 다시 시작하고 그 페이지의 과거가 아무도 가리키지 않는 경로에 고아로 남는다. 히스토리는 경로가 아니라 페이지에 속한다.

```bash
curl -X POST localhost:8000/pages/System-Overview.md/move \
  -H 'Content-Type: application/json' -H 'X-Wiki-Author: mingi' \
  -d '{"to": "docs/Architecture.md", "rewrite_links": true}'
```
```json
{"path": "docs/Architecture.md", "old_path": "System-Overview.md",
 "version": "1.1", "tombstone_version": "1.0",
 "backlinks": ["Hub.md"], "rewritten": ["Hub.md"]}
```

- **히스토리가 따라온다.** 버전 번호도 이어진다(위 예시의 `1.1`은 이동 전 그대로).
- **옛 경로엔 툼스톤.** `GET`은 404지만 `GET .../history`는 `[moved to docs/Architecture.md]`를 답한다 — 옛 링크로 온 사람이 어디로 갔는지 알 수 있다.
- **목적지가 차 있으면 거부**(409). **소프트 삭제된 페이지의 히스토리만 있는 경로도 포함** — 그 경로는 `GET`이 404라 이름이 비어 보이지만, 옮기면 그 페이지의 과거가 사라진다.
- **`rewrite_links`는 기본 꺼짐.** 꺼도 영향받는 페이지는 `backlinks`로 항상 알려준다. 켜면 각 페이지에 커밋 1개씩 생긴다. 코드 스팬·펜스·주석 안의 `[[링크]]`는 건드리지 않고(**닫는 표시가 없는 펜스는 예외 — 본문으로 취급한다**), 별칭 링크도 그대로 둔다(별칭은 페이지와 함께 이동하므로 계속 동작한다).
- 이름은 그대로 두고 **폴더만 옮기면 링크는 손댈 필요가 없다** — 해석이 파일명 기준이라 이미 맞다.

### 위키 밖에서 편집했을 때

`WIKI_ROOT`는 그냥 디렉토리다. 옵시디언 Vault로 열어도 되고, 에디터로 직접 고쳐도 되고, Dropbox/JuiceFS가 동기화해도 되고, `git checkout`이 덮어써도 된다 — **그게 정상 사용법이다.** 읽기는 항상 파일 자체를 서빙하므로 그런 편집이 즉시 보인다.

다만 그건 아직 **버전이 아니다.** 그래서:

- **쓰기/삭제할 때 자동으로**: `PUT`/`DELETE`가 건드리는 페이지의 라이브 파일이 히스토리와 다르면, 그 내용을 **먼저 별도 버전으로 커밋**하고 나서 자기 일을 한다. 작성자는 `(external edit)` — 저장 버튼을 누른 사람이 그 편집을 한 게 아니기 때문이다.
- **한 번도 안 건드린 페이지는 스윕으로**: `POST /reconcile`(MCP `reconcile` 툴)이 위키 전체를 훑어 같은 규칙을 적용한다. 여러 번 돌려도 안전하고, 이미 동기 상태면 아무것도 안 한다. 페이지 내용은 절대 바꾸지 않는다 — 히스토리만 쓴다.
- **`WIKI_RECONCILE_ON_STARTUP=true`**: 앱 시작 시 스윕을 1회 돌린다. 앱이 꺼져 있는 동안의 편집이 정확히 이게 잡으려는 대상이다. **기본값은 꺼짐** — 아직 아무도 요청하지 않은 위키에 쓰기를 하는 동작이라, 오래 방치된 Vault에서 첫 스윕이 페이지 다수에 버전을 한꺼번에 추가할 수 있다. `POST /reconcile`로 무슨 일이 일어나는지 먼저 확인하고 켜는 걸 권한다.
- **캡처했다는 사실은 로그 한 줄로만 남는다.** 캡처가 커밋에 성공하면 위키가 INFO 한 줄을 적는다 — 무엇을 몇 글자 커밋했는지, 그리고 이 요청이 그 파일을 곧 덮어쓰거나 지운다는 것. `docker logs`에서 `moziwiki.storage.local`로 찾으면 된다. 청크 사이에 쉬면서 쓰는 임포터처럼 위키가 막을 수도 경고할 수도 없는 외부 라이터에 대해서는 **이게 유일한 흔적**이라(스펙 문서 §4.5), `WIKI_LOG_LEVEL`을 `INFO` 위로 올리면 그 흔적도 같이 사라진다.

인덱스도 워처도 쓰지 않는다. 스윕은 파일 내용을 히스토리의 HEAD와 직접 비교하는데, 이 위키 110페이지 기준 **약 35ms**다 — `/recent-changes`·`/graph`와 같은 요청당 O(페이지 수) 비용 모델이다(스펙 문서 §4.1). mtime 비교로 더 싸게 만들 수는 없다: `.md`는 항상 `.srcs`보다 **나중에** 기록되므로 정상 저장된 페이지도 전부 "수정됨"으로 잡힌다(실측 110/110 오탐). 쓸모 있게 하려면 페이지별 mtime을 저장해야 하는데, 그게 바로 §4.1이 안 만들기로 한 인덱스다.

## Vault 백업 — 두 번째 사본

`.srcs`를 기준으로 적었지만 RCS도 마찬가지다. 이력이 `WIKI_ROOT` 안에 있기 때문이다. `.srcs`는 **페이지 안에서만** 시간을 안다. 위키 전체의 "어제 상태"도, 옵시디언에서 그냥 지운
페이지도(툼스톤조차 안 남는다), `.srcs` 자체의 손실도 다루지 못한다. 무엇보다 `.srcs`는
`WIKI_ROOT` **안에** 있어서 `rm -rf wiki_data` 한 번에 라이브 내용과 전체 히스토리가 함께 사라진다.

그래서 Vault 디렉토리 자체를 별도 git 저장소로 두고 타이머가 스냅샷을 뜬다 —
`tools/vault-snapshot/`. 여기서 **git은 페이지 히스토리가 아니다**(그건 `.srcs`가 맡는다).
Vault 전체의 시점 스냅샷이고, 위키 UI·API·MCP 어디에도 노출되지 않는다.

```bash
./tools/vault-snapshot/init-vault-repo.sh   # git 저장소(.git은 Vault 밖) + 규칙 파일 설치
./tools/vault-snapshot/snapshot.sh          # 손으로 한 번
./tools/vault-snapshot/install-launchd.sh   # 15분 타이머 (macOS)
```

- **단방향이다.** 커밋·push만 하고 pull도 checkout도 하지 않는다. 양방향 동기화는 언젠가
  `.srcs`를 머지하는데, RCS 델타 체인의 라인 단위 머지는 그 페이지의 히스토리 전체를 조용히 파괴한다
- **순서는 `reconcile` → `commit` → `push`.** 반대로 하면 `.md`와 `.srcs`가 어긋난 상태가
  스냅샷에 박제되고, 복구 시 어떤 버전도 기록하지 않은 내용이 되살아난다
- **원격은 선택이고 나중에 붙여도 소급된다.** 없으면 사고(실수로 삭제·덮어쓰기)에는 강하지만
  재해(디스크 고장)에는 무방비다. `git -C wiki_data remote add backup <어디든>` 하면 그동안 쌓인
  스냅샷 전부가 한 번에 올라간다
- **멈추면 위키가 말한다.** 스냅샷 도구가 `WIKI_ROOT`에 남기는 상태 파일을 위키가 읽어
  `GET /health`와 모든 페이지 상단 배너로 보고한다(`WIKI_SNAPSHOT_STALE_AFTER_HOURS`, 기본 24h,
  `0`이면 끔). 웨지된 스크립트는 자기가 웨지됐다고 알릴 수 없으니 **검사자가 검사 대상과 달라야**
  하고, 위키는 이미 돌고 있고 사람이 이미 보는 곳이다. 위키가 하는 일은 파일 하나 읽기 —
  git도 백업도 모른다. 상태 파일이 없으면 "미설치"로 보고 경고하지 않는다
- **7일마다 복구를 실제로 증명한다.** clone해서 복구된 바이트를 라이브 Vault와 비교한다.
  `git status`는 양쪽에 같은 필터를 적용해서 line-ending 손상을 못 본다(실측).
  실패하면 다음 3틱까지 즉시 재시도하고 그 뒤로는 다시 주기로 돌아간다 — 스스로 낫지 않는
  실패가 15분마다 전체 clone을 무기한 돌리던 것을 라운드 51에서 막았다
- **복구는 `git clone`이 전부다.** 자세한 절차와 검증 포인트는 `tools/vault-snapshot/README.md`

## 라이선스

Apache 2.0 ([`LICENSE`](LICENSE)) — 의존하는 SimpleRCS와 동일.
