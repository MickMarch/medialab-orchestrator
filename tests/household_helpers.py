"""A household to test with: Sam is the admin, Alex a general user."""

from collections import namedtuple

from medialab_contracts import JellyfinAccount, MediaType

from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services.storage import BYTES_PER_GB
from medialab_orchestrator.store import JobStatus

SAM, ALEX, KIM = "a" * 32, "b" * 32, "c" * 32
DISCORD = "123456789012345678"
DUNE, SHOW = 438631, 95396
KEY = {"X-API-Key": "test-api-key"}
Usage = namedtuple("Usage", "total used free")


def account(person_id: str, name: str, **more) -> JellyfinAccount:
    return JellyfinAccount(**({"id": person_id, "name": name, "is_enabled": True} | more))


def code_of(response) -> str:
    return response.json()["code"]


def refused(code=ErrorCode.SIGN_IN_REFUSED) -> AppException:
    return AppException(status_code=401, code=code, detail="no")


def found(gigabytes: float) -> dict:
    return {
        "fileName": "Dune.2021.1080p",
        "fileUrl": f"magnet:?xt=urn:btih:{'e' * 40}",
        "nbSeeders": 90,
        "fileSize": int(gigabytes * BYTES_PER_GB),
    }


BEST = {"media_type": "movie", "tmdb_id": DUNE, "title": "Dune", "year": 2021}


def stuck_job(home, owner, torrent_hash="1" * 40):
    job = home.store.create_job(
        release_name="dune", media_type=MediaType.MOVIE, tmdb_id=DUNE, added_by=owner
    )
    home.store.stamp_hash(job.id, torrent_hash)
    return home.store.update_job(job.id, status=JobStatus.NEEDS_ATTENTION, last_error="x")
