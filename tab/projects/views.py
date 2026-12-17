import re
import threading
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import AccessMixin, LoginRequiredMixin
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.generic import FormView, ListView, TemplateView

import log
from django_tables2 import SingleTableMixin

from tab.core.helpers import get_or_create_user, organization_for_email
from tab.metrics.constants import DELTA_THRESHOLD, HISTORY_CHART_ALL_POINTS_PARAM
from tab.metrics.models import Alert

from .constants import (
    FAILURE_RATE_EPSILON,
    SETUP_DURATION_TIP,
    SUITE_DURATION_OUTLINE,
    SUITE_DURATION_SERIES,
    TEARDOWN_DURATION_TIP,
    TESTS_DURATION_TIP,
)
from .enums import Browser, Platform, Target
from .forms import BulkUpdateTestForm, UpdateTestForm
from .helpers import (
    EXPORT_TOKEN_PARAM,
    build_metrics_json,
    get_disabled_test_metrics,
    get_suite_metrics,
    tokenize,
    valid_export_token,
)
from .models import Project, Result, Run, Status, Test
from .tables import DisabledTestTable, ResultTable, TestResultTable, TestTable


def _query_url(base: str, params, *, drop: str | None = None, **updates) -> str:
    query = params.copy()
    if drop:
        query.pop(drop, None)
    for key, value in updates.items():
        query[key] = value
    encoded = query.urlencode()
    return f"{base}?{encoded}" if encoded else base


def _history_chart_points_context(request) -> dict:
    all_points = request.GET.get(HISTORY_CHART_ALL_POINTS_PARAM) == "1"
    return {
        "history_chart_all_points": all_points,
        "history_chart_bucket_hours": 0 if all_points else None,
        "history_chart_all_points_url": _query_url(
            "",
            request.GET,
            expand="true",
            **{HISTORY_CHART_ALL_POINTS_PARAM: "1"},
        ),
        "history_chart_sampled_url": _query_url(
            "",
            request.GET,
            drop=HISTORY_CHART_ALL_POINTS_PARAM,
            expand="true",
        ),
    }


def _filter_menu_section(base: str, params, heading: str, choices):
    param = heading.lower()
    links = [
        (label, _query_url(base, params, **{param: value}), value)
        for value, label in choices
    ]
    return {
        "heading": heading,
        "param": param,
        "current": (params.get(param) or "").strip(),
        "links": links,
    }


def _environment_filter_menu(base: str, params) -> list[dict]:
    return [
        _filter_menu_section(base, params, "Target", Target.choices),
        _filter_menu_section(base, params, "Platform", Platform.choices),
        _filter_menu_section(base, params, "Browser", Browser.choices()),
    ]


class IndexView(LoginRequiredMixin, TemplateView):
    template_name = "projects/index.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        assert self.request.user.is_authenticated
        organization = organization_for_email(self.request.user.email)
        if organization is None:
            projects = Project.objects.none()
        else:
            projects = (
                Project.objects.filter(
                    repository__startswith=organization.repository_index
                )
                .annotate(
                    suites_count=Count("suites", distinct=True),
                    tests_count=Count("tests", distinct=True),
                )
                .order_by("repository")
            )

        context["projects"] = projects
        if self.request.user.is_staff:
            context["admin_url"] = reverse("admin:index")

        return context


class SearchLabelMixin:
    search_labels: list[str] = []

    def dispatch(self, request, *args, **kwargs):
        if search := request.GET.get("search", "").strip():
            params = request.GET.copy()
            updated = False
            # Convert certain search terms to dedicated query params
            for label in self.search_labels:
                if match := re.search(rf"{label}:(\S+)", search, re.IGNORECASE):
                    value = match.group(1).strip("@")
                    if label != "branch":
                        value = value.lower()
                    log.info(f"Converting '{label}:{value}' search to query param")
                    search = (
                        re.sub(rf"{label}:\S+", "", search, flags=re.IGNORECASE)
                        .replace("  ", " ")
                        .strip()
                    )
                    params[label] = value
                    updated = True
            # Redirect to new URL with dedicated query params
            if updated:
                if search:
                    params["search"] = search
                else:
                    params.pop("search", None)
                log.info(f"Redirecting with '?{params.urlencode()}'")
                return redirect(f"{request.path}?{params.urlencode()}")
        return super().dispatch(request, *args, **kwargs)  # type: ignore[misc]


