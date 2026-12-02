from datetime import timedelta

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from parameterized import parameterized
from temporalio.exceptions import ApplicationError

from posthog.clickhouse.client.execute import KillSwitchLevel
from posthog.exceptions import ClickHouseAtCapacity
from posthog.models import OrganizationMembership, Team, User
from posthog.models.organization import Organization

from products.web_analytics.backend.digest_audience import Arm, Source, assign_arm
from products.web_analytics.backend.models import WebAnalyticsDigestAudience, WebAnalyticsVisit
from products.web_analytics.backend.temporal.weekly_digest.activities import (
    _audience_source,
    _build_and_send_for_org,
    _get_org_batch_page,
    _is_user_targeted_for_digest,
    _run_wa_digest_batch,
    _send_test_digest,
)
from products.web_analytics.backend.temporal.weekly_digest.types import (
    WA_DIGEST_EMAIL_UNAVAILABLE_TYPE,
    AudienceSource,
    DigestBatchInput,
    DigestBatchResult,
    OrgBatchPageInput,
    OrgDigestCounts,
    WAWeeklyDigestInput,
)
from products.web_analytics.backend.weekly_digest import DIGEST_PROJECT_SETTING_KEY, CapacityRetryBudget


def _make_team_digest(team, visitors=10):
    return {
        "team": team,
        "visitors": {"current": visitors, "previous": None, "change": None},
        "pageviews": {"current": 0, "previous": None, "change": None},
        "sessions": {"current": 0, "previous": None, "change": None},
        "bounce_rate": {"current": 0.0, "previous": None, "change": None},
        "avg_session_duration": {"current": "0s", "previous": "0s", "change": None},
        "top_pages": [],
        "top_sources": [],
        "goals": [],
        "dashboard_url": "https://example.com",
    }


class _DigestTestBase(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.is_email_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.is_email_available",
            return_value=True,
        )
        self.is_email_patcher.start()
        self.email_class_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.EmailMessage"
        )
        self.mock_email_class = self.email_class_patcher.start()
        self.mock_message = MagicMock()
        self.mock_email_class.return_value = self.mock_message
        # close_old_connections is needed when running in a thread pool, but it
        # tears down the test transaction's connection when called inline.
        self.close_conn_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.close_old_connections"
        )
        self.close_conn_patcher.start()

    def tearDown(self):
        self.close_conn_patcher.stop()
        self.is_email_patcher.stop()
        self.email_class_patcher.stop()
        super().tearDown()

    def _select_projects(self, *teams: Team, enabled: bool = True) -> None:
        self.user.partial_notification_settings = {DIGEST_PROJECT_SETTING_KEY: {str(t.id): enabled for t in teams}}
        self.user.save()


class _OrgRunTestBase(_DigestTestBase):
    def setUp(self):
        super().setUp()
        self.visitors: dict[int, int] = {self.team.id: 10}
        self.mock_flag = self._patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.posthoganalytics.feature_enabled",
            return_value=True,
        )
        self.mock_build_digest = self._patch(
            "products.web_analytics.backend.weekly_digest.build_team_digest",
            side_effect=lambda team, **_kwargs: _make_team_digest(team, visitors=self.visitors.get(team.id, 0)),
        )
        self.mock_visitor_counts = self._patch(
            "products.web_analytics.backend.weekly_digest.get_visitor_counts",
            side_effect=lambda team_ids: {tid: v for tid, v in self.visitors.items() if tid in team_ids},
        )
        self._patch("products.web_analytics.backend.weekly_digest.get_goals_for_team", return_value=[])
        self._patch("products.web_analytics.backend.weekly_digest.time.sleep")

    def _patch(self, target: str, **kwargs) -> MagicMock:
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()


