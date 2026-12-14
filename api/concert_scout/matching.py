"""Steps 4 and 5: score Concerts against a Taste and keep the best. No network calls."""

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel

from concert_scout.aliases import music_tag
from concert_scout.models import Artist, Concert, SeedArtist
from concert_scout.names import normalize

# Starting values, for the evals to tune. See docs/specs/02-search-pipeline.md.
SEED_WEIGHT = 1.0
ONE_HOP_WEIGHT = 0.8
CO_BILLED_WEIGHT = 0.72
SEMANTIC_WEIGHT = 0.65
# The least cosine similarity that counts, so an unrelated Artist never qualifies. Gemini's 512
# dimensions put unrelated music near 0.58 and a fitting Artist near 0.70 on November 20, 2026,
# so the spec's 0.42 would admit everyone. Two probes only: the evals still have to tune this.
SEMANTIC_FLOOR = 0.65
TWO_HOP_WEIGHT = 0.5
TAGS_WEIGHT = 0.6
GENRE_WEIGHT = 0.15
NARROW_GENRE_WEIGHT = 0.3
NARROW_GENRE_ARTISTS = 30
SHORTLIST_SIZE = 40
# The least a tag match scores to name a festival Artist. On November 9, 2026, Insomniac Countdown's
# tag matches for a Calvin Harris Search scored 0.00 to 0.05; a described sound scores higher.
LINEUP_TAG_SCORE = 0.1

ERA_TAG = re.compile(r"\d{2,4}s?( music)?|(19|20)\d\d.*|(fif|six|seven|eigh|nine)ties")
BLOCKED_TAGS = {
    "gen z",
    "seen live",
    "top 100",
    "queer",
    "female vocals",
    "male vocals",
    "american",
    "australian",
    "belgian",
    "brazilian",
    "british",
    "canadian",
    "dutch",
    "english",
    "french",
    "german",
    "irish",
    "italian",
    "japanese",
    "korean",
    "mexican",
    "norwegian",
    "scottish",
    "spanish",
    "swedish",
    "uk",
    "united kingdom",
    "united states",
    "usa",
    "welsh",
}

type Signal = Literal["seed", "one_hop", "two_hops", "co_billed", "semantic", "tags", "genre"]


@dataclass(frozen=True)
class Neighbour:
    """An Artist near a seed. `closeness` runs from 0 to 1, the closest neighbour being 1."""

    name: str
    mbid: str | None
    hops: Literal[1, 2]
    closeness: float
    seed: str


@dataclass(frozen=True)
class CoBilledPeer:
    """An Artist who has shared live bills with a seed.

    `weight` is the accumulated bill-size weight across distinct Concerts.
    """

    artist_key: str
    weight: float
    shared_shows: int = 1


@dataclass(frozen=True)
class Taste:
    seeds: Sequence[SeedArtist]
    neighbours: Sequence[Neighbour]
    tags: Sequence[str]
    # Ticketmaster's broad genres, so a style with no tagged Artists still reaches its neighbours.
    genres: Sequence[str] = ()
    # Pre-fetched live co-billing peers per seed, so matching stays pure with zero network calls.
    cobilling: Mapping[str, Sequence[CoBilledPeer]] = field(
        default_factory=dict[str, Sequence[CoBilledPeer]]
    )
    # Pre-fetched cosine similarity between the Taste's words and each pool Artist's vector, by
    # normalized name, so matching stays pure.
    semantic: Mapping[str, float] = field(default_factory=dict[str, float])

    def __bool__(self) -> bool:
        return bool(self.seeds or self.tags or self.cobilling or self.semantic)


class Match(BaseModel):
    """Why a Concert scored. `via` names the seed behind the signal, when there is one.

    `score` is the best signal alone. `support` adds up every signal the Artist has, to order ties.
    """

    artist: str
    signal: Signal
    score: float
    support: float = 0
    via: str | None = None
    # The shared tags or genre behind a tag or genre signal, strongest first.
    styles: list[str] = []


class Candidate(BaseModel):
    concert: Concert
    match: Match | None = None
    # A festival's Lineup entries that match by name, similarity or strongly shared tags, best
    # first. A genre or a broad tag such as "electronic" fits most of a festival, so names no one.
    lineup_match: list[str] = []


