"""Natural-language filter parsing and conservative listing matching."""
from __future__ import annotations

import re
import unicodedata
from typing import Any

TOKEN_RE = re.compile(r"[\w]+(?:[.+][\w]+)*", re.UNICODE)
CAPACITIES = {16, 32, 64, 128, 256, 512, 1024, 2048}

# Azerbaijani, Turkish, Russian-friendly transliterations, and common chat shorthand.
STOP_WORDS = {
    "men", "mene", "mən", "mənə", "zehmet", "zehmət", "xahis", "xahiş",
    "olsa", "olarmi", "olarmı", "olar", "lazim", "lazimdir", "lazımdır",
    "isteyirem", "istəyirəm", "axtar", "axtariram", "axtarıram", "axtarisi", "axtarisini", "tap", "tapin",
    "tapın", "izle", "izlə", "izleyin", "izləyin", "gonder", "göndər", "gonderin",
    "göndərin", "elan", "elani", "elanı", "elanlari", "elanları", "filtrler", "filtrleri", "filtrlerim", "filtrlerimi", "filtrleriimi", "telefon", "telefonu",
    "telefonlar", "telefonlari", "smartfon", "smartfonu", "filtr", "elave", "əlavə",
    "et", "ele", "yarat", "yaradin", "yaradın", "qur", "qoy", "indi", "olsun", "olan", "olanlari", "olanları", "varsa", "ucun", "üçün", "ile",
    "ilə", "ve", "və", "bir", "dene", "dənə", "normal", "yaxsi", "yaxşı", "ucuz", "oldumu", "oldu", "ela",
    "bahali", "bahalı", "asagi", "aşağı", "yuxari", "yuxarı", "manat", "manatdan", "manata", "azn", "gb", "tb", "yaddas", "reng",
    "yaddaş", "yaddasi", "yaddaşı", "qeder", "qədər", "kimi", "mene", "mənə",
}

CITY_ALIASES = {
    "baki": "Bakı", "baku": "Bakı", "bakida": "Bakı", "bakidan": "Bakı", "bakiya": "Bakı",
    "sumqayit": "Sumqayıt", "sumqayitda": "Sumqayıt", "sumqayitde": "Sumqayıt", "sumqayitdan": "Sumqayıt",
    "gence": "Gəncə", "gencede": "Gəncə", "ganja": "Gəncə",
    "xirdalan": "Xırdalan", "lenkeran": "Lənkəran", "seki": "Şəki",
}
KEYWORD_ALIASES = {
    "qara": ("qara", "black", "siyah"), "siyah": ("qara", "black", "siyah"),
    "ag": ("ag", "white"), "white": ("ag", "white"),
    "mavi": ("mavi", "blue"), "goy": ("goy", "blue"), "blue": ("mavi", "blue", "goy"),
    "qirmizi": ("qirmizi", "red"), "red": ("qirmizi", "red"),
    "gumus": ("gumus", "silver"), "silver": ("gumus", "silver"),
    "qizili": ("qizili", "gold"), "gold": ("qizili", "gold"),
    "kredit": ("kredit", "kreditle", "kreditli", "credit"),
    "usta": ("usta", "ustada", "ustadan", "ustanin"),
    "lombard": ("lombard", "lombarda", "lombardan"),
}
COLOR_ALIASES = {
    "qara": ("qara", "siyah", "black"), "siyah": ("qara", "siyah", "black"), "black": ("qara", "siyah", "black"),
    "ag": ("ag", "white"), "white": ("ag", "white"),
    "mavi": ("mavi", "goy", "blue"), "goy": ("mavi", "goy", "blue"), "blue": ("mavi", "goy", "blue"),
    "qirmizi": ("qirmizi", "red"), "red": ("qirmizi", "red"),
    "gumus": ("gumus", "silver"), "silver": ("gumus", "silver"),
    "qizili": ("qizili", "gold"), "gold": ("qizili", "gold"),
    "yasil": ("yasil", "green"), "green": ("yasil", "green"),
    "benovseyi": ("benovseyi", "purple"), "purple": ("benovseyi", "purple"),
    "boz": ("boz", "gray", "grey"), "gray": ("boz", "gray", "grey"), "grey": ("boz", "gray", "grey"),
    "narinci": ("narinci", "orange"), "orange": ("narinci", "orange"),
    "pink": ("pink", "ciceyi"), "ciceyi": ("pink", "ciceyi"),
}
TAPAZ_KEYWORD_ALIASES = {
    "qara": "black", "siyah": "black", "ag": "white", "mavi": "blue",
    "goy": "blue", "qirmizi": "red", "gumus": "silver", "qizili": "gold",
}


