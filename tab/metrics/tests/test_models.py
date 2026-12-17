from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone
from django.utils.timesince import timesince

import pytest

from tab.core.models import Organization
from tab.projects.enums import Status
from tab.projects.models import Project, Result, Suite, Test

from ..models import Alert, Subscription, SuiteHistory, Team, TestHistory


def describe_test_history(expect):

    def describe_get_data(expect):
        @pytest.fixture
        def test():
            project = Project.objects.create(repository="https://github.com/foo/bar")
            return Test.objects.create(project=project, name="my-test")

        @pytest.mark.django_db
        def it_downsamples_to_last_point_per_bucket(test):
            base = timezone.now().replace(minute=0, second=0, microsecond=0)
            base -= timedelta(hours=base.hour % 3)
            samples = (
                (base + timedelta(hours=0, minutes=10), 0.10),
                (base + timedelta(hours=1, minutes=20), 0.20),  # last in first bucket
                (base + timedelta(hours=3, minutes=10), 0.30),
                (base + timedelta(hours=4, minutes=50), 0.40),  # last in second bucket
            )
            for timestamp, failure_rate in samples:
                history = TestHistory.objects.create(
                    test=test,
                    failure_rate=failure_rate,
                    block_rate=0.0,
                    average_duration=10.0,
                )
                TestHistory.objects.filter(pk=history.pk).update(timestamp=timestamp)

            data = test.history.get_data(test, weeks=1, bucket_hours=3)

            # Padding inserts a leading point when fewer than 10 samples remain
            expect([point["failure_rate"] for point in data]) == [
                "20.0%",
                "20.0%",
                "40.0%",
            ]

    def describe_evaluate(expect):
        def it_skips_alert_if_the_test_is_disabled():
            test = Test(enabled=False)
            history = TestHistory(test=test)
            expect(history.evaluate()) == False

        @pytest.mark.django_db
        def it_alerts_when_above_the_threshold():

            project = Project.objects.create(repository="https://github.com/foo/bar")
            test = Test.objects.create(project=project, name="my-test")
            test.last_result = Result.objects.create(
                test=test, branch="main", status=Status.PASSED
            )
            assert test.enabled == True

            # Create the initial record
            history: TestHistory = TestHistory.objects.create(
                test=test, failure_rate=0, block_rate=0, average_duration=0
            )
            history.timestamp = timezone.now() - timedelta(days=1)
            history.save()
            cache.clear()

            # Increase the failure rate slightly
            test.failure_rate = 0.01
            history = TestHistory.objects.create(
                test=test, failure_rate=0.01, block_rate=0, average_duration=0
            )
            expect(history.evaluate()) == False

            # Exceed the failure rate threshold: flat trend line
            test.failure_rate = 0.40
            test.block_rate = 0.01
            history = TestHistory.objects.create(
                test=test,
                failure_rate=test.failure_rate,
                block_rate=-1,
                average_duration=-1,
            )
            test.failure_rate = 0.40
            history = TestHistory.objects.create(
                test=test,
                failure_rate=test.failure_rate,
                block_rate=-1,
                average_duration=-1,
            )
            expect(history.evaluate()) == False

            # Exceed the failure rate threshold: upward trend line but non-blocking
            test.failure_rate = 0.35
            test.block_rate = 0
            history = TestHistory.objects.create(
                test=test,
                failure_rate=0.35,
                block_rate=-1,
                average_duration=-1,
            )
            expect(history.evaluate()) == False

            # Exceed the failure rate threshold: upward trend line and blocking
            test.failure_rate = 0.36
            test.block_rate = 0.05
            history = TestHistory.objects.create(
                test=test,
                failure_rate=0.35,
                block_rate=-1,
                average_duration=-1,
            )
            expect(history.evaluate()) == True


