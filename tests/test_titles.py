import unicodedata

import pytest

from moziwiki.titles import find


@pytest.mark.parametrize(
    "typed",
    # 회의록 as it is typed, one key after another
    [
        "ㅎ",
        "호",
        "회",
        "횡",
        "회으",
        "회의",
        "회읠",
        "회의로",
        "회의록",
        "ㅎㅇㄹ",
        "의록",
        "회의 배포",
        "배포 회의",
        "ㅂㅍ ㅎㅇㄹ",
    ],
)
def test_a_name_is_found_while_it_is_typed(typed):
    found = find(["배포 회의록.md", "장보기.md"], typed, 10)
    assert found == ["배포 회의록.md"]


@pytest.mark.parametrize(("typed", "name"), [("각", "가구"), ("닭", "달그림자"), ("갃", "각시"), ("갂", "가까이")])
def test_the_last_consonant_may_begin_the_next_syllable(typed, name):
    assert find([f"{name}.md", f"{typed}.md", "나무.md"], typed, 10) == [f"{typed}.md", f"{name}.md"]


@pytest.mark.parametrize(("typed", "name"), [("구", "권한"), ("으", "의견"), ("고", "과제")])
def test_the_vowel_may_lack_its_second_part(typed, name):
    assert find([f"{name}.md", "기타.md", "하나.md"], typed, 10) == [f"{name}.md"]


@pytest.mark.parametrize(("typed", "name"), [("갑", "값"), ("달", "닭"), ("일", "읽기"), ("안", "않음")])
def test_the_final_may_lack_its_second_part(typed, name):
    assert find([f"{name}.md", "기타.md"], typed, 10) == [f"{name}.md"]


@pytest.mark.parametrize(("typed", "name"), [("ㅂㄳ", "보고서"), ("ㄳ", "검색"), ("ㄶ", "농협"), ("ㄳㅇ", "감사원")])
def test_two_initials_may_come_as_one_character(typed, name):
    assert find([f"{name}.md", "기타.md"], typed, 10) == [f"{name}.md"]


def test_only_the_last_syllable_is_unfinished():
    assert find(["강배포.md"], "가 배포", 10) == []
    assert find(["강배포.md"], "배포 가", 10) == ["강배포.md"]


def test_case_and_composition_do_not_matter():
    decomposed = unicodedata.normalize("NFD", "회의 Plan.md")
    assert find([decomposed], "회의 pLAN", 10) == [decomposed]
    assert find(["회의 Plan.md"], unicodedata.normalize("NFD", "회의"), 10) == ["회의 Plan.md"]


def test_what_is_typed_is_not_a_pattern():
    assert find(["a.b.md", "axb.md"], "a.b", 10) == ["a.b.md"]
    assert find(["(draft.md"], "(", 10) == ["(draft.md"]


def test_the_closest_come_first():
    paths = ["plan/old.md", "My plan.md", "Plan-B.md", "x/plan.md", "Plan A.md"]
    assert find(paths, "plan", 10) == ["x/plan.md", "Plan A.md", "Plan-B.md", "My plan.md", "plan/old.md"]
    assert find(paths, "plan", 2) == ["x/plan.md", "Plan A.md"]
    assert find(paths, "  ", 2) == []
