import json
import re
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.humanize.templatetags.humanize import naturaltime
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

import pytest

from tab.core.models import Organization
from tab.metrics.managers import chart_bucket_hours

from ..constants import (
    DEFAULT_SUITE,
    SETUP_DURATION_FILL,
    SETUP_DURATION_TIP,
    SUITE_DURATION_OUTLINE,
    TEARDOWN_DURATION_TIP,
    TESTS_DURATION_TIP,
)
from ..helpers import (
    METRICS_JSON_RESULT_META,
    METRICS_JSON_TEST_META,
    _generate_export_token,
    build_metrics_json,
)
from ..models import Project, Result, Status, Suite, Test
from ..views import ResultsView


@pytest.fixture
def organization():
    return Organization.objects.create(
        name="Test Org",
        email_domain="example.com",
        repository_index="https://github.com/foo",
    )


@pytest.fixture
def project():
    return Project.objects.create(repository="https://github.com/foo/bar")


@pytest.fixture
def disabled_test(project: Project):
    test = Test.objects.create(project=project, name="test")
    test.results.create(
        branch="main",
        commit="abc123",
        status=Status.PASSED,
        duration=1.0,
    )
    test.disabled_at = timezone.now()
    test.failure_rate = 0.25
    test.save()
    return test


def describe_build_metrics_json(expect, admin_user, project: Project):
    @pytest.mark.django_db
    def it_includes_recent_results_nested_under_each_test():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        created = test.results.create(
            branch="main",
            commit="deadbeef",
            status=Status.PASSED,
            duration=2.5,
        )
        payload = json.loads(build_metrics_json(project, [test]))
        expect(payload["message"]).contains("Test Analysis Bot")
        expect(payload["tests"][0]).contains(METRICS_JSON_TEST_META)
        expect(payload["tests"][0]).contains(
            Test._meta.get_field("failure_rate").help_text
        )
        expect(payload["tests"][0]).contains(
            Test._meta.get_field("block_rate").help_text
        )
        expect(payload["tests"][0]).contains(
            Test._meta.get_field("average_duration").help_text
        )
        expect(len(payload["tests"])) == 2
        expect(len(payload["tests"][1]["results"])) == 2
        expect(payload["tests"][1]["results"][0]) == METRICS_JSON_RESULT_META
        expect(payload["tests"][1]["results"][1]["branch"]) == "main"
        expect(payload["tests"][1]["results"][1]["commit"]) == "deadbeef"
        expect(payload["tests"][1]["results"][1]["test_duration"]) == 2.5
        expect(payload["tests"][1]["results"][1]["logs"]) == []

    @pytest.mark.django_db
    def it_includes_logs_on_results():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        logs = [{"step": "pytest", "rc": 1}]
        test.results.create(
            branch="main",
            commit="deadbeef",
            status=Status.FAILED,
            duration=1.0,
            metadata={"logs": logs},
        )
        payload = json.loads(build_metrics_json(project, [test]))
        expect(payload["tests"][1]["results"][1]["logs"]) == logs

    @pytest.mark.django_db
    def it_includes_run_and_environment_urls_on_results():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        test.results.create(
            branch="main",
            commit="deadbeef",
            status=Status.FAILED,
            duration=1.0,
            metadata={
                "GITHUB_RUN_ID": "99",
                "CI_PR_NUMBER": "7",
                "url": "https://preview.example.com",
            },
        )
        payload = json.loads(build_metrics_json(project, [test]))
        row = payload["tests"][1]["results"][1]
        expect(row["urls"]["ci_run"]) == f"{project.repository}/actions/runs/99?pr=7"
        expect(row["urls"]["environment"]) == "https://preview.example.com"
        expect(row["urls"]["pull_request"]) == f"{project.repository}/pull/7"

    @pytest.mark.django_db
    def it_uses_null_for_missing_run_and_environment_urls():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        test.results.create(status=Status.PASSED, duration=1.0)
        payload = json.loads(build_metrics_json(project, [test]))
        row = payload["tests"][1]["results"][1]
        expect(row["urls"]["ci_run"]) == None
        expect(row["urls"]["environment"]) == None
        expect(row["urls"]["pull_request"]) == None

    @pytest.mark.django_db
    def it_includes_suite_setup_duration_on_results():
        suite = Suite.objects.create(project=project, name=DEFAULT_SUITE)
        test = project.tests.create(
            name="my-test", suite=suite, disabled_user=admin_user
        )
        result = test.results.create(
            suite=suite,
            branch="main",
            commit="deadbeef",
            status=Status.PASSED,
            duration=1.0,
        )
        started = timezone.now() - timedelta(seconds=8)
        tests_started = started + timedelta(seconds=3)
        project.runs.create(
            suite=suite,
            branch=result.branch,
            commit=result.commit,
            setup_started_at=started,
            tests_started_at=tests_started,
        )

        payload = json.loads(build_metrics_json(project, [test]))
        expect(payload["tests"][1]["results"][1]["setup_duration"]) == 3.0

    @pytest.mark.django_db
    def it_includes_created_at_on_project_and_tests():
        test = project.tests.create(name="my-test", disabled_user=admin_user)

        def fmt_utc(dt):
            if dt and timezone.is_aware(dt):
                dt = dt.astimezone(dt_timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None

        project.refresh_from_db()
        test.refresh_from_db()
        payload = json.loads(build_metrics_json(project, [test]))
        expect(payload["project"]["created_at"]) == fmt_utc(project.created_at)
        expect(payload["tests"][1]["created_at"]) == fmt_utc(test.created_at)

    @pytest.mark.django_db
    def it_includes_urls_on_project():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        payload = json.loads(build_metrics_json(project, [test]))
        expect(
            payload["project"]["urls"]["self"]
            == settings.BASE_URL + reverse("projects:tests", args=[project.path])
        )
        expect(payload["project"]["urls"]["repository"]) == project.repository

    @pytest.mark.django_db
    def it_includes_latest_pass_and_latest_failure_when_both_exist():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        fail = test.results.create(
            branch="main",
            commit="aaa",
            status=Status.FAILED,
            duration=1.0,
        )
        Result.objects.filter(pk=fail.pk).update(
            created_at=timezone.now() - timedelta(days=2)
        )
        passed = test.results.create(
            branch="main",
            commit="bbb",
            status=Status.PASSED,
            duration=1.0,
        )
        Result.objects.filter(pk=passed.pk).update(
            created_at=timezone.now() - timedelta(days=1)
        )

        payload = json.loads(build_metrics_json(project, [test]))
        statuses = {
            row["status"]
            for row in payload["tests"][1]["results"]
            if isinstance(row, dict)
        }
        expect(Status.FAILED.value in statuses)
        expect(Status.PASSED.value in statuses)

    @pytest.mark.django_db
    def it_caps_exported_results_at_ten():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        base = timezone.now()
        for i in range(15):
            r = test.results.create(
                branch="main",
                commit=f"c{i}",
                status=Status.FAILED,
                message=f"error {i}",
                duration=1.0,
            )
            Result.objects.filter(pk=r.pk).update(
                created_at=base - timedelta(minutes=i)
            )

        payload = json.loads(build_metrics_json(project, [test]))
        expect(len(payload["tests"][1]["results"])) == 11

    @pytest.mark.django_db
    def it_collapses_identical_outcomes_across_commits():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        for i in range(5):
            test.results.create(
                branch="main",
                commit=f"c{i}",
                status=Status.PASSED,
                duration=1.0,
            )

        payload = json.loads(build_metrics_json(project, [test]))
        expect(len(payload["tests"][1]["results"])) == 2

    @pytest.mark.django_db
    def it_counts_occurrences_of_each_outcome():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        base = timezone.now()
        commits = ["c0", "c1", "c1", "c2", "c3"]
        for i, sha in enumerate(commits):
            r = test.results.create(
                branch="main",
                commit=sha,
                status=Status.PASSED,
                duration=1.0,
            )
            Result.objects.filter(pk=r.pk).update(
                created_at=base - timedelta(minutes=10 - i)
            )

        payload = json.loads(build_metrics_json(project, [test]))
        rows = payload["tests"][1]["results"]
        expect(len(rows)) == 2
        row = rows[1]
        expect(row["occurrences"]["count"]) == 5
        expect(row["occurrences"]["commits"]) == ["c3", "c2", "c1", "c0"]
        expect(row["occurrences"]["first_seen_at"]) < row["occurrences"]["last_seen_at"]
        expect(row["occurrences"]["last_seen_at"]) == row["created_at"]

    @pytest.mark.django_db
    def it_excludes_older_results_when_the_test_runs_often():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        for i in range(100):
            r = test.results.create(
                branch="main",
                commit=f"c{i}",
                status=Status.PASSED,
                duration=1.0,
            )
            Result.objects.filter(pk=r.pk).update(
                created_at=timezone.now() - timedelta(minutes=i)
            )
        old = test.results.create(
            branch="old-branch", commit="old", status=Status.PASSED, duration=1.0
        )
        Result.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=3)
        )

        payload = json.loads(build_metrics_json(project, [test]))
        rows = payload["tests"][1]["results"]
        expect(len(rows)) == 2
        expect(rows[1]["branch"]) == "main"
        expect(rows[1]["occurrences"]["count"]) == 100

    @pytest.mark.django_db
    def it_includes_older_results_when_the_test_runs_rarely():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        old = test.results.create(
            branch="main", commit="old", status=Status.PASSED, duration=1.0
        )
        Result.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=5)
        )

        payload = json.loads(build_metrics_json(project, [test]))
        expect(len(payload["tests"][1]["results"])) == 2

    @pytest.mark.django_db
    def it_serializes_empty_results_when_test_has_none():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        payload = json.loads(build_metrics_json(project, [test]))
        row = payload["tests"][1]
        expect(row["results"]) == []
        expect(row["markers"]) == []
        expect(row["command"]) is None

    @pytest.mark.django_db
    def it_includes_markers_and_command_only_on_test():
        suite = Suite.objects.create(
            project=project,
            name=DEFAULT_SUITE,
            local_command="pytest {test.name}",
        )
        test = project.tests.create(
            name="my-test", suite=suite, disabled_user=admin_user
        )
        test.results.create(
            branch="main",
            commit="deadbeef",
            status=Status.PASSED,
            duration=2.5,
            suite=suite,
            metadata={"annotations": ["slow"]},
        )
        test.refresh_from_db()
        payload = json.loads(build_metrics_json(project, [test]))
        row = payload["tests"][1]
        res = row["results"][1]
        expect(payload["tests"][0]).contains(METRICS_JSON_TEST_META)
        expect(row["results"][0]) == METRICS_JSON_RESULT_META
        expect(row["markers"]) == ["slow"]
        expect(row["command"]) == "pytest my-test"
        expect("markers" in res) == False
        expect("command" in res) == False

    @pytest.mark.django_db
    def it_includes_default_branch_under_project():
        project.default_branches = ["staging", "production"]
        project.save(update_fields=["default_branches"])
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        payload = json.loads(build_metrics_json(project, [test]))
        expect(payload["project"]["default_branch"]) == "staging"

    @pytest.mark.django_db
    def it_includes_original_branch_and_commit():
        test = project.tests.create(
            name="my-test",
            disabled_user=admin_user,
            original_branch="feature/x",
            original_commit="abc123def",
        )
        payload = json.loads(build_metrics_json(project, [test]))
        row = payload["tests"][1]
        expect(row["original_branch"]) == "feature/x"
        expect(row["original_commit"]) == "abc123def"

    @pytest.mark.django_db
    def it_serializes_empty_original_branch_and_commit_as_null():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        payload = json.loads(build_metrics_json(project, [test]))
        row = payload["tests"][1]
        expect(row["original_branch"]) == None
        expect(row["original_commit"]) == None

    @pytest.mark.django_db
    def it_includes_maintainer():
        test = project.tests.create(
            name="my-test", disabled_user=admin_user, maintainer=admin_user
        )
        payload = json.loads(build_metrics_json(project, [test]))
        expect(payload["tests"][1]["maintainer"]) == admin_user.email

    @pytest.mark.django_db
    def it_serializes_empty_maintainer_as_null():
        test = project.tests.create(name="my-test", disabled_user=admin_user)
        payload = json.loads(build_metrics_json(project, [test]))
        expect(payload["tests"][1]["maintainer"]) == None


