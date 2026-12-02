import dataclasses
from concurrent.futures import ThreadPoolExecutor

from django.db import close_old_connections

import structlog
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.models.user import User
from posthog.ph_client import get_feature_flag_or_none
from posthog.sync import database_sync_to_async
from posthog.temporal.common.heartbeat import Heartbeater

from products.web_analytics.backend import digest_audience
from products.web_analytics.backend.temporal.weekly_digest.types import (
    SeedAudienceCounts,
    SeedAudiencePageInput,
    SeedAudiencePageResult,
)

logger = structlog.get_logger(__name__)

MAX_UNKNOWN_SHARE = 0.05


def _in_cohort(flag_key: str, user: User) -> bool | None:
    value = get_feature_flag_or_none(flag_key, str(user.distinct_id), send_feature_flag_events=False)
    return None if value is None else bool(value)


def _seed_audience_page(input: SeedAudiencePageInput) -> SeedAudiencePageResult:
    close_old_connections()
    seed = input.seed

    users = User.objects.filter(is_active=True).order_by("id")
    if seed.user_ids is not None:
        users = users.filter(id__in=seed.user_ids)
    if input.cursor is not None:
        users = users.filter(id__gt=input.cursor)
    fetched = list(users.only("id", "distinct_id", "partial_notification_settings")[: seed.page_size + 1])
    page = fetched[: seed.page_size]
    next_cursor = page[-1].id if len(fetched) > seed.page_size else None

    assigned = digest_audience.load_audience([user.id for user in page])
    split = digest_audience.split_by_setting(user for user in page if user.id not in assigned)
    with ThreadPoolExecutor(max_workers=seed.max_workers) as pool:
        memberships = list(pool.map(lambda user: _in_cohort(seed.flag_key, user), split.without_setting))

    counts = SeedAudienceCounts(
        users_scanned=len(page),
        already_assigned=len(assigned),
        existing_setting=len(split.with_setting),
        in_cohort=memberships.count(True),
        not_in_cohort=memberships.count(False),
        unknown=memberships.count(None),
    )
    if split.without_setting and counts.unknown / len(split.without_setting) > MAX_UNKNOWN_SHARE:
        raise ApplicationError(
            f"WA digest audience seed: {counts.unknown}/{len(split.without_setting)} flag results unknown"
        )

    rows = [
        digest_audience.new_audience_row(user, digest_audience.Source.EXISTING_SETTING) for user in split.with_setting
    ]
    rows += [
        digest_audience.new_audience_row(user, digest_audience.Source.SEED_COHORT)
        for user, member in zip(split.without_setting, memberships)
        if member
    ]
    if not seed.dry_run:
        digest_audience.create_audience_rows(rows)

    logger.info(
        "wa digest audience seed page",
        cursor=input.cursor,
        next_cursor=next_cursor,
        dry_run=seed.dry_run,
        **dataclasses.asdict(counts),
    )
    return SeedAudiencePageResult(counts=counts, cursor=next_cursor)


@activity.defn(name="wa-digest-audience-seed-page")
async def seed_audience_page(input: SeedAudiencePageInput) -> SeedAudiencePageResult:
    async with Heartbeater():
        return await database_sync_to_async(_seed_audience_page, thread_sensitive=False)(input)
