"""Friendly Telegram conversation handlers, commands, and scheduled monitor."""
from __future__ import annotations

import asyncio
import re
from html import escape
import logging
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import Message

import database
from matcher import describe_filter, fold, is_candidate, matches, needs_details, needs_description, parse_filter, tapaz_search_terms
from scraper import TapAzScrapeError, TapAzScraper

logger = logging.getLogger(__name__)
router = Router()

PHONE_BRANDS = {"iphone", "apple", "samsung", "xiaomi", "redmi", "google", "pixel", "oneplus", "huawei", "honor", "oppo", "vivo", "realme", "tecno", "infinix", "nokia", "motorola", "sony"}


async def _find_matches(scraper: TapAzScraper, parsed: dict[str, Any], ads: list[dict], skip_ids: set[str] | None = None, limit: int | None = None, checked_ids: set[str] | None = None, info_cache: dict[str, dict | None] | None = None) -> tuple[list[dict], int, int]:
    matches_found: list[dict] = []
    already_matched = 0
    unverifiable = 0
    skip_ids = skip_ids or set()
    checked_ids = checked_ids or set()
    already_matched = sum(1 for ad in ads if str(ad["id"]) in skip_ids)
    candidates = [
        ad for ad in ads
        if str(ad["id"]) not in checked_ids
        and str(ad["id"]) not in skip_ids
        and is_candidate(ad, parsed)
    ]
    detail_limit = asyncio.Semaphore(3)

    async def get_info(ad: dict) -> dict | None:
        async with detail_limit:
            return await scraper.fetch_ad_info(str(ad["link"]))

    detail_ads = [
        ad for ad in candidates
        if needs_details(ad, parsed) or _as_datetime(ad.get("published_at")) is None
    ]
    info_cache = info_cache if info_cache is not None else {}
    uncached = [ad for ad in detail_ads if str(ad["id"]) not in info_cache]
    infos = await asyncio.gather(*(get_info(ad) for ad in uncached), return_exceptions=True)
    for ad, result in zip(uncached, infos):
        info_cache[str(ad["id"])] = result if isinstance(result, dict) else None
    details_by_id = {str(ad["id"]): info_cache.get(str(ad["id"])) for ad in detail_ads}
    for ad in candidates:
        info = details_by_id.get(str(ad["id"]))
        description = ""
        if needs_description(ad, parsed):
            description = str(info.get("description") or "") if info else ""
            # Missing text cannot safely verify capacity/exclusion rules.
            if not description:
                unverifiable += 1
                continue
        if parsed.get("seller_type"):
            seller_type = info.get("seller_type") if info else None
            if seller_type not in {"individual", "shop"}:
                unverifiable += 1
                continue
            ad["_seller_type"] = seller_type
        if parsed.get("colors"):
            ad["_color"] = str(info.get("color") or "") if info else ""
        published_at = _as_datetime(ad.get("published_at"))
        if info and isinstance(info.get("published_at"), datetime):
            # Prefer the detail page's publication time if we fetched it.
            published_at = info["published_at"]
        if published_at is None:
            unverifiable += 1
            continue
        ad["_published_at"] = published_at
        if matches(ad, parsed, description):
            matches_found.append(ad)
    matches_found.sort(key=lambda ad: ad["_published_at"], reverse=True)
    if limit is not None:
        matches_found = matches_found[:limit]
    return matches_found, already_matched, unverifiable


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp
    except ValueError:
        return None


def _merge_ads(*groups: list[dict]) -> list[dict]:
    merged: dict[str, dict] = {}
    for group in groups:
        for ad in group:
            merged[str(ad["id"])] = ad
    return list(merged.values())


