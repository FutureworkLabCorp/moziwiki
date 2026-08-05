# SimpleRCS Wiki

파일시스템 기반 Obsidian 스타일 위키. 버전 관리를 별도 DB나 로그 포맷 없이 [SimpleRCS](https://github.com/FutureworkLabCorp/SimpleRCS)(리버스-델타 버전관리 라이브러리) 하나로 해결한다 — 페이지 히스토리도, 위키 전역 "최근 변경"도, 전부 SimpleRCS의 `commit`/`log`/`diff`를 그대로 재사용.

원래 [FutureworkLabCorp/SimpleRCS](https://github.com/FutureworkLabCorp/SimpleRCS)의 `poc/gpc-188-wiki-api` 브랜치에서 GPC-188 POC로 시작해서, 위키 자체가 완성된 뒤 독립 프로젝트로 분리됨(커밋 히스토리는 그대로 가져옴 — `git log` 참고). SimpleRCS는 이제 git 의존성으로 참조만 한다.

## 핵심 원칙

1. **버전관리는 SimpleRCS만 쓴다.** 별도 DB/로그 포맷을 새로 들여오지 않는다.
2. **최대한 가볍게.** 빌드 스텝 없음, JS 프레임워크 없음, 별도 DB/캐시 서버 없음. 서버 렌더 HTML + 바닐라 JS(에디터 저장 버튼, 그래프 뷰 force-layout)뿐.

자세한 설계 근거는 [`docs/SPEC.md`](docs/SPEC.md) 참고.

## 기능

- 페이지 CRUD, 버전 히스토리, 버전 간 diff — 전부 SimpleRCS 위에서
- 옵시디언 마크다운: `[[위키링크]]`, `![[임베드]]`, `#태그`, `%%코멘트%%`, YAML 프론트매터, `> [!type]` 콜아웃, `^블록참조`, 인라인/블록 수식(KaTeX)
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
  main.py              # FastAPI 앱 엔트리포인트
  markup.py             # 프론트매터/위키링크/태그 추출 — 순수 함수, mistune 비의존
  render.py              # mistune 파이프라인 조립 (위키링크/태그/콜아웃/블록참조/수식 플러그인)
  callout.py, blockref.py  # 옵시디언 콜아웃 / 블록 참조 — mistune 커스텀 그래머 플러그인
  templates.py            # HTML 셸 + CSS (템플릿 엔진 없음, f-string)
  storage/
    base.py                # WikiStorage 추상 인터페이스
    local.py                # SimpleRCS 기반 로컬 파일시스템 구현
  routers/
    pages.py                # JSON API (/pages)
    wiki.py                  # 위키 전역 JSON (/recent-changes, /graph)
    views.py                  # 서버렌더 HTML 뷰 (/wiki/*)
    assets.py                  # 정적 자산 서빙
```

`wiki_api/storage/local.py`가 SimpleRCS를 참조하는 유일한 지점 — `from simple_rcs.simple_rcs import SimpleRCS` 한 줄. 이 결합이 최소한이라 원래 저장소에서 분리하기 쉬웠고, 나중에 Linkbrain-server가 이 위키를 통합할 때도 같은 방식(git 의존성)으로 붙이면 된다.

## 라이선스

Apache 2.0 ([`LICENSE`](LICENSE)) — 의존하는 SimpleRCS와 동일.