class TestBuildAndSendForOrg(_OrgRunTestBase):
    def _sections(self) -> list[dict]:
        return self.mock_email_class.call_args.kwargs["template_context"]["project_sections"]

    def _built_team_ids(self) -> set[int]:
        return {call.args[0].id for call in self.mock_build_digest.call_args_list}

    def _stored_selection(self) -> dict | None:
        self.user.refresh_from_db()
        return (self.user.partial_notification_settings or {}).get(DIGEST_PROJECT_SETTING_KEY)

    def test_first_run_enrolls_the_busiest_project_and_sends(self):
        team_b = Team.objects.create(organization=self.organization, name="Team B")
        self.visitors = {self.team.id: 10, team_b.id: 50}

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.sent == 1
        kwargs = self.mock_email_class.call_args.kwargs
        assert kwargs["subject"] == f"Web analytics weekly digest for {self.organization.name}"
        assert "_test_" not in kwargs["campaign_key"]
        self.mock_message.add_user_recipient.assert_called_once_with(self.user)
        assert [s["team"].id for s in self._sections()] == [team_b.id]
        assert kwargs["template_context"]["disabled_project_names"] == [self.team.name]
        assert self._stored_selection() == {str(team_b.id): True}
        assert self._built_team_ids() == {team_b.id}

    def test_org_level_opt_out_skips_without_querying(self):
        self.user.partial_notification_settings = {"web_analytics_weekly_digest": False}
        self.user.save()

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.skipped_optout == 1
        assert counts.skipped_reason is None
        self.mock_email_class.assert_not_called()
        self.mock_visitor_counts.assert_not_called()
        self.mock_build_digest.assert_not_called()

    def test_only_enabled_projects_are_built_and_sent(self):
        team_b = Team.objects.create(organization=self.organization, name="Team B")
        self._select_projects(self.team)

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.sent == 1
        assert [s["team"].id for s in self._sections()] == [self.team.id]
        assert self.mock_email_class.call_args.kwargs["template_context"]["disabled_project_names"] == [team_b.name]
        assert self._built_team_ids() == {self.team.id}

    def test_sections_sorted_by_visitors_descending(self):
        team_b = Team.objects.create(organization=self.organization, name="Team B")
        team_c = Team.objects.create(organization=self.organization, name="Team C")
        self.visitors = {self.team.id: 5, team_b.id: 100, team_c.id: 50}
        self._select_projects(self.team, team_b, team_c)

        _build_and_send_for_org(str(self.organization.id))

        assert [s["team"].id for s in self._sections()] == [team_b.id, team_c.id, self.team.id]

    def test_dry_run_counts_the_recipient_without_sending_or_enrolling(self):
        counts = _build_and_send_for_org(str(self.organization.id), dry_run=True)

        assert counts.sent == 1
        self.mock_email_class.assert_not_called()
        assert self._stored_selection() is None
        assert self._built_team_ids() == {self.team.id}

    def test_a_failed_send_is_counted(self):
        self.mock_message.send.side_effect = RuntimeError("smtp blew up")

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.failed == 1
        assert counts.sent == 0

    def test_a_user_in_two_orgs_gets_one_email_per_org(self):
        other_org = Organization.objects.create(name="Other org")
        other_team = Team.objects.create(organization=other_org, name="Other team")
        OrganizationMembership.objects.create(
            organization=other_org, user=self.user, level=OrganizationMembership.Level.MEMBER
        )
        self.visitors = {self.team.id: 10, other_team.id: 20}

        _build_and_send_for_org(str(self.organization.id))
        _build_and_send_for_org(str(other_org.id))

        assert [
            call.kwargs["template_context"]["organization"].id for call in self.mock_email_class.call_args_list
        ] == [
            self.organization.id,
            other_org.id,
        ]
        assert self._stored_selection() == {str(self.team.id): True, str(other_team.id): True}

    def test_a_user_who_disabled_every_project_in_the_org_is_not_re_enrolled(self):
        self._select_projects(self.team, enabled=False)

        counts = _build_and_send_for_org(str(self.organization.id))

        assert counts.skipped_no_data == 1
        self.mock_email_class.assert_not_called()
        self.mock_build_digest.assert_not_called()
        assert self._stored_selection() == {str(self.team.id): False}

    def test_a_project_without_traffic_skips_the_runners(self):
        team_b = Team.objects.create(organization=self.organization, name="Team B")
        self.visitors = {self.team.id: 10}
        self._select_projects(self.team, team_b)

        _build_and_send_for_org(str(self.organization.id))

        assert self._built_team_ids() == {self.team.id}
        quiet_section = next(s for s in self._sections() if s["team"].id == team_b.id)
        assert quiet_section["visitors"] == {"current": 0, "previous": None, "change": None}
        assert quiet_section["top_pages"] == []

    @parameterized.expand(
        [
            ("capacity_within_budget", ClickHouseAtCapacity(), 600, False),
            ("capacity_past_budget", ClickHouseAtCapacity(), 0, True),
            ("other_error_is_not_retried", TimeoutError("Query timed out"), 600, True),
        ]
    )
    def test_a_failing_team_is_retried_within_the_budget_or_left_out_and_disclosed(
        self, _name: str, error: Exception, budget_seconds: float, expect_left_out: bool
    ):
        flaky_team = Team.objects.create(organization=self.organization, name="Flaky team")
        self.visitors = {self.team.id: 10, flaky_team.id: 5}
        self._select_projects(self.team, flaky_team)
        attempts: list[int] = []

        def build(team, **_kwargs):
            if team.id == flaky_team.id and not attempts:
                attempts.append(team.id)
                raise error
            return _make_team_digest(team, visitors=self.visitors[team.id])

        self.mock_build_digest.side_effect = build
        counts = _build_and_send_for_org(
            str(self.organization.id), retry_budget=CapacityRetryBudget(seconds_left=budget_seconds)
        )

        assert counts.sent == 1
        assert counts.teams_failed == int(expect_left_out)
        assert counts.team_count == 2 - int(expect_left_out)
        context = self.mock_email_class.call_args.kwargs["template_context"]
        expected_sections = [self.team.id] if expect_left_out else [self.team.id, flaky_team.id]
        assert [s["team"].id for s in context["project_sections"]] == expected_sections
        assert context["unavailable_project_names"] == (["Flaky team"] if expect_left_out else [])

    def test_raises_when_no_team_section_can_be_built(self):
        self.mock_build_digest.side_effect = TimeoutError("Query timed out")

        with self.assertRaises(RuntimeError):
            _build_and_send_for_org(str(self.organization.id))

        self.mock_email_class.assert_not_called()


