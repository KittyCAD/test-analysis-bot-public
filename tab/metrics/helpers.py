import re
from urllib.parse import parse_qs, urlparse

import log
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from tab.core.models import Organization

from .types import Message, SlackThread

SLACK_PERMALINK = re.compile(r"/archives/([^/]+)/p(\d+)")


def parse_slack_permalink(url: str) -> SlackThread | None:
    match = SLACK_PERMALINK.search(url)
    if not match:
        return None
    channel_id, raw_ts = match.groups()
    query = parse_qs(urlparse(url).query)
    if thread_ts := query.get("thread_ts"):
        return SlackThread(channel_id, thread_ts[0])
    if len(raw_ts) <= 6:
        return None
    return SlackThread(channel_id, f"{raw_ts[:-6]}.{raw_ts[-6:]}")


def send_slack_message(
    organization: Organization,
    channel: str,
    channel_id: str | None,
    message: Message,
    unfurl: bool,
    *,
    thread_ts: str | None = None,
) -> str | None:
    if not organization.slack_bot_token:
        log.warning(f"{organization} has no Slack bot token")
        return None

    client = WebClient(token=organization.slack_bot_token)
    channel_id = channel_id or _get_channel_id(client, channel)
    if not channel_id:
        log.error(f"{organization} Slack channel not found: {channel}")
        return None

    try:
        kwargs: dict = {
            "channel": channel_id,
            "text": message.mrkdwn,
            "unfurl_links": unfurl,
        }
        if thread_ts:
            kwargs["thread_ts"] = thread_ts
        response = client.chat_postMessage(**kwargs)
        log.info(f"{organization} Slack message sent to {channel}")
        response = client.chat_getPermalink(
            channel=channel_id, message_ts=response["ts"]
        )
        return response["permalink"]
    except SlackApiError as e:
        log.error(f"{organization} Slack message not sent: {e.response['error']}")
        return None


def _get_channel_id(client: WebClient, name: str) -> str | None:
    result = client.conversations_list()
    for channel in result["channels"]:
        if channel["name"] == name.lstrip("#"):
            return channel["id"]
    return None