def describe_projects_index(expect, admin_client, organization: Organization):
    index_url = "/projects/"

    @pytest.mark.django_db
    def it_hides_disabled_tests_button_when_no_disabled_tests(project: Project):
        response = admin_client.get(index_url)
        html = response.content.decode("utf-8")
        expect(response.status_code) == 200
        expect(html).excludes("disabled-tests-btn")
        expect(html).excludes("View Disabled Tests")

    @pytest.mark.django_db
    def it_shows_disabled_tests_button_when_disabled_tests_exist(disabled_test: Test):
        response = admin_client.get(index_url)
        html = response.content.decode("utf-8")
        expect(response.status_code) == 200
        expect(html).contains("disabled-tests-btn")
        expect(html).contains("View Disabled Tests")

    @pytest.mark.django_db
    def it_hides_disabled_tests_button_when_disabled_page_is_empty(project: Project):
        test = project.tests.create(name="disabled-without-result")
        test.disabled_at = timezone.now()
        test.failure_rate = 0.25
        test.save()

        index_html = admin_client.get(index_url).content.decode("utf-8")
        disabled_html = (
            admin_client.get(f"/projects/{project.path}/tests/disabled")
            .content.decode("utf-8")
        )

        expect(disabled_html).contains("0 Disabled Tests")
        expect(index_html).excludes("disabled-tests-btn")
        expect(index_html).excludes("View Disabled Tests")

    @pytest.mark.django_db
    def it_hides_disabled_tests_button_when_only_code_skipped_tests_exist(
        project: Project,
    ):
        test = project.tests.create(name="skipped-by-runner")
        test.results.create(
            branch="main",
            commit="abc123",
            status=Status.SKIPPED,
            duration=1.0,
        )
        test.save()

        index_html = admin_client.get(index_url).content.decode("utf-8")
        disabled_html = (
            admin_client.get(f"/projects/{project.path}/tests/disabled")
            .content.decode("utf-8")
        )

        expect(test.enabled) == False
        expect(disabled_html).contains("1 Disabled Test")
        expect(index_html).excludes("disabled-tests-btn")
        expect(index_html).excludes("View Disabled Tests")

    @pytest.mark.django_db
    def it_lists_projects_for_an_exact_email_address(client):
        Organization.objects.create(
            name="Personal",
            email_domain="jacebrowning@gmail.com",
            repository_index="https://github.com/jacebrowning",
        )
        Project.objects.create(
            repository="https://github.com/jacebrowning/test-analysis-bot"
        )
        user = User.objects.create_user(username="jace", email="jacebrowning@gmail.com")
        client.force_login(user)

        response = client.get(index_url)
        html = response.content.decode("utf-8")
        expect(response.status_code) == 200
        expect(html).contains("jacebrowning › test-analysis-bot")

    @pytest.mark.django_db
    def it_hides_projects_from_other_addresses_on_the_same_consumer_domain(client):
        Organization.objects.create(
            name="Personal",
            email_domain="jacebrowning@gmail.com",
            repository_index="https://github.com/jacebrowning",
        )
        Project.objects.create(
            repository="https://github.com/jacebrowning/test-analysis-bot"
        )
        user = User.objects.create_user(username="other", email="other@gmail.com")
        client.force_login(user)

        response = client.get(index_url)
        html = response.content.decode("utf-8")
        expect(response.status_code) == 200
        expect(html).excludes("test-analysis-bot")