def usable_tags(tags: Iterable[str]) -> set[str]:
    """Tags that describe a sound. Era and demographic tags pull in Artists who only share those."""
    clean = {music_tag(tag) for tag in tags}
    return {tag for tag in clean if tag not in BLOCKED_TAGS and not ERA_TAG.fullmatch(tag)}


# Only public similarity results use this bounded cache. The same neighbours
# recur along different paths, and between Searches in nearby cities.
_neighbour_name = lru_cache(maxsize=16384)(normalize)


def for_pool(taste: Taste, concerts: Sequence[Concert]) -> Taste:
    """Keep every path that could affect this pool or a later subset of it.

    Two-hop paths add by ID before the strongest spelling is picked. If even
    one alias can match, retain the whole group, including weaker spellings.
    """
    if not taste.neighbours:
        return taste
    keys: set[str] = set()
    for concert in concerts:
        for artist in concert.artists:
            if artist.mbid:
                keys.add(artist.mbid)
            keys.add(normalize(artist.name))
    groups = keys | {n.mbid for n in taste.neighbours if n.mbid and _neighbour_name(n.name) in keys}
    return replace(
        taste,
        neighbours=[n for n in taste.neighbours if (n.mbid or _neighbour_name(n.name)) in groups],
    )


def score_concerts(
    concerts: Sequence[Concert], taste: Taste, artist_tags: Mapping[str, Sequence[str]]
) -> list[Candidate]:
    """Each Concert with the best match in its Lineup, keeping the order they came in."""
    lineups = [artist for concert in concerts for artist in concert.artists]
    mbids = dict.fromkeys(a.mbid for a in lineups if a.mbid)
    tags = {mbid: usable_tags(artist_tags.get(mbid, ())) for mbid in mbids}
    keys = {name: normalize(name) for name in dict.fromkeys(a.name for a in lineups)}
    known = _known_artists(taste)
    cobilled = _cobilled_artists(taste)
    weights = _tag_weights(tags)
    tag_sets = _tag_sets(taste, weights)
    genres = _wanted_genres(lineups, taste, known, keys)
    unique = {a.mbid or keys[a.name]: a for a in lineups}
    sizes = Counter(a.subgenre for a in unique.values() if a.subgenre)

    def best(artist: Artist) -> Match | None:
        key = keys[artist.name]
        options = [
            _known_match(artist, key, known),
            cobilled.get(key),
            _semantic_match(artist, taste.semantic.get(key)),
            _tag_match(artist, tags[artist.mbid], tag_sets, weights)
            if artist.mbid and tag_sets
            else None,
            _genre_match(artist, genres, sizes) if genres else None,
        ]
        return _strongest(artist, options)

    def candidate(concert: Concert) -> Candidate:
        matches = [m for m in map(best, concert.artists) if m]
        if concert.festival and (
            fits := sorted((m for m in matches if _fits(m)), key=_rank, reverse=True)
        ):
            # The first Artist named is the one the reason describes.
            names = list(dict.fromkeys(m.artist for m in fits))
            return Candidate(concert=concert, match=fits[0], lineup_match=names)
        return Candidate(concert=concert, match=max(matches, key=_rank, default=None))

    return [candidate(concert) for concert in concerts]


def shortlist(candidates: Sequence[Candidate]) -> list[Candidate]:
    """The top Concerts by score. Ties keep their order, so with no Taste the soonest stay first."""
    ranked = sorted(candidates, key=lambda c: _rank(c.match), reverse=True)
    return ranked[:SHORTLIST_SIZE]


def notable(concerts: Sequence[Concert]) -> list[Candidate]:
    """What to show with no Taste: Concerts headlined by an Artist Ticketmaster links to
    MusicBrainz, which leaves out most unbilled bar listings. One per headliner, order kept.
    """
    firsts: dict[str, Concert] = {}
    for concert in concerts:
        if concert.artists:
            artist = concert.artists[0]
            if artist.mbid or artist.source_id:
                firsts.setdefault(normalize(artist.name), concert)
                if len(firsts) == SHORTLIST_SIZE:
                    break
    return [Candidate(concert=concert) for concert in firsts.values()]