class TestsView(LoginRequiredMixin, SingleTableMixin, SearchLabelMixin, ListView):
    table_class = TestTable
    template_name = "projects/tests.html"
    search_labels = ["tag"]

    def get_queryset(self):
        project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )

        suite_id = self.kwargs.get("suite_id")
        search = self.request.GET.get("search", "").strip()
        tag = self.request.GET.get("tag")
        enabled = self.request.GET.get("enabled", "true")

        queryset = project.tests.select_related(
            "suite", "last_result"
        ).prefetch_related("project__suites")
        if suite_id:
            queryset = queryset.filter(suite_id=suite_id)
        if search:
            queryset = queryset.filter(
                Q(suite__name__icontains=search) | Q(name__icontains=search)
            )
        if tag == "disabled":
            queryset = queryset.filter(disabled_at__isnull=False)
        elif tag:
            queryset = queryset.filter(
                Q(last_result__metadata__tags__icontains=tag)
                | Q(last_result__metadata__tags__icontains=f"@{tag}")
            )
        if enabled == "true":
            queryset = queryset.filter(enabled=True)
        elif enabled == "false":
            queryset = queryset.filter(enabled=False)
        if project.test_inactive_threshold:
            queryset = queryset.filter(
                updated_at__gte=timezone.now() - project.test_inactive_threshold
            )

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        context["project"] = project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )
        context["suites"] = project.suites.active()
        context["suite_id"] = self.kwargs.get("suite_id")
        context["search"] = self.request.GET.get("search", "").strip()
        context["tag"] = self.request.GET.get("tag", "").strip()
        context["enabled"] = self.request.GET.get("enabled", "true")
        if context["suite_id"] and (
            suite := project.suites.filter(id=context["suite_id"]).first()
        ):
            context["suite"] = suite
            if "weeks" in self.request.GET:
                weeks = float(self.request.GET["weeks"])
            else:
                weeks = 1.5
            if "expand" in self.request.GET:
                expand = self.request.GET["expand"] == "true"
            elif "weeks" in self.request.GET:
                expand = True
            else:
                expand = False
            context["expand"] = expand
            context.update(_history_chart_points_context(self.request))
            context["suite_duration_history"] = suite.history.get_data(
                suite,
                weeks,
                bucket_hours=context["history_chart_bucket_hours"],
            )
            context["suite_duration_series"] = list(SUITE_DURATION_SERIES)
            context["suite_duration_outline"] = SUITE_DURATION_OUTLINE
            if self.request.user.is_staff:
                context["suite_admin_url"] = reverse(
                    "admin:projects_suite_change", args=[suite.pk]
                )
        if self.request.user.is_staff:
            context["admin_url"] = reverse(
                "admin:projects_project_change", args=[project.pk]
            )

        return context