def describe_projects(expect):
    url = "/projects/foo/bar"

    @pytest.mark.django_db
    def it_renders_the_projects_page(admin_client, project: Project):
        response = admin_client.get(url)
        expect(response.status_code) == 200
        html = response.content.decode("utf-8")
        expect(html).contains("foo › bar")
        expect(html).contains("0 tests")


def describe_tests(expect):
    url = "/projects/foo/bar/tests"

    @pytest.mark.django_db
    def it_redirects_tag_search_to_query_param(admin_client):
        response = admin_client.get(f"{url}?search=foobar tag:@FIXME")
        expect(response.status_code) == 302
        expect(response.url) == f"{url}?search=foobar&tag=fixme"

    @pytest.fixture
    def suite(project: Project):
        suite = Suite.objects.create(
            project=project,
            name="e2e",
            local_command=(
                'npm install\n\n# then\n\nnpm run test:e2e -- --grep="{test.name}"'
            ),
        )
        suite.history.create(
            average_setup_duration=12.0,
            average_tests_duration=40.0,
            average_teardown_duration=3.0,
        )
        return suite

    @pytest.mark.django_db
    def it_renders_suite_duration_history(admin_client, suite: Suite):
        response = admin_client.get(f"/projects/foo/bar/suite/{suite.pk}")

        expect(response.status_code) == 200
        html = response.content.decode("utf-8")
        expect(html).contains("Troubleshooting")
        expect(html).contains("Duration History")
        expect(html).contains('"tests_duration": 40.0')
        expect(html).contains(SETUP_DURATION_TIP)
        expect(html).contains(TESTS_DURATION_TIP)
        expect(html).contains(TEARDOWN_DURATION_TIP)

    @pytest.mark.django_db
    def it_hides_suite_duration_history_without_data(admin_client, project: Project):
        suite = Suite.objects.create(project=project, name="e2e")

        html = admin_client.get(f"/projects/foo/bar/suite/{suite.pk}").content.decode(
            "utf-8"
        )

        expect(html).contains("Troubleshooting")
        expect(html).excludes("Duration History")

    @pytest.mark.django_db
    def it_hides_troubleshooting_when_empty(
        client, project: Project, django_user_model
    ):
        suite = Suite.objects.create(project=project, name="e2e")
        user = django_user_model.objects.create_user(username="jane")
        client.force_login(user)

        html = client.get(f"/projects/foo/bar/suite/{suite.pk}").content.decode("utf-8")

        expect(html).excludes("Troubleshooting")
        expect(html).excludes("Duration History")
        expect(html).excludes("Rerun Locally")

    @pytest.mark.django_db
    def it_renders_commands_that_run_without_a_test(admin_client, suite: Suite):
        html = admin_client.get(f"/projects/foo/bar/suite/{suite.pk}").content.decode(
            "utf-8"
        )

        expect(html).contains("Rerun Locally")
        expect(html).contains("npm run test:e2e")
        expect(html).excludes("--grep")

    @pytest.mark.django_db
    def it_hides_local_commands_from_other_users(
        client, suite: Suite, django_user_model
    ):
        user = django_user_model.objects.create_user(username="jane")
        client.force_login(user)

        html = client.get(f"/projects/foo/bar/suite/{suite.pk}").content.decode("utf-8")

        expect(html).contains("Duration History")
        expect(html).excludes("Edit in admin")

    @pytest.mark.django_db
    def it_expands_troubleshooting_on_request(admin_client, suite: Suite):
        url = f"/projects/foo/bar/suite/{suite.pk}"
        open_details = re.compile(
            r"<details\b[^>]*\bsuite-troubleshooting\b[^>]*\bopen\b"
        )

        html = admin_client.get(url).content.decode("utf-8")
        expect(open_details.search(html)).is_(None)

        html = admin_client.get(f"{url}?expand=true").content.decode("utf-8")
        expect(open_details.search(html)).is_not(None)

        html = admin_client.get(f"{url}?weeks=6").content.decode("utf-8")
        expect(open_details.search(html)).is_not(None)

        html = admin_client.get(f"{url}?weeks=6&expand=false").content.decode("utf-8")
        expect(open_details.search(html)).is_(None)

    @pytest.mark.django_db
    def it_limits_suite_duration_history_by_weeks(admin_client, suite: Suite):
        recent = suite.history.get()
        older = suite.history.create(
            average_setup_duration=5.0,
            average_tests_duration=99.0,
            average_teardown_duration=1.0,
        )
        suite.history.filter(pk=older.pk).update(
            timestamp=timezone.now() - timedelta(weeks=8)
        )

        url = f"/projects/foo/bar/suite/{suite.pk}"
        html = admin_client.get(f"{url}?weeks=6").content.decode("utf-8")
        expect(html).contains(f'"tests_duration": {recent.average_tests_duration}')
        expect(html).excludes('"tests_duration": 99.0')

        html = admin_client.get(f"{url}?weeks=10").content.decode("utf-8")
        expect(html).contains('"tests_duration": 99.0')

    @pytest.mark.django_db
    def it_downsamples_dense_suite_duration_history(admin_client, suite: Suite):
        suite.history.all().delete()
        # Align to the default bucket grid so membership does not depend on
        # wall clock (epoch boundaries can split nearby samples).
        weeks = 1.5
        bucket_seconds = chart_bucket_hours(weeks) * 3600
        now = timezone.now()
        mid = datetime.fromtimestamp(
            (int(now.timestamp() // bucket_seconds) + 0.5) * bucket_seconds,
            tz=now.tzinfo,
        )
        # Several samples inside one default downsample bucket (~4.2h at 1.5 weeks)
        for minutes_offset, tests in (
            (-15, 11.0),
            (-5, 22.0),
            (5, 33.0),
            (15, 44.0),
        ):
            history = suite.history.create(
                average_setup_duration=1.0,
                average_tests_duration=tests,
                average_teardown_duration=1.0,
            )
            suite.history.filter(pk=history.pk).update(
                timestamp=mid + timedelta(minutes=minutes_offset)
            )

        url = f"/projects/foo/bar/suite/{suite.pk}"
        html = admin_client.get(f"{url}?weeks={weeks}").content.decode("utf-8")

        expect(html).contains('"tests_duration": 44.0')
        expect(html).excludes('"tests_duration": 11.0')
        expect(html).excludes('"tests_duration": 22.0')
        expect(html).excludes('"tests_duration": 33.0')
        expect(html).contains(">sample<")
        expect(html).contains(">raw<")
        expect(html).contains("btn-group")

        html = admin_client.get(f"{url}?weeks={weeks}&all_points=1").content.decode(
            "utf-8"
        )
        expect(html).contains('"tests_duration": 11.0')
        expect(html).contains('"tests_duration": 22.0')
        expect(html).contains('"tests_duration": 33.0')
        expect(html).contains('"tests_duration": 44.0')
        expect(html).contains('aria-pressed="true"')

    def describe_details(expect, admin_client, disabled_test: Test):
        url = "/projects/foo/bar/tests/{pk}"

        @pytest.mark.django_db
        def it_renders_the_test_details_page():
            response = admin_client.get(url.format(pk=disabled_test.pk))
            expect(response.status_code) == 200
            html = response.content.decode("utf-8")
            expect(html).contains(url.format(pk=disabled_test.pk) + "/export.json")
            expect(html).contains("data-copy-agent-url")
            expect(html).contains("/export.json?token=")
            expect(html).contains("Maintainer")
            expect(html).contains("Assign to me")

        @pytest.mark.django_db
        def it_does_not_highlight_ai_button_for_explicit_expand():
            healthy_test = disabled_test.project.tests.create(
                name="healthy-test", failure_rate=0.0
            )
            healthy_test.results.create(status=Status.PASSED, branch="main")
            response = admin_client.get(url.format(pk=healthy_test.pk) + "?expand=true")
            expect(response.status_code) == 200
            html = response.content.decode("utf-8")
            expect(html).contains('<details class="troubleshooting mb-3" open>')
            expect(html).excludes("btn-ai")

        @pytest.mark.django_db
        def it_renders_a_search_filter_below_troubleshooting():
            html = admin_client.get(url.format(pk=disabled_test.pk)).content.decode(
                "utf-8"
            )
            expect(html).contains('name="search"')
            expect(html).contains("Filter by branch, commit, or tag:LABEL...")
            expect(html).contains("Show results from all branches")
            expect(html).contains('aria-label="Filter results"')
            expect(html).contains("fa-filter")
            expect(html).contains(">Status</h6>")
            expect(html).contains(">Target</h6>")
            expect(html).contains(">Browser</h6>")
            expect(html).contains("status=failed")
            expect(html).contains("target=web")
            expect(html).contains("browser=chrome")

        @pytest.mark.django_db
        def it_preserves_branch_when_showing_all_branches():
            test_url = url.format(pk=disabled_test.pk)
            html = admin_client.get(
                f"{test_url}?branch=sample-branch&branches=all"
            ).content.decode("utf-8")
            expect(html).contains('name="branch" value="sample-branch"')
            expect(html).contains('name="branches" value="all"')
            expect(html).contains('id="all_branches_checkbox"')
            expect(html).contains("branch:sample-branch")

            html = admin_client.get(f"{test_url}?branch=sample-branch").content.decode(
                "utf-8"
            )
            expect(html).contains('name="branch" value="sample-branch"')
            expect(html).contains('name="branches" value=""')

        @pytest.mark.django_db
        def it_filters_results_by_target_and_browser():
            disabled_test.results.create(
                branch="main",
                commit="web1111",
                status=Status.PASSED,
                duration=1.0,
                target="web",
                browser="Chrome",
            )
            disabled_test.results.create(
                branch="main",
                commit="desk222",
                status=Status.PASSED,
                duration=1.0,
                target="desktop",
                browser="Firefox",
            )
            test_url = url.format(pk=disabled_test.pk)
            html = admin_client.get(
                f"{test_url}?target=web&browser=chrome"
            ).content.decode("utf-8")
            expect(html).contains("web1111")
            expect(html).excludes("desk222")
            expect(html).contains("target:web")
            expect(html).contains("browser:chrome")
            expect(html).excludes("browser:Chrome")
            expect(html).contains(f"{test_url}?browser=chrome")
            expect(html).contains(f"{test_url}?target=web")

        @pytest.mark.django_db
        def it_filters_results_by_status(project: Project):
            test = Test.objects.create(project=project, name="status test")
            test.results.create(
                branch="main",
                commit="pass111",
                status=Status.PASSED,
                duration=1.0,
            )
            test.results.create(
                branch="main",
                commit="time222",
                status=Status.TIMEDOUT,
                duration=1.0,
            )
            test_url = url.format(pk=test.pk)
            html = admin_client.get(f"{test_url}?status=timedOut").content.decode(
                "utf-8"
            )
            expect(html).contains("time222")
            expect(html).excludes("pass111")
            expect(html).contains("status:timedOut")

            html = admin_client.get(f"{test_url}?status=timedout").content.decode(
                "utf-8"
            )
            expect(html).contains("time222")
            expect(html).excludes("pass111")
            expect(html).contains("status:timedout")

        @pytest.mark.django_db
        def it_redirects_filter_search_to_query_params():
            test_url = url.format(pk=disabled_test.pk)
            response = admin_client.get(
                f"{test_url}?search=abc123+platform:Windows+target:Web+browser:Chrome"
            )
            expect(response.status_code) == 302
            expect(response.url) == (
                f"{test_url}?search=abc123&platform=windows&target=web&browser=chrome"
            )

        @pytest.mark.django_db
        def it_drops_blank_params_from_the_url(admin_client, disabled_test: Test):
            test_url = url.format(pk=disabled_test.pk)
            response = admin_client.get(
                f"{test_url}?search=&status=&platform=&target=&browser=&tag=&branch=&branches=all"
            )
            expect(response.status_code) == 302
            expect(response.url) == f"{test_url}?branches=all"

        @pytest.mark.django_db
        def it_skips_auto_expand_when_a_filter_is_provided(project: Project):
            test = Test.objects.create(project=project, name="flaky-filtered")
            result = test.results.create(
                branch="main",
                commit="abc123",
                status=Status.FAILED,
                duration=1.0,
                platform="macos",
            )
            Test.objects.filter(pk=test.pk).update(last_result=result, failure_rate=0.5)
            test_url = url.format(pk=test.pk)
            open_details = re.compile(
                r"<details\b[^>]*\btroubleshooting\b[^>]*\bopen\b"
            )

            html = admin_client.get(test_url).content.decode("utf-8")
            expect(open_details.search(html)).is_not(None)

            html = admin_client.get(f"{test_url}?platform=macos").content.decode(
                "utf-8"
            )
            expect(open_details.search(html)).is_(None)

            html = admin_client.get(f"{test_url}?branches=all").content.decode("utf-8")
            expect(open_details.search(html)).is_(None)

            html = admin_client.get(
                f"{test_url}?platform=macos&expand=true"
            ).content.decode("utf-8")
            expect(open_details.search(html)).is_not(None)

        @pytest.mark.django_db
        def it_assigns_the_current_user_as_maintainer(admin_user):
            test_url = url.format(pk=disabled_test.pk)

            response = admin_client.post(
                f"/projects/foo/bar/metrics/tests/{disabled_test.pk}/maintainer",
                {"action": "assign", "next": test_url},
            )

            expect(response.status_code) == 302
            expect(response.url) == test_url
            disabled_test.refresh_from_db()
            expect(disabled_test.maintainer) == admin_user

            html = admin_client.get(test_url).content.decode("utf-8")
            expect(html).contains(admin_user.email)
            expect(html).contains("Clear maintainer")

        @pytest.mark.django_db
        def it_clears_the_maintainer(admin_user):
            disabled_test.maintainer = admin_user
            disabled_test.save()
            test_url = url.format(pk=disabled_test.pk)

            response = admin_client.post(
                f"/projects/foo/bar/metrics/tests/{disabled_test.pk}/maintainer",
                {"action": "clear", "next": test_url},
            )

            expect(response.status_code) == 302
            expect(response.url) == test_url
            disabled_test.refresh_from_db()
            expect(disabled_test.maintainer) == None

        @pytest.mark.django_db
        def it_downloads_ai_data_json():
            response = admin_client.get(
                url.format(pk=disabled_test.pk) + "/export.json"
            )
            expect(response.status_code) == 200
            expect(response["Content-Type"]).contains("application/json")
            expect(response["Content-Disposition"]).contains("attachment")
            expect(response["Content-Disposition"]).contains(
                f"tab-export-foo-bar-test-{disabled_test.pk}.json"
            )
            body = response.content.decode("utf-8")
            expect(body).contains('"name": "test"')

        @pytest.mark.django_db
        def it_renders_ai_data_export_preview():
            response = admin_client.get(url.format(pk=disabled_test.pk) + "/export")
            expect(response.status_code) == 200
            html = response.content.decode("utf-8")
            expect(html).contains("AI Data")
            expect(html).contains("Back to Test")
            expect(html).contains("data-copy-prompt")
            expect(html).contains("/export.json")
            expect(html).contains("&quot;name&quot;: &quot;test&quot;")

        @pytest.mark.django_db
        def it_allows_ai_data_access_with_an_agent_token(client):
            page = url.format(pk=disabled_test.pk) + "/export"
            token = _generate_export_token()

            preview = client.get(page, {"token": token})
            expect(preview.status_code) == 200
            expect(preview["Cache-Control"]) == "private, no-store"
            expect(preview["Referrer-Policy"]) == "no-referrer"
            expect(preview.content.decode("utf-8")).contains(
                f"export.json?token={token}"
            )

            download = client.get(f"{page}.json", {"token": token})
            expect(download.status_code) == 200

            metrics = client.get(
                "/projects/foo/bar/metrics/export.json", {"token": token}
            )
            expect(metrics.status_code) == 200

        @pytest.mark.django_db
        def it_rejects_an_unknown_agent_token(client):
            response = client.get(
                url.format(pk=disabled_test.pk) + "/export", {"token": "nope"}
            )
            expect(response.status_code) == 302

        @pytest.mark.django_db
        def it_renders_ai_prompt_preview():
            result = disabled_test.results.get()
            result_page = admin_client.get(
                url.format(pk=disabled_test.pk) + f"/results/{result.pk}"
            )
            result_html = result_page.content.decode("utf-8")
            expect(result_html).contains("data-copy-agent-url")
            expect(result_html).contains("/export.md?token=")

            response = admin_client.get(
                url.format(pk=disabled_test.pk) + f"/results/{result.pk}/export"
            )
            expect(response.status_code) == 200
            html = response.content.decode("utf-8")
            expect(html).contains("AI Prompt")
            expect(html).contains("Back to Result")
            expect(html).contains("data-copy-prompt")
            expect(html).contains("/export.md")
            expect(html).contains("## Test identity")
            expect(html).contains("- Repository: foo/bar")

        @pytest.mark.django_db
        def it_downloads_ai_prompt_markdown():
            result = disabled_test.results.get()
            response = admin_client.get(
                url.format(pk=disabled_test.pk) + f"/results/{result.pk}/export.md"
            )
            expect(response.status_code) == 200
            expect(response["Content-Type"]).contains("text/plain")
            expect(response["Content-Disposition"]).contains("attachment")
            expect(response["Content-Disposition"]).contains(
                f"tab-export-foo-bar-result-{result.pk}.md"
            )
            body = response.content.decode("utf-8")
            expect(body).contains("## Test identity")
            expect(body).contains("- Repository: foo/bar")
            expect(body).contains("## Additional research")
            expect(body).contains(
                "Recent results are available if needed. "
                "Append the same token to access them:"
            )
            expect(body).contains(
                f"http://testserver.com/projects/foo/bar/tests/{disabled_test.pk}"
                "/export.json\n"
            )

        @pytest.mark.django_db
        def it_allows_ai_prompt_access_with_an_agent_token(client):
            result = disabled_test.results.get()
            page = url.format(pk=disabled_test.pk) + f"/results/{result.pk}/export"
            token = _generate_export_token()

            preview = client.get(page, {"token": token})
            expect(preview.status_code) == 200
            expect(preview.content.decode("utf-8")).contains(f"export.md?token={token}")

            download = client.get(f"{page}.md", {"token": token})
            expect(download.status_code) == 200

        @pytest.mark.django_db
        def it_updates_override_behavior(mocker, admin_user):
            mocker.patch("tab.projects.views.Alert")  # silence thread warnings

            # Create a test in a parent suite
            parent_project = Project.objects.create(
                repository="https://github.com/foo/bar/parent"
            )
            parent_suite = Suite.objects.create(
                project=parent_project, name="parent suite"
            )
            parent_test = Test.objects.create(
                project=parent_project,
                suite=parent_suite,
                name=disabled_test.name,
            )

            # Update the main test
            suite = Suite.objects.create(
                project=disabled_test.project,
                name="suite",
                parent=parent_suite,
            )
            disabled_test.suite = suite
            disabled_test.save()

            # Create a test in a child suite
            child_project = Project.objects.create(
                repository="https://github.com/foo/bar/child"
            )
            child_suite = Suite.objects.create(
                project=child_project,
                name="child suite",
                parent=parent_suite,
            )
            child_test = Test.objects.create(
                project=child_project,
                suite=child_suite,
                name=disabled_test.name,
                disabled_reason="bar",
            )

            # Disable the test
            response = admin_client.post(
                url.format(pk=disabled_test.pk),
                data={
                    "test_id": str(disabled_test.pk),
                    "disabled": "on",
                    "disabled_reason": "foo",
                    "disabled_user": admin_user.email,
                },
            )
            expect(response.status_code) == 302
            disabled_test.refresh_from_db()
            expect(disabled_test.disabled_at).is_not(None)
            expect(disabled_test.disabled_reason) == "foo"
            expect(disabled_test.disabled_user) == admin_user
            expect(response.url) == url.format(pk=disabled_test.pk)

            # Check the sibling tests
            parent_test.refresh_from_db()
            expect(parent_test.disabled_at).is_not(None)
            expect(parent_test.disabled_reason) == "foo"
            expect(parent_test.disabled_user) == admin_user
            child_test.refresh_from_db()
            expect(child_test.disabled_at).is_not(None)
            expect(child_test.disabled_reason) == "bar"  # preserves message
            expect(child_test.disabled_user) == admin_user

            # Restore the test
            response = admin_client.post(
                url.format(pk=disabled_test.pk),
                data={
                    "test_id": str(disabled_test.pk),
                    "disabled_reason": "",
                    "disabled_user": admin_user.email,
                },
            )
            expect(response.status_code) == 302
            disabled_test.refresh_from_db()
            expect(disabled_test.disabled_at).is_(None)
            expect(disabled_test.disabled_reason) == ""
            expect(disabled_test.disabled_user) == admin_user
            expect(response.url) == url.format(pk=disabled_test.pk)

            # Check the sibling tests
            parent_test.refresh_from_db()
            expect(parent_test.disabled_at).is_not(None)  # preserves state
            expect(parent_test.disabled_reason) == "foo"  # preserves message
            expect(parent_test.disabled_user) == admin_user
            child_test.refresh_from_db()
            expect(child_test.disabled_at).is_not(None)  # preserves state
            expect(child_test.disabled_reason) == "bar"  # preserves message
            expect(child_test.disabled_user) == admin_user

    def describe_disabled(expect):
        url = "/projects/foo/bar/tests/disabled"

        @pytest.mark.django_db
        def it_renders_the_disabled_tests_page(admin_client, disabled_test: Test):
            response = admin_client.get(url)
            expect(response.status_code) == 200
            html = response.content.decode("utf-8")
            expect(html).contains("1 Disabled Test")
            expect(html).contains("Typically Fails")
            expect(html).contains("Disabled")
            expect(html).contains("Reason")
            expect(html).contains("Tracker")
            expect(html).contains(str(naturaltime(disabled_test.disabled_at)))  # type: ignore [arg-type]
            expect(html).excludes("Last Updated")

        @pytest.mark.django_db
        def it_shortens_github_issue_tracker_labels(
            admin_client, project: Project, disabled_test: Test
        ):
            disabled_test.disabled_tracker = f"{project.repository}/issues/1"
            disabled_test.save()
            other = Test.objects.create(project=project, name="other disabled")
            other.results.create(
                branch="main",
                commit="abc123",
                status=Status.PASSED,
                duration=1.0,
            )
            other.disabled_at = timezone.now()
            other.disabled_tracker = "https://github.com/foo/other/issues/99"
            other.save()

            response = admin_client.get(url)
            expect(response.status_code) == 200
            html = response.content.decode("utf-8")
            expect(html).contains(">issues/1</a>")
            expect(html).contains(">other/issues/99</a>")
            expect(html).excludes(">https://github.com/foo/other/issues/99</a>")

        @pytest.mark.django_db
        def it_filters_to_provided_preselect_ids_and_disables_search(
            admin_client, project: Project, disabled_test: Test
        ):
            other = Test.objects.create(project=project, name="other disabled")
            other.results.create(
                branch="main",
                commit="abc123",
                status=Status.PASSED,
                duration=1.0,
            )
            other.disabled_at = timezone.now()
            other.save()
            enabled = Test.objects.create(project=project, name="enabled test")
            enabled.results.create(
                branch="main",
                commit="abc123",
                status=Status.FAILED,
                duration=1.0,
            )
            enabled.save()

            response = admin_client.get(
                f"{url}?preselect={disabled_test.id},{enabled.id}"
            )
            expect(response.status_code) == 200
            html = response.content.decode("utf-8")
            expect(html).contains(disabled_test.name)
            expect(html).contains(enabled.name)
            expect(html).excludes(other.name)
            expect(html).contains("Preselected Test")
            expect(response.context["preselect"]) == f"{disabled_test.id},{enabled.id}"
            expect(html.count("checked")) >= 2

        def describe_regex(expect):
            url = "/projects/foo/bar/tests/disabled/regex"

            @pytest.mark.django_db
            def it_joins_the_regex_for_each_test(
                client, project: Project, disabled_test: Test
            ):
                for name in ["test [abc]", "test's name"]:
                    test = Test.objects.create(project=project, name=name)
                    test.results.create(
                        branch="main",
                        commit="abc123",
                        status=Status.PASSED,
                        duration=1.0,
                    )
                    test.disabled_at = timezone.now()
                    test.failure_rate = 0.25
                    test.save()

                response = client.get(url)
                expect(response.status_code) == 200
                text = response.content.decode("utf-8")
                expect(text) == r"'test|test \[abc\]|test'\''s name'"


def describe_results(expect, admin_client):
    url = "/projects/foo/bar/results"

    @pytest.mark.django_db
    def it_renders_the_results_page(project: Project):
        test = Test.objects.create(project=project, name="test")
        Result.objects.create(
            test=test,
            branch="main",
            commit="abc123",
            status=Status.PASSED,
            duration=1.0,
            target="desktop",
            platform="linux",
            browser="chromium",
        )

        response = admin_client.get(url)
        expect(response.status_code) == 200
        html = response.content.decode("utf-8")
        expect(html).contains("(1 result)")
        expect(html).contains("Environment")
        expect(html).contains("Desktop, Linux, Chrome")
        expect(html).excludes(">Target</th>")
        expect(html).excludes(">Platform</th>")
        expect(html).excludes(">Browser</th>")
        expect(html).contains('aria-label="Filter results"')
        expect(html).contains("fa-filter")
        expect(html).contains(">Status</h6>")
        expect(html).contains(">Target</h6>")
        expect(html).contains(">Platform</h6>")
        expect(html).contains(">Browser</h6>")
        expect(html).contains("Filter tests by name or tag:LABEL...")
        expect(response.context["preselect"]) == str(test.pk)

    @pytest.mark.django_db
    def it_filters_results_by_status(project: Project):
        test = Test.objects.create(project=project, name="status test")
        test.results.create(
            branch="main",
            commit="abc123",
            status=Status.PASSED,
            duration=1.0,
        )
        test.results.create(
            branch="main",
            commit="abc123",
            status=Status.TIMEDOUT,
            duration=1.0,
        )
        html = admin_client.get(f"{url}?status=timedOut").content.decode("utf-8")
        expect(html).contains("status:timedOut")
        expect(html).contains("(1 result)")

        html = admin_client.get(f"{url}?status=timedout").content.decode("utf-8")
        expect(html).contains("status:timedout")
        expect(html).contains("(1 result)")

    @pytest.mark.django_db
    def it_filters_results_by_target_and_browser(project: Project):
        test = Test.objects.create(project=project, name="env test")
        test.results.create(
            branch="main",
            commit="abc123",
            status=Status.PASSED,
            duration=1.0,
            target="web",
            browser="Chrome",
        )
        test.results.create(
            branch="main",
            commit="abc123",
            status=Status.PASSED,
            duration=1.0,
            target="desktop",
            browser="Firefox",
        )
        html = admin_client.get(f"{url}?target=web&browser=chrome").content.decode(
            "utf-8"
        )
        expect(html).contains("target:web")
        expect(html).contains("browser:chrome")
        expect(html).contains("(1 result)")

    @pytest.mark.django_db
    def it_hides_suite_troubleshooting(admin_client, project: Project):
        suite = Suite.objects.create(
            project=project,
            name="e2e",
            local_command="npm run test:e2e",
        )
        Test.objects.create(project=project, name="test", suite=suite)

        html = admin_client.get(f"{url}/suite/{suite.pk}").content.decode("utf-8")
        expect(html).excludes("Troubleshooting")
        expect(html).excludes("Rerun Locally")

    @pytest.mark.django_db
    def it_tooltips_suite_duration_labels(admin_client, project: Project):
        suite = Suite.objects.create(project=project, name="e2e")
        Test.objects.create(project=project, name="test", suite=suite)
        started = timezone.now() - timedelta(seconds=100)
        project.runs.create(
            suite=suite,
            branch="main",
            commit="abc123",
            setup_started_at=started,
            tests_started_at=started + timedelta(seconds=12),
            tests_finished_at=started + timedelta(seconds=80),
            teardown_finished_at=started + timedelta(seconds=90),
        )

        html = admin_client.get(f"{url}/suite/{suite.pk}").content.decode("utf-8")
        expect(html).contains("Suite setup duration")
        expect(html).contains(f'title="{SETUP_DURATION_TIP}"')
        expect(html).contains(f'title="{TESTS_DURATION_TIP}"')
        expect(html).contains(f'title="{TEARDOWN_DURATION_TIP}"')

    @pytest.mark.django_db
    def it_warns_when_branch_has_no_results(project: Project):
        Test.objects.create(project=project, name="test").results.create(
            branch="main",
            commit="abc123",
            status=Status.PASSED,
            duration=1.0,
        )

        response = admin_client.get(f"{url}?branch=foobar")
        expect(response.status_code) == 200
        html = response.content.decode("utf-8")
        expect(html).contains("No results found")
        expect(html).contains("(0 results)")

    @pytest.mark.django_db
    def it_caches_queryset_across_repeated_get_queryset_calls(
        project: Project, admin_user, mocker
    ):
        Test.objects.create(project=project, name="test").results.create(
            branch="main",
            commit="abc123",
            status=Status.PASSED,
            duration=1.0,
        )
        get_latest_commit = mocker.patch(
            "tab.projects.managers.ResultManager.get_latest_commit",
            return_value="abc123",
        )

        request = RequestFactory().get(url)
        request.user = admin_user
        view = ResultsView()
        view.setup(request, path="foo/bar")

        first = view.get_queryset()
        second = view.get_queryset()

        expect(second) is first
        expect(get_latest_commit.call_count) == 1

    @pytest.mark.django_db
    def it_reuses_cached_latest_commit_for_merge_url(
        project: Project, admin_user, mocker
    ):
        Test.objects.create(project=project, name="test").results.create(
            branch="main",
            commit="abc123",
            status=Status.PASSED,
            duration=1.0,
            metadata={"CI_PR_NUMBER": "42"},
        )
        get_latest_commit = mocker.patch(
            "tab.projects.managers.ResultManager.get_latest_commit",
            return_value="abc123",
        )

        request = RequestFactory().get(url)
        request.user = admin_user
        view = ResultsView()
        view.setup(request, path="foo/bar")
        view.get_queryset()

        expect(view._cached_latest_commit) == "abc123"
        expect(get_latest_commit.call_count) == 1

        merge_url = view._get_merge_url(project, "main")

        expect(merge_url) == f"{project.repository}/pull/42"
        expect(get_latest_commit.call_count) == 1

    @pytest.mark.django_db
    def it_redirects_platform_search_to_query_param():
        response = admin_client.get(f"{url}?search=foo PLATFORM:Windows bar")
        expect(response.status_code) == 302
        expect(response.url) == f"{url}?search=foo+bar&platform=windows"

    @pytest.mark.django_db
    def it_redirects_tag_search_to_query_param():
        response = admin_client.get(f"{url}?search=foobar tag:@FIXME")
        expect(response.status_code) == 302
        expect(response.url) == f"{url}?search=foobar&tag=fixme"

    def describe_regex(expect):
        url = "/projects/foo/bar/results/regex"

        @pytest.mark.django_db
        def it_joins_the_regex_for_each_results_test(project: Project):
            test1 = Test.objects.create(project=project, name="failing test")
            test1.results.create(
                branch="main",
                commit="abc123",
                status=Status.FAILED,
            )
            test2 = Test.objects.create(project=project, name="errored test")
            test2.results.create(
                branch="main",
                commit="abc123",
                status=Status.ERROR,
            )
            test3 = Test.objects.create(project=project, name="passing test")
            test3.results.create(
                branch="main",
                commit="abc123",
                status=Status.PASSED,
            )

            response = admin_client.get(url + "?show=fails")
            expect(response.status_code) == 200
            html = response.content.decode("utf-8")
            expect(html) == r"'errored test|failing test'"


def describe_metrics(expect, admin_client, admin_user, project: Project):
    url = "/projects/foo/bar/metrics"

    @pytest.mark.django_db
    def it_renders_the_metrics_page():
        project.tests.create(name="my-test", disabled_user=admin_user)

        response = admin_client.get(url)
        expect(response.status_code) == 200
        html = response.content.decode("utf-8")
        expect(html).contains(admin_user.email)
        expect(html).contains("data-copy-agent-url")
        expect(html).contains("/export.json?token=")
        expect(html).contains("Suite Metrics")
        expect(html).contains("No suite duration data is available yet.")

    @pytest.mark.django_db
    def it_renders_suite_metrics_chart():
        suite = Suite.objects.create(
            project=project,
            name="e2e",
            average_setup_duration=12.0,
            average_tests_duration=40.0,
            average_teardown_duration=3.0,
        )
        project.tests.create(name="my-test", suite=suite)

        html = admin_client.get(url).content.decode("utf-8")
        expect(html).contains("suiteMetricsChart")
        expect(html).contains('"name": "e2e"')
        expect(html).contains(
            f'"url": "/projects/{project.path}/suite/{suite.pk}?expand=true"'
        )
        expect(html).contains('"setup_duration": 12.0')
        expect(html).contains('"tests_duration": 40.0')
        expect(html).contains('"teardown_duration": 3.0')
        expect(html).contains(SETUP_DURATION_TIP)
        expect(html).contains(SETUP_DURATION_FILL)
        expect(html).contains(SUITE_DURATION_OUTLINE)

    @pytest.mark.django_db
    def it_uses_field_help_text_as_column_tooltips():
        test = project.tests.create(
            name="flaky-test", failure_rate=0.5, disabled_user=admin_user
        )
        result = test.results.create(
            branch="main", commit="abc123", status=Status.FAILED, duration=1.0
        )
        Test.objects.filter(pk=test.pk).update(
            created_at=timezone.now() - timedelta(days=8),
            last_result=result,
            failure_rate=0.5,
        )

        html = admin_client.get(url).content.decode("utf-8")
        expect(html).contains(Test._meta.get_field("maintainer").help_text)
        expect(html).contains(Test._meta.get_field("failure_rate").help_text)
        expect(html).contains(Test._meta.get_field("block_rate").help_text)
        expect(html).contains(Test._meta.get_field("average_duration").help_text)
        expect(html).contains(Test._meta.get_field("disabled_user").help_text)

    @pytest.mark.django_db
    def it_assigns_the_current_user_as_maintainer():
        test = project.tests.create(name="flaky-test")

        response = admin_client.post(
            f"/projects/foo/bar/metrics/tests/{test.pk}/maintainer",
            {"action": "assign"},
        )

        expect(response.status_code) == 302
        expect(response.url) == url
        test.refresh_from_db()
        expect(test.maintainer) == admin_user

    @pytest.mark.django_db
    def it_clears_the_maintainer():
        test = project.tests.create(name="flaky-test", maintainer=admin_user)

        response = admin_client.post(
            f"/projects/foo/bar/metrics/tests/{test.pk}/maintainer",
            {"action": "clear"},
        )

        expect(response.status_code) == 302
        expect(response.url) == url
        test.refresh_from_db()
        expect(test.maintainer) == None

    @pytest.mark.django_db
    def it_rejects_an_unsafe_maintainer_redirect():
        test = project.tests.create(name="flaky-test")

        response = admin_client.post(
            f"/projects/foo/bar/metrics/tests/{test.pk}/maintainer",
            {"action": "assign", "next": "https://evil.example/phish"},
        )

        expect(response.status_code) == 302
        expect(response.url) == url

    @pytest.mark.django_db
    def it_downloads_ai_data_json():
        project.tests.create(name="my-test", disabled_user=admin_user)

        response = admin_client.get("/projects/foo/bar/metrics/export.json")
        expect(response.status_code) == 200
        expect(response["Content-Type"]).contains("application/json")
        expect(response["Content-Disposition"]).contains("attachment")
        expect(response["Content-Disposition"]).contains("tab-export-foo-bar.json")
        body = response.content.decode("utf-8")
        expect(body).contains('"name": "foo › bar"')

    @pytest.mark.django_db
    def it_renders_metrics_export_preview():
        project.tests.create(name="my-test", disabled_user=admin_user)

        response = admin_client.get("/projects/foo/bar/metrics/export")
        expect(response.status_code) == 200
        html = response.content.decode("utf-8")
        expect(html).contains("AI Data")
        expect(html).contains("Back to Metrics")
        expect(html).contains("data-copy-prompt")
        expect(html).contains("/metrics/export.json")
        expect(html).contains("&quot;name&quot;: &quot;foo › bar&quot;")
