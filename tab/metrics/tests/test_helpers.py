from ..helpers import parse_slack_permalink
from ..types import SlackThread


def describe_parse_slack_permalink(expect):
    def it_parses_top_level_permalink():
        url = "https://kittycad.slack.com/archives/C0123ABCDEF/p1735689600123456"
        expect(parse_slack_permalink(url)) == SlackThread(
            "C0123ABCDEF", "1735689600.123456"
        )

    def it_parses_thread_reply_permalink():
        url = "https://kittycad.slack.com/archives/C0123ABCDEF/p1735689660000000?thread_ts=1735689600.123456&cid=C0123ABCDEF"
        expect(parse_slack_permalink(url)) == SlackThread(
            "C0123ABCDEF", "1735689600.123456"
        )

    def it_returns_none_for_invalid_url():
        expect(parse_slack_permalink("https://example.com/not-slack")) == None
