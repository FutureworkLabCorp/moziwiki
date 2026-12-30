"""<<TitleIndex()>>: every page under its first letter. <<TitleIndex(가)>>: one letter's."""

import unicodedata

from markupsafe import Markup

from moziwiki.markup import page_name


def _key(name):
    """A digit, a Latin capital, or the first syllable of a Hangul initial (가, 까, 나, ...)."""
    first = unicodedata.normalize("NFC", name)[:1].upper()
    if first.isascii() and first.isalnum():
        return first
    if "가" <= first <= "힣":
        # 588 syllables share each initial consonant.
        return chr(ord("가") + (ord(first) - ord("가")) // 588 * 588)
    return "Others"


def macro(wiki, args):
    groups = {}
    for path in sorted(wiki.pages, key=lambda path: page_name(path).casefold()):
        groups.setdefault(_key(page_name(path)), []).append(path)
    keys = sorted(groups, key=lambda key: (key == "Others", key))
    if only := args.strip():
        only = "Others" if only.lower() == "others" else _key(only)
        keys = [key for key in keys if key == only]
    if not keys:
        return "No such pages."
    index = Markup(" | ").join(Markup('<a href="#index-{0}">{0}</a>').format(key) for key in keys)
    out = Markup("<p>{}</p>\n").format(index)
    for key in keys:
        links = Markup("").join(Markup("<li>{}</li>\n").format(wiki.link(path)) for path in groups[key])
        out += Markup('<h3 id="index-{0}">{0}</h3>\n<ul>\n{1}</ul>\n').format(key, links)
    return out