def fold(value: str) -> str:
    """Case and accent fold text so AZ/EN spellings compare consistently."""
    value = unicodedata.normalize("NFKD", value.casefold().replace("ı", "i").replace("ə", "e"))
    return "".join(ch for ch in value if not unicodedata.combining(ch))


def _capacity_token(token: str) -> str:
    token = fold(token)
    match = re.fullmatch(r"(\d{2,4})(?:gb|tb|gigabayt|terabayt)", token)
    return match.group(1) if match else token


def _parse_prices(query: str) -> tuple[str, int | None, int | None]:
    min_price: int | None = None
    max_price: int | None = None
    text = query

    def take_range(match: re.Match[str]) -> str:
        nonlocal min_price, max_price
        if match.group(3) and fold(match.group(3)) in {"gb", "tb"}:
            return match.group(0)
        first, second = int(match.group(1)), int(match.group(2))
        min_price, max_price = sorted((first, second))
        return " "

    # Explicit min/max syntax, including the original pipe-delimited format.
    for match in list(re.finditer(r"\bmin\s*:\s*(\d{2,7})", text, re.IGNORECASE)):
        min_price = int(match.group(1))
    for match in list(re.finditer(r"\bmax\s*:\s*(\d{2,7})", text, re.IGNORECASE)):
        max_price = int(match.group(1))
    text = re.sub(r"\b(?:min|max)\s*:\s*\d{2,7}", " ", text, flags=re.IGNORECASE)

    # A price range such as "1000-1500", "1000–1500 AZN" or "1000 ilə 1500 manat".
    range_re = re.compile(r"(?<!\d)(\d{3,7})\s*(?:-|–|—|ilə|ile|to)\s*(\d{3,7})(?:\s*(azn|manat(?:a|dan)?|₼|gb|tb))?", re.IGNORECASE)
    text = range_re.sub(take_range, text)

    # Currency amounts are interpreted by direction: "1500 AZN yuxarı"
    # is a minimum, "1500 AZN aşağı" is a maximum. A bare currency amount
    # is treated as the user's upper budget.
    currency_re = re.compile(
        r"(\d{3,7})\s*(?:manatdan|manata|manat|azn(?:\s*[- ]?(?:den|dən|dan))?|₼)\s*(?:(?:qeder|qədər|ucuz|asagi|aşağı|baha|yuxari|yuxarı))?",
        re.IGNORECASE,
    )
    def take_currency(match: re.Match[str]) -> str:
        nonlocal min_price, max_price
        value = int(match.group(1))
        direction = fold(match.group(0))
        if any(word in direction for word in ("baha", "yuxari")):
            min_price = value
        else:
            max_price = value
        return " "
    text = currency_re.sub(take_currency, text)

    # Bound forms: "max 1500", "1500 manatdan ucuz", "2000-dən baha".
    max_patterns = (
        r"\b(?:maximum|max|maksimum|en cox|ən çox|qeder|qədər)\s*[:\-]?\s*(\d{3,7})",
        r"(\d{3,7})\s*(?:asagi|aşağı|ucuz)",
        r"(\d{3,7})\s*[- ]?(?:den|dən|dan|dən)\s*(?:ucuz|asagi|aşağı|cox olmasin|çox olmasın)",
    )
    min_patterns = (
        r"\b(?:minimum|min|en azi|ən az|minimumu)\s*[:\-]?\s*(\d{3,7})",
        r"(\d{3,7})\s*(?:yuxari|yuxarı|baha)",
        r"(\d{3,7})\s*[- ]?(?:den|dən|dan)\s*(?:baha|yuxari|yuxarı)",
    )
    for pattern in max_patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            value = next((int(g) for g in match.groups() if g and g.isdigit()), None)
            if value is not None:
                max_price = value
        text = re.sub(pattern, " ", text, flags=re.IGNORECASE)
    for pattern in min_patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            value = next((int(g) for g in match.groups() if g and g.isdigit()), None)
            if value is not None:
                min_price = value
        text = re.sub(pattern, " ", text, flags=re.IGNORECASE)

    if min_price is not None and max_price is not None and min_price > max_price:
        min_price, max_price = max_price, min_price
    return text, min_price, max_price


