import asyncio
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from time import monotonic
from typing import Literal

import httpx
from redis.asyncio import Redis

from concert_scout.matching import Neighbour
from concert_scout.models import SeedArtist, SimilarArtist
from concert_scout.sources import lastfm, listenbrainz

logger = logging.getLogger(__name__)

# Two hops start from this many of a seed's closest neighbours.
SECOND_HOP_FROM = 15
# ListenBrainz Labs publishes no rate limit, so a Search stays gentle with it. 8 took 0.8s
# median for a seed's two hops against 1.3s for 4; drop back to 4 if Labs starts refusing.
MAX_CONCURRENT = 8

type Lookup = Callable[[SeedArtist | SimilarArtist], Awaitable[list[SimilarArtist]]]


class RecentNeighbours:
    """Short per-worker reuse of complete, public ListenBrainz results for one Artist."""

    def __init__(self) -> None:
        self._entries: OrderedDict[tuple[str, str], tuple[float, list[Neighbour]]] = OrderedDict()

    def get(self, key: tuple[str, str]) -> list[Neighbour] | None:
        if entry := self._entries.get(key):
            expires, paths = entry
            if expires > monotonic():
                self._entries.move_to_end(key)
                return paths
            del self._entries[key]
        return None

    def put(self, key: tuple[str, str], paths: list[Neighbour]) -> None:
        # A popular Artist can have 1,600 paths. Bound both the row and worker size.
        if len(paths) <= 1600:
            self._entries[key] = (monotonic() + 60, paths)
            self._entries.move_to_end(key)
            if len(self._entries) > 32:
                self._entries.popitem(last=False)


async def find_neighbours(
    listenbrainz_client: httpx.AsyncClient,
    lastfm_client: httpx.AsyncClient | None,
    redis: Redis,
    seeds: Sequence[SeedArtist],
    hops: Literal[1, 2] = 2,
    *,
    recent: RecentNeighbours | None = None,
) -> list[Neighbour]:
    """Every seed's neighbours at one hop, or at one and two. A failure only leaves a seed with
    fewer."""
    slots = asyncio.Semaphore(MAX_CONCURRENT)

    async def from_listenbrainz(artist: SeedArtist | SimilarArtist) -> list[SimilarArtist]:
        if artist.mbid is None:
            return []
        async with slots:
            return await listenbrainz.similar_artists(listenbrainz_client, redis, artist.mbid)

    lookups: list[Lookup] = [from_listenbrainz]

    if lastfm_client:
        client = lastfm_client

        async def from_lastfm(artist: SeedArtist | SimilarArtist) -> list[SimilarArtist]:
            return await lastfm.similar_artists(client, redis, artist.name)

        lookups.append(from_lastfm)

    found = await asyncio.gather(*(_neighbours(seed, lookups, hops, recent) for seed in seeds))
    return [neighbour for group in found for neighbour in group]


def closest(neighbours: Sequence[Neighbour], count: int) -> list[str]:
    """The names of the closest neighbours, with one hop always ahead of two."""
    ranked = sorted(neighbours, key=lambda n: (n.hops, -n.closeness))
    return list(dict.fromkeys(n.name for n in ranked))[:count]


async def _neighbours(
    seed: SeedArtist,
    lookups: Sequence[Lookup],
    hops: Literal[1, 2],
    recent: RecentNeighbours | None,
) -> list[Neighbour]:
    key = (seed.mbid, seed.name) if seed.mbid and hops == 2 else None
    if recent and key and (paths := recent.get(key)):
        return paths
    for lookup in lookups:
        try:
            first_hop = await lookup(seed)
        except (listenbrainz.ListenBrainzError, lastfm.LastfmError) as exc:
            logger.warning("Similar Artists failed: %s", exc)
            continue
        if first_hop and hops == 1:
            return _ranked(seed, first_hop, [])
        if first_hop:
            # The second hop stays on the source that answered, so a dead one costs a single call.
            sources = first_hop[:SECOND_HOP_FROM]
            second_hop = await asyncio.gather(*(_second_hop(a, lookup) for a in sources))
            paths = _ranked(seed, first_hop, [group or [] for group in second_hop])
            # A failed lookup or a fallback must never delay a retry of the primary source.
            if recent and key and lookup is lookups[0] and None not in second_hop:
                recent.put(key, paths)
            return paths
    return []


async def _second_hop(artist: SimilarArtist, lookup: Lookup) -> list[SimilarArtist] | None:
    try:
        return await lookup(artist)
    except (listenbrainz.ListenBrainzError, lastfm.LastfmError) as exc:
        logger.warning("Similar Artists failed: %s", exc)
        return None


def _ranked(
    seed: SeedArtist, first_hop: list[SimilarArtist], second_hop: list[list[SimilarArtist]]
) -> list[Neighbour]:
    closeness = _closeness(first_hop)
    neighbours = [
        Neighbour(name=a.name, mbid=a.mbid, hops=1, closeness=near, seed=seed.name)
        for a, near in zip(first_hop, closeness, strict=True)
    ]
    for link, artists in zip(closeness, second_hop, strict=False):
        neighbours += [
            Neighbour(name=a.name, mbid=a.mbid, hops=2, closeness=link * near, seed=seed.name)
            for a, near in zip(artists, _closeness(artists), strict=True)
        ]
    return neighbours


def _closeness(artists: list[SimilarArtist]) -> list[float]:
    """Each Artist's score as a share of the top one, because sources score on different scales."""
    top = max((a.score for a in artists), default=0) or 1
    return [a.score / top for a in artists]
