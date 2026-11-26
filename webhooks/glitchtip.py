
"""
GlitchTip / Sentry webhook support.

Payload shape (GlitchTip error webhook):
{
    "id": "abc123",           # GlitchTip issue ID (used for dedup)
    "title": "ValueError: ...",
    "culprit": "app/views.py in my_view",
    "level": "error",         # "error" | "warning" | "info" | "fatal"
    "status": "unresolved",
    "project": {"id": 1, "name": "my-project", "slug": "my-project"},
    "count": 5,               # total occurrences
    "userCount": 2,
    "firstSeen": "2025-06-25T10:00:00Z",
    "lastSeen":  "2025-06-25T10:05:00Z",
    "permalink": "https://glitchtip.example.com/issues/abc123"
}

A minimal Sentry-compatible payload uses the same top-level keys; the
factory works for both.
"""
import abc
import uuid
import json
import requests

from webhooks.factories import WebhookFactory
from webhooks.utils import SlackCommentTemplate
from settings import SLACK_RELAY_ENDPOINT, GLITCHTIP_BASE_URL


# ---------------------------------------------------------------------------
# Base class
# ---------------------------------------------------------------------------

class GlitchTipWebhook:
    """Thin base class for GlitchTip event webhooks.

    Attributes set by the factory:
        slack_comment_template  – SlackCommentTemplate instance
        issue_id                – GlitchTip issue ID (str)
        title                   – short error title
        culprit                 – file + function that raised
        level                   – severity string
        project_name            – GlitchTip project name
        count                   – total occurrence count (int)
        permalink               – full URL to the GlitchTip issue
    """

    slack_relay_endpoint: str = SLACK_RELAY_ENDPOINT
    slack_comment_template: SlackCommentTemplate

    # Populated at instantiation time from the webhook payload
    issue_id: str = ""
    title: str = ""
    culprit: str = ""
    level: str = "error"
    project_name: str = ""
    count: int = 0
    permalink: str = ""

    def __init__(self, **attributes):
        for key, val in attributes.items():
            setattr(self, key, val)

    def post(self) -> int:
        """Render the Slack template and POST to the relay endpoint."""
        blocks = self.slack_comment_template.format(
            issue_id=self.issue_id,
            title=self.title,
            culprit=self.culprit,
            level=self.level,
            project_name=self.project_name,
            count=self.count,
            permalink=self.permalink,
        )
        resp = requests.post(
            self.slack_relay_endpoint,
            headers={"Content-Type": "application/json"},
            data=json.dumps({"blocks": blocks}),
        )
        return resp.status_code


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

class GlitchTipWebhookFactory(WebhookFactory):
    """Dynamically creates a GlitchTipWebhook subclass for a named event type."""

    def createWebhook(self, event_type: str, **attributes) -> type:
        attributes["event_type"] = event_type
        return type(
            event_type + "GlitchTipWebhook",
            (GlitchTipWebhook,),
            attributes,
        )


glitchTipWebhookFactory = GlitchTipWebhookFactory()


# ---------------------------------------------------------------------------
# Slack template (shared across all GlitchTip event types)
# ---------------------------------------------------------------------------

LEVEL_EMOJI = {
    "fatal":   ":rotating_light:",
    "error":   ":red_circle:",
    "warning": ":warning:",
    "info":    ":information_source:",
}

glitchtip_slack_template = SlackCommentTemplate(
    # Header row: severity emoji + issue title linked to GlitchTip
    {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": (
                "{% set emoji = {'fatal': ':rotating_light:', 'error': ':red_circle:',"
                " 'warning': ':warning:', 'info': ':information_source:'} %}"
                "{{ emoji.get(level, ':red_circle:') }} *New {{ level | upper }} detected* — "
                "<{{ permalink }}|{{ title }}>"
            ),
        },
    },
    # Project + culprit
    {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": (
                "*Project:* {{ project_name }}    "
                "*Culprit:* `{{ culprit }}`"
            ),
        },
    },
    # Occurrence count + issue ID (useful for dedup cross-referencing)
    {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": (
                "*Occurrences:* {{ count }}    "
                "*Issue ID:* `{{ issue_id }}`"
            ),
        },
    },
    # Divider for readability
    {"type": "divider"},
)


# ---------------------------------------------------------------------------
# Public factory function (mirrors create_sendgrid_issue_webhook)
# ---------------------------------------------------------------------------

def create_glitchtip_webhook(
    event_type: str,
    issue_id: str,
    title: str,
    culprit: str,
    level: str,
    project_name: str,
    count: int,
    permalink: str,
) -> GlitchTipWebhook:
    """Instantiate a ready-to-post GlitchTip webhook object.

    Usage::

        webhook = create_glitchtip_webhook(
            event_type="new_issue",
            issue_id=payload["id"],
            title=payload["title"],
            culprit=payload["culprit"],
            level=payload["level"],
            project_name=payload["project"]["name"],
            count=payload["count"],
            permalink=payload["permalink"],
        )
        status_code = webhook.post()
    """
    webhook_cls = glitchTipWebhookFactory.createWebhook(
        event_type,
        slack_comment_template=glitchtip_slack_template,
        issue_id=issue_id,
        title=title,
        culprit=culprit,
        level=level,
        project_name=project_name,
        count=count,
        permalink=permalink,
    )
    return webhook_cls()
