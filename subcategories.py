"""Category / sub category detection with singular-plural standardisation.

A message names a category (any of config.CATEGORIES, singular or plural:
"investments" -> Investment) and may follow it directly with a sub category.
A sub category must already exist: either another main category name or a
value already present in column E of the out sheet. Singular/plural forms
collapse to one spelling ("snack"/"snacks" -> whichever the sheet uses most).
"""

import re
import time
from collections import Counter

from config import CATEGORIES

_CACHE_TTL_SECONDS = 300
_cache = {"at": 0.0, "subs": {}}

_WORD = re.compile(r"[A-Za-z][A-Za-z'&]*")
_SEP = r"[\s,/&+>\-]*"


def _word_key(word: str) -> str:
    w = word.lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("es") and w[:-2].endswith(("s", "x", "ch", "sh")):
        return w[:-2]
    if len(w) > 2 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def key_of(phrase: str) -> str:
    return " ".join(_word_key(w) for w in _WORD.findall(phrase))


_CATEGORY_BY_KEY = {key_of(c): c for c in CATEGORIES}


def _load_known_subs() -> dict:
    """key -> canonical spelling. Main categories always win; otherwise the
    spelling used most often in column E (ties: first seen)."""
    subs: dict = {}
    try:
        import sheets

        counts: dict = {}
        order: dict = {}
        for value in sheets.get_sub_category_values():
            value = str(value).strip()
            if not value:
                continue
            k = key_of(value)
            if not k:
                continue
            counts.setdefault(k, Counter())[value] += 1
            order.setdefault(k, len(order))
        for k, c in counts.items():
            best = max(c.items(), key=lambda kv: kv[1])[0]
            subs[k] = best
    except Exception:
        pass  # sheet unreachable: main categories alone still work
    subs.update(_CATEGORY_BY_KEY)
    return subs


def known_subs() -> dict:
    if time.time() - _cache["at"] > _CACHE_TTL_SECONDS:
        _cache["subs"] = _load_known_subs()
        _cache["at"] = time.time()
    return _cache["subs"]


def remember_sub(sub: str):
    """Add a just-logged sub category to the cache so it's usable immediately."""
    known_subs()[key_of(sub)] = known_subs().get(key_of(sub), sub)


def canonical_sub(phrase: str):
    """A known sub category matching `phrase` (case/plural-insensitive), else None."""
    return known_subs().get(key_of(phrase))


def find_category(text: str):
    """First word that is a main category (singular or plural, any case) ->
    canonical category, else None."""
    for m in _WORD.finditer(text):
        cat = _CATEGORY_BY_KEY.get(_word_key(m.group()))
        if cat:
            return cat
    return None


def resolve(text: str):
    """-> (category_or_None, sub_or_None, text).

    If a main category word is directly followed by a known sub category, the
    category and sub are returned and both phrases are removed from the text.
    Otherwise the text comes back unchanged (sub None) and category is the
    first category word found, if any.
    """
    subs = known_subs()
    for m in _WORD.finditer(text):
        cat = _CATEGORY_BY_KEY.get(_word_key(m.group()))
        if not cat:
            continue
        tail = text[m.end() :]
        sep = re.match(_SEP, tail)
        after = tail[sep.end() :]
        words = list(_WORD.finditer(after))
        # Sub category = 1-3 directly adjacent words, longest match first.
        for n in (3, 2, 1):
            if len(words) < n:
                continue
            # words must be adjacent (only spaces between)
            span_ok = all(
                after[words[i].end() : words[i + 1].start()].strip() == "" for i in range(n - 1)
            ) and words[0].start() == 0
            if not span_ok:
                continue
            phrase = after[: words[n - 1].end()]
            sub = subs.get(key_of(phrase))
            if sub and key_of(phrase) != key_of(cat):
                remaining = text[: m.start()] + " " + after[words[n - 1].end() :]
                remaining = re.sub(r"\s{2,}", " ", remaining).strip(" ,-")
                return cat, sub, remaining
        return cat, None, text
    return None, None, text
