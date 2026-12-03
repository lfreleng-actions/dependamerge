# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""
Step 5: refresh a stale branch, but only when GitHub insists.

Rebases are expensive: they restart every required CI check (minutes
of wall-clock time per PR), and same-repo batches compound the cost
because every sibling merge moves the base again.  So Step 5 rebases
**only when GitHub actually requires it**:

- ``behind`` alone is NOT enough.  GitHub happily merges a
  behind-but-green PR unless the branch's protection enforces the
  *strict* status-check policy ("require branches to be up to date
  before merging"), so we probe that policy (cached per repo/branch)
  and otherwise send the PR straight to the merge attempt.  Should a
  merge still be rejected for staleness, the reactive path in
  ``_handle_merge_failure`` recovers.
- ``blocked`` masks ``behind`` (``mergeable_state`` is a single
  value).  A required check that *failed* on a head demonstrably
  behind base was judged against pre-rebase content --- e.g. an
  org-required workflow audit that the base branch has since fixed
  --- and only a rebase re-runs it against the current base.  Pending
  checks are excluded: they resolve on their own, no rebase required.

The rebase itself is dispatched to the dedicated ``rebase`` module so
the macro-vs-local-vs-REST decision tree, the local-git workflow, and
the post-rebase polling loop all live in one place where they can be
tested in isolation.
"""

from __future__ import annotations

import asyncio

from .. import rebase
from ..bot_identity import is_dependabot
from ._base import _MergeManagerBase
from ._head_pin import stop_after_head_move
from ._single_pr_context import _MergeFlow
from ._types import MergeResult, MergeStatus


class _SinglePrRebaseMixin(_MergeManagerBase):
    """The Step 5 staleness probe and its dispatch to ``rebase``."""

    async def _pr_needs_rebase(self, flow: _MergeFlow) -> bool:
        """Whether GitHub requires this PR's branch refreshed first."""
        pr_info = flow.pr_info
        if not (
            self.fix_out_of_date
            and not self.preview_mode
            and self._github_client is not None
        ):
            return False

        if pr_info.mergeable_state == "behind":
            return await self._behind_pr_requires_rebase(
                pr_info, flow.repo_owner, flow.repo_name
            )
        if pr_info.mergeable_state == "blocked" and flow.blocked_analysis_ok:
            return await self._blocked_pr_needs_rebase(
                pr_info, flow.repo_owner, flow.repo_name, flow.blocked_reason
            )
        return False

    async def _run_step5_rebase(self, flow: _MergeFlow) -> MergeResult | None:
        """Rebase the PR, returning a terminal result on failure.

        Raises:
            ConfirmedHeadSignal: When the rebase moves the head of a PR
                confirmed at its current commit; it is counted first.
        """

        def record_rebase() -> None:
            self._record_rebase()
            stop_after_head_move(self, flow.pr_info, "rebase")

        rebase_ctx = rebase.RebaseContext(
            github_client=self._github_client,
            token=self.token,
            host=self.host,
            rebase_local=self.rebase_local,
            preview_mode=self.preview_mode,
            merge_recheck_interval=self._merge_recheck_interval,
            merge_poll_max_attempts=self._merge_poll_max_attempts,
            log=self.log,
            console=self._console,
            rebased_prs=self._rebased_prs,
            enable_auto_merge=self._enable_auto_merge_with_approval,
            track_pr_state=self._track_pr_state,
            record_rebase=record_rebase,
            request_dependabot_rebase=self._request_dependabot_rebase,
            suppressed_rebases=self._rebase_suppressed,
        )
        scanned_head = flow.pr_info.head_sha
        announced = is_dependabot(flow.pr_info.author) and self._dependabot_is_rebasing(
            flow.pr_info.body
        )
        head_before, baseline_read, live_body = await self._rebase_baseline(
            flow, with_body=announced
        )
        outcome = await rebase.perform_step5_rebase(
            ctx=rebase_ctx,
            pr_info=flow.pr_info,
            owner=flow.repo_owner,
            repo=flow.repo_name,
        )
        if outcome.failed:
            flow.result.status = MergeStatus.FAILED
            flow.result.error = outcome.error_message
            return flow.result
        flow.rebase_requested = outcome.rebase_requested
        # A local rebase that pushed the commit the PR already had moves
        # nothing, so there is no landing to wait for, only the checks.
        moves_head = outcome.rebased_head is None or outcome.rebased_head != head_before
        if (
            announced
            and baseline_read
            and outcome.rebased_head is None
            and self._announced_rebase_over(scanned_head, head_before, live_body)
        ):
            # The scanned notice, not a new request, said a rebase was
            # under way, and the live reading shows it already over.
            moves_head = False
        awaits_landing = outcome.rebase_requested and moves_head
        flow.rebase_from_head = head_before if awaits_landing else None
        flow.rebase_baseline_unverified = awaits_landing and not baseline_read
        return None

    def _announced_rebase_over(
        self, scanned_head: str | None, live_head: str | None, live_body: object
    ) -> bool:
        """Whether a rebase dependabot's scanned notice announced is over.

        Step 5 posts nothing when the scanned body says dependabot is
        rebasing, so no further head change is due once the rebase has
        pushed.  If it pushed after the scan, the live head Step 5 reads
        is already the rebased one, and waiting for the PR to leave it
        would burn the whole timeout on a head that may be clean.  The
        rebase is over when the live head differs from the scanned one,
        or when the live reading carries a body without the notice.
        """
        if scanned_head and live_head and live_head != scanned_head:
            return True
        return isinstance(live_body, str) and not self._dependabot_is_rebasing(
            live_body
        )

    async def _rebase_baseline(
        self, flow: _MergeFlow, *, with_body: bool = False
    ) -> tuple[str | None, bool, object]:
        """The live head a rebase requested now would move the PR off.

        The snapshot can trail the PR: a push after the scan leaves it
        naming an older head, and Step 5's approval then records the live
        one.  Measured from the snapshot, the landing wait would take that
        live head for the rebased one and let Step 6 merge it before the
        rebase lands.  The snapshot's head stands in when the live one
        cannot be read, and the second value, False then, says so.  The
        third is the live reading's body, None when it carries none.  With
        *with_body* the PR is read over REST, which carries the body; the
        batched poller does not, and earlier gates refresh the snapshot's
        head from it, so only the body is sure to show a rebase is over.
        """
        pr_info = flow.pr_info
        data: object
        try:
            if with_body and self._github_client is not None:
                data = await self._github_client.get(
                    f"/repos/{flow.repo_owner}/{flow.repo_name}/pulls/{pr_info.number}"
                )
            else:
                data = await self._fetch_pr_state(
                    flow.repo_owner, flow.repo_name, pr_info.number
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log.debug(
                "Could not read the live head of %s before rebasing: %s",
                flow.pr_key,
                exc,
            )
            data = None
        head = data.get("head") if isinstance(data, dict) else None
        sha = head.get("sha") if isinstance(head, dict) else None
        body = data.get("body") if isinstance(data, dict) else None
        if isinstance(sha, str) and sha:
            return sha, True, body
        return pr_info.head_sha or None, False, None
