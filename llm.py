import asyncio
import json
import logging
import re
import urllib.request
from datetime import date as date_type
from decimal import Decimal, DivisionByZero, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP

from google import genai
from google.genai import types

from config import CATEGORIES, GEMINI_API_KEY
from utils import extract_date

logger = logging.getLogger(__name__)

# We never pass tools/functions, so the SDK's one-time AFC advisory (logged via
# this logger name) is a false positive — silence it rather than clutter the log.
logging.getLogger("google_genai.models").setLevel(logging.ERROR)

_MODEL = "gemini-flash-lite-latest"

_EXPENSE_SCHEMA = {
    "type": "object",
    "properties": {
        "date": {
            "type": "string",
            "nullable": True,
            "description": "YYYY-MM-DD if a date/day is mentioned in the message, else null",
        },
        "item": {"type": "string", "description": "short description of what was purchased"},
        "price": {"type": "number", "description": "amount spent, as a positive number"},
        "category": {"type": "string", "enum": CATEGORIES},
    },
    "required": ["date", "item", "price", "category"],
}

_INCOME_SCHEMA = {
    "type": "object",
    "properties": {
        "date": {
            "type": "string",
            "nullable": True,
            "description": "YYYY-MM-DD if a date/day is mentioned in the message, else null",
        },
        "amount": {"type": "number", "description": "amount received, as a positive number"},
        "description": {"type": "string", "description": "free text describing the income source"},
    },
    "required": ["date", "amount", "description"],
}

_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

def find_explicit_category(text: str):
    """If the user's raw text already names one of the fixed categories
    (any case, whole word), return its canonically-cased form. This overrides
    whatever the LLM/fallback would have guessed, and skips the confirm-category
    keyboard entirely since the user already said exactly what they meant."""
    for category in CATEGORIES:
        if re.search(r"\b" + re.escape(category) + r"\b", text, re.IGNORECASE):
            return category
    return None


_CATEGORY_PAIR_RE = re.compile(
    r"\b(" + "|".join(re.escape(c) for c in CATEGORIES) + r")\b[\s,/&+>-]*\b(" + "|".join(re.escape(c) for c in CATEGORIES) + r")\b",
    re.IGNORECASE,
)


def find_category_pair(text: str):
    """Two category names written right after each other ("12 lunch FNB Shopping")
    mean category + sub category. Returns (cat1, cat2, text_without_the_pair)
    with canonical casing, or None."""
    m = _CATEGORY_PAIR_RE.search(text)
    if not m:
        return None
    canon = {c.lower(): c for c in CATEGORIES}
    remaining = re.sub(r"\s{2,}", " ", text[: m.start()] + " " + text[m.end() :]).strip(" ,-")
    return canon[m.group(1).lower()], canon[m.group(2).lower()], remaining


_CATEGORY_KEYWORDS = {
    "FNB": ["lunch", "dinner", "breakfast", "brunch", "coffee", "food", "restaurant", "hawker", "snack",
            "bubble tea", "milk tea", "grocery", "groceries", "makan"],
    "Transport": ["grab", "mrt", "bus", "taxi", "gojek", "petrol", "parking", "ez-link", "ezlink", "cab"],
    "Travel": ["flight", "hotel", "airbnb", "trip", "vacation", "airasia", "scoot", "visa fee"],
    "Shopping": ["shopee", "lazada", "clothes", "shirt", "shoes", "amazon", "taobao", "bag"],
    "Subscription": ["netflix", "spotify", "youtube", "subscription", "icloud", "chatgpt", "claude"],
    "Entertainment": ["movie", "cinema", "concert", "game", "steam", "karaoke", "ktv"],
    "Alcohol": ["beer", "wine", "whisky", "whiskey", "cocktail", "bar", "liquor"],
    "Gifts": ["gift", "present", "ang bao", "angbao"],
    "Hobbies": ["hobby", "craft", "gym", "yoga", "class"],
    "Investment": ["stock", "crypto", "invest", "etf", "bitcoin"],
    "Allowance": ["allowance", "pocket money"],
}


def _fallback_category(item: str) -> str:
    lowered = item.lower()
    for category, keywords in _CATEGORY_KEYWORDS.items():
        if any(re.search(r"\b" + re.escape(kw) + r"\b", lowered) for kw in keywords):
            return category
    return "Misc"


