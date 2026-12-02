# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2025 The Linux Foundation
"""Owner and repository enumeration, plus the open-PR page fetches."""

# pyright: reportUninitializedInstanceVariable=false

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Any

from ..github_async import GraphQLError
from ..github_graphql import REPO_OPEN_PRS_PAGE
from ._base import _GitHubServiceBase
from ._constants import DEFAULT_PRS_PAGE_SIZE
from ._scan_lists import ScanLists


def _listed_without_open_prs(repo: Mapping[str, Any]) -> bool:
    """Whether the listing says ``repo`` has no open pull request.

    Only a readable count of zero says so: a node without the count, or
    with one that is not an integer, is read as before.  The count is a
    snapshot taken with the listing, so a pull request opened between
    the listing and the scan of its repository is not seen.
    """
    connection = repo.get("pullRequests")
    if not isinstance(connection, Mapping):
        return False
    count = connection.get("totalCount")
    return type(count) is int and count == 0


def _only_count_errors(error: GraphQLError, root_key: str) -> bool:
    """Whether every error in ``error`` sits in a node's open PR count.

    Such an error nulls only the nodes it names, so the page is worth
    asking for again without counts.  Any other error, rate limits
    included, is not.
    """
    prefix = [root_key, "repositories", "nodes"]
    return bool(error.errors) and all(
        isinstance(item, dict)
        and item.get("type") != "RATE_LIMITED"
        and isinstance(path := item.get("path"), list)
        and len(path) >= 5
        and path[:3] == prefix
        and type(path[3]) is int
        and path[4] == "pullRequests"
        for item in error.errors
    )


