# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""A mistyped owner, repository or pull request is reported in one line.

Each case drives the real service code against a fake GitHub, so the
error is raised where the target is first read, and the command reports
it before any token permission check.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from typer.testing import CliRunner

from dependamerge.cli import app
from dependamerge.error_codes import ExitCode
from dependamerge.github_async import GraphQLError
from dependamerge.github_graphql import (
    ORG_REPOS_ONLY,
    OWNER_PROFILE,
    REPO_OPEN_PRS_PAGE,
)
from dependamerge.github_service import GitHubService
from dependamerge.merge_manager import MergeResult, MergeStatus
from dependamerge.models import PullRequestInfo
from dependamerge.target_not_found import TargetNotFoundError

Answer = Callable[[str, dict[str, Any]], dict[str, Any]]

OWNER_MISSING = "❌ GitHub owner 'ghost' not found"
REPO_MISSING = "❌ Repository 'acme/nope' not found, or not visible to this token"
PR_MISSING = "❌ Pull request acme/widget#7 not found, or not visible to this token"
PERMISSION_REPORT = "Token Permission Check Failed"


def _not_found(*path: str) -> dict[str, Any]:
    return {
        "type": "NOT_FOUND",
        "path": list(path),
        "message": "Could not resolve to a Repository with the name 'acme/nope'.",
    }


def _github(query: str, variables: dict[str, Any]) -> dict[str, Any]:
    """GitHub as it answers for owner ``acme``, holding no ``nope``."""
    if query == OWNER_PROFILE:
        if variables["owner"] != "acme":
            return {"data": {"repositoryOwner": None}}
        owner = {"__typename": "Organization", "dotgithub": None, "target": None}
        return {"data": {"repositoryOwner": owner}}
    if query == REPO_OPEN_PRS_PAGE:
        return {"data": {"repository": None}, "errors": [_not_found("repository")]}
    if query == ORG_REPOS_ONLY:
        node = {"nameWithOwner": "acme/nope", "isArchived": False, "isFork": False}
        page = {"hasNextPage": False, "endCursor": None}
        repos = {"totalCount": 1, "pageInfo": page, "nodes": [node]}
        return {"data": {"organization": {"repositories": repos}}}
    raise AssertionError(f"unexpected query: {query[:60]}")


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Callable[[Answer], None]:
    """Route every async GitHub client to an ``Answer`` for GraphQL.

    REST requests (policy variables) answer 404, as for an unset one.
    """
    real_client = httpx.AsyncClient

    def serve(answer: Answer) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if not request.url.path.endswith("/graphql"):
                return httpx.Response(404, json={"message": "Not Found"})
            payload = json.loads(request.content)
            return httpx.Response(
                200, json=answer(payload["query"], payload["variables"])
            )

        def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs.pop("mounts", None)
            kwargs.pop("http2", None)
            return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", client)

    serve(_github)
    return serve


@pytest.fixture
def permissions(monkeypatch: pytest.MonkeyPatch) -> Mock:
    check = Mock()
    monkeypatch.setattr("dependamerge.cli._check_merge_permissions", check)
    return check


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Mock:
    sync_client = Mock(token="t")
    monkeypatch.setattr("dependamerge.cli.GitHubClient", Mock(return_value=sync_client))
    return sync_client


def _invoke(*args: str) -> Any:
    return CliRunner().invoke(app, [*args, "--token", "t", "--no-progress"])


def _pr(number: int = 1) -> PullRequestInfo:
    return PullRequestInfo(
        number=number,
        title="Bump foo from 1.0 to 1.1",
        body="",
        author="dependabot[bot]",
        head_sha="abc123",
        base_branch="main",
        head_branch="dependabot/foo",
        state="open",
        mergeable=True,
        mergeable_state="clean",
        behind_by=0,
        files_changed=[],
        repository_full_name="acme/widget",
        html_url=f"https://github.com/acme/widget/pull/{number}",
    )