# Numbers joined by +, -, *, / with optional parentheses (e.g. "100/3",
# "50+20-5", "(3.6*4)-2"). Normal precedence: * and / bind tighter than +/-.
_NUM = r"\d+(?:\.\d+)?"
_TERM = r"\(*\s*" + _NUM + r"\s*\)*"
_ARITHMETIC_CHAIN = re.compile(r"(?<![\w.])" + _TERM + r"(?:\s*[+\-*/]\s*" + _TERM + r")+(?![\w.])")
_ARITHMETIC_TOKEN = re.compile(_NUM + r"|[+\-*/()]")


def _eval_arithmetic(expr: str) -> Decimal:
    tokens = _ARITHMETIC_TOKEN.findall(expr)
    pos = 0

    def peek():
        return tokens[pos] if pos < len(tokens) else None

    def parse_expr() -> Decimal:
        nonlocal pos
        value = parse_term()
        while peek() in ("+", "-"):
            op = tokens[pos]
            pos += 1
            rhs = parse_term()
            value = value + rhs if op == "+" else value - rhs
        return value

    def parse_term() -> Decimal:
        nonlocal pos
        value = parse_atom()
        while peek() in ("*", "/"):
            op = tokens[pos]
            pos += 1
            rhs = parse_atom()
            value = value * rhs if op == "*" else value / rhs
        return value

    def parse_atom() -> Decimal:
        nonlocal pos
        tok = peek()
        if tok == "(":
            pos += 1
            value = parse_expr()
            if peek() != ")":
                raise IndexError("unbalanced parentheses")
            pos += 1
            return value
        if tok is None or tok in "+-*/)":
            raise IndexError("unexpected token")
        pos += 1
        return Decimal(tok)

    result = parse_expr()
    if pos != len(tokens):
        raise IndexError("trailing tokens")
    return result


def _apply_arithmetic(text: str, today: date_type) -> str:
    """Replaces a standalone +/-// amount expression with its computed
    value, rounded UP to 2dp (e.g. "100/3 lunch" -> "33.34 lunch"), so
    downstream price parsing (Gemini or the regex fallback) just sees a
    plain number. A pure "/"-only chain of 2 or 3 whole numbers that also
    parses as a valid DD/MM or DD/MM/YY(YY) date (e.g. "15/3" or
    "12/3/2025") is left alone, since dates never use +/- and that's the
    only real ambiguity with this feature."""
    m = _ARITHMETIC_CHAIN.search(text)
    if not m:
        return text

    expr = m.group()
    parts = re.split(r"\s*[+\-*/]\s*", expr)
    ops = re.findall(r"[+\-*/]", expr)

    if "(" not in expr and all(op == "/" for op in ops) and len(parts) in (2, 3) and all("." not in p for p in parts):
        try:
            day, month = int(parts[0]), int(parts[1])
            year = today.year
            if len(parts) == 3:
                year_str = parts[2]
                if len(year_str) == 4:
                    year = int(year_str)
                elif len(year_str) == 2:
                    year = 2000 + int(year_str)
                else:
                    year = None
            if year is not None:
                date_type(year, month, day)
                return text  # looks like a DD/MM(/YY(YY)) date -- let extract_date handle it
        except ValueError:
            pass

    try:
        value = _eval_arithmetic(expr).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    except (InvalidOperation, DivisionByZero, ZeroDivisionError, IndexError):
        return text

    return text[: m.start()] + str(value) + text[m.end() :]


class CurrencyError(Exception):
    """Raised when a foreign-currency amount can't be converted to SGD."""


# Only an explicitly written currency code counts (e.g. "267 usd", "usd 267").
_CURRENCIES = (
    "usd eur gbp jpy myr aud cny rmb hkd thb idr krw twd inr nzd cad chf php vnd aed sar"
).split()
_CCY = "|".join(_CURRENCIES)
_CCY_AFTER = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)\s*(" + _CCY + r")\b", re.IGNORECASE)
_CCY_BEFORE = re.compile(r"\b(" + _CCY + r")\s*(\d[\d,]*(?:\.\d+)?)(?![\w.])", re.IGNORECASE)
_FX_API = "https://api.frankfurter.dev/v1/{when}?base={base}&symbols=SGD"
_fx_cache: dict = {}