async def _fetch_filter_ads(scraper: TapAzScraper, parsed: dict[str, Any]) -> list[dict]:
    """Combine the newest phone feed with the keyword search results.

    Tap.az can delay indexing a new ad in keyword search, so the category's
    cursor-paginated recent feed is always included as a second discovery path.
    """
    recent: list[dict] = []
    recent_error: TapAzScrapeError | None = None
    try:
        recent = await scraper.fetch_listings()
    except TapAzScrapeError as exc:
        recent_error = exc
        logger.exception("Tap.az latest phone feed failed")
    terms = tapaz_search_terms(parsed)
    targeted: list[dict] = []
    if terms:
        try:
            targeted = await scraper.fetch_listings(terms)
        except TapAzScrapeError:
            if not recent:
                raise
            logger.exception("Tap.az keyword search failed; using the latest phone feed")
    if not recent and not targeted and recent_error:
        raise recent_error
    return _merge_ads(recent, targeted)


def _as_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)


def _after_filter_creation(ads: list[dict], created_at: datetime | None) -> list[dict]:
    if created_at is None:
        return ads
    return [
        ad for ad in ads
        if ad["_published_at"].astimezone(timezone.utc) > created_at
    ]


async def _send_ad(bot: Bot, chat_id: int, path: str, filter_id: int, ad: dict) -> None:
    await bot.send_message(chat_id, format_ad(ad), disable_web_page_preview=False, parse_mode="HTML")
    # Mark only after Telegram accepts the message, so a send failure can retry.
    await database.mark_ad_sent(path, filter_id, str(ad["id"]))


async def _create_filter(message: Message, bot: Bot, path: str, chat_id: int, scraper: TapAzScraper, query: str) -> None:
    query = query.strip().strip(".,!?… ")
    try:
        parsed = parse_filter(query)
    except ValueError as exc:
        await message.answer(f"Tam anlaya bilmədim 🙂 {exc}")
        return

    # Avoid duplicate active filters when the same request is sent twice.
    current = await database.list_filters(path, chat_id, active_only=True)
    fields = ("must_include", "exclude", "min_price", "max_price", "city", "capacity_any", "colors", "seller_type")
    def same_filter(saved: dict) -> bool:
        for key in fields:
            old, new = saved["parsed"].get(key), parsed.get(key)
            if key in {"must_include", "exclude", "capacity_any", "colors"}:
                old, new = old or [], new or []
            if old != new:
                return False
        return True
    existing = next((f for f in current if same_filter(f)), None)
    if existing:
        filter_id = existing["id"]
        await message.answer(f"Bu axtarış artıq aktivdir 🙂\n{describe_filter(parsed)}\nYenə də elanlara baxıram.")
    else:
        filter_id = await database.add_filter(path, chat_id, query, parsed)
        await message.answer(f"Oldu 🙂 Bu şərtlərlə axtarışa başladım:\n{describe_filter(parsed)}")

    try:
        filter_row = existing or await database.get_filter(path, filter_id, chat_id)
        created_at = _as_utc(filter_row.get("created_at") if filter_row else None)
        ads = await _fetch_filter_ads(scraper, parsed)
        skip_ids = await database.sent_ad_ids(path, filter_id) if existing else set()
        checked_ids = await database.checked_ad_ids(path, filter_id) if existing else set()
        found, already_matched, unverifiable = await _find_matches(scraper, parsed, ads, skip_ids=skip_ids, checked_ids=checked_ids)
        found = _after_filter_creation(found, created_at)
        for ad in found:
            await _send_ad(bot, chat_id, path, filter_id, ad)
        if not unverifiable:
            await database.mark_ads_checked(path, filter_id, [str(ad["id"]) for ad in ads])
            await database.advance_filter_scan(path, filter_id)
        if not found and already_matched:
            await message.answer("Uyğun elanlar var, amma onları sənə əvvəl göndərmişəm. Təkrar göndərməyəcəyəm; yeni uyğun elan çıxanda yazacağam. 🙂")
        elif not found and unverifiable:
            await message.answer(f"{unverifiable} elan üzrə təsviri yoxlamaq alınmadı. Uyğun deyil deyə silmədim; monitor sonra yenidən yoxlayacaq.")
        elif not found:
            await message.answer(
                f"Yoxladım: son {len(ads)} elanda filtr əlavə ediləndən sonra dərc olunmuş uyğun elan tapmadım. "
                "Əvvəlki elanları göndərməyəcəyəm; bu vaxtdan sonra çıxan uyğun elanları yazacağam."
            )
    except TapAzScrapeError:
        logger.exception("Tap.az scan failed after adding filter %s", filter_id)
        await message.answer("Filtri saxladım, amma Tap.az-dan elanları oxumaq alınmadı. Bir az sonra yenidən yoxlayacağam.")
    except Exception:
        logger.exception("Initial scan failed for filter %s", filter_id)
        await message.answer("Filtr saxlanıldı, amma ilkin yoxlama yarımçıq qaldı. Növbəti skanda davam edəcəyəm.")


