"""Which logs alerts count PostHog pipeline logs, which property access rules hide from some members."""

from collections.abc import Iterable, Mapping
from typing import Any

from posthog.hogql.database.schema.logs import PIPELINE_LOG_SERVICE_NAMES

from posthog.models import User

from products.access_control.backend.facade import api as access_control_api
from products.alerts.backend.facade.destinations import active_alert_destination_creator_ids
from products.logs.backend.alert_destinations import LOGS_ALERT_EVENT_IDS


def reads_pipeline_logs(filters: Mapping[str, Any]) -> bool:
    services = set(filters.get("serviceNames") or [])
    return not services or bool(services & PIPELINE_LOG_SERVICE_NAMES)


def counts_hidden_from_team(*, team_id: int, filters: Mapping[str, Any]) -> bool:
    """Whether a count this alert produced must stay out of what anyone in the team can read."""
    return reads_pipeline_logs(filters) and access_control_api.team_has_property_access_rules(team_id=team_id)


def delivered_counts_hidden(
    *, team_id: int, alert_id: str, alert_creator_id: int | None, filters: Iterable[Mapping[str, Any]]
) -> bool:
    """Whether the alert's notifications must leave its counts out: the alert's creator or the member who
    added any of its destinations may no longer see pipeline logs. One event feeds every destination, so
    one such member withholds the counts from all of them."""
    if not any(reads_pipeline_logs(one) for one in filters) or not access_control_api.team_has_property_access_rules(
        team_id=team_id
    ):
        return False
    creator_ids = active_alert_destination_creator_ids(
        team_id=team_id, alert_id=alert_id, allowed_event_ids=LOGS_ALERT_EVENT_IDS
    )
    user_ids = {alert_creator_id, *creator_ids} - {None}
    return any(
        access_control_api.get_restricted_properties_with_group_type_index_for_team(team_id=team_id, user=user)
        for user in User.objects.filter(id__in=user_ids)
    )
