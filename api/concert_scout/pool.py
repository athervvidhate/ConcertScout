import asyncio
import calendar
import datetime as dt
import logging
from collections.abc import Sequence

import httpx
from pydantic import BaseModel
from redis.asyncio import Redis
from redis.exceptions import RedisError

from concert_scout import cache, catalog, clock, underground
from concert_scout.models import Artist, Concert, Place
from concert_scout.names import normalize, title_names
from concert_scout.sources import musicbrainz, ticketmaster

logger = logging.getLogger(__name__)

CACHE_TTL = dt.timedelta(hours=6)
IMPORT_CONCURRENCY = 4
ELSEWHERE_SIZE = 12
DEFAULT_WINDOW = dt.timedelta(days=180)


class CachedConcerts(BaseModel):
    concerts: list[Concert]


class ConcertNotFound(Exception):
    """The Concert's source no longer lists it, or it was cancelled."""


class SourceUnavailable(Exception):
    """The Concert's source could not be read just now."""


async def find_concert(client: httpx.AsyncClient, redis: Redis, concert_id: str) -> Concert:
    """One Concert's facts by its source ID, for a Concert saved away from its Poster."""
    if catalog.holds(concert_id):
        try:
            found = await catalog.find(redis, concert_id)
        except RedisError as exc:
            raise SourceUnavailable(type(exc).__name__) from None
        if found is None:
            raise ConcertNotFound
        return found
    if underground.holds(concert_id):
        try:
            found = await underground.find(redis, concert_id)
        except RedisError as exc:
            raise SourceUnavailable(type(exc).__name__) from None
        if found is None:
            raise ConcertNotFound
        return found
    key = f"concert:{concert_id}"
    if cached := await cache.read(redis, key, Concert):
        return cached
    return await _fetch_concert(client, redis, concert_id)


async def _fetch_concert(client: httpx.AsyncClient, redis: Redis, concert_id: str) -> Concert:
    try:
        concert = await ticketmaster.find_concert(client, redis, concert_id)
    except ticketmaster.ConcertNotFound:
        raise ConcertNotFound from None
    except ticketmaster.TicketmasterError as exc:
        raise SourceUnavailable(str(exc)) from None
    await cache.write(redis, f"concert:{concert_id}", concert, CACHE_TTL)
    return concert


async def for_import(
    client: httpx.AsyncClient, redis: Redis, ids: Sequence[str]
) -> list[Concert | None]:
    """Read guest saves in order. Only source lookups need a concurrency slot."""
    keys = {
        cid: f"concert:{cid}"
        for cid in ids
        if not catalog.holds(cid) and not underground.holds(cid)
    }
    cached = await cache.read_many(redis, list(keys.values()), Concert)
    gate = asyncio.Semaphore(IMPORT_CONCURRENCY)

    async def lookup(cid: str) -> Concert | None:
        async with gate:
            try:
                if cid in keys:
                    return await _fetch_concert(client, redis, cid)
                return await find_concert(client, redis, cid)
            except (ConcertNotFound, SourceUnavailable):
                return None

    found: dict[str, Concert | None] = {
        cid: cached[key] for cid, key in keys.items() if key in cached
    }
    missing = [cid for cid in ids if cid not in found]
    if missing:
        results = await asyncio.gather(*(lookup(cid) for cid in missing))
        found.update(zip(missing, results, strict=True))
    return [found[cid] for cid in ids]


def date_window(
    start: dt.date | None, end: dt.date | None, today: dt.date
) -> tuple[dt.date, dt.date]:
    first = max(start or today, today)
    return first, end or first + DEFAULT_WINDOW


