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
) -> PullRequestInfo:
    return PullRequestInfo(
        number=number,
        title=title,
        body="Automation change",
        author="dependabot[bot]",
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


@pytest.mark.xfail(strict=True)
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
    def test_title_refused_for_change_targets_without_api_calls(self, target, extra):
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
            _make_pr(3, "campaign"),
            _make_pr(4, "prefix Campaign suffix"),
            _make_pr(5, "Not a campaign", draft=True),
            _make_pr(6, "Other"),
        ]
        mock_client = Mock(token="test_token")
        bot_scope_inputs = []
        merge_inputs = []
        captured_context = []

        def fake_fetch(_parsed_org, _ctx, *, only_automation):
            assert only_automation
            return prs, []

        def track_bot_scope(policy, candidates):
            bot_scope_inputs.extend(candidates)
            from dependamerge.cli._bot_scope import _remove_out_of_scope_bots

            return _remove_out_of_scope_bots(policy, candidates)

        def fake_merge_pass(ctx, _parsed_org, candidates, *, preview_run):
            assert preview_run
            captured_context.append(ctx)
            merge_inputs.extend(pr for pr, _comparison in candidates)
            return []

        with (
            patch("dependamerge.cli.GitHubClient", return_value=mock_client),
            patch("dependamerge.cli._org_merge._fetch_owner_prs", fake_fetch),
            patch("dependamerge.cli._org_merge._apply_policy_files"),
            patch(
                "dependamerge.cli._org_merge._remove_out_of_scope_bots",
                track_bot_scope,
            ),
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
        assert [pr.number for pr in bot_scope_inputs] == [1, 2, 6]
        assert [pr.number for pr in merge_inputs] == [1, 6]
        [ctx] = captured_context
        assert [item.pr_info.number for item in ctx.set_aside_results] == [2]
        assert "3 of 6" in _strip_ansi(result.stdout)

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
            patch("dependamerge.cli._org_merge._apply_policy_files"),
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
            patch("dependamerge.cli._repo_merge._apply_policy_files"),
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
            patch("dependamerge.cli._repo_merge._apply_policy_files"),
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
        output = _strip_ansi(result.stdout)
        assert result.exit_code == 0
        assert "--title" in output
        assert "repeatable" in output
        assert "exact" in output
