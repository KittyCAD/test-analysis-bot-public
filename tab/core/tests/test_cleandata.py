from datetime import datetime, timedelta
from unittest.mock import PropertyMock
from zoneinfo import ZoneInfo

from django.utils import timezone

import pytest

from tab.core.management.commands.cleandata import Command, should_run
from tab.projects.enums import Status
from tab.projects.models import Project, Result, Test

PT = ZoneInfo("America/Los_Angeles")


def _command_with_budget() -> Command:
    command = Command()
    command._time_budget_deadline = timezone.now() + timedelta(hours=1)
    command._time_budget_warned = False
    return command


def describe_should_run_cleanup(expect):
    def it_is_true_on_weekends():
        expect(should_run(datetime(2026, 8, 8, 10, tzinfo=PT))) is True

    def it_is_true_on_weekday_off_peak_hours():
        expect(should_run(datetime(2026, 8, 7, 2, tzinfo=PT))) is True

    def it_is_false_during_weekday_peak_hours():
        expect(should_run(datetime(2026, 8, 7, 10, tzinfo=PT))) is False


@pytest.mark.django_db
def describe_handle_weekend_cleanup(expect):
    def it_skips_stale_cleanup_during_weekday_peak_hours(mocker):
        mocker.patch(
            "tab.core.management.commands.cleandata.should_run",
            return_value=False,
        )
        delete_stale = mocker.patch.object(Command, "delete_stale_environments")

        Command().handle(dry_run=False, force=False)

        expect(delete_stale.called) is False

    def it_runs_stale_cleanup_on_weekends(mocker):
        mocker.patch(
            "tab.core.management.commands.cleandata.should_run",
            return_value=True,
        )
        delete_stale = mocker.patch.object(Command, "delete_stale_environments")
        mocker.patch.object(Command, "delete_stale_releases")

        Command().handle(dry_run=False, force=False)

        expect(delete_stale.called) is True

    def it_runs_stale_cleanup_with_force_during_peak_hours(mocker):
        mocker.patch(
            "tab.core.management.commands.cleandata.should_run",
            return_value=False,
        )
        delete_stale = mocker.patch.object(Command, "delete_stale_environments")
        mocker.patch.object(Command, "delete_stale_releases")

        Command().handle(dry_run=False, force=True)

        expect(delete_stale.called) is True


@pytest.mark.django_db
def describe_delete_stale_tests(expect):
    def it_deletes_tests_older_than_threshold_relative_to_last_result():
        project = Project.objects.create(
            repository="https://github.com/foo/tests-active",
            test_stale_threshold=timedelta(days=30),
        )
        now = timezone.now()
        last_activity = now - timedelta(days=10)

        active_test = project.tests.create(name="active-test")
        stale_test = project.tests.create(name="stale-test")
        latest_result = Result.objects.create(
            test=active_test, status=Status.PASSED, branch="main", commit="a1"
        )
        Result.objects.filter(pk=latest_result.pk).update(created_at=last_activity)
        # Active test updated 25 days before last_activity (35 days ago, > threshold from now)
        Test.objects.filter(pk=active_test.pk).update(
            updated_at=last_activity - timedelta(days=25)
        )
        # Stale test updated 31 days before last_activity
        Test.objects.filter(pk=stale_test.pk).update(
            updated_at=last_activity - timedelta(days=31)
        )

        deleted = _command_with_budget().delete_stale_tests(project, dry_run=False)

        expect(deleted) == 1
        expect(list(project.tests.values_list("name", flat=True))) == ["active-test"]

    def it_falls_back_to_now_when_project_has_no_results():
        project = Project.objects.create(
            repository="https://github.com/foo/tests-empty",
            test_stale_threshold=timedelta(days=30),
        )
        test = project.tests.create(name="lonely-test")
        Test.objects.filter(pk=test.pk).update(
            updated_at=timezone.now() - timedelta(days=60)
        )

        deleted = _command_with_budget().delete_stale_tests(project, dry_run=False)

        expect(deleted) == 1
        expect(project.tests.count()) == 0


