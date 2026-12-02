import dataclasses
from enum import StrEnum
from typing import Self

from posthog.temporal.common.digest import DigestBatchTotals


class AudienceSource(StrEnum):
    FLAG = "flag"
    POSTGRES = "postgres"


@dataclasses.dataclass(frozen=False)
class OrgDigestCounts:
    """`skipped_reason` is set when the org was skipped before any email attempt
    (no teams, no targeted members, etc.) — present means the org should be
    counted as skipped, not processed.
    """

    sent: int = 0
    skipped_optout: int = 0
    skipped_no_data: int = 0
    failed: int = 0
    team_count: int = 0
    teams_failed: int = 0
    build_duration: float = 0.0
    send_duration: float = 0.0
    skipped_reason: str | None = None


@dataclasses.dataclass(frozen=True)
class WAWeeklyDigestInput:
    dry_run: bool = False
    batch_size: int = 25
    max_concurrent: int = 4
    failure_threshold: float = 0.2
    active_since_days: int | None = 30
    org_ids: list[str] | None = None
    audience_source: str | None = None


@dataclasses.dataclass
class OrgBatchPageInput:
    workflow_input: WAWeeklyDigestInput
    cursor: str | None = None
    page_size: int = 5000


@dataclasses.dataclass(frozen=True)
class DigestBatchInput:
    org_ids: list[str]
    dry_run: bool = False
    audience_source: str | None = None


@dataclasses.dataclass(frozen=False)
class DigestBatchResult(DigestBatchTotals):
    emails_sent: int = 0
    emails_skipped_optout: int = 0
    emails_skipped_no_data: int = 0
    emails_failed: int = 0


@dataclasses.dataclass
class SendTestDigestInput:
    """Input for the test activity.

    Two modes:
    - email only: send the user's full real digest (one email per org they're in)
    - email + team_id: preview that single team's digest as if the user were receiving it

    Bypasses notification settings and feature flags. Always enforces org membership
    and team access.
    """

    email: str
    team_id: int | None = None


WA_DIGEST_THRESHOLD_EXCEEDED_TYPE = "WADigestThresholdExceeded"
WA_DIGEST_EMAIL_UNAVAILABLE_TYPE = "WADigestEmailUnavailable"


@dataclasses.dataclass(frozen=True)
class SeedAudienceInput:
    flag_key: str
    dry_run: bool = True
    user_ids: list[int] | None = None
    max_workers: int = 8
    page_size: int = 1000


@dataclasses.dataclass(frozen=True)
class SeedAudiencePageInput:
    seed: SeedAudienceInput
    cursor: int | None = None


@dataclasses.dataclass(frozen=False)
class SeedAudienceCounts:
    users_scanned: int = 0
    already_assigned: int = 0
    existing_setting: int = 0
    in_cohort: int = 0
    not_in_cohort: int = 0
    unknown: int = 0

    def __iadd__(self, other: Self) -> Self:
        for field in dataclasses.fields(self):
            setattr(self, field.name, getattr(self, field.name) + getattr(other, field.name))
        return self


@dataclasses.dataclass(frozen=True)
class SeedAudiencePageResult:
    counts: SeedAudienceCounts
    cursor: int | None