def _extract_foreign_amount(text: str):
    """Returns (amount_str, CODE, text_with_currency_removed) or None. The
    amount is left in the text as a bare number so the normal parsers see it."""
    m = _CCY_AFTER.search(text)
    if m:
        amount, code = m.group(1), m.group(2)
    else:
        m = _CCY_BEFORE.search(text)
        if not m:
            return None
        code, amount = m.group(1), m.group(2)
    code = code.upper()
    stripped = text[: m.start()] + amount.replace(",", "") + text[m.end() :]
    return amount.replace(",", ""), ("CNY" if code == "RMB" else code), stripped


def _fetch_sgd_rate(code: str, when: date_type) -> Decimal:
    """SGD per 1 unit of `code` on `when` (ECB reference rate via Frankfurter;
    weekends/holidays use the previous business day). Falls back to the latest
    rate if that date isn't published yet (today / future)."""
    key = (code, when)
    if key in _fx_cache:
        return _fx_cache[key]
    for endpoint in (when.isoformat(), "latest"):
        try:
            url = _FX_API.format(when=endpoint, base=code)
            with urllib.request.urlopen(url, timeout=10) as resp:
                rate = Decimal(str(json.load(resp)["rates"]["SGD"]))
            _fx_cache[key] = rate
            return rate
        except Exception:
            logger.warning("FX lookup failed for %s on %s", code, endpoint, exc_info=True)
    raise CurrencyError(f"Couldn't fetch the {code}→SGD rate")


_FEE_AMOUNT = r"\d[\d,]*(?:\.\d+)?"
_FEE_CODE = _CCY + "|sgd"
_FEE_RE = re.compile(
    r"^\s*(?:(?P<c1>" + _FEE_CODE + r")\s*)?\$?\s*(?P<amt>" + _FEE_AMOUNT + r")\s*(?P<c2>" + _FEE_CODE + r")?\s*$",
    re.IGNORECASE,
)


def parse_fee_reply(text: str):
    """A reply that is nothing but an amount, optionally with a currency code
    ("2.5", "2.5 usd", "usd 2.5", "sgd 3"). Returns (Decimal amount, CODE) —
    SGD when no currency is given — or None if it's anything else."""
    m = _FEE_RE.match(text)
    if not m:
        return None
    code = (m.group("c1") or m.group("c2") or "SGD").upper()
    return Decimal(m.group("amt").replace(",", "")), ("CNY" if code == "RMB" else code)