class TestFetchRepoOpenPrs:
    @pytest.mark.asyncio
    async def test_a_missing_repository_is_reported(self, github) -> None:
        svc = GitHubService(token="t")
        try:
            with pytest.raises(TargetNotFoundError) as raised:
                await svc.fetch_repo_open_prs("acme", "nope")
        finally:
            await svc.close()
        assert raised.value.message == REPO_MISSING
        assert raised.value.exit_code == ExitCode.GITHUB_API_ERROR

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            _not_found("repository", "pullRequests"),
            {"type": "FORBIDDEN", "path": ["repository"], "message": "no"},
        ],
    )
    async def test_any_other_error_is_left_alone(self, github, error) -> None:
        github(lambda query, variables: {"data": None, "errors": [error]})
        svc = GitHubService(token="t")
        try:
            with pytest.raises(GraphQLError) as raised:
                await svc.fetch_repo_open_prs("acme", "nope")
        finally:
            await svc.close()
        assert not isinstance(raised.value, TargetNotFoundError)

    @pytest.mark.asyncio
    async def test_a_name_holding_timeout_is_not_retried(self, github) -> None:
        error = _not_found("repository")
        error["message"] = (
            "Could not resolve to a Repository with the name 'acme/timeout-demo'."
        )
        calls: list[str] = []

        def answer(query: str, variables: dict[str, Any]) -> dict[str, Any]:
            calls.append(query)
            return {"data": {"repository": None}, "errors": [error]}

        github(answer)
        svc = GitHubService(token="t")
        try:
            with pytest.raises(TargetNotFoundError) as raised:
                await svc.fetch_repo_open_prs("acme", "timeout-demo")
        finally:
            await svc.close()
        assert raised.value.message == (
            "❌ Repository 'acme/timeout-demo' not found, or not visible to this token"
        )
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_an_owner_scan_still_isolates_a_missing_repository(
        self, github
    ) -> None:
        svc = GitHubService(token="t")
        try:
            prs, errors = await svc.fetch_owner_open_prs("acme")
        finally:
            await svc.close()
        assert prs == []
        assert len(errors) == 1
        assert "acme/nope" in errors[0]


class TestMergeRepository:
    @pytest.mark.parametrize("mode", ["--no-confirm", "--dry-run"])
    @pytest.mark.parametrize(
        ("target", "message"),
        [("ghost/widget", OWNER_MISSING), ("acme/nope", REPO_MISSING)],
    )
    def test_a_missing_target_is_one_line_and_exits_3(
        self, github, client, permissions, mode, target, message
    ) -> None:
        result = _invoke("merge", target, mode)

        assert result.exit_code == ExitCode.GITHUB_API_ERROR, result.output
        assert message in result.output
        assert PERMISSION_REPORT not in result.output
        assert "Details:" not in result.output
        permissions.assert_not_called()

    def test_an_existing_repository_checks_permissions_before_merging(
        self, client, permissions, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pr = _pr()
        order = Mock()
        order.attach_mock(permissions, "check")
        order.merge.return_value = [MergeResult(pr_info=pr, status=MergeStatus.MERGED)]
        monkeypatch.setattr("dependamerge.cli._run_parallel_merge", order.merge)
        monkeypatch.setattr(
            "dependamerge.cli._repo_merge._fetch_repo_prs", Mock(return_value=[pr])
        )

        result = _invoke("merge", "acme/widget", "--no-confirm")

        assert result.exit_code == 0, result.output
        permissions.assert_called_once()
        assert [name for name, _, _ in order.mock_calls[:2]] == ["check", "merge"]


class TestMergePullRequest:
    URL = "https://github.com/acme/widget/pull/7"

    @staticmethod
    def _status_error(code: int) -> httpx.HTTPStatusError:
        request = httpx.Request("GET", "https://api.github.com/repos/acme/widget")
        response = httpx.Response(code, request=request)
        return httpx.HTTPStatusError(str(code), request=request, response=response)

    @pytest.mark.parametrize("command", ["merge", "close"])
    def test_a_missing_pull_request_is_one_line_and_exits_3(
        self, client, permissions, command
    ) -> None:
        client.parse_pr_url.return_value = ("acme", "widget", 7)
        client.get_pull_request_info.side_effect = self._status_error(404)

        result = _invoke(command, self.URL)

        assert result.exit_code == ExitCode.GITHUB_API_ERROR, result.output
        assert PR_MISSING in result.output
        assert "GITHUB_TOKEN" not in result.output
        permissions.assert_not_called()

    @pytest.mark.parametrize("command", ["merge", "close"])
    def test_a_refusal_is_still_a_permission_error(
        self, client, permissions, command
    ) -> None:
        client.parse_pr_url.return_value = ("acme", "widget", 7)
        client.get_pull_request_info.side_effect = self._status_error(403)

        result = _invoke(command, self.URL)

        assert result.exit_code == ExitCode.GITHUB_API_ERROR, result.output
        assert "not found" not in result.output
        assert "GITHUB_TOKEN" in result.output


class TestOwnerCommands:
    @pytest.mark.parametrize(
        "command",
        [["status"], ["blocked"], ["merge", "--dry-run"]],
    )
    def test_a_missing_owner_is_one_line_and_exits_3(
        self, github, client, command
    ) -> None:
        result = _invoke(command[0], "ghost", *command[1:])

        assert result.exit_code == ExitCode.GITHUB_API_ERROR, result.output
        assert OWNER_MISSING in result.output
        assert "NOT_FOUND" not in result.output
        assert "Error during scan" not in result.output


def test_display_and_exit_prints_the_message_only(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    error = TargetNotFoundError.repository("acme/nope", RuntimeError("404"))

    with caplog.at_level(logging.DEBUG), pytest.raises(SystemExit) as exited:
        error.display_and_exit()

    assert exited.value.code == ExitCode.GITHUB_API_ERROR
    assert capsys.readouterr().out.strip() == REPO_MISSING
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