def parse_filter(query: str) -> dict[str, Any]:
    """Accept command syntax or a normal request such as
    'mənə iPhone 15 Pro 256 GB tap, 1500 manatdan ucuz, kredit olmasın'.
    """
    if not query or not query.strip():
        raise ValueError("Axtarış üçün telefon modelini yaz, məsələn: iPhone 15 Pro 256 GB.")

    original = query.strip()
    text, min_price, max_price = _parse_prices(original)
    exclude: list[str] = []

    # Seller preference is a structured condition because seller type is shown
    # on the detail page, not reliably in the listing title.
    seller_type: str | None = None
    seller_patterns = (
        r"\b(?:magaza|mağaza|store|shop)\s+(?:olmasin|olmasın|istemirem|istəmirəm|yox)\b",
        r"\b(?:ferdi|fərdi)\s+(?:satici|satıcı)(?:\s+olsun)?\b",
    )
    for pattern in seller_patterns:
        if re.search(pattern, text, flags=re.IGNORECASE):
            seller_type = "individual"
            text = re.sub(pattern, " ", text, flags=re.IGNORECASE)
    if seller_type:
        # "yeni fərdi satıcı olsun" is conversational filler; "yeni" here
        # describes the preference, not a required title word.
        text = re.sub(r"\b(yeni|elan|satici|satıcı|ferdi|fərdi)\b", " ", text, flags=re.IGNORECASE)

    # Negative words can be written as -kredit or "kredit olmasın".
    for match in re.finditer(r"(?:^|\s)-([\w]+)", text, re.UNICODE):
        exclude.append(_capacity_token(match.group(1)))
    for match in re.finditer(r"([\w]+)\s+(?:olmasin|olmasın|istemirem|istəmirəm|yox|olmasin)", text, re.IGNORECASE):
        exclude.append(_capacity_token(match.group(1)))
    shorthand_excludes = {"kreditsiz": "kredit", "lombardsiz": "lombard", "ustasiz": "usta"}
    for raw, canonical in shorthand_excludes.items():
        if re.search(rf"(?<!\w){raw}(?!\w)", fold(text)):
            exclude.append(canonical)
    text = re.sub(r"(?:^|\s)-[\w]+", " ", text)
    text = re.sub(r"[\w]+\s+(?:olmasin|olmasın|istemirem|istəmirəm|yox)", " ", text, flags=re.IGNORECASE)

    city: str | None = None
    folded_text = fold(text)
    for alias, city_name in CITY_ALIASES.items():
        if re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", folded_text):
            city = city_name
            text = re.sub(rf"(?<!\w){re.escape(alias)}(?!\w)", " ", text, flags=re.IGNORECASE)
            break

    capacity_any: list[str] = []
    storage_range = re.search(r"\b(32|64|128|256|512|1024|2048)\s*[-–—]\s*(32|64|128|256|512|1024|2048)\s*(?:gb|tb)\b", text, re.IGNORECASE)
    if storage_range:
        capacity_any = [storage_range.group(1), storage_range.group(2)]
        text = text[:storage_range.start()] + " " + text[storage_range.end():]

    include: list[str] = []
    colors: list[str] = []
    for raw_token in TOKEN_RE.findall(text):
        token = raw_token.lstrip("-")
        token = _capacity_token(token)
        token = fold(token)
        if token in CITY_ALIASES:
            city = city or CITY_ALIASES[token]
            continue
        if token in shorthand_excludes:
            exclude.append(shorthand_excludes[token])
            continue
        if token in COLOR_ALIASES:
            colors.append(token)
            continue
        if not token or token in STOP_WORDS or token in {"salam", "sagol", "tesekkur"}:
            continue
        model_parts = re.fullmatch(r"([a-z]+)(\d+)([a-z]*)", token)
        if model_parts and model_parts.group(3) in {"pro", "max", "promax", "ultra", "plus", "mini", "air", "fe"}:
            prefix, number, suffix = model_parts.groups()
            if prefix in {"iphone", "pixel", "redmi", "realme", "oneplus", "galaxy"}:
                include.extend((prefix, number))
            else:
                include.append(prefix + number)
            include.extend(("pro", "max") if suffix == "promax" else (suffix,))
        elif model_parts and not model_parts.group(3) and model_parts.group(1) in {"iphone", "pixel", "redmi", "realme", "oneplus", "galaxy"}:
            include.extend((model_parts.group(1), model_parts.group(2)))
        else:
            include.append(token)

    if min_price is not None and max_price is not None and min_price > max_price:
        raise ValueError("Minimum qiymət maksimum qiymətdən böyük ola bilməz.")
    include = list(dict.fromkeys(include))
    exclude = list(dict.fromkeys(fold(x) for x in exclude if x))
    if not include:
        raise ValueError("Modeli və ya əsas xüsusiyyəti yaz, məsələn: iPhone 15 Pro 256 GB.")
    return {
        "must_include": include,
        "exclude": exclude,
        "min_price": min_price,
        "max_price": max_price,
        "city": city,
        "capacity_any": capacity_any,
        "colors": list(dict.fromkeys(colors)),
        "seller_type": seller_type,
    }