class DisabledTestsView(LoginRequiredMixin, SingleTableMixin, FormView):
    table_class = DisabledTestTable
    table_pagination = False
    template_name = "projects/tests-disabled.html"
    form_class = BulkUpdateTestForm

    def get_queryset(self):
        project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )
        if ids := self._parse_preselect_ids():
            return project.tests.filter(id__in=ids).select_related(
                "suite", "last_result", "disabled_user"
            )

        search = self.request.GET.get("search", "").strip()
        tracker = self.request.GET.get("tracker", "").strip()

        queryset = project.tests.disabled().select_related(
            "suite", "last_result", "disabled_user"
        )
        if search:
            queryset = queryset.filter(
                Q(suite__name__icontains=search)
                | Q(name__icontains=search)
                | Q(disabled_reason__icontains=search)
                | Q(disabled_tracker__icontains=search)
                | Q(disabled_user__email__icontains=search)
            )
        if tracker == "true":
            queryset = queryset.exclude(disabled_tracker__isnull=True)
        elif tracker == "false":
            queryset = queryset.filter(disabled_tracker__isnull=True)

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        context["project"] = project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )
        context["disabled_only"] = True
        context["search"] = self.request.GET.get("search", "").strip()
        context["preselect"] = self.request.GET.get("preselect", "").strip()
        context["query_string"] = self.request.GET.urlencode(safe=",")
        context["base_url"] = settings.BASE_URL
        if self.request.user.is_staff:
            context["admin_url"] = reverse(
                "admin:projects_project_change", args=[project.pk]
            )

        return context

    def get_table_kwargs(self):
        return {"preselect": bool(self._parse_preselect_ids())}

    def get_initial(self):
        tests = self.get_queryset()
        initial = {
            "disabled_user": (
                self.request.user.email if self.request.user.is_authenticated else ""
            ),
        }
        emails = set(t.disabled_user.email for t in tests if t.disabled_user)
        if len(emails) == 1:
            initial["disabled_user"] = emails.pop()
        reasons = set(t.disabled_reason for t in tests)
        if len(reasons) == 1:
            initial["disabled_reason"] = reasons.pop()
        trackers = set(t.disabled_tracker for t in tests)
        if len(trackers) == 1:
            initial["disabled_tracker"] = trackers.pop()
        return initial

    def form_valid(self, form):
        test_ids = form.cleaned_data["test_ids"].split(",")
        disabled = form.cleaned_data["disabled"]
        disabled_reason = form.cleaned_data["disabled_reason"]
        disabled_tracker = form.cleaned_data["disabled_tracker"]
        disabled_user = get_or_create_user(form.cleaned_data["disabled_user"])

        tests = self.get_queryset().filter(id__in=test_ids)
        for test in tests:
            test.disabled_at = timezone.now() if disabled else None
            test.disabled_reason = disabled_reason
            test.disabled_tracker = disabled_tracker
            test.disabled_user = disabled_user
            if (
                not disabled
                and test.last_result
                and test.last_result.status in Status.test_disabled()
            ):
                # Change the status to hide it from this view
                test.last_result.status = Status.INTERRUPTED
                test.last_result.save()
            test.save()

        log.info(f"{self.request.user} updated {len(tests)} tests")
        s = "" if len(tests) == 1 else "s"
        messages.success(self.request, f"Successfully updated {len(tests)} test{s}.")

        query_string = self.request.GET.urlencode(safe=",")
        redirect_url = self.request.path
        if query_string:
            redirect_url += f"?{query_string}"
        return redirect(redirect_url)

    def _parse_preselect_ids(self) -> list[int]:
        if not (raw := self.request.GET.get("preselect", "").strip()):
            return []
        return [int(part) for part in raw.split(",") if part.strip().isdigit()]


class DisabledTestsRegexView(DisabledTestsView):
    def dispatch(self, request, *args, **kwargs):
        """Disable authentication for this view to work with local test runners."""
        return super(FormView, self).dispatch(request, *args, **kwargs)

    def render_to_response(self, context, **response_kwargs):
        regex = "|".join(row.record.regex for row in context["table"].rows)
        return HttpResponse(f"'{regex}'", content_type="text/plain")


