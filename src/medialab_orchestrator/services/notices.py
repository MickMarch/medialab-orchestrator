"""Whether media-ready messages need a look.

A broken Discord cannot report itself, so these reach the web banner and the
doctor through ``/health``.
"""

from datetime import UTC, datetime, timedelta

from medialab_contracts import NoticeDetail, NoticeWarning

from medialab_orchestrator.core.config import config
from medialab_orchestrator.store.notices import NoticeStore

# After a start the bot gets this long to catch up before old times count. Short,
# so a service that keeps restarting cannot hide a warning.
STARTUP_GRACE = timedelta(minutes=2)
_STARTED_AT = datetime.now(UTC)


def notice_warnings(
    notices: NoticeStore, *, now: datetime | None = None, started_at: datetime = _STARTED_AT
) -> list[NoticeWarning]:
    moment = now or datetime.now(UTC)
    allowed = timedelta(minutes=config.notice_overdue_minutes)
    detail = config.media_notice_detail

    settled = moment - started_at > STARTUP_GRACE

    def too_long_since(since: datetime | None) -> bool:
        return settled and moment - (since or started_at) > allowed

    warnings: list[NoticeWarning] = []
    if notices.has_failed():
        warnings.append(NoticeWarning.FAILED)
    oldest = notices.oldest_waiting(detail)
    if oldest is not None and too_long_since(oldest):
        warnings.append(NoticeWarning.OVERDUE)
    expecting_the_bot = detail is not NoticeDetail.OFF and notices.recipient_count() > 0
    if expecting_the_bot and too_long_since(notices.last_seen()):
        warnings.append(NoticeWarning.BOT_SILENT)
    return warnings