class TestDigestAudience(_OrgRunTestBase):
    def setUp(self):
        super().setUp()
        self.mock_capture = self._patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.ph_background_capture"
        ).return_value

    def _run(self, *, percent: int = 0, dry_run: bool = False, source: AudienceSource = AudienceSource.POSTGRES):
        with override_settings(WEB_ANALYTICS_DIGEST_AUDIENCE_ROLLOUT_PERCENT=percent):
            return _build_and_send_for_org(str(self.organization.id), dry_run=dry_run, audience_source=source)

    def _row(self) -> WebAnalyticsDigestAudience | None:
        return WebAnalyticsDigestAudience.objects.filter(user=self.user).first()

    def _captured_arms(self) -> list[str]:
        return [call.kwargs["properties"]["arm"] for call in self.mock_capture.call_args_list]

    @parameterized.expand(
        [
            ("setting_user_before_the_ramp", True, False, None, False, 0, True, Source.EXISTING_SETTING, True),
            ("visit_only_user_before_the_ramp", False, True, None, False, 0, False, Source.VISIT, False),
            ("send_arm_inside_the_ramp", False, True, Arm.SEND, False, 100, True, Source.VISIT, True),
            ("holdout_inside_the_ramp", False, True, Arm.HOLDOUT, False, 100, False, Source.VISIT, True),
            ("exposed_send_arm_after_ramp_down", False, True, Arm.SEND, True, 0, True, Source.VISIT, True),
        ]
    )
    def test_postgres_audience_decides_who_is_emailed(
        self,
        _name: str,
        has_setting: bool,
        has_visit: bool,
        prior_arm: Arm | None,
        previously_exposed: bool,
        percent: int,
        expect_emailed: bool,
        expect_source: Source,
        expect_exposed: bool,
    ):
        if has_setting:
            self._select_projects(self.team)
        if has_visit:
            WebAnalyticsVisit.objects.unscoped().create(
                team=self.team, user=self.user, visit_date=timezone.now().date()
            )
        if prior_arm is not None:
            WebAnalyticsDigestAudience.objects.create(
                user=self.user,
                arm=prior_arm,
                source=Source.VISIT,
                exposed_at=timezone.now() - timedelta(days=7) if previously_exposed else None,
            )

        self._run(percent=percent)

        assert self.mock_email_class.called is expect_emailed
        self.mock_flag.assert_not_called()
        row = self._row()
        assert row is not None
        assert row.arm == (prior_arm or assign_arm(self.user.id, has_setting=has_setting))
        assert (row.source, row.exposed_at is not None) == (expect_source, expect_exposed)
        assert self._captured_arms() == ([row.arm] if expect_exposed and not previously_exposed else [])

    def test_a_user_without_the_setting_or_a_visit_gets_no_row(self):
        self._run(percent=100)

        assert self._row() is None
        self.mock_email_class.assert_not_called()

    def test_a_dry_run_writes_no_rows_stamps_or_events(self):
        self._select_projects(self.team)

        counts = self._run(dry_run=True)

        assert counts.sent == 1
        assert self._row() is None
        assert self._captured_arms() == []

    def test_exposure_is_announced_once(self):
        self._select_projects(self.team)

        self._run()
        self._run()

        assert self._captured_arms() == [Arm.SEND]

    def test_flag_mode_skips_users_held_out_by_the_audience(self):
        WebAnalyticsDigestAudience.objects.create(user=self.user, arm=Arm.HOLDOUT, source=Source.SEED_COHORT)

        counts = self._run(source=AudienceSource.FLAG)

        assert counts.skipped_reason == "no_targeted_memberships"
        self.mock_email_class.assert_not_called()


