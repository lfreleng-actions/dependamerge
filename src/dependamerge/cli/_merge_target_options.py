# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>

"""Resolve merge options whose validity depends on the parsed target."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..error_codes import exit_for_configuration_error
from ..repo_selection import RepoSelection, parse_repo_selection
from ._title_scope import TitleFilter

if TYPE_CHECKING:
    from ._merge_target import _MergeTarget


def _resolve_repo_selection(
    target: _MergeTarget,
    include_repos: list[str] | None,
    exclude_repos: list[str] | None,
) -> RepoSelection | None:
    """Parse ``--include-repos`` / ``--exclude-repos`` for this target.

    Only an owner-wide run enumerates repositories, so the options are
    refused for any other target rather than silently ignored: an
    operator who named repositories expects them to limit the run.

    Args:
        target: The parsed target.
        include_repos: ``--include-repos`` values, or ``None``.
        exclude_repos: ``--exclude-repos`` values, or ``None``.

    Returns:
        The selection, or ``None`` when neither option was given.
    """
    # A direct Python call to ``merge`` (as some tests make) passes Typer's
    # unresolved ``OptionInfo`` default, which must read as "not given".
    if not isinstance(include_repos, list):
        include_repos = None
    if not isinstance(exclude_repos, list):
        exclude_repos = None
    if include_repos is None and exclude_repos is None:
        return None
    if target.org is None:
        exit_for_configuration_error(
            message=(
                "❌ --include-repos and --exclude-repos apply only to an "
                "owner-wide run (an organisation or user URL)"
            ),
        )
    try:
        return parse_repo_selection(target.org.owner, include_repos, exclude_repos)
    except ValueError as exc:
        exit_for_configuration_error(message=f"❌ {exc}")


def _resolve_title_filter(
    target: _MergeTarget,
    titles: list[str] | None,
    title_contains: list[str] | None,
) -> TitleFilter | None:
    """Validate and normalize title filters for the parsed target.

    Args:
        target: The parsed merge target.
        titles: Repeatable ``--title`` values, or ``None``.
        title_contains: Repeatable ``--title-contains`` values, or ``None``.

    Returns:
        The normalized title filter, or ``None`` when both options were
        omitted.
    """
    if not isinstance(titles, list):
        titles = None
    if not isinstance(title_contains, list):
        title_contains = None
    if titles is None and title_contains is None:
        return None
    if target.org is None and target.repo is None:
        exit_for_configuration_error(
            message=(
                "❌ --title and --title-contains apply only to owner-wide "
                "and repository runs"
            )
        )
    normalized_titles = [title.strip() for title in titles or []]
    normalized_contains = [title.strip() for title in title_contains or []]
    if titles is not None and (
        not normalized_titles or any(not title for title in normalized_titles)
    ):
        exit_for_configuration_error(
            message="❌ --title must not be empty or whitespace-only"
        )
    if title_contains is not None and (
        not normalized_contains or any(not title for title in normalized_contains)
    ):
        exit_for_configuration_error(
            message="❌ --title-contains must not be empty or whitespace-only"
        )
    return TitleFilter(tuple(normalized_titles), tuple(normalized_contains))