async def find_concerts(
    client: httpx.AsyncClient,
    names: httpx.AsyncClient,
    redis: Redis,
    place: Place | None,
    artists: Sequence[str],
    start: dt.date | None,
    end: dt.date | None,
    now: dt.datetime,
    on_found: ticketmaster.OnPage | None = None,
    on_refresh: ticketmaster.OnPage | None = None,
) -> list[Concert]:
    """Every Concert for the Search, seed Artists first, then the pool soonest first.

    Chunks and lookups stay whole in the cache, so any date window can share them. `on_found`
    sees each page's Concerts in the window as they arrive, so later steps can start early.
    `on_refresh` sees freshly fetched Ticketmaster Concerts after cache writes. `names` is the
    MusicBrainz client that confirms Artists read from titles.
    """
    first, last = date_window(start, end, now.date())
    state = (
        (place.country_code, place.state_code)
        if place and place.country_code and place.state_code
        else None
    )
    point = ticketmaster.rounded_point(place) if place and not state else None
    radius = (place.radius_miles if place else None) or ticketmaster.RADIUS_MILES
    # An Artist lookup already holds every listed date, so only a chosen end cuts it short.
    seed_last = end or dt.date.max

    def found_within(last_day: dt.date) -> ticketmaster.OnPage | None:
        if on_found is None:
            return None
        report = on_found
        return lambda concerts: report([c for c in concerts if _ahead(c, start, last_day, now)])

    refreshed_ids: set[str] = set()

    def mark(concerts: list[Concert]) -> None:
        refreshed_ids.update(c.id for c in concerts)

    mark_refreshed: ticketmaster.OnPage | None = mark if on_refresh else None

    seeds = await asyncio.gather(
        *(
            _artist(
                client, redis, name, point, state, radius, found_within(seed_last), mark_refreshed
            )
            for name in artists
        )
    )
    chunks: list[list[Concert]] = []
    if state or point:
        earliest = _earliest(first, now.date())
        months = clock.months(earliest, last)
        chunks = await asyncio.gather(
            *(
                _chunk(
                    client,
                    redis,
                    point,
                    m,
                    earliest,
                    state,
                    radius,
                    found_within(last),
                    mark_refreshed,
                )
                for m in months
            )
        )
    from_seeds = [c for group in seeds for c in group if _ahead(c, start, seed_last, now)]
    from_pool = [c for group in chunks for c in group if _ahead(c, start, last, now)]
    primary = list({c.id: c for c in [*from_seeds, *from_pool]}.values())
    primary = await _read_titles(names, redis, primary)
    if on_refresh and refreshed_ids:
        if fresh := [c for c in primary if c.id in refreshed_ids]:
            on_refresh(fresh)
    # The JamBase and underground stores are local Redis reads, so this never waits on them.
    if place:
        jambase_extra, underground_extra = await asyncio.gather(
            catalog.concerts_near(redis, place, start, end, now),
            underground.concerts_near(redis, place, start, end, now),
        )
        extra = [*jambase_extra, *underground_extra]
    else:
        extra = []
    merged = merge_sources(primary, extra)
    if on_found and (added := merged[len(primary) :]):
        on_found(added)
    return merged


# Words every venue name shares, so they never prove two listings are the same room.
_VENUE_FILLER = frozenset(
    "the a an at of and by on in theatre theater theatres theaters club room hall bar "
    "lounge center centre venue house live music ca los angeles".split()
)
# Sources disagree on doors versus set time. Early and late sets sit further apart.
_SAME_SET = dt.timedelta(minutes=90)


# Words that only pad a venue-level title; stripped when matching non-Lineup duplicates.
_TITLE_FILLER = frozenset("the a an at of and in live music presents night show".split())
# Words that signal a distinct kind of event (e.g. an afterparty vs the main Concert).
_EVENT_KIND_WORDS = frozenset(
    "afterparty after afters tribute early late matinee preparty vip".split()
)


def _venue_words(venue: str | None) -> set[str]:
    return {w for w in normalize(venue or "").split() if w not in _VENUE_FILLER}


def _same_set(a: dt.time | None, b: dt.time | None) -> bool:
    if a is None or b is None:
        return True
    day = dt.date(2000, 1, 1)
    gap = dt.datetime.combine(day, a) - dt.datetime.combine(day, b)
    return abs(gap) <= _SAME_SET