def describe_alert(expect):

    @pytest.fixture
    def organization():
        return Organization.objects.create(name="my-slack")

    @pytest.fixture
    def alert():
        project = Project.objects.create(
            repository="https://github.com/my-user/my-project"
        )
        suite = Suite.objects.create(project=project, name="my-suite")
        test = Test.objects.create(project=project, suite=suite, name="my-test")
        history = TestHistory.objects.create(
            test=test, failure_rate=-1, block_rate=-1, average_duration=-1
        )
        return Alert.objects.create(test=test, history=history)

    def describe_teams(expect, organization, alert):
        @pytest.mark.django_db
        def it_sorts_by_primary():
            assert alert.history and alert.history.test
            project = alert.history.test.project
            t1 = Team.objects.create(
                organization=organization, slack_channel_name="#primary"
            )
            s1 = Subscription.objects.create(team=t1, project=project, primary=True)
            t2 = Team.objects.create(
                organization=organization, slack_channel_name="#secondary"
            )
            s2 = Subscription.objects.create(team=t2, project=project, primary=False)

            expect(alert.subscriptions) == [s1, s2]

        @pytest.mark.django_db
        def it_matches_by_suite_and_test():
            assert alert.history and alert.history.test
            project = alert.history.test.project
            suite = alert.history.test.suite
            team = Team.objects.create(
                organization=organization, slack_channel_name="#foobar"
            )
            s1 = Subscription.objects.create(team=team, project=project, suite=suite)
            s2 = Subscription.objects.create(team=team, project=project, test="my-test")
            s3 = Subscription.objects.create(
                team=team, project=project, suite=suite, test="xyz|.*test"
            )
            s4 = Subscription.objects.create(team=team, project=project, test="other")
            s5 = Subscription.objects.create(
                team=team, project=project, suite=suite, test="other"
            )
            s6 = Subscription.objects.create(
                team=team,
                project=project,
                suite=Suite.objects.create(project=project, name="other"),
            )

            expect(alert.subscriptions) == [s1, s3, s2]

    def describe_build(expect):
        @pytest.mark.django_db
        def it_reminds_when_disabled_in_the_past():
            project = Project.objects.create(repository="https://github.com/foo/bar")
            test = Test.objects.create(project=project, name="my-test")
            test.disabled_at = timezone.now() - timedelta(days=2)
            alert = Alert(test=test)
            message = alert.build()
            age = timesince(test.disabled_at, depth=1)
            expect(message.text) == (
                f"Some tests have been disabled for more than {age}. "
                "Prioritize fixes to restore them"
            )
            expect(message.url).contains(
                "/projects/foo/bar/tests/disabled?sort=disabled_at"
            )
            expect(message.label) == message.url

        @pytest.mark.django_db
        def it_keeps_the_manual_disabled_copy_when_recent():
            project = Project.objects.create(repository="https://github.com/foo/bar")
            test = Test.objects.create(
                project=project, name="my-test", disabled_reason="flaky"
            )
            test.disabled_at = timezone.now() - timedelta(hours=12)
            alert = Alert(test=test)
            message = alert.build()
            expect(message.text) == "Manually disabled from blocking merges"
            expect(message.extra) == "unknown user: flaky"

    def describe_send(expect, organization):
        @pytest.fixture
        def project():
            return Project.objects.create(repository="https://github.com/foo/bar")

        @pytest.fixture
        def team(organization):
            return Team.objects.create(
                organization=organization,
                slack_channel_name="#primary",
                slack_channel_id="C0123ABCDEF",
                alerted_at=timezone.now(),
            )

        def _seed_recent_alert(test):
            return Alert.objects.create(
                test=test,
                url="https://kittycad.slack.com/archives/C0123ABCDEF/p1735689600123456",
                sent_at=timezone.now() - timedelta(minutes=10),
            )

        @pytest.mark.django_db
        def it_replies_in_recent_alert_thread_when_disabled(mocker, project, team):
            test = Test.objects.create(
                project=project,
                name="my-test",
                disabled_at=timezone.now(),
                disabled_reason="flaky",
            )
            Subscription.objects.create(team=team, project=project, primary=True)
            _seed_recent_alert(test)
            disabled_alert = Alert.objects.create(test=test)

            send = mocker.patch(
                "tab.metrics.models.send_slack_message",
                return_value="https://kittycad.slack.com/archives/C0123ABCDEF/p1735689660000000",
            )

            count = disabled_alert.send(should_forward=False, can_thread=True)

            expect(count) == 1
            expect(send.call_count) == 1
            expect(send.call_args.kwargs["thread_ts"]) == "1735689600.123456"

        @pytest.mark.django_db
        def it_replies_in_recent_alert_thread_when_restored(mocker, project, team):
            test = Test.objects.create(project=project, name="my-test")
            Subscription.objects.create(team=team, project=project, primary=True)
            _seed_recent_alert(test)
            restore_alert = Alert.objects.create(test=test)

            send = mocker.patch(
                "tab.metrics.models.send_slack_message",
                return_value="https://kittycad.slack.com/archives/C0123ABCDEF/p1735689660000000",
            )

            count = restore_alert.send(should_forward=False, can_thread=True)

            expect(count) == 1
            expect(send.call_args.kwargs["thread_ts"]) == "1735689600.123456"

        @pytest.mark.django_db
        def it_posts_top_level_when_threading_disabled(mocker, project, team):
            test = Test.objects.create(
                project=project,
                name="my-test",
                disabled_at=timezone.now(),
                disabled_reason="flaky",
            )
            Subscription.objects.create(team=team, project=project, primary=True)
            _seed_recent_alert(test)
            alert = Alert.objects.create(test=test)

            send = mocker.patch(
                "tab.metrics.models.send_slack_message",
                return_value="https://kittycad.slack.com/archives/C0123ABCDEF/p1735689660000000",
            )

            count = alert.send(should_forward=False, force=True)

            expect(count) == 1
            expect(send.call_args.kwargs["thread_ts"]) == None

        @pytest.mark.django_db
        def it_posts_top_level_when_previous_alert_is_stale(
            mocker, project, organization
        ):
            test = Test.objects.create(
                project=project,
                name="my-test",
                disabled_at=timezone.now(),
                disabled_reason="flaky",
            )
            team = Team.objects.create(
                organization=organization,
                slack_channel_name="#primary",
                slack_channel_id="C0123ABCDEF",
            )
            Subscription.objects.create(team=team, project=project, primary=True)

            Alert.objects.create(
                test=test,
                url="https://kittycad.slack.com/archives/C0123ABCDEF/p1735689600123456",
                sent_at=timezone.now() - timedelta(days=3, hours=1),
            )
            disabled_alert = Alert.objects.create(test=test)

            send = mocker.patch(
                "tab.metrics.models.send_slack_message",
                return_value="https://kittycad.slack.com/archives/C0123ABCDEF/p1735689660000000",
            )

            count = disabled_alert.send(should_forward=False, can_thread=True)

            expect(count) == 1
            expect(send.call_args.kwargs["thread_ts"]) == None