class TestAudienceSource(SimpleTestCase):
    @parameterized.expand(
        [
            ("scheduled_run_uses_the_setting", False, None, "flag", AudienceSource.FLAG),
            ("scheduled_run_ignores_an_input_override", False, "postgres", "flag", AudienceSource.FLAG),
            ("dry_run_honours_an_input_override", True, "postgres", "flag", AudienceSource.POSTGRES),
            ("dry_run_without_override_uses_the_setting", True, None, "postgres", AudienceSource.POSTGRES),
        ]
    )
    def test_audience_source(self, _name, dry_run, override, setting, expected):
        with override_settings(WEB_ANALYTICS_DIGEST_AUDIENCE_SOURCE=setting):
            assert _audience_source(DigestBatchInput(org_ids=[], dry_run=dry_run, audience_source=override)) == expected


class TestSendTestDigestSingleTeamMode(_DigestTestBase):
    def setUp(self):
        super().setUp()
        self.build_digest_patcher = patch(
            "products.web_analytics.backend.weekly_digest.build_team_digest",
            side_effect=lambda team, **_kwargs: _make_team_digest(team),
        )
        self.build_digest_patcher.start()

    def tearDown(self):
        self.build_digest_patcher.stop()
        super().tearDown()

    def test_sends_to_user_with_team_access(self):
        _send_test_digest(email=self.user.email, team_id=self.team.id)
        self.mock_email_class.assert_called_once()
        self.mock_message.add_user_recipient.assert_called_once_with(self.user)

    def test_raises_when_team_not_found(self):
        with self.assertRaises(ValueError) as cm:
            _send_test_digest(email=self.user.email, team_id=999_999)
        assert "Team 999999 not found" in str(cm.exception)
        self.mock_email_class.assert_not_called()

    def test_raises_when_email_has_no_user(self):
        with self.assertRaises(ValueError) as cm:
            _send_test_digest(email="nobody@example.com", team_id=self.team.id)
        assert "No active user found with email nobody@example.com" in str(cm.exception)
        self.mock_email_class.assert_not_called()

    def test_raises_when_user_not_in_teams_org(self):
        other_org = Organization.objects.create(name="Other org")
        other_team = Team.objects.create(organization=other_org, name="Other team")
        with self.assertRaises(PermissionError) as cm:
            _send_test_digest(email=self.user.email, team_id=other_team.id)
        assert "is not a member of the organization that owns team" in str(cm.exception)
        self.mock_email_class.assert_not_called()

    def test_raises_when_user_inactive(self):
        self.user.is_active = False
        self.user.save()
        with self.assertRaises(ValueError):
            _send_test_digest(email=self.user.email, team_id=self.team.id)
        self.mock_email_class.assert_not_called()

    def test_email_lookup_is_case_insensitive(self):
        _send_test_digest(email=self.user.email.upper(), team_id=self.team.id)
        self.mock_email_class.assert_called_once()
        self.mock_message.add_user_recipient.assert_called_once_with(self.user)

    def test_sends_despite_an_org_level_opt_out(self):
        self.user.partial_notification_settings = {"web_analytics_weekly_digest": False}
        self.user.save()

        _send_test_digest(email=self.user.email, team_id=self.team.id)

        assert "_test_" in self.mock_email_class.call_args.kwargs["campaign_key"]

    def test_propagates_send_errors(self):
        self.mock_message.send.side_effect = RuntimeError("smtp blew up")

        with self.assertRaises(RuntimeError) as cm:
            _send_test_digest(email=self.user.email, team_id=self.team.id)

        assert "smtp blew up" in str(cm.exception)