def format_ad(ad: dict) -> str:
    price = f"{ad['price']:,}".replace(",", " ") + " AZN" if ad.get("price") is not None else "qiymət göstərilməyib"
    city = str(ad.get("city") or "")
    published_at = ad.get("_published_at")
    date = published_at.astimezone(ZoneInfo("Asia/Baku")).strftime("%d.%m.%Y %H:%M") + " · dərc olunub" if isinstance(published_at, datetime) else str(ad.get("date") or "")
    place_time = " · ".join(x for x in (city, date) if x) or ""
    title = escape(str(ad.get("title", "Elan")))
    link = escape(str(ad.get("link", "")), quote=True)
    rows = [f"📱 <b>{title}</b>", f"💰 {escape(price)}"]
    if place_time:
        rows.append(f"📍 {escape(place_time)}")
    rows.append(f"🔗 <a href=\"{link}\">Elana bax</a>")
    return "Uyğun elan tapdım 🙂\n\n" + "\n".join(rows)


def _filter_lines(filters: list[dict]) -> str:
    if not filters:
        return "Hələ aktiv filtr yoxdur. Modeli adi mesajla yaz, məsələn: “iPhone 15 Pro, 256 GB, 1500 manatdan ucuz”."
    lines = ["Bunları izləyirəm:"]
    for item in filters:
        status = "aktivdir" if item["active"] else "dayandırılıb"
        lines.append(f"#{item['id']} · {describe_filter(item['parsed'])} · {status}")
    return "\n".join(lines)


async def _list_filters(message: Message, path: str, chat_id: int) -> None:
    filters = await database.list_filters(path, chat_id)
    await message.answer(_filter_lines(filters))


async def _delete_one(message: Message, path: str, chat_id: int, filter_id: int) -> None:
    if await database.delete_filter(path, filter_id, chat_id):
        await message.answer(f"Oldu, #{filter_id} filtrini sildim. 🙂")
    else:
        await message.answer(f"#{filter_id} ID-li filtr tapılmadı. “Filtrlərimi göstər” yaz, siyahını göndərim.")


async def _update_filter(message: Message, bot: Bot, path: str, chat_id: int, scraper: TapAzScraper, filter_id: int, new_query: str) -> None:
    try:
        parsed = parse_filter(new_query)
    except ValueError as exc:
        await message.answer(f"Yeni şərtləri tam anlaya bilmədim 🙂 {exc}")
        return
    updated = await database.update_filter(path, filter_id, chat_id, new_query.strip(), parsed)
    if updated:
        await message.answer(f"#{filter_id} filtrini yenilədim 🙂\n{describe_filter(parsed)}")
        try:
            filter_row = await database.get_filter(path, filter_id, chat_id)
            created_at = _as_utc(filter_row.get("created_at") if filter_row else None)
            ads = await _fetch_filter_ads(scraper, parsed)
            found, _, unverifiable = await _find_matches(scraper, parsed, ads)
            found = _after_filter_creation(found, created_at)
            found = [ad for ad in found if not await database.is_ad_sent(path, filter_id, str(ad["id"]))]
            for ad in found:
                await _send_ad(bot, chat_id, path, filter_id, ad)
            if not unverifiable:
                await database.mark_ads_checked(path, filter_id, [str(ad["id"]) for ad in ads])
                await database.advance_filter_scan(path, filter_id)
            if not found and unverifiable:
                await message.answer(f"{unverifiable} elanın təsvirini yoxlaya bilmədim. Yeni şərtlə monitor davam edir.")
            elif not found:
                await message.answer(f"Son {len(ads)} elanda hələ uyğun elan yoxdur. Filtri yenilənmiş şərtlərlə izləyirəm.")
        except TapAzScrapeError:
            await message.answer("Filtr yeniləndi, amma Tap.az-a qoşulmaq alınmadı. Sonra yenidən yoxlayacağam.")
        except Exception:
            logger.exception("Could not run an immediate scan after updating filter %s", filter_id)
            await message.answer("Filtr yeniləndi. İlkin yoxlama alınmadı, amma monitor davam edir.")
    else:
        await message.answer("Bu filtr ID-sini tapa bilmədim. “Filtrlərimi göstər” yaz, siyahını göndərim.")


