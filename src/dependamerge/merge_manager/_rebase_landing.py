# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""
Waiting for a rebase this run requested to land.

Step 5 asks dependabot to rebase and moves on; dependabot force-pushes a
minute or so later.  Until it does, every reading of the pull request
describes the head being replaced.  That head can read ``clean``, or
mergeable ``unstable``, before the rebase lands, and the check wait
would end on it, so Step 6 would merge the head dependabot is about to
replace, racing the force-push.  This wait runs first and ends only
when GitHub has read the new head, the pull request closes, or the
deadline it shares with the check wait passes.  A rebase that has not
landed by then ends the pull request's processing: nothing it read
describes the head that will be merged.  So does one whose starting
head Step 5 could not read: the snapshot's head stood in, and a push
from before the request would pass for the rebase landing.

A local rebase can push the commit the pull request already had, so no
head change is coming.  GitHub may still be computing that head's
mergeability, and the check wait would end on the first such reading,
so this wait then holds only until the state is computed.
"""

from __future__ import annotations

import asyncio
from typing import Any

from ..models import PullRequestInfo
from ._single_pr_context import _MergeFlow
from ._types import MergeResult, MergeStatus
from ._wait import _UNREAD_STATES, _AutoMergeWaitMixin


def rebase_settled(refreshed: dict[str, Any], from_head: str | None) -> bool:
    """Whether a live reading shows the PR off *from_head*, the new head read.

    Judged from the reading alone, never from *pr_info*: the snapshot can
    trail the live head Step 5 measured from, so its head can differ from
    *from_head* with no rebase landed.  The reading must name its head
    and carry a state GitHub has computed for it.  With no *from_head*,
    the rebase moved nothing, and only the reading is awaited.
    """
    head = (refreshed.get("head") or {}).get("sha")
    if not head or (from_head is not None and head == from_head):
        return False
    return refreshed.get("mergeable_state") not in _UNREAD_STATES


class _RebaseLandingMixin(_AutoMergeWaitMixin):
    """Holding the check wait until a requested rebase moves the head."""

    async def _await_rebase_landing(
        self,
        pr_info: PullRequestInfo,
        owner: str,
        repo: str,
        *,
        from_head: str | None,
        deadline: float,
    ) -> tuple[bool, bool, bool]:
        """Poll until the rebase settles, the PR closes, or *deadline* passes.

        Settled means :func:`rebase_settled` on a reading polled here: a
        head other than *from_head*, with a mergeable state GitHub has
        computed for it, or that state alone when *from_head* is None.
        What *pr_info* held before the wait never settles it, so at least
        one poll is made.  An open reading that names no head leaves the
        state alone.
        Returns ``(closed, merged, landed)``: the first two as
        :meth:`_wait_for_auto_merge` does, and *landed* when the last
        reading polled here that named a head named one other than
        *from_head*, or when no head change is awaited (*from_head*
        None).  A later reading back on *from_head* clears it.  Failed
        polls and a deadline that passes before any poll leave it False,
        whatever *pr_info* names.  Each reading is folded into *pr_info* as the check wait
        does, so a draft or a confirmed PR's moved head raises here too.
        Under ``--max-wait 0`` nothing is waited for.  The wait runs
        outside the dispatch lock, so it parks this worker's slot as the
        check wait does.
        """
        # Resolved through the package at call time, so a test rebinding
        # ``parked`` on the package is observed.
        from dependamerge import merge_manager as _mm

        if self._github_client is None or self._no_wait:
            return False, False, False
        pr_key = f"{owner}/{repo}#{pr_info.number}"
        loop = asyncio.get_running_loop()
        async with self._waiting_lock:
            self._waiting_prs[pr_key] = deadline
        try:
            async with _mm.parked():
                settled = False
                landed = from_head is None
                first_poll = True
                while not settled and loop.time() < deadline:
                    interval = self._merge_recheck_interval
                    if first_poll:
                        interval = min(interval, _mm.MERGE_WAIT_FIRST_POLL_SECONDS)
                        first_poll = False
                    remaining = max(0.0, deadline - loop.time())
                    await asyncio.sleep(min(interval, remaining))
                    try:
                        refreshed = await self._read_wait_state(
                            pr_info, owner, repo, require_head=True
                        )
                    except Exception as exc:
                        self.log.debug(
                            "Failed to refresh PR state while waiting for the "
                            "rebase of %s: %s",
                            pr_key,
                            exc,
                        )
                        continue
                    if not isinstance(refreshed, dict):
                        continue
                    if self._apply_wait_refresh(pr_info, refreshed):
                        return True, bool(refreshed.get("merged", False)), landed
                    head = (refreshed.get("head") or {}).get("sha")
                    # The newest reading naming a head decides: one back on
                    # the baseline undoes an earlier move.
                    if head and from_head is not None:
                        landed = head != from_head
                    settled = rebase_settled(refreshed, from_head)
        finally:
            async with self._waiting_lock:
                self._waiting_prs.pop(pr_key, None)
        return False, False, landed

    def _rebase_not_landed(
        self, flow: _MergeFlow, *, unconfirmed: bool = False, returned: bool = False
    ) -> MergeResult:
        """End a PR whose requested rebase did not land within the wait.

        Its head is still the one Step 5 asked dependabot to replace, so
        a direct merge would land the stale commit.  With *unconfirmed*,
        Step 5 could not read the head it rebased from, so a head that
        moved may be a push from before the request rather than the
        rebase, and the same holds.  With *returned*, Step 5.5 saw the
        rebase land but Step 6 then read the replaced head again.
        Auto-merge, when armed, is left to finish the job once the
        rebase arrives.
        """
        pr_info = flow.pr_info
        result = flow.result
        head = (pr_info.head_sha or "unknown")[:7]
        if unconfirmed:
            detail = f"requested rebase not confirmed (head now {head})"
            error = (
                f"head before the requested rebase could not be read, so "
                f"{head} may predate it; re-run once the rebase has landed"
            )
            tag = "requested rebase not confirmed"
        elif returned:
            head = (flow.rebase_from_head or head)[:7]
            detail = f"head returned to {head}, which the requested rebase replaced"
            error = f"{detail}; re-run once the rebase holds"
            tag = "requested rebase not landed"
        else:
            # The baseline was read live; the snapshot can trail it when
            # no poll succeeded.
            head = (flow.rebase_from_head or head)[:7]
            detail = f"requested rebase of {head} not landed"
            error = (
                f"requested rebase did not land before the wait ended "
                f"(head still {head}); re-run once it has"
            )
            tag = "requested rebase not landed"
        if flow.pr_key in self._auto_merge_enabled:
            result.status = MergeStatus.AUTO_MERGE_PENDING
            result.error = f"auto-merge pending: {detail}"
            self._pr_status(
                f"⏳ Waiting: {pr_info.html_url} [{tag}]",
                level="debug",
            )
            return result
        result.status = MergeStatus.FAILED
        result.error = error
        self._pr_status(
            f"❌ Failed: {pr_info.html_url} [{tag}]",
            level="error",
        )
        return result
