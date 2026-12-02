from collections.abc import Callable, Collection
from typing import TYPE_CHECKING, Any

from django.db import transaction

if TYPE_CHECKING:
    from _typeshed import SupportsRichComparison


def _needs_selection(stored_settings: dict | None, setting_key: str, org_team_ids: Collection[int] | None) -> bool:
    stored_settings = stored_settings or {}
    if org_team_ids is None:
        return setting_key not in stored_settings
    selection = stored_settings.get(setting_key)
    if selection is None:
        return True
    if not selection:
        return False
    return not any(str(team_id) in selection for team_id in org_team_ids)


def _with_selection(stored_settings: dict | None, setting_key: str, team_id: str) -> dict:
    stored_settings = stored_settings or {}
    return {**stored_settings, setting_key: {**(stored_settings.get(setting_key) or {}), team_id: True}}


def auto_select_digest_project(
    user: Any,
    team_data: dict[int, Any],
    setting_key: str,
    sort_key: Callable[[Any], "SupportsRichComparison"],
    persist: bool = True,
    org_team_ids: Collection[int] | None = None,
) -> bool:
    """Auto-select the busiest project for first-time digest users.

    Returns True if settings were written to the database. The loaded user is updated in place.
    ``persist=False`` applies the selection to the in-memory user only, so a simulated run does
    not consume the one-shot enrollment.
    """
    from posthog.models.user import User

    if not team_data or not _needs_selection(user.partial_notification_settings, setting_key, org_team_ids):
        return False

    busiest_team_id = str(max(team_data, key=lambda tid: sort_key(team_data[tid])))
    if not persist:
        user.partial_notification_settings = _with_selection(
            user.partial_notification_settings, setting_key, busiest_team_id
        )
        return False

    if org_team_ids is None:
        updated = _with_selection(user.partial_notification_settings, setting_key, busiest_team_id)
        User.objects.filter(pk=user.pk).update(partial_notification_settings=updated)
        user.partial_notification_settings = updated
        return True

    with transaction.atomic():
        stored = (
            User.objects.select_for_update().values_list("partial_notification_settings", flat=True).get(pk=user.pk)
        )
        if not _needs_selection(stored, setting_key, org_team_ids):
            user.partial_notification_settings = stored
            return False
        updated = _with_selection(stored, setting_key, busiest_team_id)
        User.objects.filter(pk=user.pk).update(partial_notification_settings=updated)
    user.partial_notification_settings = updated
    return True


def compute_week_over_week_change(current: float, previous: float | None, higher_is_better: bool) -> dict | None:
    """Compute a week-over-week percentage change dict for use in email templates.

    Returns None when there's no meaningful comparison (no previous data or 0% change).
    """
    if previous is None or previous == 0:
        return None

    percent_change = ((current - previous) / previous) * 100
    rounded = round(abs(percent_change))
    if rounded == 0:
        return None

    is_increase = percent_change > 0
    direction = "Up" if is_increase else "Down"
    is_good = (is_increase and higher_is_better) or (not is_increase and not higher_is_better)
    color = "#2f7d4f" if is_good else "#a13232"

    return {
        "percent": rounded,
        "direction": direction,
        "color": color,
        "text": f"{direction} {rounded}%",
        "long_text": f"{direction} {rounded}% from previous week",
    }