def setup_handlers(path: str, allowed_chat_id: int, scraper: TapAzScraper, state: dict[str, bool]) -> Router:
    def authorized(message: Message) -> bool:
        return message.chat.id == allowed_chat_id

    @router.message(Command("start"))
    async def start(message: Message) -> None:
        if not authorized(message):
            return
        await message.answer(
            "Salam 🙂 Telefon axtarışını mənə adi dildə yaz; məsələn: “iPhone 15 Pro 256 GB, qara rəng, 1500 manatdan ucuz, mağaza olmasın, fərdi satıcı olsun”.\n\n"
            "Filtrləri görmək, silmək, dəyişmək və bildirişləri dayandırmaq üçün də sadəcə yaz. İstəsən /siyahi və /sil 3 komandaları da işləyir."
        )

    @router.message(Command("elave_et"))
    async def add_command(message: Message, bot: Bot) -> None:
        if not authorized(message):
            return
        query = (message.text or "").partition(" ")[2].strip()
        await _create_filter(message, bot, path, allowed_chat_id, scraper, query)

    @router.message(Command("siyahi"))
    async def list_command(message: Message) -> None:
        if authorized(message):
            await _list_filters(message, path, allowed_chat_id)

    @router.message(Command("sil"))
    async def delete_command(message: Message) -> None:
        if not authorized(message):
            return
        arg = (message.text or "").partition(" ")[2].strip().lstrip("#")
        if arg.isdigit():
            await _delete_one(message, path, allowed_chat_id, int(arg))
            return
        filters = await database.list_filters(path, allowed_chat_id)
        if len(filters) == 1:
            await _delete_one(message, path, allowed_chat_id, filters[0]["id"])
        else:
            await message.answer("Hansını silim? ID-ni yaz, məsələn: /sil 3. ID-lər üçün /siyahi yaz.")

    @router.message(Command("deyis"))
    async def update_command(message: Message, bot: Bot) -> None:
        if not authorized(message):
            return
        body = (message.text or "").partition(" ")[2].strip()
        match = re.match(r"#?(\d+)\s+(.+)", body)
        if not match:
            await message.answer("Belə yaz: /deyis 3 iPhone 15 Pro, 256 GB, maksimum 1800 manat")
            return
        await _update_filter(message, bot, path, allowed_chat_id, scraper, int(match.group(1)), match.group(2))

    @router.message(Command("dayandir"))
    async def pause_command(message: Message) -> None:
        if not authorized(message):
            return
        state["paused"] = True
        await database.set_all_active(path, allowed_chat_id, False)
        await message.answer("Oldu, bildirişləri saxladım. Yenidən başlamaq üçün /baslat yaz.")

    @router.message(Command("baslat"))
    async def resume_command(message: Message) -> None:
        if not authorized(message):
            return
        state["paused"] = False
        await database.set_all_active(path, allowed_chat_id, True)
        await message.answer("Oldu, bildirişləri yenidən başladım. 🙂")

    @router.message()
    async def natural_message(message: Message, bot: Bot) -> None:
        if not authorized(message) or not message.text:
            return
        text = message.text.strip()
        norm = fold(text)
        if text.startswith("/"):
            await message.answer("Bu əmri tanımadım. Filtri adi mesajla yaz, ya da /siyahi və /sil ID istifadə et. 🙂")
            return

        if re.search(r"\b(salam|sagol|tesekkur|cox sag ol|coxsagol)\b", norm):
            await message.answer("Salam 🙂 Nə axtardığını və ya hansı filtri dəyişmək istədiyini yaza bilərsən.")
            return

        if any(phrase in norm for phrase in ("filtrlerimi goster", "filtrler goster", "filtrleri goster", "siyahi", "ne izleyirsen", "hansi filtrl", "nece filtr")):
            await _list_filters(message, path, allowed_chat_id)
            return

        if any(phrase in norm for phrase in ("bildirisleri dayandir", "bildirisleri sondur", "izlemeni saxla", "monitoru dayandir")) or norm in {"dayandir", "dayan"}:
            state["paused"] = True
            await database.set_all_active(path, allowed_chat_id, False)
            await message.answer("Oldu, bildirişləri saxladım. Yenidən başlamaq üçün “başlat” yaz.")
            return
        if any(phrase in norm for phrase in ("bildirisleri baslat", "bildirisleri davam et", "izlemeni baslat", "yeniden izle")) or norm in {"baslat", "davam et"}:
            state["paused"] = False
            await database.set_all_active(path, allowed_chat_id, True)
            await message.answer("Oldu, bildirişlər yenidən aktivdir. 🙂")
            return

        delete_intent = re.search(r"\b(?:sil\w*|poz\w*|legv et)\b", norm)
        delete_all_requested = any(word in norm for word in ("butun", "hamisini", "hamisi", "all"))
        if delete_intent and ("filtr" in norm or re.search(r"#?\d+", norm) or delete_all_requested):
            filters = await database.list_filters(path, allowed_chat_id)
            if delete_all_requested:
                count = await database.delete_all_filters(path, allowed_chat_id)
                await message.answer(f"Oldu, {count} filtri sildim. İstəsən yenisini adi mesajla əlavə edə bilərsən. 🙂")
                return
            id_match = re.search(r"(?:filtr\w*\s*#?\s*|#)(\d+)(?:-ci|-cu|-cü|-cı)?", norm)
            if not id_match:
                id_match = re.search(r"#?(\d+)(?:-ci|-cu|-cü|-cı)?\s+filtr", norm)
            if id_match:
                await _delete_one(message, path, allowed_chat_id, int(id_match.group(1)))
                return
            if len(filters) == 1:
                await _delete_one(message, path, allowed_chat_id, filters[0]["id"])
            elif filters:
                await message.answer("Hansını silim? ID-ni yaz, məsələn “3-cü filtri sil”. İstəsən “bütün filtrləri sil” də deyə bilərsən.")
            else:
                await message.answer("Silmək üçün filtr yoxdur 🙂")
            return

        update_intent = re.search(r"\b(?:deyis\w*|yenile\w*)\b", norm) and "filtr" in norm
        if update_intent:
            filters = await database.list_filters(path, allowed_chat_id)
            id_match = re.search(r"(?:filtr\w*\s*#?\s*|#)(\d+)", norm)
            if not id_match:
                id_match = re.search(r"#?(\d+)(?:-ci|-cu|-cü|-cı)?\s+filtr", norm)
            target = int(id_match.group(1)) if id_match else (filters[0]["id"] if len(filters) == 1 else None)
            new_query = re.sub(r".*?\b(?:deyis\w*|dəyiş\w*|yenilə\w*|yenile\w*)\b", "", text, count=1, flags=re.IGNORECASE).strip(" :-,.")
            new_query = re.sub(r"^#?\d+\s*", "", new_query)
            if target is None:
                await message.answer("Hansı filtri dəyişəcəyimi de: “2-ci filtri belə dəyiş: iPhone 15 Pro, maksimum 1800 manat”.")
            elif not new_query:
                await message.answer("Yeni axtarış şərtlərini də yaz, məsələn: “filtri 2 iPhone 15 Pro, maksimum 1800 manat et”.")
            else:
                await _update_filter(message, bot, path, allowed_chat_id, scraper, target, new_query)
            return

        # Infer search requests from product names and common conversational verbs.
        try:
            parsed = parse_filter(text)
        except ValueError as exc:
            if any(word in norm for word in ("filtr", "izle", "axtar", "tap")):
                await message.answer(f"Başa düşmədim 🙂 {exc}")
            else:
                await message.answer("Nə axtardığını model ilə yaz, məsələn: “iPhone 15 Pro 256 GB, 1500 manatdan ucuz”. 🙂")
            return
        words = set(parsed["must_include"])
        search_verb = re.search(r"\b(?:tap\w*|axtar\w*|izle\w*|gonder\w*)\b", norm)
        has_search_cue = parsed.get("city") or parsed.get("min_price") is not None or parsed.get("max_price") is not None or any(w.isdigit() and int(w) in {32, 64, 128, 256, 512, 1024, 2048} for w in words)
        if not words.intersection(PHONE_BRANDS) and not search_verb and not has_search_cue:
            await message.answer("Nə axtaraq? Telefonun markasını/modelini və istəsən qiymətini yaz 🙂")
            return
        await _create_filter(message, bot, path, allowed_chat_id, scraper, text)

    return router


