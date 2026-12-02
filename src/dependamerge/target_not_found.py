# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""
The error for a run pointed at something GitHub cannot find.

A mistyped owner, repository or pull request used to surface as whatever
the first request against it happened to raise: a block of token
permission failures, a GraphQL error document, or advice to supply a
token with more permissions.  Raising one typed error where the target
is first read lets every command report it the same way, in one line.
"""

from __future__ import annotations

import logging
import sys
from typing import TYPE_CHECKING, NoReturn

import httpx

from .error_codes import DependamergeError, ExitCode, console

if TYPE_CHECKING:
    from .github_client import GitHubClient
    from .models import PullRequestInfo

log = logging.getLogger("dependamerge.target_not_found")

# GitHub answers alike for a repository or pull request that does not
# exist and for one the token cannot see, so the message says both.
_OR_HIDDEN = "not found, or not visible to this token"


class TargetNotFoundError(DependamergeError):
    """The owner, repository or pull request a run names was not found.

    The exit code stays ``GITHUB_API_ERROR``: a missing target cannot be
    told from one the token may not read.  The message is the whole
    report, so it is printed once and logged for debugging only.
    """

    def __init__(
        self,
        reason: str,
        original_exception: Exception | None = None,
    ):
        super().__init__(
            ExitCode.GITHUB_API_ERROR,
            message=f"❌ {reason}",
            original_exception=original_exception,
        )

    @classmethod
    def owner(cls, login: str) -> TargetNotFoundError:
        """No organization or user account has the login ``login``."""
        return cls(f"GitHub owner '{login}' not found")

    @classmethod
    def repository(
        cls, full_name: str, original_exception: Exception | None = None
    ) -> TargetNotFoundError:
        """``full_name`` names no repository the token can see."""
        return cls(f"Repository '{full_name}' {_OR_HIDDEN}", original_exception)

    @classmethod
    def pull_request(
        cls, full_name: str, number: int, original_exception: Exception | None = None
    ) -> TargetNotFoundError:
        """``full_name#number`` names no pull request the token can see."""
        return cls(
            f"Pull request {full_name}#{number} {_OR_HIDDEN}", original_exception
        )

    def display_and_exit(self) -> NoReturn:
        """Print the one-line message and exit."""
        log.debug(
            "Exit code %d: %s (Exception: %s)",
            self.exit_code,
            self.message,
            self.original_exception,
        )
        console.print(self.message, style="red")
        sys.exit(int(self.exit_code))


def read_source_pull_request(
    client: GitHubClient, owner: str, repo: str, number: int
) -> PullRequestInfo:
    """Read the pull request a command was pointed at.

    A 404 here names a target that is missing, not a token short of
    permissions, so it raises ``TargetNotFoundError``; any other failure
    is left to the command's own handling.
    """
    try:
        return client.get_pull_request_info(owner, repo, number)
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 404:
            raise TargetNotFoundError.pull_request(
                f"{owner}/{repo}", number, error
            ) from error
        raise
