"""A job that never reached qBittorrent must not sit in DOWNLOAD_SUBMITTED
forever (MickMarch/medialab#184)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import status as fastapi_status
from medialab_contracts import MediaType

from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services.attention import NO_HASH_MESSAGE, NOT_SUBMITTED_PREFIX
from medialab_orchestrator.services.health_poll import HealthPoller
from medialab_orchestrator.store import JobStatus, JobStore

GRACE_SECONDS = 600
PAGE_URL = "https://x.test/page.html"


def _poller(store: JobStore, torrent_client: AsyncMock, *, now: datetime) -> HealthPoller:
    return HealthPoller(
        store=store,
        torrent_client=torrent_client,
        worker=AsyncMock(),
        auto_resume_max=3,
        auto_retry_max=2,
        unsubmitted_grace_seconds=GRACE_SECONDS,
        clock=lambda: now,
    )


def _hashless(store: JobStore):
    return store.create_job(release_name="Show S01", media_type=MediaType.SHOW, tmdb_id=7, season=1)


class TestRefusedSubmission:
    def test_a_refused_download_flags_the_job_and_still_returns_the_error(
        self, app_client, store: JobStore, torrent_client: AsyncMock
    ):
        torrent_client.download.side_effect = AppException(
            status_code=fastapi_status.HTTP_503_SERVICE_UNAVAILABLE,
            code=ErrorCode.SOURCE_UNREACHABLE,
            detail="source down",
        )
        resp = app_client.post(
            "/api/v1/download",
            json={"source_url": PAGE_URL, "media_type": "movie", "tmdb_id": 99},
        )
        assert resp.status_code == fastapi_status.HTTP_503_SERVICE_UNAVAILABLE
        assert resp.json()["code"] == ErrorCode.SOURCE_UNREACHABLE.value
        (job,) = store.list_jobs()
        assert job.status is JobStatus.NEEDS_ATTENTION
        assert job.last_error is not None
        assert job.last_error.startswith(NOT_SUBMITTED_PREFIX)
        assert "source down" in job.last_error

    def test_an_unexpected_failure_also_flags_the_job(
        self, app_client, store: JobStore, torrent_client: AsyncMock
    ):
        torrent_client.download.side_effect = RuntimeError("connection reset")
        with pytest.raises(RuntimeError):
            app_client.post(
                "/api/v1/download",
                json={"source_url": PAGE_URL, "media_type": "movie", "tmdb_id": 99},
            )
        (job,) = store.list_jobs()
        assert job.status is JobStatus.NEEDS_ATTENTION


class TestHealthPollCatchesHashlessJobs:
    async def test_a_hashless_job_past_the_grace_period_is_flagged(
        self, store: JobStore, torrent_client: AsyncMock
    ):
        job = _hashless(store)
        later = datetime.now(UTC) + timedelta(seconds=GRACE_SECONDS + 1)
        torrent_client.transfers.return_value = {"data": []}

        await _poller(store, torrent_client, now=later).tick()

        flagged = store.get_job_by_id(job.id)
        assert flagged.status is JobStatus.NEEDS_ATTENTION
        # The torrent may have been added without a readable hash: say so,
        # rather than claim it never reached qBittorrent.
        assert flagged.last_error == NO_HASH_MESSAGE

    async def test_a_fresh_hashless_job_is_left_alone(
        self, store: JobStore, torrent_client: AsyncMock
    ):
        job = _hashless(store)
        torrent_client.transfers.return_value = {"data": []}

        await _poller(store, torrent_client, now=datetime.now(UTC)).tick()

        assert store.get_job_by_id(job.id).status is JobStatus.DOWNLOAD_SUBMITTED

    async def test_a_job_with_a_hash_is_not_judged_by_age(
        self, store: JobStore, torrent_client: AsyncMock
    ):
        job = store.create_job(
            torrent_hash="d" * 40, release_name="Foo", media_type=MediaType.MOVIE, tmdb_id=1
        )
        later = datetime.now(UTC) + timedelta(days=30)
        torrent_client.transfers.return_value = {
            "data": [{"hash": "d" * 40, "state": "downloading", "progress": 0.2, "name": "Foo"}]
        }

        await _poller(store, torrent_client, now=later).tick()

        assert store.get_job_by_id(job.id).status is not JobStatus.NEEDS_ATTENTION