async def monitor(bot: Bot, path: str, allowed_chat_id: int, scraper: TapAzScraper, state: dict[str, bool]) -> None:
    # The immediate startup scan can take longer than one scheduler interval.
    # Never let it overlap a scheduled run and race Telegram sends/checkpoints.
    lock = state.setdefault("_monitor_lock", asyncio.Lock())
    if lock.locked():
        logger.info("Skipping monitor tick because the previous scan is still running")
        return
    async with lock:
        await _monitor_once(bot, path, allowed_chat_id, scraper, state)


async def _monitor_once(bot: Bot, path: str, allowed_chat_id: int, scraper: TapAzScraper, state: dict[str, bool]) -> None:
    if state.get("paused"):
        return
    try:
        filters = await database.list_filters(path, allowed_chat_id, active_only=True)
        if not filters:
            return
        try:
            recent_ads = await scraper.fetch_listings()
        except TapAzScrapeError:
            recent_ads = []
            logger.exception("Tap.az recent phone feed could not be read")
        cached_searches: dict[tuple[str, ...], list[dict]] = {}
        detail_cache: dict[str, dict | None] = {}
        for item in filters:
            parsed = item["parsed"]
            terms = tuple(tapaz_search_terms(parsed))
            if terms not in cached_searches:
                try:
                    cached_searches[terms] = await scraper.fetch_listings(list(terms))
                except TapAzScrapeError:
                    cached_searches[terms] = []
                    logger.exception("Tap.az keyword search failed for filter %s", item["id"])
            ads = _merge_ads(recent_ads, cached_searches[terms])
            if not ads:
                continue
            sent_ids = await database.sent_ad_ids(path, item["id"])
            checked_ids = await database.checked_ad_ids(path, item["id"])
            found, _, unverifiable = await _find_matches(
                scraper, parsed, ads, skip_ids=sent_ids, checked_ids=checked_ids, info_cache=detail_cache
            )
            created_at = _as_utc(item.get("created_at"))
            # Filter creation is the strict freshness boundary: inventory
            # published before this instant must never be notified.
            found = _after_filter_creation(found, created_at)
            # Send every new matching ad as soon as this scan finds it; there
            # is no batch threshold or wait for a set number of matches.
            for ad in found:
                try:
                    await _send_ad(bot, allowed_chat_id, path, item["id"], ad)
                except Exception:
                    logger.exception("Could not send ad %s for filter %s", ad["id"], item["id"])
                    unverifiable += 1
            if not unverifiable:
                # A card that was considered should not need another detail
                # page request on each 60-second pass.
                await database.mark_ads_checked(path, item["id"], [str(ad["id"]) for ad in ads])
                await database.advance_filter_scan(path, item["id"])
    except asyncio.CancelledError:
        raise
    except TapAzScrapeError:
        logger.exception("Tap.az monitor scan could not read listings")
    except Exception:
        logger.exception("Background monitor scan failed")