def describe_suite_history(expect):
    @pytest.fixture
    def project():
        return Project.objects.create(repository="https://github.com/foo/bar")

    @pytest.fixture
    def suite(project):
        return Suite.objects.create(project=project, name="my-suite")

    def describe_create_from_suite(expect, suite):
        @pytest.mark.django_db
        def it_skips_new_suites():
            expect(SuiteHistory.objects.create_from_suite(suite)) == None

        @pytest.mark.django_db
        def it_creates_a_history_record():
            suite.average_setup_duration = 12.5
            suite.save()
            history = SuiteHistory.objects.create_from_suite(suite)
            expect(history.average_setup_duration) == 12.5
            expect(history.average_tests_duration) == -1
            expect(history.average_teardown_duration) == -1
            expect(history.suite) == suite

        @pytest.mark.django_db
        def it_copies_tests_and_teardown_averages():
            suite.average_setup_duration = 12.5
            suite.average_tests_duration = 40.0
            suite.average_teardown_duration = 3.0
            suite.save()
            history = SuiteHistory.objects.create_from_suite(suite)
            expect(history.average_setup_duration) == 12.5
            expect(history.average_tests_duration) == 40.0
            expect(history.average_teardown_duration) == 3.0

        @pytest.mark.django_db
        def it_updates_metrics_within_an_hour():
            suite.average_setup_duration = 12.5
            suite.save()
            first = SuiteHistory.objects.create_from_suite(suite)
            suite.average_setup_duration = 15.0
            suite.save()
            second = SuiteHistory.objects.create_from_suite(suite)
            expect(second.id) == first.id
            expect(second.average_setup_duration) == 15.0

    def describe_get_data(expect, suite):
        @pytest.mark.django_db
        def it_returns_duration_history_in_timestamp_order():
            older = SuiteHistory.objects.create(
                suite=suite,
                average_setup_duration=10.0,
                average_tests_duration=-1,
                average_teardown_duration=2.0,
            )
            newer = SuiteHistory.objects.create(
                suite=suite,
                average_setup_duration=12.0,
                average_tests_duration=40.0,
                average_teardown_duration=3.0,
            )
            SuiteHistory.objects.filter(pk=older.pk).update(
                timestamp=timezone.now() - timedelta(days=1)
            )

            data = suite.history.get_data(suite, weeks=1)

            expect(len(data)) == 1
            expect(data[0]["setup_duration"]) == 12.0
            expect(data[0]["tests_duration"]) == 40.0
            expect(data[0]["teardown_duration"]) == 3.0

        @pytest.mark.django_db
        def it_skips_records_without_tests_duration():
            SuiteHistory.objects.create(
                suite=suite,
                average_setup_duration=10.0,
                average_tests_duration=-1,
                average_teardown_duration=2.0,
            )
            suite.average_tests_duration = -1

            expect(suite.history.get_data(suite, weeks=1)) == []

        @pytest.mark.django_db
        def it_downsamples_to_last_point_per_bucket():
            # Align to a 3-hour grid so bucket membership does not depend on wall clock
            base = timezone.now().replace(minute=0, second=0, microsecond=0)
            base -= timedelta(hours=base.hour % 3)
            samples = (
                (base + timedelta(hours=0, minutes=10), 10.0),
                (base + timedelta(hours=1, minutes=20), 20.0),  # last in first bucket
                (base + timedelta(hours=3, minutes=10), 30.0),
                (base + timedelta(hours=4, minutes=50), 40.0),  # last in second bucket
            )
            for timestamp, tests in samples:
                history = SuiteHistory.objects.create(
                    suite=suite,
                    average_setup_duration=1.0,
                    average_tests_duration=tests,
                    average_teardown_duration=1.0,
                )
                SuiteHistory.objects.filter(pk=history.pk).update(timestamp=timestamp)

            data = suite.history.get_data(suite, weeks=1, bucket_hours=3)

            expect([point["tests_duration"] for point in data]) == [20.0, 40.0]