def _same_title(a: str, b: str, venue_words: set[str]) -> bool:
    """Conservative title match for non-Lineup listings at the same venue and set time."""
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    words_a, words_b = na.split(), nb.split()
    if (set(words_a) & _EVENT_KIND_WORDS) != (set(words_b) & _EVENT_KIND_WORDS):
        return False
    core_a = [w for w in words_a if w not in venue_words and w not in _TITLE_FILLER]
    core_b = [w for w in words_b if w not in venue_words and w not in _TITLE_FILLER]
    return bool(core_a) and core_a == core_b


def merge_sources(primary: Sequence[Concert], extra: Sequence[Concert]) -> list[Concert]:
    """Prefer the primary source's listing of a performance; keep other sets, rooms and dates.

    Sources spell venues and cities differently, so a duplicate is the same date, a shared
    Lineup Artist, a shared distinctive venue word and a nearby start time. A non-Lineup
    listing (such as Eventbrite) deduplicates conservatively only by same date, shared
    distinctive venue word, nearby start time and matching normalized title. A primary listing
    without a photo takes its duplicate's.
    """
    merged = list(primary)
    if not extra:
        return merged
    # An unbilled listing can only use the title index. Build the Artist
    # index just for days with a billed listing from a secondary source.
    billed_dates = {c.date for c in extra if c.artists}
    unbilled_dates = {c.date for c in extra if not c.artists}
    by_artist: dict[tuple[dt.date, str], list[int]] = {}
    by_date: dict[dt.date, list[int]] = {}

    rooms: dict[str | None, set[str]] = {}

    def venue_words(venue: str | None) -> set[str]:
        if venue not in rooms:
            rooms[venue] = _venue_words(venue)
        return rooms[venue]

    def index(at: int, concert: Concert) -> None:
        if concert.date is None:
            return
        if concert.date in unbilled_dates:
            by_date.setdefault(concert.date, []).append(at)
        if concert.date in billed_dates:
            for artist in concert.artists:
                by_artist.setdefault((concert.date, normalize(artist.name)), []).append(at)

    for at, concert in enumerate(merged):
        index(at, concert)

    for concert in extra:
        words = venue_words(concert.venue)
        same: int | None = None
        if concert.date and words:
            if concert.artists:
                seen_candidates: set[int] = set()
                matches: list[int] = []
                for artist in concert.artists:
                    for at in by_artist.get((concert.date, normalize(artist.name)), []):
                        if at not in seen_candidates:
                            seen_candidates.add(at)
                            matches.append(at)
                same = next(
                    (
                        at
                        for at in matches
                        if words & venue_words(merged[at].venue)
                        and _same_set(concert.time, merged[at].time)
                    ),
                    None,
                )
            else:
                same = next(
                    (
                        at
                        for at in by_date.get(concert.date, [])
                        if (shared := words & venue_words(merged[at].venue))
                        and _same_set(concert.time, merged[at].time)
                        and _same_title(concert.name, merged[at].name, shared)
                    ),
                    None,
                )
        if same is None:
            at = len(merged)
            merged.append(concert)
            index(at, concert)
        elif concert.image and not merged[same].image:
            merged[same] = merged[same].model_copy(update={"image": concert.image})
    return merged


async def find_elsewhere(
    client: httpx.AsyncClient,
    redis: Redis,
    keyword: str,
    start: dt.date | None,
    end: dt.date | None,
    now: dt.datetime,
) -> list[Concert]:
    """Concerts that match a Search's words in any place. This costs one Ticketmaster call."""
    first, last = date_window(start, end, now.date())
    earliest = _earliest(first, now.date())
    key = f"elsewhere:{normalize(keyword)}:{earliest}:{last}"
    if cached := await cache.read(redis, key, CachedConcerts):
        concerts = cached.concerts
    else:
        concerts = await ticketmaster.find_keyword(
            client, redis, keyword, earliest, last, ELSEWHERE_SIZE
        )
        await cache.write(redis, key, CachedConcerts(concerts=concerts), CACHE_TTL)
    return [concert for concert in concerts if _ahead(concert, start, last, now)]


