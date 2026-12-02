from django.db import models

from posthog.models.utils import UUIDModel


class WebAnalyticsDigestAudience(UUIDModel):
    class Arm(models.TextChoices):
        SEND = "send", "Send"
        HOLDOUT = "holdout", "Holdout"

    class Source(models.TextChoices):
        EXISTING_SETTING = "existing_setting", "Existing setting"
        SEED_COHORT = "seed_cohort", "Seed cohort"
        VISIT = "visit", "Visit"

    user = models.OneToOneField("posthog.User", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    arm = models.CharField(max_length=16, choices=Arm.choices)
    source = models.CharField(max_length=32, choices=Source.choices)
    exposed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "posthog_webanalyticsdigestaudience"
