# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>

"""Tests for exact PR-title scoping on repository and owner merge runs."""

import re
from unittest.mock import Mock, patch

import pytest
from typer.testing import CliRunner

from dependamerge.cli import app
from dependamerge.models import PullRequestInfo


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _make_pr(
    number: int,
    title: str,
    *,
    repo: str = "acme/widget",
    draft: bool = False,
    author: str = "dependabot[bot]",
) -> PullRequestInfo:
    return PullRequestInfo(
        number=number,
        title=title,
        body="Automation change",
        author=author,
        head_sha="abc123",
        base_branch="main",
        head_branch=f"dependabot/change-{number}",
        state="open",
        mergeable=True,
        mergeable_state="clean",
        is_draft=draft,
        behind_by=0,
        files_changed=[],
        repository_full_name=repo,
        html_url=f"https://github.com/{repo}/pull/{number}",
    )


class TestTitleScope:
    runner = CliRunner()

    @pytest.mark.parametrize(
        "target,extra",
        [
            ("https://github.com/acme/widget/pull/7", []),
            (
                "https://gerrit.example.org/c/project/+/7",
                ["--gerrit-host", "gerrit.example.org"],
            ),
        ],
    )
    @pytest.mark.xfail(strict=True, reason="--title-contains is not implemented yet")
    def test_title_contains_refused_for_non_bulk_targets_without_api_calls(
        self, target, extra
    ):
        with (
            patch("dependamerge.cli.GitHubClient") as github_client,
            patch("dependamerge.cli._merge_cmd._dispatch_gerrit") as dispatch_gerrit,
        ):
            result = self.runner.invoke(
                app,
                [
                    "merge",
                    target,
                    "--token",
                    "test_token",
                    "--title-contains",
                    "Campaign",
                    *extra,
                ],
            )

        assert result.exit_code == 2, result.stdout
        assert "owner-wide and repository" in _strip_ansi(result.stdout)
        github_client.assert_not_called()
        dispatch_gerrit.assert_not_called()

    @pytest.mark.parametrize("title", ["", "   "])
    @pytest.mark.xfail(strict=True, reason="--title-contains is not implemented yet")
    def test_empty_title_contains_is_refused_before_api_calls(self, title):
        with patch("dependamerge.cli.GitHubClient") as github_client:
            result = self.runner.invoke(
                app,
                [
                    "merge",
                    "https://github.com/acme",
                    "--token",
                    "test_token",
                    "--title-contains",
                    title,
                ],
            )

        assert result.exit_code == 2, result.stdout
        assert "must not be empty" in _strip_ansi(result.stdout)
        github_client.assert_not_called()

    @pytest.mark.xfail(strict=True, reason="--title-contains is not implemented yet")
    def test_owner_run_filters_substring_before_draft_and_merge_steps(self):
        prs = [
            _make_pr(1, " Chore(basedpyright): Declare the type-check mode "),
            _make_pr(2, "Chore(basedpyright): Raise the mode to strict"),
            _make_pr(3, "chore(basedpyright): Lowercase title"),
            _make_pr(4, "Chore(ruff): Pin the lint rule selection"),
            _make_pr(5, "Chore(basedpyright): Draft", draft=True),
        ]
        merged_inputs = []
        captured_context = []

        def fake_fetch(_parsed_org, _ctx, *, only_automation):
            assert only_automation
            return prs, []

        def fake_merge_pass(ctx, _parsed_org, candidates, *, preview_run):
            assert preview_run
            captured_context.append(ctx)
            merged_inputs.extend(pr for pr, _comparison in candidates)
            return []

        with (
            patch(
                "dependamerge.cli.GitHubClient",
                return_value=Mock(token="test_token"),
            ),
            patch("dependamerge.cli._org_merge._fetch_owner_prs", fake_fetch),
            patch(
                "dependamerge.cli._org_merge._run_owner_merge_pass",
                fake_merge_pass,
            ),
        ):
            result = self.runner.invoke(
                app,
                [
                    "merge",
                    "https://github.com/acme",
                    "--token",
                    "test_token",
                    "--title-contains",
                    "Chore(basedpyright)",
                    "--dry-run",
                    "--no-progress",
                ],
            )

        assert result.exit_code == 0, result.stdout
        assert [pr.number for pr in merged_inputs] == [1, 2]
        [ctx] = captured_context
        assert [item.pr_info.number for item in ctx.set_aside_results] == [5]
        output = _strip_ansi(result.stdout)
        assert "3 of 5" in output

    @pytest.mark.xfail(strict=True, reason="--title-contains is not implemented yet")
    def test_repository_run_keeps_exact_or_substring_matches(self):
        prs = [
            _make_pr(1, " Campaign "),
            _make_pr(2, "prefix Campaign suffix"),
            _make_pr(3, "Another matching title"),
            _make_pr(4, "campaign"),
            _make_pr(5, "Other"),
            _make_pr(6, "Also exact"),
            _make_pr(7, "matching follow-up"),
        ]
        merged_inputs = []

        def fake_merge_pass(_ctx, candidates, *, preview_run):
            merged_inputs.extend(pr for pr, _comparison in candidates)
            return []

        with (
            patch(
                "dependamerge.cli.GitHubClient",
                return_value=Mock(token="test_token"),
            ),
            patch("dependamerge.cli._repo_merge._fetch_repo_prs", return_value=prs),
            patch(
                "dependamerge.cli._repo_merge._run_repo_merge_pass",
                fake_merge_pass,
            ),
        ):
            result = self.runner.invoke(
                app,
                [
                    "merge",
                    "https://github.com/acme/widget",
                    "--token",
                    "test_token",
                    "--title",
                    "Campaign",
                    "--title",
                    "Also exact",
                    "--title-contains",
                    "matching",
                    "--title-contains",
                    "follow-up",
                    "--dry-run",
                    "--no-progress",
                ],
            )

        assert result.exit_code == 0, result.stdout
        assert [pr.number for pr in merged_inputs] == [1, 3, 6, 7]

    @pytest.mark.xfail(strict=True, reason="--title-contains is not implemented yet")
    def test_no_title_contains_match_reports_filter_and_processes_nothing(self):
        called = []

        with (
            patch(
                "dependamerge.cli.GitHubClient",
                return_value=Mock(token="test_token"),
            ),
            patch(
                "dependamerge.cli._repo_merge._fetch_repo_prs",
                return_value=[_make_pr(1, "Other")],
            ),
            patch(
                "dependamerge.cli._repo_merge._run_repo_merge_pass",
                side_effect=lambda *args, **kwargs: called.append(True),
            ),
        ):
            result = self.runner.invoke(
                app,
                [
                    "merge",
                    "https://github.com/acme/widget",
                    "--token",
                    "test_token",
                    "--title-contains",
                    "Campaign",
                    "--dry-run",
                    "--no-progress",
                ],
            )

        output = _strip_ansi(result.stdout)
        assert result.exit_code == 0, result.stdout
        assert "title containing: 'Campaign'" in output
        assert "requested title filter" in output
        assert not called

    @pytest.mark.xfail(strict=True, reason="--title-contains is not implemented yet")
    def test_help_describes_title_contains_scope_and_matching(self):
        result = self.runner.invoke(app, ["merge", "--help"])
        output = " ".join(_strip_ansi(result.stdout).split())

        assert result.exit_code == 0
        assert "--title-contains" in output
        assert "owner-wide and repository" in output
        assert "case-sensitive substring" in output
        assert "repeatable" in output
        assert "combines with --title" in output

    @pytest.mark.parametrize(
        "target,extra",
        [
            ("https://github.com/acme/widget/pull/7", []),
            (
                "https://gerrit.example.org/c/project/+/7",
                ["--gerrit-host", "gerrit.example.org"],
            ),
            (
                "https://gerrit.example.org/q/topic:campaign",
                ["--gerrit-host", "gerrit.example.org"],
            ),
        ],
    )
    def test_title_refused_for_non_bulk_targets_without_api_calls(self, target, extra):
        with (
            patch("dependamerge.cli.GitHubClient") as github_client,
            patch("dependamerge.cli._merge_cmd._dispatch_gerrit") as dispatch_gerrit,
        ):
            result = self.runner.invoke(
                app,
                [
                    "merge",
                    target,
                    "--token",
                    "test_token",
                    "--title",
                    "Campaign",
                    *extra,
                ],
            )

        assert result.exit_code == 2, result.stdout
        assert "owner-wide and repository" in _strip_ansi(result.stdout)
        github_client.assert_not_called()
        dispatch_gerrit.assert_not_called()

    @pytest.mark.parametrize("title", ["", "   "])
    def test_empty_title_is_refused_before_api_calls(self, title):
        with patch("dependamerge.cli.GitHubClient") as github_client:
            result = self.runner.invoke(
                app,
                [
                    "merge",
                    "https://github.com/acme",
                    "--token",
                    "test_token",
                    "--title",
                    title,
                ],
            )

        assert result.exit_code == 2, result.stdout
        assert "must not be empty" in _strip_ansi(result.stdout)
        github_client.assert_not_called()

    def test_owner_run_filters_before_bot_draft_and_merge_steps(self):
        prs = [
            _make_pr(1, " Campaign "),
            _make_pr(2, "Campaign", draft=True),
            _make_pr(3, "campaign", author="lf-releng-code-monkey-bot[bot]"),
            _make_pr(4, "prefix Campaign suffix"),
            _make_pr(5, "Not a campaign", draft=True),
            _make_pr(6, "Other"),
        ]
        mock_client = Mock(token="test_token")
        merge_inputs = []
        captured_context = []

        def fake_fetch(_parsed_org, _ctx, *, only_automation):
            assert only_automation
            return prs, []

        def fake_merge_pass(ctx, _parsed_org, candidates, *, preview_run):
            assert preview_run
            captured_context.append(ctx)
            merge_inputs.extend(pr for pr, _comparison in candidates)
            return []

        with (
            patch("dependamerge.cli.GitHubClient", return_value=mock_client),
            patch("dependamerge.cli._org_merge._fetch_owner_prs", fake_fetch),
            patch(
                "dependamerge.cli._org_merge._run_owner_merge_pass",
                fake_merge_pass,
            ),
        ):
            result = self.runner.invoke(
                app,
                [
                    "merge",
                    "https://github.com/acme",
                    "--token",
                    "test_token",
                    "--title",
                    " Campaign ",
                    "--title",
                    "Other",
                    "--dry-run",
                    "--no-progress",
                ],
            )

        assert result.exit_code == 0, result.stdout
        assert [pr.number for pr in merge_inputs] == [1, 6]
        [ctx] = captured_context
        assert [item.pr_info.number for item in ctx.set_aside_results] == [2]
        output = _strip_ansi(result.stdout)
        assert "3 of 6" in output
        assert "Bot PRs out of scope" not in output
        assert "lf-releng-code-monkey-bot[bot]" not in output

    def test_excluded_repository_stays_out_of_title_scoped_owner_run(self):
        prs = [
            _make_pr(1, "Campaign", repo="acme/alpha"),
            _make_pr(2, "Campaign", repo="acme/beta"),
        ]
        merged_inputs = []

        def fake_fetch(_parsed_org, ctx, *, only_automation):
            assert only_automation
            return [
                pr
                for pr in prs
                if ctx.repo_selection is None
                or ctx.repo_selection.admits(pr.repository_full_name)
            ], []

        def fake_merge_pass(_ctx, _parsed_org, candidates, *, preview_run):
            merged_inputs.extend(pr for pr, _comparison in candidates)
            return []

        with (
            patch(
                "dependamerge.cli.GitHubClient",
                return_value=Mock(token="test_token"),
            ),
            patch("dependamerge.cli._org_merge._fetch_owner_prs", fake_fetch),
            patch(
                "dependamerge.cli._org_merge._run_owner_merge_pass",
                fake_merge_pass,
            ),
        ):
            result = self.runner.invoke(
                app,
                [
                    "merge",
                    "https://github.com/acme",
                    "--token",
                    "test_token",
                    "--title",
                    "Campaign",
                    "--exclude-repos",
                    "alpha",
                    "--dry-run",
                    "--no-progress",
                ],
            )

        assert result.exit_code == 0, result.stdout
        assert [pr.repository_full_name for pr in merged_inputs] == ["acme/beta"]

    def test_repository_run_filters_by_exact_title(self):
        prs = [
            _make_pr(1, " Campaign "),
            _make_pr(2, "campaign"),
            _make_pr(3, "Campaign: follow-up"),
        ]
        merged_inputs = []

        def fake_merge_pass(_ctx, candidates, *, preview_run):
            merged_inputs.extend(pr for pr, _comparison in candidates)
            return []

        with (
            patch(
                "dependamerge.cli.GitHubClient",
                return_value=Mock(token="test_token"),
            ),
            patch("dependamerge.cli._repo_merge._fetch_repo_prs", return_value=prs),
            patch(
                "dependamerge.cli._repo_merge._run_repo_merge_pass",
                fake_merge_pass,
            ),
        ):
            result = self.runner.invoke(
                app,
                [
                    "merge",
                    "https://github.com/acme/widget",
                    "--token",
                    "test_token",
                    "--title",
                    "Campaign",
                    "--dry-run",
                    "--no-progress",
                ],
            )

        assert result.exit_code == 0, result.stdout
        assert [pr.number for pr in merged_inputs] == [1]

    def test_no_title_match_reports_and_processes_nothing(self):
        called = []

        with (
            patch(
                "dependamerge.cli.GitHubClient",
                return_value=Mock(token="test_token"),
            ),
            patch(
                "dependamerge.cli._repo_merge._fetch_repo_prs",
                return_value=[_make_pr(1, "Other")],
            ),
            patch(
                "dependamerge.cli._repo_merge._run_repo_merge_pass",
                side_effect=lambda *args, **kwargs: called.append(True),
            ),
        ):
            result = self.runner.invoke(
                app,
                [
                    "merge",
                    "https://github.com/acme/widget",
                    "--token",
                    "test_token",
                    "--title",
                    "Campaign",
                    "--dry-run",
                    "--no-progress",
                ],
            )

        output = _strip_ansi(result.stdout)
        assert result.exit_code == 0, result.stdout
        assert "No open PRs with the requested title" in output
        assert not called

    def test_help_describes_title_scope_and_matching(self):
        result = self.runner.invoke(app, ["merge", "--help"])
        output = " ".join(_strip_ansi(result.stdout).split())
        assert result.exit_code == 0
        assert "--title" in output
        assert "owner-wide" in output.lower()
        assert "repository" in output.lower()
        assert "repeatable" in output
        assert "exact" in output
