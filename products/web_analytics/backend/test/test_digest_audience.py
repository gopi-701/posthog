from collections.abc import Mapping

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from temporalio.exceptions import ApplicationError

from posthog.models import User

from products.web_analytics.backend.digest_audience import HOLDOUT_PERCENT, Arm, Source, assign_arm, in_ramp
from products.web_analytics.backend.models import WebAnalyticsDigestAudience
from products.web_analytics.backend.temporal.weekly_digest.audience_seed import _seed_audience_page
from products.web_analytics.backend.temporal.weekly_digest.types import SeedAudienceInput, SeedAudiencePageInput
from products.web_analytics.backend.weekly_digest import DIGEST_PROJECT_SETTING_KEY

USER_IDS = range(1, 20_001)


class TestAudienceHashing(SimpleTestCase):
    def test_a_user_with_the_setting_is_never_held_out(self):
        assert {assign_arm(user_id, has_setting=True) for user_id in USER_IDS} == {Arm.SEND}

    def test_holdout_is_about_a_fifth_of_never_sent_users_inside_and_outside_the_ramp(self):
        ramped = [user_id for user_id in USER_IDS if in_ramp(user_id, 50)]
        for population in (USER_IDS, ramped):
            held_out = sum(assign_arm(user_id, has_setting=False) == Arm.HOLDOUT for user_id in population)
            assert abs(held_out / len(population) * 100 - HOLDOUT_PERCENT) < 1.5

    def test_raising_the_ramp_only_adds_users(self):
        for user_id in USER_IDS:
            ramp_steps = [in_ramp(user_id, percent) for percent in (0, 10, 50, 90, 100)]
            assert ramp_steps == sorted(ramp_steps)
        assert not any(in_ramp(user_id, 0) for user_id in USER_IDS)
        assert all(in_ramp(user_id, 100) for user_id in USER_IDS)


class TestSeedAudiencePage(APIBaseTest):
    def _users(self, count: int) -> list[User]:
        return [
            User.objects.create(email=f"seed-{index}@example.com", distinct_id=f"seed-{index}")
            for index in range(count)
        ]

    def _seed(self, users: list[User], answers: Mapping[str | None, bool | None], *, dry_run: bool = False):
        with (
            patch(
                "posthog.ph_client.posthoganalytics.get_feature_flag",
                side_effect=lambda _key, distinct_id, **_kwargs: answers.get(distinct_id, False),
            ) as flag,
            patch("products.web_analytics.backend.temporal.weekly_digest.audience_seed.close_old_connections"),
        ):
            result = _seed_audience_page(
                SeedAudiencePageInput(
                    seed=SeedAudienceInput(flag_key="cohort-flag", dry_run=dry_run, user_ids=[u.id for u in users])
                )
            )
        return result, flag

    def _rows(self) -> dict[int, WebAnalyticsDigestAudience]:
        return {row.user_id: row for row in WebAnalyticsDigestAudience.objects.all()}

    def test_seeds_setting_holders_and_cohort_members_once(self):
        with_setting, in_cohort, outside = self._users(3)
        with_setting.partial_notification_settings = {DIGEST_PROJECT_SETTING_KEY: {"1": True}}
        with_setting.save()
        answers = {in_cohort.distinct_id: True, outside.distinct_id: False}

        first, flag = self._seed([with_setting, in_cohort, outside], answers)
        rerun, rerun_flag = self._seed([with_setting, in_cohort, outside], answers)

        rows = self._rows()
        assert set(rows) == {with_setting.id, in_cohort.id}
        assert (rows[with_setting.id].arm, rows[with_setting.id].source) == (Arm.SEND, Source.EXISTING_SETTING)
        assert rows[in_cohort.id].source == Source.SEED_COHORT
        assert rows[in_cohort.id].arm == assign_arm(in_cohort.id, has_setting=False)
        assert {call.args[1] for call in flag.call_args_list} == {in_cohort.distinct_id, outside.distinct_id}
        assert (first.counts.in_cohort, first.counts.not_in_cohort, first.counts.existing_setting) == (1, 1, 1)
        assert rerun.counts.already_assigned == 2
        assert {call.args[1] for call in rerun_flag.call_args_list} == {outside.distinct_id}

    def test_an_unknown_flag_answer_is_counted_and_never_read_as_outside_the_cohort(self):
        users = self._users(21)
        unknown = users[-1]

        result, _ = self._seed(users, {unknown.distinct_id: None})

        assert result.counts.unknown == 1
        assert unknown.id not in self._rows()

    def test_too_many_unknown_flag_answers_fail_the_page_without_writing(self):
        users = self._users(6)
        unknown = users[-1]

        with self.assertRaises(ApplicationError):
            self._seed(users, {unknown.distinct_id: None})

        assert self._rows() == {}

    def test_a_dry_run_counts_without_writing(self):
        (in_cohort,) = self._users(1)

        result, _ = self._seed([in_cohort], {in_cohort.distinct_id: True}, dry_run=True)

        assert result.counts.in_cohort == 1
        assert self._rows() == {}
