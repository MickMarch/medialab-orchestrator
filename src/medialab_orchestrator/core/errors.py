"""Application error codes and base exception for structured error responses."""

from enum import Enum

from medialab_contracts import AccessCode, CommonErrorCode


class ErrorCode(str, Enum):
    """Service error codes: the shared CommonErrorCode set plus service-specific
    codes. Shared values are sourced from CommonErrorCode so a rename there
    surfaces in the superset test."""

    UNAUTHORIZED = CommonErrorCode.UNAUTHORIZED.value
    RATE_LIMITED = CommonErrorCode.RATE_LIMITED.value
    INVALID_INPUT = CommonErrorCode.INVALID_INPUT.value
    INTERNAL_ERROR = CommonErrorCode.INTERNAL_ERROR.value
    PATH_NOT_FOUND = CommonErrorCode.PATH_NOT_FOUND.value
    PERMISSION_DENIED = CommonErrorCode.PERMISSION_DENIED.value
    SIGNED_OUT = AccessCode.SIGNED_OUT.value
    ADMIN_ONLY = AccessCode.ADMIN_ONLY.value
    NOT_YOURS = AccessCode.NOT_YOURS.value
    SIGN_IN_REFUSED = AccessCode.SIGN_IN_REFUSED.value
    TOO_MANY_TRIES = AccessCode.TOO_MANY_TRIES.value
    PERSON_NOT_FOUND = "PERSON_NOT_FOUND"
    # Relayed from medialab-jellyfin.
    ACCOUNT_NOT_FOUND = "ACCOUNT_NOT_FOUND"
    NOT_A_PICTURE = "NOT_A_PICTURE"
    JOB_NOT_FOUND = "JOB_NOT_FOUND"
    TITLE_NOT_FOUND = "TITLE_NOT_FOUND"
    WATCHLIST_ITEM_NOT_FOUND = "WATCHLIST_ITEM_NOT_FOUND"
    DOWNSTREAM_UNAVAILABLE = "DOWNSTREAM_UNAVAILABLE"
    EPISODE_UNPARSEABLE = "EPISODE_UNPARSEABLE"
    SOURCE_NOT_FOUND = "SOURCE_NOT_FOUND"
    RENAME_INCOMPLETE = "RENAME_INCOMPLETE"
    # POST /download: a copy of the movie is in the library; say what to do with it.
    COPY_IN_LIBRARY = "COPY_IN_LIBRARY"
    # POST /download with ``replace``: an old copy that only the user can delete.
    COPY_NOT_REPLACEABLE = "COPY_NOT_REPLACEABLE"
    # POST /download: another job has this very release, so it was not started.
    ALREADY_DOWNLOADED = "ALREADY_DOWNLOADED"
    # POST /jobs/{id}/redo: only a DONE job, or a flagged job that placed
    # nothing, can be redone.
    JOB_NOT_DONE = "JOB_NOT_DONE"
    # POST /jobs/{id}/dismiss: only a FAILED or NEEDS_ATTENTION job.
    JOB_NOT_DISMISSABLE = "JOB_NOT_DISMISSABLE"
    # POST /jobs/{id}/retry: a DISMISSED or DELETED job is closed.
    JOB_NOT_RETRYABLE = "JOB_NOT_RETRYABLE"
    # POST /jobs/{id}/redo: the old job's deletion failed; the replacement
    # row exists and the old job is untouched, so the redo can be retried.
    REDO_DELETION_FAILED = "REDO_DELETION_FAILED"
    # Relayed from torrent-downloader when TMDB is unconfigured or unreachable.
    TMDB_UNAVAILABLE = "TMDB_UNAVAILABLE"
    # Relayed from torrent-downloader when TMDB has no such title or person.
    TMDB_NOT_FOUND = "TMDB_NOT_FOUND"
    # Relayed from torrent-downloader when the details page a download points
    # at could not be fetched; the request was valid and a retry may succeed.
    SOURCE_UNREACHABLE = "SOURCE_UNREACHABLE"


class AppException(Exception):
    def __init__(self, status_code: int, code: ErrorCode, detail: str) -> None:
        self.status_code = status_code
        self.code = code
        self.detail = detail
        super().__init__(detail)