class TestSendTestDigestFullUserMode(_DigestTestBase):
    def setUp(self):
        super().setUp()
        self.build_digest_patcher = patch(
            "products.web_analytics.backend.weekly_digest.build_team_digest",
            side_effect=lambda team, **_kwargs: _make_team_digest(team),
        )
        self.build_digest_patcher.start()

    def tearDown(self):
        self.build_digest_patcher.stop()
        super().tearDown()

    def test_sends_one_email_per_org(self):
        other_org = Organization.objects.create(name="Other org")
        Team.objects.create(organization=other_org, name="Other team")
        OrganizationMembership.objects.create(
            organization=other_org,
            user=self.user,
            level=OrganizationMembership.Level.MEMBER,
        )

        _send_test_digest(email=self.user.email)

        assert self.mock_email_class.call_count == 2
        org_names = {
            call.kwargs["template_context"]["organization"].name for call in self.mock_email_class.call_args_list
        }
        assert org_names == {self.organization.name, "Other org"}

    def test_includes_all_teams_in_an_org_despite_per_team_opt_outs(self):
        Team.objects.create(organization=self.organization, name="Team B")
        self._select_projects(self.team)
        _send_test_digest(email=self.user.email)
        self.mock_email_class.assert_called_once()
        sections = self.mock_email_class.call_args.kwargs["template_context"]["project_sections"]
        assert len(sections) == 2

    def test_raises_when_user_has_no_memberships(self):
        self.organization_membership.delete()
        with self.assertRaises(ValueError) as cm:
            _send_test_digest(email=self.user.email)
        assert "has no organization memberships" in str(cm.exception)
        self.mock_email_class.assert_not_called()

    def test_raises_when_email_has_no_user(self):
        with self.assertRaises(ValueError):
            _send_test_digest(email="nobody@example.com")
        self.mock_email_class.assert_not_called()