def _earliest(first: dt.date, today: dt.date) -> dt.date:
    """The first day to ask for. A venue can still be on the visitor's yesterday."""
    return first - dt.timedelta(days=1) if first == today else first


def _ahead(concert: Concert, start: dt.date | None, last: dt.date, now: dt.datetime) -> bool:
    """Whether a Concert is in the window and not over by the calendar at its own venue."""
    if concert.date is None:
        return False
    venue_today = clock.date_at(now, concert.time_zone)
    return max(start or venue_today, venue_today) <= concert.date <= last


def _scope(point: str | None, state: tuple[str, str] | None, radius: int) -> str:
    if state:
        return ":".join(state)
    return f"{point}:{radius}" if point else "anywhere"


async def _chunk(
    client: httpx.AsyncClient,
    redis: Redis,
    point: str | None,
    month: dt.date,
    earliest: dt.date,
    state: tuple[str, str] | None,
    radius: int,
    on_found: ticketmaster.OnPage | None,
    on_refresh: ticketmaster.OnPage | None = None,
) -> list[Concert]:
    key = f"pool:{_scope(point, state, radius)}:{month:%Y-%m}"
    if cached := await cache.read(redis, key, CachedConcerts):
        if on_found:
            on_found(cached.concerts)
        return cached.concerts
    last_day = calendar.monthrange(month.year, month.month)[1]
    concerts = await ticketmaster.find_concerts(
        client,
        redis,
        point,
        max(month, earliest),
        month.replace(day=last_day),
        state=state,
        radius=radius,
        on_page=on_found,
    )
    await cache.write(redis, key, CachedConcerts(concerts=concerts), CACHE_TTL)
    if on_refresh and concerts:
        on_refresh(concerts)
    return concerts


async def _read_titles(
    names: httpx.AsyncClient, redis: Redis, concerts: list[Concert]
) -> list[Concert]:
    """Give a Concert with no Lineup the Artists its title bills that MusicBrainz confirms.

    A name it cannot confirm stays out, so a Concert can still have no Lineup. It then keeps its
    title as the Concert's name only. MusicBrainz is asked for a bounded number of new names,
    soonest Concert first, and each answer is cached by name, so a repeated title costs no call
    and the names left over are asked on a later Search.
    """
    titled = {c.id: title_names(c.name) for c in concerts if not c.artists}
    wanted = [name for billed in titled.values() for name in billed]
    if not wanted:
        return concerts
    try:
        confirmed = await musicbrainz.confirm(names, redis, wanted)
    except musicbrainz.MusicBrainzError as exc:
        logger.warning("Reading titles failed: %s", exc)
        return concerts

    def lineup(concert: Concert) -> Concert:
        billed = {normalize(n): n for n in titled.get(concert.id, []) if normalize(n) in confirmed}
        artists = [Artist(name=name, mbid=confirmed[key]) for key, name in billed.items()]
        return concert.model_copy(update={"artists": artists}) if artists else concert

    return [lineup(concert) for concert in concerts]


async def _artist(
    client: httpx.AsyncClient,
    redis: Redis,
    name: str,
    point: str | None,
    state: tuple[str, str] | None,
    radius: int,
    on_found: ticketmaster.OnPage | None,
    on_refresh: ticketmaster.OnPage | None = None,
) -> list[Concert]:
    key = f"artist:{_scope(point, state, radius)}:{normalize(name)}"
    if cached := await cache.read(redis, key, CachedConcerts):
        concerts = cached.concerts
    else:
        concerts = await ticketmaster.find_artist_concerts(
            client, redis, name, point, state=state, radius=radius
        )
        await cache.write(redis, key, CachedConcerts(concerts=concerts), CACHE_TTL)
        if on_refresh and concerts:
            on_refresh(concerts)
    if on_found:
        on_found(concerts)
    return concerts