class ResultsView(LoginRequiredMixin, SingleTableMixin, SearchLabelMixin, ListView):
    table_class = ResultTable
    template_name = "projects/results.html"
    search_labels = ["status", "platform", "target", "browser", "tag"]

    def get_queryset(self):
        if hasattr(self, "_cached_queryset"):
            return self._cached_queryset  # type: ignore[has-type]

        project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )
        branch = self.request.GET.get("branch", project.default_branch)
        self._cached_project = project
        self._cached_branch = branch

        latest_commit = Result.objects.get_latest_commit(project, branch)
        self._cached_latest_commit = latest_commit
        if not latest_commit:
            self._cached_queryset = Result.objects.none()
            return self._cached_queryset

        suite_id = self.kwargs.get("suite_id")
        search = self.request.GET.get("search")
        status = self.request.GET.get("status")
        platform = self.request.GET.get("platform")
        target = self.request.GET.get("target")
        browser = self.request.GET.get("browser")
        tag = self.request.GET.get("tag")
        show = self.request.GET.get("show", "all")

        queryset = (
            Result.objects.filter(project=project, branch=branch, commit=latest_commit)
            .select_related("suite", "test", "test__project", "test__suite")
            .prefetch_related("test__project__suites")
        )

        if suite_id:
            queryset = queryset.filter(suite_id=suite_id)
        if search:
            queryset = queryset.filter(
                Q(suite__name__icontains=search) | Q(test__name__icontains=search)
            )
        if status:
            queryset = queryset.filter(status__iexact=status)
        if platform:
            queryset = queryset.filter(platform=platform)
        if target:
            queryset = queryset.filter(target=target)
        if browser:
            queryset = queryset.filter(browser__iexact=browser)
        if tag == "disabled":
            queryset = queryset.filter(test__disabled_at__isnull=False)
        elif tag:
            queryset = queryset.filter(
                Q(metadata__tags__icontains=tag)
                | Q(metadata__tags__icontains=f"@{tag}")
            )
        if show == "fails":
            queryset = queryset.exclude(status__in=Status.merge_allowed()).filter(
                final=True
            )

        self._cached_queryset = queryset
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        project = getattr(self, "_cached_project", None) or get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )
        branch = getattr(self, "_cached_branch", None) or self.request.GET.get(
            "branch", project.default_branch
        )
        if not getattr(self, "_cached_latest_commit", None):
            messages.warning(
                self.request,
                "No results found. Stale data is pruned automatically. Try rerunning tests on this branch.",
            )

        context["project"] = project
        context["branch"] = branch
        context["merge_url"] = self._get_merge_url(project, branch)
        context["branches"] = Result.objects.get_active_branches(project)
        context["suites"] = project.suites.active()
        context["suite_id"] = self.kwargs.get("suite_id")
        context["search"] = self.request.GET.get("search", "").strip()
        context["status"] = self.request.GET.get("status", "").strip()
        context["platform"] = self.request.GET.get("platform", "").strip()
        context["target"] = self.request.GET.get("target", "").strip()
        context["browser"] = self.request.GET.get("browser", "").strip()
        context["tag"] = self.request.GET.get("tag", "").strip()
        context["show"] = self.request.GET.get("show", "all")
        context["base_url"] = settings.BASE_URL
        context["preselect"] = ",".join(self._get_test_ids())
        if context["suite_id"] and (
            suite := project.suites.filter(id=context["suite_id"]).first()
        ):
            context["setup_duration"] = Run.objects.get_setup_duration(suite, branch)
            context["tests_duration"] = Run.objects.get_tests_duration(suite, branch)
            context["teardown_duration"] = Run.objects.get_teardown_duration(
                suite, branch
            )
            context["setup_duration_tip"] = SETUP_DURATION_TIP
            context["tests_duration_tip"] = TESTS_DURATION_TIP
            context["teardown_duration_tip"] = TEARDOWN_DURATION_TIP
        if self.request.user.is_staff:
            if branch != project.default_branch:
                context["admin_url"] = (
                    reverse("admin:releases_release_changelist")
                    + f"?environment__project__repository={project.repository}&branch={branch}"
                )
            else:
                context["admin_url"] = (
                    reverse("admin:projects_result_changelist")
                    + f"?test__project__repository={project.repository}"
                )

        results_base = self.request.path
        params = self.request.GET.copy()
        context["clear_status_filter_url"] = _query_url(
            results_base, params, drop="status"
        )
        context["clear_platform_filter_url"] = _query_url(
            results_base, params, drop="platform"
        )
        context["clear_target_filter_url"] = _query_url(
            results_base, params, drop="target"
        )
        context["clear_browser_filter_url"] = _query_url(
            results_base, params, drop="browser"
        )
        context["clear_tag_filter_url"] = _query_url(results_base, params, drop="tag")
        context["clear_search_filter_url"] = _query_url(
            results_base, params, drop="search"
        )
        context["filter_menu_sections"] = [
            _filter_menu_section(results_base, params, "Status", Status.choices),
            *_environment_filter_menu(results_base, params),
        ]
        context["show_filter_results_menu"] = any(
            section["links"] for section in context["filter_menu_sections"]
        )
        context["filter_menu_active"] = bool(
            context["status"]
            or context["platform"]
            or context["target"]
            or context["browser"]
        )

        return context

    def get_table_kwargs(self):
        return {"request": self.request}

    def post(self, request, *args, **kwargs):
        project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )

        if result_id := request.POST.get("rerun"):
            result = get_object_or_404(Result, pk=result_id, project=project)
            if url := result.rerun():
                messages.success(
                    request,
                    format_html(
                        'Tests are rerunning <a href="{}" target="_blank" rel="noopener">here</a>. '
                        "Check back in a few minutes for new results.",
                        url,
                    ),
                )
                return redirect(request.get_full_path())

        messages.error(
            request,
            "Unable to rerun tests. Wait for any existing jobs to complete.",
        )
        return redirect(request.get_full_path())

    def _get_merge_url(self, project: Project, branch: str) -> str:
        latest_commit = getattr(self, "_cached_latest_commit", None)
        if not latest_commit:
            return ""
        result = (
            Result.objects.filter(
                project=project,
                branch=branch,
                commit=latest_commit,
            )
            .select_related("test__project")
            .first()
        )
        return result.merge_url if result else ""

    def _get_test_ids(self) -> list[str]:
        return [
            str(test_id)
            for test_id in self.get_queryset()
            .order_by("test_id")
            .values_list("test_id", flat=True)
            .distinct()
        ]