def candidate_names(candidates: Sequence[Candidate]) -> list[str]:
    """Who the shortlist is about, once each. A Concert with no Lineup is about no Artist."""
    names = (
        c.match.artist if c.match else c.concert.artists[0].name
        for c in candidates
        if c.match or c.concert.artists
    )
    return list(dict.fromkeys(names))


def _fits(match: Match) -> bool:
    """Whether a festival's Lineup entry is worth naming as a reason to go."""
    if match.signal in ("seed", "one_hop", "two_hops", "co_billed"):
        return True
    return match.signal in ("tags", "semantic") and match.score >= LINEUP_TAG_SCORE


def _rank(match: Match | None) -> tuple[float, float]:
    return (match.score, match.support) if match else (0, 0)


def _strongest(artist: Artist, options: Sequence[Match | None]) -> Match | None:
    matches = [m for m in options if m]
    if not matches:
        return None
    top = max(matches, key=lambda m: m.score)
    return top.model_copy(update={"artist": artist.name, "support": sum(m.score for m in matches)})


def matched_lineups(concerts: Sequence[Concert], taste: Taste) -> list[Candidate]:
    """For You uses Artist identities only. Skip genre, tag and vector work and unmatched rows."""
    known = _known_artists(taste)
    cobilled = _cobilled_artists(taste)
    found: list[Candidate] = []
    for concert in concerts:
        best: Match | None = None
        for artist in concert.artists:
            key = normalize(artist.name)
            direct = _known_match(artist, key, known)
            peer = cobilled.get(key)
            if direct or peer:
                match = _strongest(artist, (direct, peer))
                if best is None or _rank(match) > _rank(best):
                    best = match
        if best:
            found.append(Candidate(concert=concert, match=best))
    return found


def _known_artists(taste: Taste) -> dict[str, Match]:
    """The seeds and their neighbours, under both ID and normalized name, best score kept.

    Listening counts fall off fast, so one hop takes a square root to keep good neighbours in
    range. A lone two-hop path is often noise, so two hops add up every path to the Artist.
    """
    known: dict[str, Match] = {}

    def keep(mbid: str | None, match: Match) -> None:
        for key in (mbid, normalize(match.artist)):
            if key and (key not in known or known[key].score < match.score):
                known[key] = match

    paths: defaultdict[str, list[Neighbour]] = defaultdict(list)
    for seed in taste.seeds:
        keep(seed.mbid, Match(artist=seed.name, signal="seed", score=SEED_WEIGHT, via=seed.name))
    for neighbour in taste.neighbours:
        if neighbour.hops == 1:
            score = ONE_HOP_WEIGHT * math.sqrt(neighbour.closeness)
            match = Match(artist=neighbour.name, signal="one_hop", score=score, via=neighbour.seed)
            keep(neighbour.mbid, match)
        else:
            paths[neighbour.mbid or normalize(neighbour.name)].append(neighbour)
    for group in paths.values():
        strongest = max(group, key=lambda n: n.closeness)
        score = TWO_HOP_WEIGHT * min(1, sum(n.closeness for n in group))
        match = Match(artist=strongest.name, signal="two_hops", score=score, via=strongest.seed)
        keep(strongest.mbid, match)
    return known


def _known_match(artist: Artist, key: str, known: Mapping[str, Match]) -> Match | None:
    # ID first: a name can belong to two Artists, so it only counts when the ID has nothing.
    return (artist.mbid and known.get(artist.mbid)) or known.get(key)


def _cobilled_artists(taste: Taste) -> dict[str, Match]:
    """Pre-fetched live co-billing peers per seed, indexed by normalized name, best score kept.

    Uses a 1.0 club-bill floor so a lone mid-festival appearance (0.15) never inflates to full
    weight, and takes a square root like one-hop similarity so regular openers stay in range.
    """
    seed_names = {normalize(seed.name): seed.name for seed in taste.seeds}
    cobilled: dict[str, Match] = {}
    for seed_key, peers in taste.cobilling.items():
        norm_seed = normalize(seed_key)
        via = seed_names.get(norm_seed, seed_key)
        valid = [
            (key, peer)
            for peer in peers
            if peer.weight > 0 and (key := normalize(peer.artist_key)) and key != norm_seed
        ]
        if not valid:
            continue
        scale = max(max(peer.weight for _, peer in valid), 1.0)
        for key, peer in valid:
            score = CO_BILLED_WEIGHT * math.sqrt(min(1.0, peer.weight / scale))
            match = Match(artist=peer.artist_key, signal="co_billed", score=score, via=via)
            if key not in cobilled or cobilled[key].score < score:
                cobilled[key] = match
    return cobilled