def _has_keyword(text: str, keyword: str) -> bool:
    text = fold(text)
    keyword = fold(keyword)
    aliases = KEYWORD_ALIASES.get(keyword) or COLOR_ALIASES.get(keyword, (keyword,))
    return any(_has_raw_keyword(text, alias) for alias in aliases)


def _has_raw_keyword(text: str, keyword: str) -> bool:
    if keyword.isdigit():
        # Numeric model and capacity tokens match only as whole number parts;
        # capacities also accept 256GB, 256 GB, or 256 TB-style notation.
        unit = r"\s*(?:gb|tb)?" if int(keyword) in CAPACITIES else ""
        return re.search(rf"(?<!\d){re.escape(keyword)}{unit}(?!\w)", text) is not None
    return re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", text) is not None


def _excluded_present(text: str, keyword: str) -> bool:
    """Check exclusions while respecting common negative wording in listings."""
    text = fold(text)
    variants = KEYWORD_ALIASES.get(fold(keyword), (fold(keyword),))
    negative_tail = re.compile(
        r"^(?:(?:teklif|mumkun|movcud|hec)\s+){0,2}(?:yoxdur|yox|deyil|olmur|olunmur|verilmir|edilmir|gosterilmir|istifade olunmur)\b"
    )
    for variant in variants:
        # A word ending in -siz/-sız means the excluded item is absent.
        if variant.endswith("siz"):
            continue
        for match in re.finditer(rf"(?<!\w){re.escape(variant)}(?!\w)", text):
            tail = text[match.end():].lstrip(" ,:;.!?—-\n")
            if negative_tail.search(tail):
                continue
            return True
    return False


def _is_capacity(keyword: str) -> bool:
    return keyword.isdigit() and int(keyword) in CAPACITIES


def _price_and_city_ok(ad: dict[str, Any], parsed: dict[str, Any]) -> bool:
    price = ad.get("price")
    if price is None:
        return False
    if parsed.get("min_price") is not None and price < parsed["min_price"]:
        return False
    if parsed.get("max_price") is not None and price > parsed["max_price"]:
        return False
    city = parsed.get("city")
    if city and not _has_keyword(str(ad.get("city", "")), fold(city)):
        return False
    return True


def is_candidate(ad: dict[str, Any], parsed: dict[str, Any]) -> bool:
    """Reject wrong phone models by title before any expensive detail request.

    Only storage capacities may be absent from the title and checked in the
    description. This avoids treating a seller's unrelated description text as
    proof that the listing is for a different requested model.
    """
    if not _price_and_city_ok(ad, parsed):
        return False
    title = str(ad.get("title", ""))
    title_folded = fold(title)
    core = [x for x in parsed.get("must_include", []) if not _is_capacity(x)]
    if "pro" in core and "max" not in core and re.search(r"\bpro\s*max\b|\bpromax\b", title_folded):
        return False
    requested_capacities = [word for word in parsed.get("must_include", []) if _is_capacity(word)]
    requested_alternatives = parsed.get("capacity_any", [])
    title_has_capacity = any(_has_keyword(title, str(capacity)) for capacity in CAPACITIES)
    if title_has_capacity and requested_capacities and not all(_has_keyword(title, word) for word in requested_capacities):
        return False
    if title_has_capacity and requested_alternatives and not any(_has_keyword(title, word) for word in requested_alternatives):
        return False
    return all(_has_keyword(title, word) for word in core)