class ResultsRegexView(ResultsView):
    def dispatch(self, request, *args, **kwargs):
        """Disable authentication for this view to work with local test runners."""
        return super(ListView, self).dispatch(request, *args, **kwargs)

    def render_to_response(self, context, **response_kwargs):
        regex = "|".join(row.record.test.regex for row in context["table"].rows)
        return HttpResponse(f"'{regex}'", content_type="text/plain")


class TestResultsView(LoginRequiredMixin, SingleTableMixin, SearchLabelMixin, FormView):
    table_class = TestResultTable
    template_name = "projects/test-results.html"
    form_class = UpdateTestForm
    search_labels = ["status", "platform", "target", "browser", "branch", "tag"]

    def get_queryset(self):
        project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )
        test = get_object_or_404(Test, project=project, id=self.kwargs["test_id"])

        branch = self.request.GET.get("branch")
        status = self.request.GET.get("status")
        platform = self.request.GET.get("platform")
        target = self.request.GET.get("target")
        browser = self.request.GET.get("browser")
        tag = self.request.GET.get("tag")
        search = self.request.GET.get("search")

        queryset = Result.objects.filter_with_default_branches(
            test, branch, all_branches=self.request.GET.get("branches") == "all"
        )
        if status:
            queryset = queryset.filter(status__iexact=status)
        if platform:
            queryset = queryset.filter(platform=platform)
        if target:
            queryset = queryset.filter(target=target)
        if browser:
            queryset = queryset.filter(browser__iexact=browser)
        if tag:
            queryset = queryset.filter(
                Q(metadata__tags__icontains=tag)
                | Q(metadata__tags__icontains=f"@{tag}")
            )
        if search:
            queryset = queryset.filter(
                Q(branch__icontains=search) | Q(commit__icontains=search)
            )

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )
        test = get_object_or_404(
            Test.objects.select_related(
                "suite",
                "suite__parent",
                "suite__parent__project",
                "maintainer",
            ).prefetch_related("suite__children", "suite__parent__children"),
            project=project,
            id=self.kwargs["test_id"],
        )

        if "weeks" in self.request.GET:
            weeks = float(self.request.GET["weeks"])
        else:
            weeks = 1.5

        if test.last_result:
            emphasize = test.failure_rate >= DELTA_THRESHOLD
        elif result := test.results.first():
            emphasize = result.status in Status.merge_blocked()
        else:
            emphasize = False

        if "expand" in self.request.GET:
            expand = self.request.GET["expand"] == "true"
        elif self._has_result_filter(self.request.GET):
            expand = False
        elif "weeks" in self.request.GET:
            expand = True
        else:
            expand = emphasize

        context["project"] = project
        context["test"] = test
        context["parent_suite"] = test.suite.parent if test.suite else None
        context["parent_test"], context["child_tests"] = (
            Test.objects.get_parent_and_child_tests(test)
        )
        context["expand"] = expand
        context["emphasize"] = emphasize
        context["branch"] = self.request.GET.get("branch") or ""
        context["branches"] = self.request.GET.get("branches") or ""
        context["status"] = self.request.GET.get("status", "").strip()
        context["platform"] = self.request.GET.get("platform", "").strip()
        context["target"] = self.request.GET.get("target", "").strip()
        context["browser"] = self.request.GET.get("browser", "").strip()
        context["tag"] = self.request.GET.get("tag", "").strip()
        context["search"] = self.request.GET.get("search", "").strip()
        context.update(_history_chart_points_context(self.request))
        context["history_data"] = test.history.get_data(
            test,
            weeks,
            bucket_hours=context["history_chart_bucket_hours"],
        )

        for field in test._meta.get_fields():
            if hasattr(field, "help_text") and field.help_text:
                context[f"{field.name}_help"] = field.help_text
        context["setup_duration"] = Run.objects.get_setup_duration(test.suite)
        if self.request.user.is_staff:
            context["admin_url"] = reverse("admin:projects_test_change", args=[test.pk])
            if test.suite:
                context["suite_admin_url"] = reverse(
                    "admin:projects_suite_change", args=[test.suite.pk]
                )

        test_results_base = reverse(
            "projects:test-results",
            kwargs={
                "path": self.kwargs["path"],
                "test_id": test.id,
            },
        )
        params = self.request.GET.copy()
        context["clear_branch_filter_url"] = _query_url(
            test_results_base, params, drop="branch"
        )
        context["clear_status_filter_url"] = _query_url(
            test_results_base, params, drop="status"
        )
        context["clear_platform_filter_url"] = _query_url(
            test_results_base, params, drop="platform"
        )
        context["clear_target_filter_url"] = _query_url(
            test_results_base, params, drop="target"
        )
        context["clear_browser_filter_url"] = _query_url(
            test_results_base, params, drop="browser"
        )
        context["clear_tag_filter_url"] = _query_url(
            test_results_base, params, drop="tag"
        )
        context["clear_search_filter_url"] = _query_url(
            test_results_base, params, drop="search"
        )
        context["filter_menu_sections"] = [
            _filter_menu_section(test_results_base, params, "Status", Status.choices),
            *_environment_filter_menu(test_results_base, params),
        ]
        context["show_filter_results_menu"] = any(
            section["links"] for section in context["filter_menu_sections"]
        )
        context["filter_menu_active"] = bool(
            context["status"]
            or context["platform"]
            or context["target"]
            or context["browser"]
            or context["branch"]
        )
        context["download_url"] = tokenize(
            self.request,
            reverse("projects:test-export", args=[project.path, test.id]),
        )

        return context

    def get_initial(self):
        test = get_object_or_404(
            Test,
            project__repository__iendswith=self.kwargs["path"].strip("/"),
            id=self.kwargs["test_id"],
        )
        original_email = test.disabled_user.email if test.disabled_user else ""
        current_email = (
            self.request.user.email if self.request.user.is_authenticated else ""
        )
        return {
            "test_id": test.id,
            "disabled": bool(test.disabled_at),
            "disabled_reason": test.disabled_reason,
            "disabled_tracker": test.disabled_tracker,
            "disabled_user": original_email or current_email,
        }

    def form_valid(self, form):
        test = get_object_or_404(
            Test,
            project__repository__iendswith=self.kwargs["path"].strip("/"),
            id=self.kwargs["test_id"],
        )
        disabled = form.cleaned_data["disabled"]
        disabled_reason = form.cleaned_data["disabled_reason"] or ""
        disabled_tracker = form.cleaned_data["disabled_tracker"] or ""

        previously_disabled = self._update_override_behavior(
            test,
            disabled=disabled,
            disabled_reason=disabled_reason,
            disabled_tracker=disabled_tracker,
            sibling=False,
        )

        parent_test, child_tests = Test.objects.get_parent_and_child_tests(test)
        related = [t for t in (parent_test, *child_tests) if t is not None]
        for other in related:
            self._update_override_behavior(
                other,
                disabled=disabled,
                disabled_reason=disabled_reason,
                disabled_tracker=disabled_tracker,
                sibling=True,
            )

        log.info(f"{self.request.user} updated test {test.name}")
        blocking = "disabled from blocking" if test.disabled_at else "allowed to block"
        if bool(test.disabled_at) != previously_disabled:
            blocking = "now " + blocking
        messages.success(self.request, f"Test is {blocking} merges.")

        redirect_url = self.request.path
        if branch := self.request.GET.get("branch"):
            self._rerun(test, branch)
            redirect_url += f"?branch={branch}"

        return redirect(redirect_url)

    @staticmethod
    def _has_result_filter(params) -> bool:
        return any(
            (params.get(key) or "").strip()
            for key in (
                "status",
                "platform",
                "target",
                "browser",
                "branch",
                "branches",
                "tag",
                "search",
            )
        )

    def _update_override_behavior(
        self,
        test: Test,
        *,
        disabled: bool,
        disabled_reason: str,
        disabled_tracker: str,
        sibling: bool = False,
    ):
        previously_disabled = bool(test.disabled_at)
        if sibling:
            test.disabled_reason = test.disabled_reason or disabled_reason
            test.disabled_tracker = test.disabled_tracker or disabled_tracker
            if disabled and not previously_disabled:
                test.disabled_at = timezone.now()
        else:
            test.disabled_reason = disabled_reason
            test.disabled_tracker = disabled_tracker
            test.disabled_at = timezone.now() if disabled else None
        test.disabled_user = self.request.user  # type: ignore[assignment]
        test.failure_rate = min(  # prevent from being restored on save
            max(test.failure_rate + FAILURE_RATE_EPSILON, FAILURE_RATE_EPSILON),
            1.0,
        )
        test.save()
        newly_disabled = disabled and not previously_disabled
        if newly_disabled:
            log.info(f"Sending alert for disabled test: {test.name}")
            alert = Alert.objects.create(test=test)
            threading.Thread(
                target=alert.send,
                kwargs={"should_forward": False, "can_thread": True},
            ).start()
        return previously_disabled

    def _rerun(self, test: Test, branch: str):
        if result := Result.objects.filter(
            test=test, branch=branch, final=True
        ).first():
            log.info(f"Rerunning test with updated behavior: {test.name}")
            thread = threading.Thread(target=result.rerun)
            thread.start()


