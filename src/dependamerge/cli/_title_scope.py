# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>

"""Exact PR-title filtering for bulk merge targets."""

from ..models import PullRequestInfo
from ._app import console


def _filter_title_scoped_prs(
    titles: list[str] | None,
    prs: list[PullRequestInfo],
) -> list[PullRequestInfo]:
    """Keep only PRs whose trimmed title exactly matches a requested title."""
    if titles is None:
        return prs

    matching = [pr for pr in prs if pr.title.strip() in titles]
    displayed_titles = ", ".join(repr(title) for title in titles)
    console.print(
        f"🎯 {len(matching)} of {len(prs)} enumerated open PRs match "
        f"title(s): {displayed_titles}",
        markup=False,
    )
    return matching