@pytest.mark.django_db
def describe_delete_stale_results(expect):
    def it_deletes_stale_results_and_keeps_recent_ones():
        project = Project.objects.create(
            repository="https://github.com/foo/bar",
            result_stale_threshold=timedelta(days=7),
            default_branches=["main"],
        )
        test = project.tests.create(name="my-test")
        now = timezone.now()

        stale_feature = Result.objects.create(
            test=test, status=Status.PASSED, branch="feature", commit="a1"
        )
        recent_feature = Result.objects.create(
            test=test, status=Status.PASSED, branch="feature", commit="a2"
        )
        stale_default = Result.objects.create(
            test=test, status=Status.PASSED, branch="main", commit="b1"
        )
        old_default = Result.objects.create(
            test=test, status=Status.PASSED, branch="main", commit="b2"
        )
        Result.objects.filter(pk=stale_feature.pk).update(
            created_at=now - timedelta(days=9)
        )
        Result.objects.filter(pk=recent_feature.pk).update(
            created_at=now - timedelta(days=1)
        )
        # Default branches use a 5x longer threshold
        Result.objects.filter(pk=stale_default.pk).update(
            created_at=now - timedelta(days=9)
        )
        Result.objects.filter(pk=old_default.pk).update(
            created_at=now - timedelta(days=37)
        )
        # Point last_result at a row that will be deleted (bypass Test.save)
        Test.objects.filter(pk=test.pk).update(last_result=stale_feature)

        deleted = _command_with_budget().delete_stale_results(project, dry_run=False)

        expect(deleted) == 2
        expect(set(test.results.values_list("commit", flat=True))) == {"a2", "b1"}
        test.refresh_from_db()
        expect(test.last_result_id) == None

    def it_keeps_results_for_inactive_projects():
        project = Project.objects.create(
            repository="https://github.com/foo/quiet",
            result_stale_threshold=timedelta(days=7),
            default_branches=["main"],
        )
        test = project.tests.create(name="my-test")
        now = timezone.now()

        result = Result.objects.create(
            test=test, status=Status.PASSED, branch="feature", commit="a1"
        )
        Result.objects.filter(pk=result.pk).update(
            created_at=now - timedelta(days=30)
        )

        deleted = _command_with_budget().delete_stale_results(project, dry_run=False)

        expect(deleted) == 0
        expect(test.results.count()) == 1

    def it_does_nothing_on_dry_run():
        project = Project.objects.create(
            repository="https://github.com/foo/baz",
            result_stale_threshold=timedelta(days=7),
        )
        test = project.tests.create(name="my-test")
        now = timezone.now()
        old_result = Result.objects.create(
            test=test, status=Status.PASSED, branch="feature", commit="a1"
        )
        Result.objects.filter(pk=old_result.pk).update(
            created_at=now - timedelta(days=8)
        )
        Result.objects.create(
            test=test, status=Status.PASSED, branch="feature", commit="a2"
        )

        deleted = _command_with_budget().delete_stale_results(project, dry_run=True)

        expect(deleted) == 0
        expect(test.results.count()) == 2

    def it_stops_when_time_budget_is_exhausted(mocker):
        project = Project.objects.create(
            repository="https://github.com/foo/budget",
            result_stale_threshold=timedelta(days=7),
        )
        test = project.tests.create(name="my-test")
        now = timezone.now()
        Result.objects.create(
            test=test, status=Status.PASSED, branch="feature", commit="latest"
        )
        for i in range(3):
            result = Result.objects.create(
                test=test, status=Status.PASSED, branch="feature", commit=f"c{i}"
            )
            Result.objects.filter(pk=result.pk).update(
                created_at=now - timedelta(days=8)
            )

        mocker.patch("tab.core.management.commands.cleandata.CHUNK_SIZE", 1)
        command = Command()
        mocker.patch.object(
            type(command),
            "time_budget_remaining",
            new_callable=PropertyMock,
            side_effect=[True, False],
        )

        deleted = command.delete_stale_results(project, dry_run=False)

        expect(deleted) == 1
        expect(test.results.count()) == 3