class TestResultView(LoginRequiredMixin, TemplateView):
    template_name = "projects/test-result.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )
        test = get_object_or_404(Test, project=project, id=self.kwargs["test_id"])
        result = get_object_or_404(Result, test=test, id=self.kwargs["result_id"])

        context["project"] = project
        context["test"] = test
        context["result"] = result
        status = Status(result.status)
        context["status"] = status
        context["emphasize"] = status in Status.merge_blocked()
        context["download_url"] = tokenize(
            self.request,
            reverse("projects:result-export", args=[project.path, test.id, result.id]),
        )

        if self.request.user.is_staff:
            context["admin_url"] = reverse(
                "admin:projects_result_change", args=[result.pk]
            )

        return context


class ResultDetailsView(LoginRequiredMixin, TemplateView):
    """API view to lazily load result details modal content."""

    template_name = "projects/_result_details.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        result = get_object_or_404(Result, pk=self.kwargs["result_id"])
        context["result"] = result
        return context


class DataExportMixin:
    def _attachment(
        self,
        project: Project,
        body: str,
        suffix: str = "",
        *,
        extension: str = "json",
        content_type: str = "application/json; charset=utf-8",
    ) -> HttpResponse:
        stem = project.path.replace("/", "-").lower()
        filename = f"tab-export-{stem}{suffix}.{extension}"
        response = HttpResponse(body, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


class ExportAccessMixin(AccessMixin, View):
    def dispatch(self, request, *args, **kwargs):
        token = request.GET.get(EXPORT_TOKEN_PARAM, "")
        if not request.user.is_authenticated and not valid_export_token(token):
            return self.handle_no_permission()

        response = super().dispatch(request, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        response["Referrer-Policy"] = "no-referrer"
        return response


class LeastReliableTestsMixin:
    def _least_reliable_tests(self, project: Project) -> list[Test]:
        week_ago = timezone.now() - timedelta(days=7)
        five_days_ago = timezone.now() - timedelta(days=5)
        least_reliable = (
            Q(failure_rate__gt=0.25, block_rate__gt=0)
            | Q(block_rate__gt=0.05, failure_rate__gt=0.20)
            | Q(failure_rate__gt=0.33)
            | Q(average_duration__gt=90)
        )
        queryset = (
            project.tests.filter(
                least_reliable,
                created_at__lte=week_ago,
                last_result__isnull=False,
                last_result__created_at__gte=five_days_ago,
                disabled_at__isnull=True,
            )
            .exclude(last_result__status=Status.DISABLED)
            .select_related("maintainer", "suite")
            .order_by("-failure_rate", "-average_duration")[:10]
        )
        return sorted(queryset, key=lambda t: str(t).lower())


class TestMaintainerView(LoginRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )
        test = get_object_or_404(Test, pk=self.kwargs["test_id"], project=project)

        action = request.POST.get("action")
        if action == "assign":
            test.maintainer = request.user
        elif action == "clear":
            test.maintainer = None
        else:
            return HttpResponse("Invalid maintainer action", status=400)

        test.save(update_fields=["maintainer", "updated_at"])
        next_url = request.POST.get("next")
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect("projects:metrics", path=project.path)


class MetricsView(LeastReliableTestsMixin, LoginRequiredMixin, TemplateView):
    template_name = "projects/metrics.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )

        context["project"] = project
        tests_sorted = self._least_reliable_tests(project)
        context["least_reliable_tests"] = tests_sorted
        context["emphasize"] = len(tests_sorted) >= 5
        context["disabled_test_metrics"] = get_disabled_test_metrics(project)
        context["suite_metrics"] = get_suite_metrics(project)
        context["suite_duration_series"] = list(SUITE_DURATION_SERIES)
        context["suite_duration_outline"] = SUITE_DURATION_OUTLINE
        for field in Test._meta.get_fields():
            if hasattr(field, "help_text") and field.help_text:
                context[f"{field.name}_help"] = field.help_text
        context["download_url"] = tokenize(
            self.request,
            reverse("projects:metrics-export", args=[project.path]),
        )
        if self.request.user.is_staff:
            context["admin_url"] = (
                reverse(
                    "admin:projects_test_changelist",
                )
                + f"?project__repository={project.repository}"
            )

        return context


class MetricsDownloadView(
    ExportAccessMixin, DataExportMixin, LeastReliableTestsMixin, View
):

    def get(self, request, *args, **kwargs):
        project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )
        tests = self._least_reliable_tests(project)
        return self._attachment(project, build_metrics_json(project, tests, limit=100))


class MetricsRawView(ExportAccessMixin, LeastReliableTestsMixin, TemplateView):

    template_name = "projects/export.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )
        context["project"] = project
        tests = self._least_reliable_tests(project)
        context["heading"] = "AI Data"
        context["export_body"] = build_metrics_json(project, tests, limit=100)
        context["download_url"] = tokenize(
            self.request,
            reverse("projects:metrics-export", args=[project.path]),
        )
        context["back_url"] = reverse("projects:metrics", args=[project.path])
        context["back_label"] = "Back to Metrics"
        return context


class SingleTestMixin:
    kwargs: dict

    def _project_and_test(self) -> tuple[Project, Test]:
        project = get_object_or_404(
            Project, repository__iendswith=self.kwargs["path"].strip("/")
        )
        test = get_object_or_404(
            Test.objects.select_related("suite", "maintainer"),
            project=project,
            id=self.kwargs["test_id"],
        )
        return project, test


class TestDownloadView(ExportAccessMixin, DataExportMixin, SingleTestMixin, View):

    def get(self, request, *args, **kwargs):
        project, test = self._project_and_test()
        body = build_metrics_json(project, [test], limit=100)
        return self._attachment(project, body, suffix=f"-test-{test.pk}")


class TestRawView(ExportAccessMixin, SingleTestMixin, TemplateView):

    template_name = "projects/export.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        project, test = self._project_and_test()
        context["project"] = project
        context["test"] = test
        context["heading"] = "AI Data"
        context["export_body"] = build_metrics_json(project, [test], limit=100)
        context["download_url"] = tokenize(
            self.request,
            reverse("projects:test-export", args=[project.path, test.id]),
        )
        context["back_url"] = reverse(
            "projects:test-results", args=[project.path, test.id]
        )
        context["back_label"] = "Back to Test"
        return context


class ResultDownloadView(ExportAccessMixin, DataExportMixin, SingleTestMixin, View):

    def get(self, request, *args, **kwargs):
        project, test = self._project_and_test()
        result = get_object_or_404(Result, test=test, id=self.kwargs["result_id"])
        return self._attachment(
            project,
            result.prompt,
            suffix=f"-result-{result.pk}",
            extension="md",
            content_type="text/plain; charset=utf-8",
        )


class ResultRawView(ExportAccessMixin, SingleTestMixin, TemplateView):

    template_name = "projects/export.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        project, test = self._project_and_test()
        result = get_object_or_404(Result, test=test, id=self.kwargs["result_id"])
        context["project"] = project
        context["test"] = test
        context["result"] = result
        context["heading"] = "AI Prompt"
        context["export_body"] = result.prompt
        context["download_url"] = tokenize(
            self.request,
            reverse("projects:result-export", args=[project.path, test.id, result.id]),
        )
        context["back_url"] = reverse(
            "projects:test-result", args=[project.path, test.id, result.id]
        )
        context["back_label"] = "Back to Result"
        return context