class TestGetOrgBatchPage(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.kill_switch_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.get_kill_switch_level",
        )
        self.mock_kill_switch = self.kill_switch_patcher.start()
        self.mock_kill_switch.return_value = KillSwitchLevel.OFF
        self.email_available_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.is_email_available",
            return_value=True,
        )
        self.mock_email_available = self.email_available_patcher.start()
        self.close_conn_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.close_old_connections"
        )
        self.close_conn_patcher.start()

    def tearDown(self):
        self.close_conn_patcher.stop()
        self.email_available_patcher.stop()
        self.kill_switch_patcher.stop()
        super().tearDown()

    def test_returns_empty_list_when_kill_switch_active(self):
        self.mock_kill_switch.return_value = KillSwitchLevel.LIGHT
        page = _get_org_batch_page(OrgBatchPageInput(workflow_input=WAWeeklyDigestInput()))
        assert page.batches == []
        assert page.cursor is None

    def test_raises_when_email_unavailable(self):
        self.mock_email_available.return_value = False
        with self.assertRaises(ApplicationError) as ctx:
            _get_org_batch_page(OrgBatchPageInput(workflow_input=WAWeeklyDigestInput()))
        assert ctx.exception.type == WA_DIGEST_EMAIL_UNAVAILABLE_TYPE
        assert ctx.exception.non_retryable is True

    def test_kill_switch_short_circuits_before_email_check(self):
        self.mock_kill_switch.return_value = KillSwitchLevel.LIGHT
        self.mock_email_available.return_value = False
        page = _get_org_batch_page(OrgBatchPageInput(workflow_input=WAWeeklyDigestInput()))
        assert page.batches == []
        assert page.cursor is None

    def test_keyset_pagination_returns_first_middle_and_final_pages(self):
        for i in range(4):
            Organization.objects.create(name=f"Org {i}")
        # Expected ids come from the database rather than just the orgs created above:
        # committed strays from earlier suites can survive in CI's shared --reuse-db
        # database, and pagination pages over whatever exists.
        expected_ids = sorted(str(oid) for oid in Organization.objects.values_list("id", flat=True))

        first_page = _get_org_batch_page(
            OrgBatchPageInput(
                workflow_input=WAWeeklyDigestInput(active_since_days=None, batch_size=2),
                page_size=2,
            )
        )
        assert [oid for batch in first_page.batches for oid in batch] == expected_ids[:2]
        assert first_page.cursor == expected_ids[1]

        final_ids: list[str] = []
        cursor: str | None = first_page.cursor
        while cursor is not None:
            page = _get_org_batch_page(
                OrgBatchPageInput(
                    workflow_input=WAWeeklyDigestInput(active_since_days=None, batch_size=2),
                    cursor=cursor,
                    page_size=2,
                )
            )
            final_ids.extend(oid for batch in page.batches for oid in batch)
            cursor = page.cursor

        assert expected_ids[:2] + final_ids == expected_ids

    def test_active_since_filter_excludes_orgs_with_only_dormant_members(self):
        self.user.last_login = timezone.now()
        self.user.save()

        dormant_org = Organization.objects.create(name="Dormant org")
        dormant_user = User.objects.create_user(email="dormant@example.com", password="x", first_name="Dormant")
        dormant_user.last_login = timezone.now() - timedelta(days=200)
        dormant_user.save()
        OrganizationMembership.objects.create(
            organization=dormant_org,
            user=dormant_user,
            level=OrganizationMembership.Level.MEMBER,
        )

        page = _get_org_batch_page(OrgBatchPageInput(workflow_input=WAWeeklyDigestInput(active_since_days=30)))
        all_org_ids = {oid for batch in page.batches for oid in batch}
        assert str(self.organization.id) in all_org_ids
        assert str(dormant_org.id) not in all_org_ids

    def test_admin_org_ids_override_pages_by_index_and_bypasses_filters(self):
        override = ["1111", "2222", "3333"]
        first_page = _get_org_batch_page(
            OrgBatchPageInput(
                workflow_input=WAWeeklyDigestInput(org_ids=override, batch_size=2, active_since_days=1),
                page_size=2,
            )
        )
        assert [oid for batch in first_page.batches for oid in batch] == ["1111", "2222"]
        assert first_page.cursor == "2"

        second_page = _get_org_batch_page(
            OrgBatchPageInput(
                workflow_input=WAWeeklyDigestInput(org_ids=override, batch_size=2, active_since_days=1),
                cursor=first_page.cursor,
                page_size=2,
            )
        )
        assert [oid for batch in second_page.batches for oid in batch] == ["3333"]
        assert second_page.cursor is None