def _semantic_match(artist: Artist, cosine: float | None) -> Match | None:
    """Cosine similarity above the floor, stretched so the floor scores 0 and a twin scores 1."""
    if cosine is None or cosine < SEMANTIC_FLOOR:
        return None
    score = SEMANTIC_WEIGHT * min(1.0, (cosine - SEMANTIC_FLOOR) / (1 - SEMANTIC_FLOOR))
    return Match(artist=artist.name, signal="semantic", score=score) if score > 0 else None


def _tag_weights(tags: Mapping[str, set[str]]) -> dict[str, float]:
    """A tag's rarity in the pool: near 0 for a tag on everyone, 1 for a tag on one Artist."""
    counts = Counter(tag for artist_tags in tags.values() for tag in artist_tags)
    if len(tags) < 2:
        return dict.fromkeys(counts, 1.0)
    return {tag: 1 - math.log(n) / math.log(len(tags)) for tag, n in counts.items()}


def _tag_sets(taste: Taste, weights: Mapping[str, float]) -> list[tuple[str | None, set[str]]]:
    """What each seed and the Search's own tags ask for. A tag absent from the pool can't help."""
    sets: list[tuple[str | None, set[str]]]
    sets = [(seed.name, usable_tags(seed.tags)) for seed in taste.seeds]
    sets.append((None, usable_tags(taste.tags)))
    return [(via, wanted) for via, tags in sets if (wanted := tags & weights.keys())]


def _tag_match(
    artist: Artist,
    tags: set[str],
    tag_sets: Sequence[tuple[str | None, set[str]]],
    weights: Mapping[str, float],
) -> Match | None:
    best: Match | None = None
    for via, wanted in tag_sets:
        shared = tags & wanted
        if not shared:
            continue
        # How much of the Taste is met, discounted by how much the rarest shared tag says at all.
        total = sum(weights[tag] for tag in wanted) or 1
        met = sum(weights[tag] for tag in shared) / total
        score = TAGS_WEIGHT * met * max(weights[tag] for tag in shared)
        if score > 0 and (best is None or score > best.score):
            styles = sorted(shared, key=lambda tag: weights[tag], reverse=True)
            best = Match(artist=artist.name, signal="tags", score=score, via=via, styles=styles)
    return best


def _wanted_genres(
    lineups: Sequence[Artist], taste: Taste, known: Mapping[str, Match], keys: Mapping[str, str]
) -> set[str]:
    """Genres named by the Taste's tags or reported for a seed playing in the pool."""
    seeds = [
        a for a in lineups if (m := _known_match(a, keys[a.name], known)) and m.signal == "seed"
    ]
    reported = {genre for a in seeds for genre in (a.genre, a.subgenre) if genre}
    tags = [tag for seed in taste.seeds for tag in seed.tags] + list(taste.tags)
    return {name.casefold() for name in reported} | usable_tags([*tags, *taste.genres])


def _genre_match(artist: Artist, genres: set[str], sizes: Mapping[str, int]) -> Match | None:
    if artist.subgenre and music_tag(artist.subgenre) in genres:
        narrow = sizes[artist.subgenre] < NARROW_GENRE_ARTISTS
        score = NARROW_GENRE_WEIGHT if narrow else GENRE_WEIGHT
        style = music_tag(artist.subgenre)
        return Match(artist=artist.name, signal="genre", score=score, styles=[style])
    if artist.genre and music_tag(artist.genre) in genres:
        style = music_tag(artist.genre)
        return Match(artist=artist.name, signal="genre", score=GENRE_WEIGHT, styles=[style])
    return None