def needs_details(ad: dict[str, Any], parsed: dict[str, Any]) -> bool:
    if not is_candidate(ad, parsed):
        return False
    title = str(ad.get("title", ""))
    explicit_capacity_missing = any(
        _is_capacity(word) and not _has_keyword(title, word)
        for word in parsed.get("must_include", [])
    )
    alternative_capacity_missing = bool(parsed.get("capacity_any")) and not any(
        _has_keyword(title, word) for word in parsed["capacity_any"]
    )
    capacity_missing = explicit_capacity_missing or alternative_capacity_missing
    exclusion_needs_check = any(not _has_keyword(title, word) for word in parsed.get("exclude", []))
    color_missing = bool(parsed.get("colors")) and not any(_has_keyword(title, color) for color in parsed["colors"])
    seller_unknown = bool(parsed.get("seller_type")) and not ad.get("seller_type")
    return capacity_missing or exclusion_needs_check or color_missing or seller_unknown


def needs_description(ad: dict[str, Any], parsed: dict[str, Any]) -> bool:
    """Whether title-only matching needs the free-text description."""
    title = str(ad.get("title", ""))
    capacity_missing = any(
        _is_capacity(word) and not _has_keyword(title, word)
        for word in parsed.get("must_include", [])
    ) or (bool(parsed.get("capacity_any")) and not any(
        _has_keyword(title, word) for word in parsed["capacity_any"]
    ))
    exclusion_needs_check = any(not _has_keyword(title, word) for word in parsed.get("exclude", []))
    return capacity_missing or exclusion_needs_check


def matches(ad: dict[str, Any], parsed: dict[str, Any], description: str = "") -> bool:
    if not is_candidate(ad, parsed):
        return False
    searchable = f"{ad.get('title', '')} {description}"
    if not all(_has_keyword(searchable, word) for word in parsed.get("must_include", [])):
        return False
    if parsed.get("capacity_any") and not any(_has_keyword(searchable, word) for word in parsed["capacity_any"]):
        return False
    if parsed.get("colors"):
        color_text = f"{ad.get('_color', '')} {ad.get('title', '')} {description}"
        if not any(_has_keyword(color_text, color) for color in parsed["colors"]):
            return False
    if parsed.get("seller_type") and ad.get("_seller_type") != parsed["seller_type"]:
        return False
    if any(_excluded_present(searchable, word) for word in parsed.get("exclude", [])):
        return False
    return True


def describe_filter(parsed: dict[str, Any]) -> str:
    parts = [" ".join(parsed.get("must_include", []))]
    if parsed.get("min_price") is not None or parsed.get("max_price") is not None:
        low = str(parsed["min_price"]) if parsed.get("min_price") is not None else "aşağısı yoxdur"
        high = str(parsed["max_price"]) if parsed.get("max_price") is not None else "yuxarı hədd yoxdur"
        parts.append(f"{low}–{high} AZN")
    if parsed.get("city"):
        parts.append(str(parsed["city"]))
    if parsed.get("exclude"):
        parts.append("olmasın: " + ", ".join(parsed["exclude"]))
    if parsed.get("capacity_any"):
        parts.append("yaddaş: " + "/".join(parsed["capacity_any"]) + " GB")
    if parsed.get("colors"):
        parts.append("rəng: " + "/".join(parsed["colors"]))
    if parsed.get("seller_type") == "individual":
        parts.append("fərdi satıcı")
    return " · ".join(x for x in parts if x)


def tapaz_search_terms(parsed: dict[str, Any]) -> list[str]:
    """Terms Tap.az itself can use to narrow its phone-category results."""
    terms = [TAPAZ_KEYWORD_ALIASES.get(word, word) for word in parsed.get("must_include", [])]
    if parsed.get("capacity_any"):
        terms = [word for word in terms if not _is_capacity(word)]
    return list(dict.fromkeys(terms))
