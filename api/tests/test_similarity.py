"""Fallback and partial-result contracts, without inventing any vendor response body."""

from unittest.mock import AsyncMock

import httpx
import pytest
from fakeredis import FakeAsyncRedis

from concert_scout import similarity
from concert_scout.models import SeedArtist, SimilarArtist
from concert_scout.sources import lastfm, listenbrainz
from tests.contracts import forbidden_http

SEED = SeedArtist(name="Seed", mbid="seed")
NEAR = SimilarArtist(name="Near", mbid="near", score=1)


@pytest.mark.parametrize("labs", [[], listenbrainz.ListenBrainzError("down")])
async def test_missing_primary_similarity_falls_back_without_losing_the_seed(
    monkeypatch: pytest.MonkeyPatch,
    labs: list[SimilarArtist] | Exception,
) -> None:
    first = (
        AsyncMock(side_effect=labs) if isinstance(labs, Exception) else AsyncMock(return_value=labs)
    )
    backup = AsyncMock(side_effect=[[NEAR], []])
    monkeypatch.setattr(listenbrainz, "similar_artists", first)
    monkeypatch.setattr(lastfm, "similar_artists", backup)
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden_http)) as client:
        found = await similarity.find_neighbours(client, client, FakeAsyncRedis(), [SEED])
    assert [(n.name, n.seed, n.hops) for n in found] == [("Near", "Seed", 1)]


async def test_a_failed_second_hop_keeps_the_first_and_does_not_switch_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = AsyncMock(side_effect=[[NEAR], listenbrainz.ListenBrainzError("down")])
    backup = AsyncMock(side_effect=AssertionError("must not change sources"))
    monkeypatch.setattr(listenbrainz, "similar_artists", primary)
    monkeypatch.setattr(lastfm, "similar_artists", backup)
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden_http)) as client:
        found = await similarity.find_neighbours(client, client, FakeAsyncRedis(), [SEED])
    assert [(n.name, n.hops) for n in found] == [("Near", 1)]
    backup.assert_not_awaited()


async def test_one_hop_stops_after_the_first_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    lookup = AsyncMock(return_value=[NEAR])
    monkeypatch.setattr(listenbrainz, "similar_artists", lookup)
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden_http)) as client:
        found = await similarity.find_neighbours(client, None, FakeAsyncRedis(), [SEED], hops=1)
    assert [(n.name, n.hops) for n in found] == [("Near", 1)]
    lookup.assert_awaited_once()


async def test_only_complete_two_hop_results_are_reused_for_one_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    later = SimilarArtist(name="Later", mbid="later", score=0.5)
    lookup = AsyncMock(
        side_effect=[
            [NEAR],
            listenbrainz.ListenBrainzError("down"),
            [NEAR],
            [later],
            [NEAR],
            [NEAR],
            [],
        ]
    )
    monkeypatch.setattr(listenbrainz, "similar_artists", lookup)
    now = 10.0
    monkeypatch.setattr(similarity, "monotonic", lambda: now)
    recent = similarity.RecentNeighbours()
    redis = FakeAsyncRedis()
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden_http)) as client:

        async def both() -> list[similarity.Neighbour]:
            return await similarity.find_neighbours(client, None, redis, [SEED], recent=recent)

        assert [n.name for n in await both()] == ["Near"]
        assert [n.name for n in await both()] == ["Near", "Later"]
        assert [n.name for n in await both()] == ["Near", "Later"]
        assert lookup.await_count == 4
        direct = await similarity.find_neighbours(
            client, None, redis, [SEED], hops=1, recent=recent
        )
        assert [n.name for n in direct] == ["Near"]
        now += 61
        assert [n.name for n in await both()] == ["Near"]
        assert lookup.await_count == 7
