import hashlib
from collections.abc import Collection, Iterable

from django.utils import timezone

from posthog.dataclasses import frozen
from posthog.models.user import User

from products.web_analytics.backend.models import WebAnalyticsDigestAudience, WebAnalyticsVisit
from products.web_analytics.backend.weekly_digest import DIGEST_PROJECT_SETTING_KEY

Arm = WebAnalyticsDigestAudience.Arm
Source = WebAnalyticsDigestAudience.Source

HOLDOUT_PERCENT = 20
_BUCKETS = 10_000
_ARM_SALT = "wa-digest-audience-arm"
_RAMP_SALT = "wa-digest-audience-ramp"


def _hash_below(salt: str, user_id: int, percent: int) -> bool:
    digest = hashlib.sha256(f"{salt}:{user_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % _BUCKETS < percent * _BUCKETS / 100


def has_digest_setting(user: User) -> bool:
    return DIGEST_PROJECT_SETTING_KEY in (user.partial_notification_settings or {})


@frozen
class SettingSplit:
    with_setting: list[User]
    without_setting: list[User]


def split_by_setting(users: Iterable[User]) -> SettingSplit:
    split = SettingSplit(with_setting=[], without_setting=[])
    for user in users:
        (split.with_setting if has_digest_setting(user) else split.without_setting).append(user)
    return split


def assign_arm(user_id: int, has_setting: bool) -> Arm:
    if not has_setting and _hash_below(_ARM_SALT, user_id, HOLDOUT_PERCENT):
        return Arm.HOLDOUT
    return Arm.SEND


def in_ramp(user_id: int, percent: int) -> bool:
    return _hash_below(_RAMP_SALT, user_id, percent)


def _is_exposed(row: WebAnalyticsDigestAudience, percent: int) -> bool:
    return row.source == Source.EXISTING_SETTING or row.exposed_at is not None or in_ramp(row.user_id, percent)


def new_audience_row(user: User, source: Source) -> WebAnalyticsDigestAudience:
    return WebAnalyticsDigestAudience(
        user_id=user.id,
        arm=assign_arm(user.id, has_setting=source == Source.EXISTING_SETTING),
        source=source,
    )


def load_audience(user_ids: Collection[int]) -> dict[int, WebAnalyticsDigestAudience]:
    return {row.user_id: row for row in WebAnalyticsDigestAudience.objects.filter(user_id__in=user_ids)}


def holdout_user_ids(user_ids: Collection[int]) -> set[int]:
    return set(
        WebAnalyticsDigestAudience.objects.filter(user_id__in=user_ids, arm=Arm.HOLDOUT).values_list(
            "user_id", flat=True
        )
    )


def _user_ids_with_visits(user_ids: Collection[int]) -> set[int]:
    return set(
        WebAnalyticsVisit.objects.unscoped().filter(user_id__in=user_ids).values_list("user_id", flat=True).distinct()
    )


def create_audience_rows(rows: Iterable[WebAnalyticsDigestAudience]) -> dict[int, WebAnalyticsDigestAudience]:
    rows = list(rows)
    WebAnalyticsDigestAudience.objects.bulk_create(rows, ignore_conflicts=True)
    return load_audience([row.user_id for row in rows])


def _mark_exposed(row: WebAnalyticsDigestAudience) -> bool:
    exposed_at = timezone.now()
    stamped = WebAnalyticsDigestAudience.objects.filter(pk=row.pk, exposed_at__isnull=True).update(
        exposed_at=exposed_at
    )
    if stamped:
        row.exposed_at = exposed_at
    return bool(stamped)


@frozen
class AudienceMember:
    user: User
    row: WebAnalyticsDigestAudience
    exposed: bool
    newly_exposed: bool

    @property
    def targeted(self) -> bool:
        return self.exposed and self.row.arm == Arm.SEND


def resolve_org_audience(users: Collection[User], *, percent: int, persist: bool) -> list[AudienceMember]:
    active_users = [user for user in users if user.is_active]
    rows = load_audience([user.id for user in active_users])

    split = split_by_setting(user for user in active_users if user.id not in rows)
    visitors = _user_ids_with_visits([user.id for user in split.without_setting])
    new_rows = [new_audience_row(user, Source.EXISTING_SETTING) for user in split.with_setting]
    new_rows += [new_audience_row(user, Source.VISIT) for user in split.without_setting if user.id in visitors]
    rows.update(create_audience_rows(new_rows) if persist else {row.user_id: row for row in new_rows})

    members: list[AudienceMember] = []
    for user in active_users:
        row = rows.get(user.id)
        if row is None:
            continue
        exposed = _is_exposed(row, percent)
        newly_exposed = exposed and row.exposed_at is None and persist and _mark_exposed(row)
        members.append(AudienceMember(user=user, row=row, exposed=exposed, newly_exposed=newly_exposed))
    return members