class TestRunWaDigestBatch(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.close_conn_patcher = patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.close_old_connections"
        )
        self.close_conn_patcher.start()

    def tearDown(self):
        self.close_conn_patcher.stop()
        super().tearDown()

    def test_aggregates_per_org_results(self):
        results_by_org = {
            "1": OrgDigestCounts(
                sent=2,
                skipped_optout=1,
                team_count=3,
                build_duration=0.4,
                send_duration=0.2,
            ),
            "2": OrgDigestCounts(
                skipped_no_data=5,
                failed=1,
                team_count=1,
                build_duration=0.1,
                send_duration=0.05,
            ),
            "3": OrgDigestCounts(skipped_reason="no_teams"),
        }

        with patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities._build_and_send_for_org",
            side_effect=lambda org_id, **_kwargs: results_by_org[org_id],
        ):
            totals = _run_wa_digest_batch(DigestBatchInput(org_ids=["1", "2", "3"]))

        assert totals.batch_size == 3
        assert totals.orgs_processed == 2
        assert totals.orgs_skipped == 1
        assert totals.orgs_failed == 0
        assert totals.emails_sent == 2
        assert totals.emails_skipped_optout == 1
        assert totals.emails_skipped_no_data == 5
        assert totals.emails_failed == 1

    def test_isolates_per_org_failures(self):
        def fake_build_and_send(org_id, **_kwargs):
            if org_id == "2":
                raise RuntimeError("clickhouse exploded for org 2")
            return OrgDigestCounts(sent=1, team_count=1)

        with patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities._build_and_send_for_org",
            side_effect=fake_build_and_send,
        ):
            totals = _run_wa_digest_batch(DigestBatchInput(org_ids=["1", "2", "3"]))

        assert totals.orgs_processed == 2
        assert totals.orgs_failed == 1
        assert totals.emails_sent == 2

    def test_failure_rate_excludes_skipped_orgs(self):
        with patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities._build_and_send_for_org",
            side_effect=lambda org_id, **_kwargs: OrgDigestCounts(skipped_reason="no_teams"),
        ):
            totals = _run_wa_digest_batch(DigestBatchInput(org_ids=["1", "2", "3"]))

        assert totals.orgs_skipped == 3
        assert totals.orgs_failed == 0
        assert totals.failure_rate == 0.0

    @parameterized.expand(
        [
            ("all_skipped", {"batch_size": 100, "orgs_skipped": 100}, 0.0),
            ("all_failed", {"batch_size": 10, "orgs_failed": 10}, 1.0),
            ("mixed_skip_and_fail", {"batch_size": 100, "orgs_skipped": 90, "orgs_failed": 10}, 1.0),
            (
                "mixed_processed_and_failed",
                {"batch_size": 10, "orgs_processed": 8, "orgs_failed": 2},
                0.2,
            ),
            (
                "skipped_does_not_dilute",
                {"batch_size": 100, "orgs_processed": 1, "orgs_skipped": 98, "orgs_failed": 1},
                0.5,
            ),
            ("empty", {}, 0.0),
        ]
    )
    def test_failure_rate_denominator_excludes_skipped(self, _name, fields, expected):
        result = DigestBatchResult(**fields)
        assert result.failure_rate == expected

    def test_aggregates_email_attribution_via_real_build_and_send(self):
        opted_out = User.objects.create_user(email="opted-out@example.com", password="x", first_name="Out")
        opted_out.partial_notification_settings = {"web_analytics_weekly_digest": False}
        opted_out.save()
        OrganizationMembership.objects.create(
            organization=self.organization,
            user=opted_out,
            level=OrganizationMembership.Level.MEMBER,
        )

        with (
            patch(
                "products.web_analytics.backend.temporal.weekly_digest.activities.posthoganalytics.feature_enabled",
                return_value=True,
            ),
            patch(
                "products.web_analytics.backend.weekly_digest.build_team_digest",
                side_effect=lambda team, **_kwargs: _make_team_digest(team),
            ),
            patch(
                "products.web_analytics.backend.weekly_digest.get_visitor_counts",
                return_value={self.team.id: 10},
            ),
            patch("products.web_analytics.backend.temporal.weekly_digest.activities.EmailMessage") as mock_email_class,
        ):
            mock_email_class.return_value = MagicMock()
            totals = _run_wa_digest_batch(DigestBatchInput(org_ids=[str(self.organization.id)]))

        assert totals.orgs_processed == 1
        assert totals.emails_sent == 1
        assert totals.emails_skipped_optout == 1


class TestIsUserTargetedForDigest(APIBaseTest):
    def test_returns_true_when_flag_evaluates_true(self):
        with patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.posthoganalytics.feature_enabled",
            return_value=True,
        ) as mock_flag:
            assert _is_user_targeted_for_digest(self.user, str(self.organization.id)) is True

        kwargs = mock_flag.call_args.kwargs
        assert kwargs["only_evaluate_locally"] is False
        assert kwargs["groups"] == {"organization": str(self.organization.id)}
        assert kwargs["distinct_id"] == str(self.user.distinct_id)

    def test_returns_false_when_flag_evaluates_false(self):
        with patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.posthoganalytics.feature_enabled",
            return_value=False,
        ):
            assert _is_user_targeted_for_digest(self.user, str(self.organization.id)) is False

    def test_fails_closed_on_flag_service_error(self):
        with patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.posthoganalytics.feature_enabled",
            side_effect=RuntimeError("decide endpoint timeout"),
        ):
            assert _is_user_targeted_for_digest(self.user, str(self.organization.id)) is False

    def test_returns_false_when_flag_evaluator_returns_none(self):
        with patch(
            "products.web_analytics.backend.temporal.weekly_digest.activities.posthoganalytics.feature_enabled",
            return_value=None,
        ):
            assert _is_user_targeted_for_digest(self.user, str(self.organization.id)) is False
