# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""
The core single-PR merge sequence.

``_merge_single_pr_impl`` is the spine of the whole tool: it takes a
single pull request from 'not yet looked at' to a terminal
``MergeResult``, delegating each specialised step to the other
mixins.  What lives here is the shape of the sequence --- the gates in
order, the two waits, the merge, and the two error classifiers --- with
each step's substance in a ``_single_pr_*`` sibling:

``_single_pr_context``
    The ``_MergeFlow`` scratchpad every step reads and writes.
``_single_pr_gates``
    Steps 0 to 4: Gerrit mirroring, PR state, mergeability, blocking
    reviews, pre-commit.ci repair, merge requirements, Copilot.
``_single_pr_rebase``
    Step 5: whether the branch must be refreshed, and doing it.
``_single_pr_wait``
    Step 5.5: arming auto-merge and waiting for required checks.
``_single_pr_merge``
    Step 6: the merge dispatch, or deferral to auto-merge.
``_single_pr_outcome`` / ``_single_pr_recreate``
    Classifying the result, including the dependabot recreate path.
"""

# pyright: reportUninitializedInstanceVariable=false

from __future__ import annotations

import logging
import time

from ..bot_identity import is_automation_author
from ..bot_policy import BotPolicy
from ..github_async import (
    GitHubServerError,
    RateLimitError,
    SecondaryRateLimitError,
    _is_primary_rate_limited,
    _is_secondary_rate_limited,
    github_error_detail,
)
from ..github_async import PermissionError as GitHubPermissionError
from ..merge_signals import (
    ConfirmedHeadSignal,
    DraftPullRequestError,
    DraftStateUnknownError,
    PullRequestStopSignal,
    ReplacedHeadSignal,
    ReviewsUnreadableError,
)
from ..models import PullRequestInfo
from ._base import _MergeManagerBase
from ._head_pin import (
    HEAD_CHANGED_DURING_MERGE,
    ApprovalHeadMovedError,
    check_confirmed_pr,
)
from ._single_pr_context import _MergeFlow
from ._single_pr_gates import _SinglePrGatesMixin
from ._single_pr_merge import _SinglePrMergeMixin
from ._single_pr_rebase import _SinglePrRebaseMixin
from ._single_pr_wait import _SinglePrWaitMixin
from ._types import MergeResult, MergeStatus


class _SinglePullRequestMixin(
    _SinglePrGatesMixin,
    _SinglePrRebaseMixin,
    _SinglePrWaitMixin,
    _SinglePrMergeMixin,
    _MergeManagerBase,
):
    """The end-to-end merge of one pull request."""

    # Established by ``_LifecycleMixin.__init__``; only read here.
    _permission_failure_reasons: dict[str, str]
    _preflight_repository: str | None
    # Which GitHub Apps this run may act on.  Callers decide scope before
    # handing PRs over; checking again on entry means a PR reaching the
    # manager by another route cannot widen it.  Without a policy, only
    # the built-in Apps qualify.
    bot_policy: BotPolicy

    async def _merge_single_pr_impl(self, pr_info: PullRequestInfo) -> MergeResult:
        """
        Merge a single pull request with retry logic.

        Args:
            pr_info: Pull request information

        Returns:
            MergeResult with operation status and details
        """
        start_time = time.time()
        repo_owner, repo_name = pr_info.repository_full_name.split("/", 1)

        # Fast-fail when a previous PR in this batch was refused with a
        # genuine 401 or 403 in the same repository.  Attempting the
        # GitHub API calls again would only produce another refusal and
        # another copy of the token-guidance block.  Report the skip
        # cleanly (single ❌ line, no traceback) and move on.
        if pr_info.repository_full_name in self._permission_failed_repos:
            return self._permission_fast_fail(pr_info, start_time)

        # Scope is the caller's decision, but a PR can reach the manager
        # by more than one route; one whose App author the run's bot
        # policy does not admit is never acted on, whatever brought it,
        # and nor is any PR in a repository whose own policy is invalid.
        problem = self.bot_policy.repository_error(pr_info.repository_full_name)
        if problem is not None:
            return self._entry_skip(
                pr_info,
                f"the repository's bot policy is invalid ({problem})",
                start_time,
            )
        if is_automation_author(pr_info.author):
            scope = self.bot_policy.decide(pr_info.author, pr_info.repository_full_name)
            if not scope.in_scope:
                return self._entry_skip(
                    pr_info,
                    f"{pr_info.author} is not in this run's scope ({scope.reason})",
                    start_time,
                )
        # A draft cannot merge until its author marks it ready, so every
        # attempt would only produce a refusal.
        if pr_info.is_draft:
            return self._entry_skip(pr_info, "draft PR", start_time)

        # Early determination of merge method based on repository settings
        merge_method = await self._get_merge_method_for_repo(repo_owner, repo_name)

        # Store the determined merge method for this PR
        self._pr_merge_methods[f"{repo_owner}/{repo_name}"] = merge_method

        result = MergeResult(pr_info=pr_info, status=MergeStatus.PENDING)
        flow = _MergeFlow(
            pr_info=pr_info,
            repo_owner=repo_owner,
            repo_name=repo_name,
            result=result,
        )
        outcome = result

        try:
            outcome = await self._run_merge_sequence(flow)
        except DraftPullRequestError as signal:
            # Marked not ready since the scan: neither approved nor merged.
            stopped = self._stopped_pr(result, signal)
            result.status = MergeStatus.SKIPPED
            result.error = "draft PR"
            self._pr_status(
                f"⏭️ Skipped: {stopped.html_url} [now a draft PR]", level="warning"
            )
        except ConfirmedHeadSignal as signal:
            # Confirmed at one commit; the head is, or will be, another.
            stopped = self._stopped_pr(result, signal)
            result.status = MergeStatus.SKIPPED
            result.error = signal.reason
            self._pr_status(
                f"⏭️ Skipped: {stopped.html_url} [{signal.reason}]", level="warning"
            )
        except DraftStateUnknownError as signal:
            # Not approved without knowing it is no draft; a re-run retries.
            stopped = self._stopped_pr(result, signal)
            result.status = MergeStatus.FAILED
            result.error = "could not confirm the PR is not a draft; not approved"
            self._pr_status(
                f"❌ Failed: {stopped.html_url} [{result.error}]", level="error"
            )
        except ReviewsUnreadableError as signal:
            # Our own approval may sit among the reviews not read.
            stopped = self._stopped_pr(result, signal)
            result.status = MergeStatus.SKIPPED
            result.error = "reviews could not all be read; not approved"
            self._pr_status(
                f"⚠️ Skipped: {stopped.html_url} [{result.error}]", level="warning"
            )
        except ApprovalHeadMovedError:
            # GitHub judging the head, so a later reading can settle it.
            result.status = MergeStatus.FAILED
            result.merge_refused = True
            result.error = HEAD_CHANGED_DURING_MERGE
            self._pr_status(
                f"❌ Failed: {result.pr_info.html_url} [{result.error}]",
                level="error",
            )
        except GitHubPermissionError as e:
            self._report_permission_error(flow, e)
        except GitHubServerError as e:
            # GitHub did not answer; a re-run may well merge it, which
            # the confirmation step's re-read can tell.  A replacement's
            # approval names the replacement, as a stop signal does.
            if e.pull_request is not None:
                result.pr_info = e.pull_request
            result.status = MergeStatus.FAILED
            result.error = str(e)
            result.server_error = str(e)
            self._pr_status(
                f"❌ Failed: {result.pr_info.html_url} [{result.error}]",
                level="error",
            )
        except Exception as e:
            self._report_processing_error(flow, e)
        finally:
            result.duration = time.time() - start_time
            # Clean up recently-approved tracking to avoid unbounded growth
            pr_key = f"{repo_owner}/{repo_name}#{pr_info.number}"
            self._recently_approved.discard(pr_key)

        return outcome

    async def _run_merge_sequence(self, flow: _MergeFlow) -> MergeResult:
        """Run every step in order, stopping at the first terminal one."""
        early = await self._gate_github2gerrit(flow)
        if early is not None:
            return early
        early = await self._gate_pr_still_open(flow)
        if early is not None:
            return early
        await check_confirmed_pr(self, flow.pr_info, flow.repo_owner, flow.repo_name)
        early = await self._gate_mergeable_state(flow)
        if early is not None:
            return early

        await self._repair_blocked_pr(flow)

        early = await self._gate_merge_requirements(flow)
        if early is not None:
            return early
        early = await self._gate_copilot_reviews(flow)
        if early is not None:
            return early

        await self._analyze_blocked_state(flow)

        flow.needs_rebase = await self._pr_needs_rebase(flow)
        if flow.needs_rebase:
            early = await self._run_step5_rebase(flow)
            if early is not None:
                return early

        flow.already_rebased = flow.pr_key in self._rebased_prs
        flow.should_wait = self._should_wait_for_checks(flow)
        if flow.should_wait:
            early = await self._wait_for_checks(flow)
            if early is not None:
                return early

        try:
            early = await self._perform_merge(flow)
        except ReplacedHeadSignal:
            # Step 6 read the commit the landed rebase replaced again.
            return self._rebase_not_landed(flow, returned=True)
        if early is not None:
            return early
        return flow.result

    @staticmethod
    def _stopped_pr(
        result: MergeResult, signal: PullRequestStopSignal
    ) -> PullRequestInfo:
        """The PR a stop signal ended, recorded as the one ``result`` is about.

        The PR the merge began with, unless the signal names another:
        dependabot's replacement, raised while arming it.  The original
        is closed by then, so a failure confirmed against it would read
        as closed, with nothing to follow up.
        """
        if signal.pull_request is not None:
            result.pr_info = signal.pull_request
        return result.pr_info

    def _entry_skip(
        self, pr_info: PullRequestInfo, reason: str, start_time: float
    ) -> MergeResult:
        """Skip a PR the run must not act on, before any API call."""
        result = MergeResult(pr_info=pr_info, status=MergeStatus.SKIPPED)
        result.error = reason
        self._pr_status(
            f"⏭️ Skipped: {pr_info.html_url} [{reason}]",
            level="warning",
        )
        result.duration = time.time() - start_time
        return result

    def _permission_fast_fail(
        self, pr_info: PullRequestInfo, start_time: float
    ) -> MergeResult:
        """Skip a PR whose repository already refused an earlier one."""
        repository = pr_info.repository_full_name
        refusal = self._permission_failure_reasons.get(repository)
        result = MergeResult(pr_info=pr_info, status=MergeStatus.FAILED)
        if refusal:
            result.error = (
                f"skipped: an earlier PR in {repository} was refused with {refusal}"
            )
            status_reason = f"skipped: earlier {refusal} in this repository"
        else:
            result.error = f"skipped: an earlier PR in {repository} was refused"
            status_reason = "skipped: earlier refusal in this repository"
        self._pr_status(
            f"❌ Failed: {pr_info.html_url} [{status_reason}]",
            level="error",
        )
        result.duration = time.time() - start_time
        return result

    @staticmethod
    def _skips_repository(e: GitHubPermissionError) -> bool:
        """Whether ``e`` shows the token cannot act on the repository at all.

        Only a 401 or 403 does.  A rate-limit 403 is GitHub pacing the
        client, which the transport handles; anything else (a refused
        approval, say) concerns one pull request, not its siblings.
        """
        if e.status_code not in (401, 403):
            return False
        cause = e.__cause__
        if isinstance(cause, RateLimitError | SecondaryRateLimitError):
            return False
        detail = github_error_detail(cause) if cause is not None else ""
        return not (
            _is_secondary_rate_limited(detail) or _is_primary_rate_limited(detail)
        )

    def _report_permission_error(
        self, flow: _MergeFlow, e: GitHubPermissionError
    ) -> None:
        """Handle permission errors with detailed guidance.

        A genuine 401 or 403 fires for every PR in the repository.  Record
        the repo so subsequent PRs in the batch short-circuit via the
        fast-fail check at the top of ``_merge_single_pr_impl``, and emit
        the verbose guidance block only the first time.  Any other
        refusal fails this PR alone; its siblings are attempted normally.
        """
        # The result's PR: dependabot's replacement, when acting on it
        # raised.  Both live in the same repository.
        pr_info = flow.result.pr_info
        repository = pr_info.repository_full_name
        result = flow.result
        result.status = MergeStatus.FAILED
        result.error = str(e)

        first_failure_for_repo = repository not in self._permission_failed_repos
        skips_repository = self._skips_repository(e)
        if skips_repository:
            self._permission_failed_repos.add(repository)
            self._permission_failure_reasons.setdefault(
                repository, f"HTTP {e.status_code} ({e.operation})"
            )

        operation_desc = e.operation.replace("_", " ")
        self._pr_status(
            f"❌ Failed: {pr_info.html_url} [permission denied: {operation_desc}]",
            level="error",
        )

        if not first_failure_for_repo:
            # Already printed the full guidance for this repo;
            # do not repeat it for every remaining PR.
            return

        # Provide token-specific guidance (printed once per repo)
        self._console.print("\n💡 Token Permission Issue:")
        self._console.print(f"   Problem: {e}")

        preflight = self._preflight_repository
        if skips_repository and preflight:
            # The pre-flight check probes one repository.  A refusal
            # elsewhere means this repository's access or rules differ,
            # so pointing at the token's scopes would mislead.
            self._console.print(
                f"\n   The pre-flight check passed against {preflight}, so "
                "the token's scopes are not the likely cause. Check the "
                f"token's access to {repository} and that repository's "
                "rulesets and settings."
            )

        if e.token_type_guidance:
            self._console.print("\n   For Classic Tokens:")
            self._console.print(
                f"   • {e.token_type_guidance.get('classic', 'Check token scopes')}"
            )
            self._console.print("\n   For Fine-Grained Tokens:")
            self._console.print(
                f"   • {e.token_type_guidance.get('fine_grained', 'Check token permissions')}"
            )
            if "fix" in e.token_type_guidance:
                self._console.print("\n   Quick Fix:")
                self._console.print(f"   • {e.token_type_guidance['fix']}")

        self._console.print()

    def _report_processing_error(self, flow: _MergeFlow, e: Exception) -> None:
        """Provide clean single-line error messages for other errors.

        The stack trace is attached only when the logger is in DEBUG mode
        (i.e. the user passed ``--verbose``).  In the default WARNING
        setup the trace would otherwise be printed to stderr for every
        failure, swamping a repo-scoped batch run with several hundred
        lines of noise per PR when the underlying cause is something
        uniform (e.g. token without the required scope) that a single
        clean line already conveys.
        """
        pr_info = flow.result.pr_info
        flow.result.status = MergeStatus.FAILED
        flow.result.error = str(e)

        self.log.error(
            "Failed to process PR %s: %s",
            pr_info.html_url,
            e,
            exc_info=self.log.isEnabledFor(logging.DEBUG),
        )
        self._pr_status(
            f"❌ Failed: {pr_info.html_url} [processing error: {e}]",
            level="error",
        )
