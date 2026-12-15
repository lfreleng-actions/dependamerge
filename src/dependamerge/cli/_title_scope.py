# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>

"""Exact and substring PR-title filtering for bulk merge targets."""

from dataclasses import dataclass

from ..models import PullRequestInfo
from ._app import console


@dataclass(frozen=True)
class TitleFilter:
    """Exact and substring title matches for a bulk merge run."""

    exact: tuple[str, ...]
    contains: tuple[str, ...]

    def matches(self, title: str) -> bool:
        """Whether the trimmed title matches either filter kind."""
        trimmed = title.strip()
        return trimmed in self.exact or any(value in trimmed for value in self.contains)

    def describe(self) -> str:
        """Describe the configured filters for the run summary."""
        parts: list[str] = []
        if self.exact:
            parts.append(f"title(s): {', '.join(repr(title) for title in self.exact)}")
        if self.contains:
            parts.append(
                f"title containing: {', '.join(repr(value) for value in self.contains)}"
            )
        return "; ".join(parts)


def _filter_title_scoped_prs(
    title_filter: TitleFilter | None,
    prs: list[PullRequestInfo],
) -> list[PullRequestInfo]:
    """Keep only PRs matching the requested exact or substring title filter."""
    if title_filter is None:
        return prs

    matching = [pr for pr in prs if title_filter.matches(pr.title)]
    console.print(
        f"🎯 {len(matching)} of {len(prs)} enumerated open PRs match "
        f"{title_filter.describe()}",
        markup=False,
    )
    return matching