async def convert_to_sgd(amount: Decimal, code: str, when: date_type) -> Decimal:
    """Amount in `code` -> SGD at `when`'s rate, rounded to the cent."""
    if code == "SGD":
        return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    rate = await asyncio.to_thread(_fetch_sgd_rate, code, when)
    return (amount * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _split_amount_and_text(text: str):
    match = re.search(r"[\d,]*\d(\.\d+)?", text)
    if not match:
        return 0.0, text.strip()
    try:
        amount = float(match.group().replace(",", ""))
    except ValueError:
        return 0.0, text.strip()
    remainder = (text[: match.start()] + text[match.end() :]).strip(" -,:")
    return amount, remainder


def _fallback_parse_expense(text: str, today: date_type):
    date_found, remaining = extract_date(text, today)
    price, item = _split_amount_and_text(remaining)
    item = item or "expense"
    return {"date": date_found, "item": item, "price": price, "category": _fallback_category(item)}


def _fallback_parse_income(text: str, today: date_type):
    date_found, remaining = extract_date(text, today)
    amount, description = _split_amount_and_text(remaining)
    return {"date": date_found, "amount": amount, "description": description or "income"}


async def parse_expense(text: str, today: date_type):
    """Wrapper: handles an explicit foreign currency ("267 usd lunch"), converting
    to SGD at that day's rate and keeping the original figure in the item."""
    text = re.sub(r"\bytd\b", "yesterday", text, flags=re.IGNORECASE)
    text = _apply_arithmetic(text, today)
    foreign = _extract_foreign_amount(text)
    if not foreign:
        return await _parse_expense(text, today)

    amount_str, code, stripped = foreign
    result = await _parse_expense(stripped, today)
    rate = await asyncio.to_thread(_fetch_sgd_rate, code, result["date"] or today)
    original = result["price"]
    result["price"] = float((Decimal(str(original)) * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    result["item"] = f"{result['item']} ({original:,.2f} {code})"
    return result


async def _parse_expense(text: str, today: date_type):
    """Parse a free-text expense message into date/item/price/category.

    Tries Gemini first for flexible language understanding; falls back to a
    simple regex + keyword parser if Gemini isn't configured or errors. If the
    user's raw text already names a fixed category explicitly, that always
    wins over whatever Gemini/fallback guessed (result["category_explicit"]
    tells the caller so it can skip the confirm-category keyboard).

    A leading arithmetic amount (+, -, /, e.g. "100/3 lunch" to split a bill
    three ways) is resolved to a plain number up front, rounded UP to 2dp,
    before either parser sees the text.
    """
    text = re.sub(r"\bytd\b", "yesterday", text, flags=re.IGNORECASE)
    text = _apply_arithmetic(text, today)
    pair = find_category_pair(text)
    sub_category = None
    if pair:
        explicit_category, sub_category, text = pair
    else:
        explicit_category = find_explicit_category(text)

    if _client:
        try:
            response = await _client.aio.models.generate_content(
                model=_MODEL,
                contents=text,
                config=types.GenerateContentConfig(
                    system_instruction=(
                        f"Today's date is {today.isoformat()} ({today.strftime('%A')}). "
                        "The user is logging a personal expense in free text, e.g. '3.9 lunch' "
                        "or '25 grab to office yesterday'. Extract: "
                        "date (YYYY-MM-DD if a date/day is mentioned, else null), "
                        "item (short description of the purchase), "
                        "price (the amount spent, as a positive number), "
                        f"and category (pick the single best match from exactly this list: "
                        f"{', '.join(CATEGORIES)})."
                    ),
                    response_mime_type="application/json",
                    response_schema=_EXPENSE_SCHEMA,
                    temperature=0,
                ),
            )
            data = json.loads(response.text)
            date_str = data.get("date")
            category = data.get("category")
            result = {
                "date": date_type.fromisoformat(date_str) if date_str else None,
                "item": data["item"],
                "price": float(data["price"]),
                "category": category if category in CATEGORIES else _fallback_category(data["item"]),
            }
            result["category"] = explicit_category or result["category"]
            result["category_explicit"] = explicit_category is not None
            result["sub_category"] = sub_category
            return result
        except Exception:
            logger.exception("Gemini call failed while parsing expense")

    result = _fallback_parse_expense(text, today)
    result["category"] = explicit_category or result["category"]
    result["category_explicit"] = explicit_category is not None
    result["sub_category"] = sub_category
    return result


async def parse_income(text: str, today: date_type):
    """Parse a free-text income message into date/amount/description.

    Tries Gemini first; falls back to a simple regex parser if Gemini isn't
    configured or errors. If the raw text is nothing but an amount (and
    optionally a date phrase, e.g. '3200' or '3200 yesterday'), the
    description defaults to "salary" regardless of what either parser
    guessed — salary is the income /income gets used for bare-number-only.
    """
    text = re.sub(r"\bytd\b", "yesterday", text, flags=re.IGNORECASE)
    _, remaining = extract_date(text, today)
    _, remaining = _split_amount_and_text(remaining)
    bare_amount_only = not remaining.strip()

    if _client:
        try:
            response = await _client.aio.models.generate_content(
                model=_MODEL,
                contents=text,
                config=types.GenerateContentConfig(
                    system_instruction=(
                        f"Today's date is {today.isoformat()} ({today.strftime('%A')}). "
                        "The user is logging personal income in free text, e.g. '1221 salary'. "
                        "Extract: date (YYYY-MM-DD if a date/day is mentioned, else null), "
                        "amount (the amount received, as a positive number), "
                        "and description (free text describing the income source)."
                    ),
                    response_mime_type="application/json",
                    response_schema=_INCOME_SCHEMA,
                    temperature=0,
                ),
            )
            data = json.loads(response.text)
            date_str = data.get("date")
            return {
                "date": date_type.fromisoformat(date_str) if date_str else None,
                "amount": float(data["amount"]),
                "description": "salary" if bare_amount_only else data["description"],
            }
        except Exception:
            logger.exception("Gemini call failed while parsing income")

    result = _fallback_parse_income(text, today)
    if bare_amount_only:
        result["description"] = "salary"
    return result