class _RepositoriesMixin(_GitHubServiceBase):
    """Repository enumeration and open-PR paging for ``GitHubService``."""

    async def _iter_org_repositories(self, org: str) -> AsyncIterator[dict[str, Any]]:
        """Iterate an owner's non-archived repositories (forks included).

        Despite the historical name, this works for both organizations
        and personal user accounts: the correct GraphQL root
        (``organization`` vs ``user``) is resolved once at runtime via
        :meth:`_resolve_owner_root`, so org-wide *read* operations
        (``status``, ``blocked``, and ``close``'s similar-PR scan) no
        longer fail with a ``NOT_FOUND`` error when handed a user
        account.  This mirrors the owner-aware enumeration the merge
        path already uses via :meth:`_iter_owner_repositories`.

        Unlike :meth:`_iter_owner_repositories`, fork repositories are
        *not* skipped here: the read-only reporting commands want a
        complete picture of every repository the owner has, whereas the
        bulk-merge path deliberately excludes forks.  The progress total
        is published from the first page's ``totalCount``, which counts
        the owner's non-archived repositories, forks included: exactly
        the repositories this iterator yields.
        """
        async for repo in self._iter_owner_repositories(org, skip_forks=False):
            yield repo

    async def _iter_org_repositories_with_open_prs(
        self, org: str
    ) -> AsyncIterator[dict[str, Any]]:
        """
        Iterate organization repositories only; PRs are fetched per repository.

        This reduces per-query node pressure. Consumers should fetch PR pages
        using _fetch_repo_prs_first_page and _iter_repo_open_prs_pages.
        """
        async for repo in self._iter_org_repositories(org):
            yield repo

    async def _resolve_owner_root(self, owner: str) -> tuple[str, str]:
        """Resolve whether ``owner`` is an organization or a user account.

        One inexpensive profile query answers, and brings the owner's
        bot policy file with it (see :meth:`_read_owner_profile`), so
        the first page of repositories is fetched only once, to list
        them.  An owner that does not resolve raises
        ``TargetNotFoundError``.  The verdict is cached so repeated
        pagination pages do not re-probe.

        Returns:
            A ``(root_key, query)`` tuple where ``root_key`` is the
            top-level GraphQL field (``"organization"`` or ``"user"``)
            and ``query`` is the matching query document.
        """
        if owner not in self._owner_root_cache:
            await self._read_owner_profile(owner)
        return self._owner_root_cache[owner]

    async def _iter_owner_repositories(
        self, owner: str, *, skip_forks: bool = True
    ) -> AsyncIterator[dict[str, Any]]:
        """Iterate an owner's non-archived repositories.

        Works for both organizations and personal user accounts: the
        correct GraphQL root is resolved once via
        :meth:`_resolve_owner_root` and reused for every page.
        User-account enumeration pins GitHub's ``ownerAffiliations`` to
        ``OWNER`` so collaborator repositories owned by someone else are
        not swept into owner-wide operations.

        Archived repositories are never yielded: the listing query asks
        GitHub to leave them out, and a node that still reports itself
        archived is skipped here as well.  Fork repositories are
        skipped by default (``skip_forks=True``): owner-wide bulk merges
        target the owner's own automation PRs, not PRs on mirrored
        forks.  Read-only reporting paths pass ``skip_forks=False`` to
        include forks for a complete picture.  The progress total is
        published from the first page's ``totalCount``, which counts
        every non-archived repository of the owner, forks included.
        With ``skip_forks=True`` it therefore still counts the forks
        this iterator skips, so the percentage can finish below 100%
        for an owner that has forks.

        A page GitHub cannot count open pull requests in, whose every
        error sits in a node's count, is asked for again without counts,
        so its repositories are read rather than lost with the listing.
        """
        root_key, query = await self._resolve_owner_root(owner)
        cursor: str | None = None
        total_set = False
        while True:
            variables: dict[str, Any] = {"org": owner, "reposCursor": cursor}
            try:
                data = await self._api.graphql(query, variables)
            except GraphQLError as error:
                if not _only_count_errors(error, root_key):
                    raise
                # Read every repository on this page, as before the count.
                variables["withCounts"] = False
                data = await self._api.graphql(query, variables)
            root = (data or {}).get(root_key) or {}
            repos = root.get("repositories") or {}

            if not total_set:
                total_count = repos.get("totalCount")
                if total_count is not None and self._progress:
                    self._progress.update_total_repositories(total_count)
                total_set = True

            nodes: list[dict[str, Any]] = repos.get("nodes", []) or []
            for repo in nodes:
                # The query leaves archived repositories out; never scan
                # one that is listed regardless.
                if repo.get("isArchived"):
                    continue
                if skip_forks and repo.get("isFork"):
                    continue
                yield repo

            page_info = repos.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info.get("endCursor")

    def _open_prs_page_variables(
        self,
        owner: str,
        name: str,
        cursor: str | None,
        *,
        with_policy: bool,
        lists: ScanLists,
    ) -> dict[str, Any]:
        """Variables for one ``REPO_OPEN_PRS_PAGE`` request.

        The pull request page size halves while rate limited; the nested
        list sizes are fixed, so rate limiting never changes a result.
        ``with_policy`` also asks for the repository's bot policy file,
        which only the first page needs, and ``lists`` selects the nested
        lists the scan reads.
        """
        prs_size = DEFAULT_PRS_PAGE_SIZE
        if getattr(self, "_rate_limited", False):
            prs_size = max(10, prs_size // 2)
        return {
            "owner": owner,
            "name": name,
            "prsCursor": cursor,
            "prsPageSize": prs_size,
            "withPolicy": with_policy,
            **lists.variables(),
        }

    async def _iter_repo_open_prs_pages(
        self, owner: str, name: str, cursor: str | None, *, lists: ScanLists
    ) -> AsyncIterator[dict[str, Any]]:
        """
        Iterate additional pages of open PRs for a specific repository.
        """
        prs_cursor = cursor
        while prs_cursor:
            variables = self._open_prs_page_variables(
                owner, name, prs_cursor, with_policy=False, lists=lists
            )
            async with self._page_semaphore:
                data = await self._api.graphql(REPO_OPEN_PRS_PAGE, variables)
            repo = (data or {}).get("repository") or {}
            prs = repo.get("pullRequests") or {}
            nodes: list[dict[str, Any]] = prs.get("nodes", []) or []
            for pr in nodes:
                yield pr

            page_info = prs.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            prs_cursor = page_info.get("endCursor")

    async def _fetch_repo_prs_first_page(
        self, owner: str, name: str, *, lists: ScanLists
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """
        Fetch the first page of open PRs for a repository using GraphQL.
        Returns a tuple of (nodes, pageInfo).

        ``lists`` selects the nested lists each node carries.  The
        repository's bot policy file comes with it when the service
        reads policy, and is kept for ``policy_files``.
        """
        variables = self._open_prs_page_variables(
            owner, name, None, with_policy=self._read_policies, lists=lists
        )
        async with self._page_semaphore:
            data = await self._api.graphql(REPO_OPEN_PRS_PAGE, variables)
        repo = (data or {}).get("repository") or {}
        self._record_repository_policy(f"{owner}/{name}", repo)
        prs = repo.get("pullRequests") or {}
        nodes: list[dict[str, Any]] = prs.get("nodes", []) or []
        page_info: dict[str, Any] = prs.get("pageInfo") or {}
        return nodes, page_info
