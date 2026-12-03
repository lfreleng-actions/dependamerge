# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Step 5.5 waits for an asynchronous rebase this run requested.

The block reason is read before Step 5.  When that reason is a failing
check on the old head, it will not clear on its own, so the wait used
to be skipped and the merge was refused moments after the rebase was
asked for.  The rebase is what clears it, so the wait now bridges it.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dependamerge import rebase as rebase_module
from dependamerge.github_async._reviews import IssueComments
from dependamerge.merge_manager import AsyncMergeManager, MergeResult, MergeStatus
from dependamerge.merge_manager._head_pin import merge_head
from dependamerge.merge_manager._single_pr_context import _MergeFlow
from dependamerge.merge_signals import ReplacedHeadSignal
from dependamerge.models import PullRequestInfo
from tests.conftest import make_merge_manager

OLD_HEAD = "0123456789abcdef0123456789abcdef01234567"
NEW_HEAD = "fedcba9876543210fedcba9876543210fedcba98"
LIVE_HEAD = "5555555555555555555555555555555555555555"
FAILING = "required status check: pre-commit.ci - pr failed"
NOTICE = "Dependabot is rebasing this PR"


def _pr() -> PullRequestInfo:
    return PullRequestInfo(
        number=11,
        title="Chore: Bump foo from 1 to 2",
        body="bump",
        author="dependabot[bot]",
        head_sha=OLD_HEAD,
        base_branch="main",
        head_branch="dependabot/pip/foo-2",
        state="open",
        mergeable=False,
        mergeable_state="blocked",
        behind_by=3,
        files_changed=[],
        repository_full_name="o/r",
        html_url="https://github.com/o/r/pull/11",
    )


def _flow(pr: PullRequestInfo) -> _MergeFlow:
    """Blocked on a failing check, behind, a rebase requested, not armed."""
    return _MergeFlow(
        pr_info=pr,
        repo_owner="o",
        repo_name="r",
        result=MergeResult(pr_info=pr, status=MergeStatus.PENDING),
        blocked_reason=FAILING,
        blocked_analysis_ok=True,
        needs_rebase=True,
        rebase_requested=True,
    )


def _manager(**overrides: object) -> tuple[AsyncMergeManager, AsyncMock]:
    mgr, client = make_merge_manager(preview_mode=False, **overrides)
    mgr._no_wait = False
    return mgr, client


class TestTheRecheckAfterARebase:
    """A status unreported on the rebased head is left to the next run (#669)."""

    @pytest.mark.parametrize("rebased", [True, False])
    @pytest.mark.asyncio
    async def test_a_missing_status_is_nudged_only_without_a_rebase(
        self, rebased: bool
    ) -> None:
        mgr, client = _manager()
        flow = _flow(_pr())
        flow.rebase_requested = rebased
        mgr._precommit_ci_required = AsyncMock(return_value=True)  # type: ignore[method-assign]
        mgr._precommit_status = AsyncMock(return_value=(True, None))  # type: ignore[method-assign]
        mgr._await_precommit_ci = AsyncMock(return_value=False)  # type: ignore[method-assign]
        client.list_issue_comments = AsyncMock(
            return_value=IssueComments([], complete=True)
        )
        client.post_issue_comment = AsyncMock()

        assert await mgr._recheck_late_precommit(flow) is None

        assert client.post_issue_comment.await_count == (0 if rebased else 1)


class TestTheWaitDecision:
    def test_a_requested_rebase_is_waited_for(self) -> None:
        mgr, _ = _manager()

        assert mgr._should_wait_for_checks(_flow(_pr())) is True

    def test_without_a_rebase_the_failing_check_still_skips_the_wait(self) -> None:
        mgr, _ = _manager()
        flow = _flow(_pr())
        flow.needs_rebase = False
        flow.rebase_requested = False

        assert mgr._should_wait_for_checks(flow) is False

    def test_a_rebase_that_never_went_out_is_not_waited_for(self) -> None:
        mgr, _ = _manager()
        flow = _flow(_pr())
        flow.rebase_requested = False

        assert mgr._should_wait_for_checks(flow) is False

    def test_a_rebase_the_cooldown_held_back_is_not_waited_for(self) -> None:
        mgr, _ = _manager()
        flow = _flow(_pr())
        mgr._rebase_suppressed[flow.pr_key] = "rebase requested 10m ago"

        assert mgr._should_wait_for_checks(flow) is False

    def test_max_wait_zero_does_not_wait(self) -> None:
        mgr, _ = _manager()
        mgr._no_wait = True

        assert mgr._should_wait_for_checks(_flow(_pr())) is False

    def test_a_rebase_step5_already_waited_for_is_not_waited_again(self) -> None:
        # The REST path waits inside Step 5 and requests nothing async.
        mgr, _ = _manager()
        flow = _flow(_pr())
        flow.already_rebased = True
        flow.rebase_requested = False
        flow.blocked_reason = "required status check: CI pending"

        assert mgr._should_wait_for_checks(flow) is False

    @pytest.mark.parametrize("state", ["blocked", "clean", "unknown"])
    def test_a_requested_rebase_armed_by_step5_is_waited_for(self, state: str) -> None:
        # Step 5 marks an async rebase already rebased when it arms
        # auto-merge, but it waited for none of it.
        mgr, _ = _manager()
        pr = _pr()
        pr.mergeable_state = state
        flow = _flow(pr)
        flow.already_rebased = True
        mgr._auto_merge_enabled.add(flow.pr_key)

        assert mgr._should_wait_for_checks(flow) is True

    @pytest.mark.parametrize("state", ["unknown", None, "", "clean"])
    def test_a_requested_rebase_is_waited_for_in_any_state(
        self, state: str | None
    ) -> None:
        mgr, _ = _manager()
        pr = _pr()
        pr.head_sha, pr.mergeable, pr.mergeable_state = NEW_HEAD, None, state
        flow = _flow(pr)
        flow.rebase_from_head = OLD_HEAD

        assert mgr._should_wait_for_checks(flow) is True

    @pytest.mark.parametrize(
        "guard",
        ["preview", "force_all", "suppressed", "no_wait"],
    )
    def test_an_unread_state_keeps_the_other_guards(self, guard: str) -> None:
        mgr, _ = _manager()
        pr = _pr()
        pr.mergeable, pr.mergeable_state = None, "unknown"
        flow = _flow(pr)
        if guard == "preview":
            mgr.preview_mode = True
        elif guard == "force_all":
            mgr.force_level = "all"
        elif guard == "suppressed":
            mgr._rebase_suppressed[flow.pr_key] = "rebase requested 10m ago"
        else:
            mgr._no_wait = True

        assert mgr._should_wait_for_checks(flow) is False


class TestTheMergeAfterTheWait:
    @pytest.mark.asyncio
    async def test_the_merge_names_the_rebased_head(self) -> None:
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        flow = _flow(pr)
        client.get = AsyncMock(
            return_value={
                "state": "open",
                "merged": False,
                "draft": False,
                "mergeable": True,
                "mergeable_state": "clean",
                "head": {"sha": NEW_HEAD},
            }
        )

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert mgr._should_wait_for_checks(flow) is True
            assert await mgr._await_auto_merge(flow) is None

        assert pr.mergeable_state == "clean"
        assert await merge_head(mgr, pr, "o", "r") == NEW_HEAD

    @pytest.mark.asyncio
    async def test_the_old_head_going_clean_does_not_end_the_wait(self) -> None:
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        flow = _flow(pr)
        flow.rebase_from_head = OLD_HEAD
        client.get = AsyncMock(
            side_effect=[
                _payload(OLD_HEAD, "clean", mergeable=True),
                _payload(OLD_HEAD, "unstable", mergeable=True),
                _payload(OLD_HEAD, "dirty", mergeable=False),
                _payload(NEW_HEAD, "clean", mergeable=True),
            ]
        )

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await mgr._await_auto_merge(flow) is None

        assert client.get.await_count == 4
        assert await merge_head(mgr, pr, "o", "r") == NEW_HEAD

    @pytest.mark.asyncio
    async def test_the_new_head_unread_does_not_inherit_the_old_clean(self) -> None:
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        flow = _flow(pr)
        flow.rebase_from_head = OLD_HEAD
        unread = {**_payload(NEW_HEAD, "unknown", mergeable=True), "mergeable": None}
        client.get = AsyncMock(
            side_effect=[
                _payload(OLD_HEAD, "clean", mergeable=True),
                unread,
                unread,
                _payload(NEW_HEAD, "blocked", mergeable=False),
                _payload(NEW_HEAD, "clean", mergeable=True),
            ]
        )

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await mgr._await_auto_merge(flow) is None

        assert client.get.await_count == 5
        assert (pr.head_sha, pr.mergeable_state) == (NEW_HEAD, "clean")

    @pytest.mark.asyncio
    async def test_a_headless_clean_reading_does_not_settle_the_new_head(
        self,
    ) -> None:
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        flow = _flow(pr)
        flow.rebase_from_head = OLD_HEAD
        unread = {**_payload(NEW_HEAD, "unknown", mergeable=True), "mergeable": None}
        headless = _payload(NEW_HEAD, "clean", mergeable=True)
        del headless["head"]
        client.get = AsyncMock(
            side_effect=[
                unread,
                headless,
                _payload(NEW_HEAD, "blocked", mergeable=False),
                _payload(NEW_HEAD, "clean", mergeable=True),
            ]
        )

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await mgr._await_auto_merge(flow) is None

        assert client.get.await_count == 4
        assert (pr.head_sha, pr.mergeable_state) == (NEW_HEAD, "clean")

    @pytest.mark.asyncio
    async def test_a_headless_clean_reading_does_not_end_the_check_wait(
        self,
    ) -> None:
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        flow = _flow(pr)
        flow.rebase_from_head = OLD_HEAD
        headless = _payload(NEW_HEAD, "clean", mergeable=True)
        del headless["head"]
        client.get = AsyncMock(
            side_effect=[
                _payload(NEW_HEAD, "blocked", mergeable=False),
                headless,
                _payload(NEW_HEAD, "clean", mergeable=True),
            ]
        )

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await mgr._await_auto_merge(flow) is None

        assert client.get.await_count == 3
        assert (pr.head_sha, pr.mergeable_state) == (NEW_HEAD, "clean")

    @pytest.mark.asyncio
    async def test_a_snapshot_trailing_the_baseline_does_not_settle_the_rebase(
        self,
    ) -> None:
        # The snapshot still names OLD_HEAD; Step 5 measured from the live
        # LIVE_HEAD and its approval left the snapshot alone.  The landing
        # wait must poll for the rebase rather than take OLD_HEAD != LIVE_HEAD
        # for it, or LIVE_HEAD reading clean ends the PR as not landed.
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        flow = _flow(pr)
        flow.rebase_from_head = LIVE_HEAD
        client.get = AsyncMock(
            side_effect=[
                _payload(LIVE_HEAD, "clean", mergeable=True),
                _payload(LIVE_HEAD, "clean", mergeable=True),
                _payload(NEW_HEAD, "blocked", mergeable=False),
                _payload(NEW_HEAD, "clean", mergeable=True),
            ]
        )

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await mgr._await_auto_merge(flow) is None

        assert client.get.await_count == 4
        assert (pr.head_sha, pr.mergeable_state) == (NEW_HEAD, "clean")

    @pytest.mark.asyncio
    async def test_a_later_head_change_drops_the_landed_heads_mergeability(
        self,
    ) -> None:
        # The landing wait settles on NEW_HEAD unstable and mergeable; the
        # head then moves to LIVE_HEAD, unread.  NEW_HEAD's mergeability
        # must not end the check wait on LIVE_HEAD.
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        flow = _flow(pr)
        flow.rebase_from_head = OLD_HEAD
        unread = {**_payload(LIVE_HEAD, "unknown", mergeable=True), "mergeable": None}
        client.get = AsyncMock(
            side_effect=[
                _payload(NEW_HEAD, "unstable", mergeable=True),
                unread,
                _payload(LIVE_HEAD, "blocked", mergeable=False),
                _payload(LIVE_HEAD, "clean", mergeable=True),
            ]
        )

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await mgr._await_auto_merge(flow) is None

        assert client.get.await_count == 4
        assert (pr.head_sha, pr.mergeable, pr.mergeable_state) == (
            LIVE_HEAD,
            True,
            "clean",
        )

    @pytest.mark.asyncio
    async def test_a_new_head_still_unread_at_the_deadline_is_not_clean(
        self,
    ) -> None:
        mgr, client = _manager(merge_timeout=60)
        _expire_quickly(mgr)
        pr = _pr()
        flow = _flow(pr)
        flow.rebase_from_head = OLD_HEAD
        unread = {**_payload(NEW_HEAD, "unknown", mergeable=True), "mergeable": None}
        client.get = AsyncMock(
            side_effect=[_payload(OLD_HEAD, "clean", mergeable=True)] + [unread] * 1000
        )

        assert await mgr._await_auto_merge(flow) is None

        assert (pr.head_sha, pr.mergeable, pr.mergeable_state) == (
            NEW_HEAD,
            None,
            "unknown",
        )

    @pytest.mark.asyncio
    async def test_a_rebase_that_never_lands_is_not_merged_at_the_deadline(
        self,
    ) -> None:
        mgr, client = _manager(merge_timeout=60)
        _expire_quickly(mgr)
        pr = _pr()
        flow = _flow(pr)
        client.get = AsyncMock(return_value=_payload(OLD_HEAD, "clean", mergeable=True))
        merge = AsyncMock(return_value=True)

        with (
            patch.object(mgr, "_merge_pr_with_retry", merge),
            patch.object(mgr, "_enable_auto_merge_with_approval", AsyncMock()),
        ):
            result = await _run_sequence(mgr, flow)

        assert client.get.await_count > 1
        merge.assert_not_awaited()
        assert result.status is MergeStatus.FAILED
        assert result.error is not None and OLD_HEAD[:7] in result.error
        assert pr.head_sha == OLD_HEAD

    @pytest.mark.parametrize("cause", ["failed polls", "deadline passed"])
    @pytest.mark.asyncio
    async def test_a_trailing_snapshot_is_not_merged_without_a_landing(
        self, cause: str
    ) -> None:
        # The snapshot names OLD_HEAD, the live baseline is LIVE_HEAD, and
        # no reading of the PR arrives: every poll fails, or the run's
        # ceiling has passed before the first one.  OLD_HEAD differing
        # from LIVE_HEAD is no evidence the rebase landed.
        mgr, client = _manager(merge_timeout=60)
        _expire_quickly(mgr)
        pr = _pr()
        flow = _flow(pr)
        pr.mergeable, pr.mergeable_state = True, "clean"
        polls = 0

        async def get(url: str, **_: object) -> object:
            nonlocal polls
            if not url.endswith("/pulls/11"):
                return []
            polls += 1
            raise RuntimeError("GitHub unavailable")

        client.get = AsyncMock(side_effect=get)
        if cause == "deadline passed":
            mgr._run_deadline = 0.0

        async def step5(flow: _MergeFlow) -> None:
            flow.rebase_requested = True
            flow.rebase_from_head = LIVE_HEAD

        merge = AsyncMock(return_value=True)
        with (
            patch.object(mgr, "_merge_pr_with_retry", merge),
            patch.object(mgr, "_enable_auto_merge_with_approval", AsyncMock()),
        ):
            result = await _run_sequence(mgr, flow, step5=step5)

        assert (polls > 0) is (cause == "failed polls")
        merge.assert_not_awaited()
        assert result.status is MergeStatus.FAILED
        assert result.error is not None and LIVE_HEAD[:7] in result.error
        assert pr.head_sha == OLD_HEAD

    @pytest.mark.asyncio
    async def test_a_head_back_on_the_baseline_is_not_merged_at_the_deadline(
        self,
    ) -> None:
        # The head leaves OLD_HEAD for NEW_HEAD, unread, then reads OLD_HEAD
        # clean until the deadline.  The move it undid is no landing.
        mgr, client = _manager(merge_timeout=60)
        _expire_quickly(mgr)
        pr = _pr()
        flow = _flow(pr)
        unread = {**_payload(NEW_HEAD, "unknown", mergeable=True), "mergeable": None}
        readings = iter([unread])

        async def get(url: str, **_: object) -> object:
            if not url.endswith("/pulls/11"):
                return []
            return next(readings, _payload(OLD_HEAD, "clean", mergeable=True))

        client.get = AsyncMock(side_effect=get)
        merge = AsyncMock(return_value=True)

        with (
            patch.object(mgr, "_merge_pr_with_retry", merge),
            patch.object(mgr, "_enable_auto_merge_with_approval", AsyncMock()),
        ):
            result = await _run_sequence(mgr, flow)

        merge.assert_not_awaited()
        assert result.status is MergeStatus.FAILED
        assert result.error is not None and OLD_HEAD[:7] in result.error
        assert (pr.head_sha, pr.mergeable_state) == (OLD_HEAD, "clean")

    @pytest.mark.asyncio
    async def test_a_head_back_on_the_baseline_after_landing_is_not_merged(
        self,
    ) -> None:
        # The landing wait settles on NEW_HEAD blocked; the check wait
        # then reads OLD_HEAD clean, which ends it.  Step 6 must not
        # merge the head the rebase was asked to replace.
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        flow = _flow(pr)
        readings = iter([_payload(NEW_HEAD, "blocked", mergeable=False)])

        async def get(url: str, **_: object) -> object:
            if not url.endswith("/pulls/11"):
                return []
            return next(readings, _payload(OLD_HEAD, "clean", mergeable=True))

        client.get = AsyncMock(side_effect=get)
        merge = AsyncMock(return_value=True)

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch.object(mgr, "_merge_pr_with_retry", merge),
            patch.object(mgr, "_enable_auto_merge_with_approval", AsyncMock()),
        ):
            result = await _run_sequence(mgr, flow)

        merge.assert_not_awaited()
        assert result.status is MergeStatus.FAILED
        assert result.error is not None and OLD_HEAD[:7] in result.error
        assert (pr.head_sha, pr.mergeable_state) == (OLD_HEAD, "clean")

    @pytest.mark.asyncio
    async def test_the_pre_dispatch_read_cannot_return_to_the_baseline(
        self,
    ) -> None:
        # Step 5.5 settles on NEW_HEAD clean; the single read inside the
        # dispatch lock then finds OLD_HEAD again and records it.
        mgr, client = _manager(merge_timeout=60, repo_scoped=True)
        pr = _pr()
        phase = {"step6": False}

        async def get(url: str, **_: object) -> object:
            if not url.endswith("/pulls/11"):
                return []
            if phase["step6"]:
                return _payload(OLD_HEAD, "clean", mergeable=True)
            return _payload(NEW_HEAD, "clean", mergeable=True)

        async def entering_step6(*_: object) -> None:
            phase["step6"] = True

        client.get = AsyncMock(side_effect=get)
        client.merge_pull_request = AsyncMock(return_value=True)

        with patch.object(
            mgr, "_approve_if_review_mandated", AsyncMock(side_effect=entering_step6)
        ):
            result = await _run_pr(mgr, pr)

        client.merge_pull_request.assert_not_awaited()
        assert result.status is MergeStatus.FAILED
        assert result.error is not None and OLD_HEAD[:7] in result.error

    @pytest.mark.asyncio
    async def test_a_head_moved_retry_cannot_return_to_the_baseline(self) -> None:
        # The merge at NEW_HEAD is refused as naming an old head, and the
        # read after it finds OLD_HEAD: the retry must not name it.
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        phase = {"refused": False}

        async def get(url: str, **_: object) -> object:
            if not url.endswith("/pulls/11"):
                return []
            if phase["refused"]:
                return _payload(OLD_HEAD, "clean", mergeable=True)
            return _payload(NEW_HEAD, "clean", mergeable=True)

        async def merge(*_: object, sha: str, **__: object) -> bool:
            if sha == NEW_HEAD:
                phase["refused"] = True
                raise RuntimeError(
                    "Client error '409 Conflict' for url "
                    "'https://api.github.com/repos/o/r/pulls/11/merge'"
                )
            return True

        client.get = AsyncMock(side_effect=get)
        client.merge_pull_request = AsyncMock(side_effect=merge)

        with patch.object(mgr, "_approve_if_review_mandated", AsyncMock()):
            result = await _run_pr(mgr, pr)

        shas = [c.kwargs["sha"] for c in client.merge_pull_request.await_args_list]
        assert shas == [NEW_HEAD]
        assert result.status is MergeStatus.FAILED
        assert result.error is not None and OLD_HEAD[:7] in result.error

    @pytest.mark.asyncio
    async def test_an_auto_merge_retry_cannot_return_to_the_baseline(self) -> None:
        # Arming at NEW_HEAD fails, and the read after it finds OLD_HEAD,
        # the commit the landed rebase replaced: the retry must not arm it.
        mgr, client = _manager()
        pr = _pr()
        pr.head_sha, pr.node_id = NEW_HEAD, "PR_node"
        mgr._replaced_heads[("o/r", 11)] = OLD_HEAD
        client.enable_auto_merge = AsyncMock(return_value=False)
        client.get = AsyncMock(
            return_value={
                **_payload(OLD_HEAD, "clean", mergeable=True),
                "auto_merge": None,
            }
        )

        with pytest.raises(ReplacedHeadSignal):
            await mgr._enable_auto_merge_for_pr(pr, "o", "r")

        heads = [
            c.kwargs["expected_head_oid"]
            for c in client.enable_auto_merge.await_args_list
        ]
        assert heads == [NEW_HEAD]

    @pytest.mark.asyncio
    async def test_a_new_run_forgets_the_replaced_heads(self) -> None:
        # A reused manager: the head an earlier run saw replaced may be
        # evaluated afresh by a later run that requested no rebase.
        mgr, _ = _manager()
        mgr._replaced_heads[("o/r", 11)] = OLD_HEAD

        assert await mgr.merge_prs_parallel([]) == []

        assert await merge_head(mgr, _pr(), "o", "r") == OLD_HEAD

    @pytest.mark.asyncio
    async def test_armed_auto_merge_reports_pending_when_it_never_lands(
        self,
    ) -> None:
        mgr, client = _manager(merge_timeout=60)
        _expire_quickly(mgr)
        pr = _pr()
        flow = _flow(pr)
        flow.rebase_from_head = OLD_HEAD
        mgr._auto_merge_enabled.add(flow.pr_key)
        client.get = AsyncMock(return_value=_payload(OLD_HEAD, "clean", mergeable=True))

        result = await mgr._await_auto_merge(flow)

        assert result is not None
        assert result.status is MergeStatus.AUTO_MERGE_PENDING

    @pytest.mark.asyncio
    async def test_a_pr_merged_before_the_rebase_lands_ends_the_wait(self) -> None:
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        flow = _flow(pr)
        flow.rebase_from_head = OLD_HEAD
        merged = {**_payload(OLD_HEAD, "clean", mergeable=True)}
        merged.update(state="closed", merged=True)
        client.get = AsyncMock(return_value=merged)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert (await mgr._wait_through_rebase(flow))[:2] == (True, True)

        assert client.get.await_count == 1

    @pytest.mark.asyncio
    async def test_a_step5_reading_of_the_unread_new_head_still_waits(
        self,
    ) -> None:
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        flow = _flow(pr)
        unread = {**_payload(NEW_HEAD, "unknown", mergeable=True), "mergeable": None}
        readings = [
            unread,
            _payload(NEW_HEAD, "blocked", mergeable=False),
            _payload(NEW_HEAD, "clean", mergeable=True),
        ]
        pr_reads = 0

        async def get(url: str, **_: object) -> object:
            nonlocal pr_reads
            if not url.endswith("/pulls/11"):
                return []
            pr_reads += 1
            return readings[min(pr_reads, len(readings)) - 1]

        client.get = AsyncMock(side_effect=get)
        seen: list[tuple[str | None, str | None]] = []

        async def merge(pr_info: PullRequestInfo, *_: object) -> bool:
            seen.append((pr_info.head_sha, pr_info.mergeable_state))
            return True

        async def step5(flow: _MergeFlow) -> None:
            # The approval after the macro reads the rebased head before
            # GitHub has computed its mergeability.
            flow.rebase_requested = True
            flow.rebase_from_head = OLD_HEAD
            flow.pr_info.head_sha = NEW_HEAD
            flow.pr_info.mergeable = None
            flow.pr_info.mergeable_state = "unknown"

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch.object(mgr, "_merge_pr_with_retry", AsyncMock(side_effect=merge)),
            patch.object(mgr, "_enable_auto_merge_with_approval", AsyncMock()),
        ):
            await _run_sequence(mgr, flow, step5=step5)

        assert pr_reads >= len(readings)
        assert seen == [(NEW_HEAD, "clean")]


def _expire_quickly(mgr: AsyncMergeManager) -> None:
    mgr._merge_recheck_interval = 0.01
    mgr._merge_timeout = 0.05


async def _run_sequence(
    mgr: AsyncMergeManager,
    flow: _MergeFlow,
    *,
    step5: Callable[[_MergeFlow], Awaitable[None]] | None = None,
) -> MergeResult:
    """Steps 5 to 6, the gates before them passing and Step 5 asking."""

    async def asking(flow: _MergeFlow) -> None:
        flow.rebase_requested = True
        flow.rebase_from_head = flow.pr_info.head_sha

    flow.rebase_requested = False
    passing = AsyncMock(return_value=None)
    with (
        patch.object(mgr, "_gate_github2gerrit", passing),
        patch.object(mgr, "_gate_pr_still_open", passing),
        patch("dependamerge.merge_manager._single_pr.check_confirmed_pr", passing),
        patch.object(mgr, "_gate_mergeable_state", passing),
        patch.object(mgr, "_repair_blocked_pr", passing),
        patch.object(mgr, "_gate_merge_requirements", passing),
        patch.object(mgr, "_gate_copilot_reviews", passing),
        patch.object(mgr, "_analyze_blocked_state", passing),
        patch.object(mgr, "_pr_needs_rebase", AsyncMock(return_value=True)),
        patch.object(mgr, "_run_step5_rebase", step5 or asking),
    ):
        return await mgr._run_merge_sequence(flow)


async def _run_pr(mgr: AsyncMergeManager, pr: PullRequestInfo) -> MergeResult:
    """The whole single-PR handler, through Step 6's dispatch and retries.

    Step 5 asks for a rebase of OLD_HEAD; the stop signals Step 6 can
    raise are turned into the PR's outcome only at this level.
    """

    async def asking(flow: _MergeFlow) -> None:
        flow.rebase_requested = True
        flow.rebase_from_head = OLD_HEAD

    passing = AsyncMock(return_value=None)
    with (
        patch("asyncio.sleep", new_callable=AsyncMock),
        patch.object(
            mgr, "_get_merge_method_for_repo", AsyncMock(return_value="merge")
        ),
        patch.object(mgr, "_gate_github2gerrit", passing),
        patch.object(mgr, "_gate_pr_still_open", passing),
        patch("dependamerge.merge_manager._single_pr.check_confirmed_pr", passing),
        patch.object(mgr, "_gate_mergeable_state", passing),
        patch.object(mgr, "_repair_blocked_pr", passing),
        patch.object(mgr, "_gate_merge_requirements", passing),
        patch.object(mgr, "_gate_copilot_reviews", passing),
        patch.object(mgr, "_analyze_blocked_state", passing),
        patch.object(mgr, "_pr_needs_rebase", AsyncMock(return_value=True)),
        patch.object(mgr, "_run_step5_rebase", asking),
        patch.object(mgr, "_enable_auto_merge_with_approval", AsyncMock()),
    ):
        return await mgr._merge_single_pr_impl(pr)


def _payload(head: str, state: str, *, mergeable: bool) -> dict[str, object]:
    return {
        "state": "open",
        "merged": False,
        "draft": False,
        "mergeable": mergeable,
        "mergeable_state": state,
        "head": {"sha": head},
    }


def _rebase_ctx(**overrides: object) -> rebase_module.RebaseContext:
    fields: dict[str, object] = {
        "github_client": AsyncMock(),
        "token": "t",
        "host": "github.com",
        "rebase_local": True,
        "preview_mode": False,
        "merge_recheck_interval": 0.0,
        "merge_poll_max_attempts": 1,
        "log": logging.getLogger("test"),
        "console": MagicMock(),
        "rebased_prs": set(),
        "enable_auto_merge": AsyncMock(return_value=False),
        **overrides,
    }
    return rebase_module.RebaseContext(**fields)  # type: ignore[arg-type]


async def _step5(ctx: rebase_module.RebaseContext) -> rebase_module.Step5Outcome:
    with (
        patch(
            "dependamerge.rebase.dispatch.should_use_local_rebase",
            AsyncMock(return_value=(True, "signatures required")),
        ),
        patch("dependamerge.rebase.dispatch.in_github_actions", return_value=False),
    ):
        return await rebase_module.perform_step5_rebase(
            ctx=ctx, pr_info=_pr(), owner="o", repo="r"
        )


class TestStep5ReportsWhetherARebaseIsComing:
    @pytest.mark.parametrize("pushed", [True, False])
    @pytest.mark.asyncio
    async def test_a_local_rebase_counts_only_when_it_pushed(
        self, pushed: bool
    ) -> None:
        with patch.object(
            rebase_module.local_rebase,
            "local_rebase_pr",
            new=AsyncMock(return_value=pushed),
        ):
            outcome = await _step5(_rebase_ctx())

        assert not outcome.failed
        assert outcome.rebase_requested is pushed

    @pytest.mark.asyncio
    async def test_a_posted_macro_counts(self) -> None:
        ctx = _rebase_ctx(request_dependabot_rebase=AsyncMock(return_value=True))

        assert (await _step5(ctx)).rebase_requested is True

    @pytest.mark.asyncio
    async def test_a_macro_the_cooldown_held_back_does_not_count(self) -> None:
        ctx = _rebase_ctx(
            request_dependabot_rebase=AsyncMock(return_value=False),
            suppressed_rebases={"o/r#11": "rebase requested 10m ago"},
        )

        assert (await _step5(ctx)).rebase_requested is False

    @pytest.mark.parametrize("requested", [True, False])
    @pytest.mark.asyncio
    async def test_the_flow_waits_only_for_a_rebase_that_went_out(
        self, requested: bool
    ) -> None:
        mgr, _ = _manager()
        flow = _flow(_pr())
        flow.rebase_requested = False
        outcome = rebase_module.Step5Outcome(rebase_requested=requested)

        async def rebase_moving_the_snapshot(**kwargs: object) -> object:
            kwargs["pr_info"].head_sha = NEW_HEAD  # type: ignore[attr-defined]
            return outcome

        with patch.object(
            rebase_module, "perform_step5_rebase", rebase_moving_the_snapshot
        ):
            assert await mgr._run_step5_rebase(flow) is None

        assert mgr._should_wait_for_checks(flow) is requested
        assert flow.rebase_from_head == (OLD_HEAD if requested else None)

    @pytest.mark.asyncio
    async def test_the_baseline_is_the_live_head_not_the_snapshot(self) -> None:
        mgr, client = _manager(merge_timeout=60)
        _expire_quickly(mgr)
        pr = _pr()
        flow = _flow(pr)
        flow.rebase_requested = False
        client.get = AsyncMock(
            return_value=_payload(LIVE_HEAD, "clean", mergeable=True)
        )

        async def approval_reading_the_live_head(**kwargs: object) -> object:
            kwargs["pr_info"].head_sha = LIVE_HEAD  # type: ignore[attr-defined]
            return rebase_module.Step5Outcome(rebase_requested=True)

        with patch.object(
            rebase_module, "perform_step5_rebase", approval_reading_the_live_head
        ):
            assert await mgr._run_step5_rebase(flow) is None

        assert flow.rebase_from_head == LIVE_HEAD
        result = await mgr._await_auto_merge(flow)

        assert result is not None
        assert result.status is MergeStatus.FAILED
        assert result.error is not None and LIVE_HEAD[:7] in result.error

    @pytest.mark.parametrize("armed", [False, True])
    @pytest.mark.asyncio
    async def test_an_unread_baseline_is_not_merged_on(self, armed: bool) -> None:
        # Snapshot OLD_HEAD; the PR already names LIVE_HEAD, pushed after
        # the scan; the baseline read fails; the rebase later gives
        # NEW_HEAD.  LIVE_HEAD reads clean, so the waits end on it.
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        flow = _flow(pr)
        if armed:
            # Step 5 marks both when it arms auto-merge on an async rebase.
            mgr._auto_merge_enabled.add(flow.pr_key)
            mgr._rebased_prs.add(flow.pr_key)
        readings = [
            _payload(LIVE_HEAD, "clean", mergeable=True),
            _payload(NEW_HEAD, "clean", mergeable=True),
        ]
        reads = 0

        async def get(url: str, **_: object) -> object:
            nonlocal reads
            if not url.endswith("/pulls/11"):
                return []
            reads += 1
            if reads == 1:
                raise RuntimeError("baseline read failed")
            return readings[min(reads - 1, len(readings)) - 1]

        client.get = AsyncMock(side_effect=get)
        real_step5 = mgr._run_step5_rebase

        async def step5(flow: _MergeFlow) -> None:
            async def approval_reading_the_pushed_head(**kwargs: object) -> object:
                pr_info = kwargs["pr_info"]
                pr_info.head_sha = LIVE_HEAD  # type: ignore[attr-defined]
                pr_info.mergeable = True  # type: ignore[attr-defined]
                pr_info.mergeable_state = "clean"  # type: ignore[attr-defined]
                return rebase_module.Step5Outcome(rebase_requested=True)

            with patch.object(
                rebase_module, "perform_step5_rebase", approval_reading_the_pushed_head
            ):
                assert await real_step5(flow) is None

        merge = AsyncMock(return_value=True)
        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch.object(mgr, "_merge_pr_with_retry", merge),
            patch.object(mgr, "_enable_auto_merge_with_approval", AsyncMock()),
        ):
            result = await _run_sequence(mgr, flow, step5=step5)

        merge.assert_not_awaited()
        assert flow.rebase_from_head == OLD_HEAD
        assert flow.rebase_baseline_unverified is True
        if armed:
            assert result.status is MergeStatus.AUTO_MERGE_PENDING
        else:
            assert result.status is MergeStatus.FAILED
            assert result.error is not None and LIVE_HEAD[:7] in result.error

    @pytest.mark.asyncio
    async def test_a_read_baseline_is_verified(self) -> None:
        mgr, client = _manager()
        flow = _flow(_pr())
        client.get = AsyncMock(
            return_value=_payload(OLD_HEAD, "blocked", mergeable=False)
        )

        with patch.object(
            rebase_module,
            "perform_step5_rebase",
            AsyncMock(return_value=rebase_module.Step5Outcome(rebase_requested=True)),
        ):
            assert await mgr._run_step5_rebase(flow) is None

        assert flow.rebase_from_head == OLD_HEAD
        assert flow.rebase_baseline_unverified is False

    @pytest.mark.asyncio
    async def test_a_local_rebase_reports_the_commit_it_pushed(self) -> None:
        async def pushing(**kwargs: object) -> bool:
            kwargs["on_pushed"](NEW_HEAD)  # type: ignore[operator]
            return True

        with patch.object(rebase_module.local_rebase, "local_rebase_pr", new=pushing):
            outcome = await _step5(_rebase_ctx())

        assert outcome.rebase_requested is True
        assert outcome.rebased_head == NEW_HEAD

    @pytest.mark.asyncio
    async def test_a_local_rebase_that_moved_nothing_waits_only_for_checks(
        self,
    ) -> None:
        mgr, client = _manager(merge_timeout=60)
        _expire_quickly(mgr)
        flow = _flow(_pr())
        flow.rebase_requested = False
        client.get = AsyncMock(
            return_value=_payload(LIVE_HEAD, "clean", mergeable=True)
        )

        async def pushing_the_live_head(**kwargs: object) -> object:
            kwargs["pr_info"].head_sha = LIVE_HEAD  # type: ignore[attr-defined]
            return rebase_module.Step5Outcome(
                rebase_requested=True, rebased_head=LIVE_HEAD
            )

        with patch.object(rebase_module, "perform_step5_rebase", pushing_the_live_head):
            assert await mgr._run_step5_rebase(flow) is None

        assert flow.rebase_from_head is None
        assert mgr._should_wait_for_checks(flow) is True
        assert await mgr._await_auto_merge(flow) is None
        assert flow.pr_info.head_sha == LIVE_HEAD

    @pytest.mark.asyncio
    async def test_a_local_rebase_that_moved_nothing_waits_for_the_reading(
        self,
    ) -> None:
        mgr, client = _manager(merge_timeout=60)
        flow = _flow(_pr())
        unread = {**_payload(LIVE_HEAD, "unknown", mergeable=True), "mergeable": None}
        readings = [
            # The baseline Step 5 reads before rebasing.
            _payload(LIVE_HEAD, "blocked", mergeable=False),
            unread,
            _payload(LIVE_HEAD, "blocked", mergeable=False),
            _payload(LIVE_HEAD, "clean", mergeable=True),
        ]
        pr_reads = 0

        async def get(url: str, **_: object) -> object:
            nonlocal pr_reads
            if not url.endswith("/pulls/11"):
                return []
            pr_reads += 1
            return readings[min(pr_reads, len(readings)) - 1]

        client.get = AsyncMock(side_effect=get)

        async def pushing_the_live_head(**kwargs: object) -> object:
            # The approval records the pushed head before GitHub has
            # computed its mergeability.
            pr_info = kwargs["pr_info"]
            pr_info.head_sha = LIVE_HEAD  # type: ignore[attr-defined]
            pr_info.mergeable = None  # type: ignore[attr-defined]
            pr_info.mergeable_state = "unknown"  # type: ignore[attr-defined]
            return rebase_module.Step5Outcome(
                rebase_requested=True, rebased_head=LIVE_HEAD
            )

        seen: list[tuple[str | None, str | None]] = []

        async def merge(pr_info: PullRequestInfo, *_: object) -> bool:
            seen.append((pr_info.head_sha, pr_info.mergeable_state))
            return True

        run_step5 = mgr._run_step5_rebase

        async def step5(flow: _MergeFlow) -> None:
            assert await run_step5(flow) is None

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch.object(rebase_module, "perform_step5_rebase", pushing_the_live_head),
            patch.object(mgr, "_merge_pr_with_retry", AsyncMock(side_effect=merge)),
            patch.object(mgr, "_enable_auto_merge_with_approval", AsyncMock()),
        ):
            await _run_sequence(mgr, flow, step5=step5)

        assert flow.rebase_from_head is None
        assert pr_reads >= len(readings)
        assert seen == [(LIVE_HEAD, "clean")]

    @pytest.mark.asyncio
    async def test_a_local_rebase_that_moved_the_head_still_awaits_it(
        self,
    ) -> None:
        mgr, client = _manager()
        flow = _flow(_pr())
        flow.rebase_requested = False
        client.get = AsyncMock(
            return_value=_payload(OLD_HEAD, "blocked", mergeable=False)
        )

        async def pushing_a_new_head(**_: object) -> object:
            return rebase_module.Step5Outcome(
                rebase_requested=True, rebased_head=NEW_HEAD
            )

        with patch.object(rebase_module, "perform_step5_rebase", pushing_a_new_head):
            assert await mgr._run_step5_rebase(flow) is None

        assert flow.rebase_from_head == OLD_HEAD

    @pytest.mark.asyncio
    async def test_a_rebase_announced_and_landed_before_the_baseline_merges(
        self,
    ) -> None:
        # The scan saw dependabot's notice on OLD_HEAD; the rebase pushed
        # NEW_HEAD before Step 5 read its baseline, so no macro is posted
        # and no further head change is coming.  NEW_HEAD reads clean.
        mgr, client = _manager(merge_timeout=60)
        pr = _pr()
        pr.body = NOTICE
        flow = _flow(pr)
        client.get = AsyncMock(
            side_effect=lambda url, **_: (
                _payload(NEW_HEAD, "clean", mergeable=True)
                if url.endswith("/pulls/11")
                else []
            )
        )
        client.post_issue_comment = AsyncMock()

        async def asking_through_the_notice(**kwargs: object) -> object:
            requested = await mgr._request_dependabot_rebase(
                kwargs["pr_info"],  # type: ignore[arg-type]
                "o",
                "r",
            )
            return rebase_module.Step5Outcome(rebase_requested=requested)

        seen: list[tuple[str | None, str | None]] = []

        async def merge(pr_info: PullRequestInfo, *_: object) -> bool:
            seen.append((pr_info.head_sha, pr_info.mergeable_state))
            return True

        run_step5 = mgr._run_step5_rebase

        async def step5(flow: _MergeFlow) -> None:
            assert await run_step5(flow) is None

        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch.object(
                rebase_module, "perform_step5_rebase", asking_through_the_notice
            ),
            patch.object(mgr, "_merge_pr_with_retry", AsyncMock(side_effect=merge)),
            patch.object(mgr, "_enable_auto_merge_with_approval", AsyncMock()),
        ):
            result = await _run_sequence(mgr, flow, step5=step5)

        client.post_issue_comment.assert_not_awaited()
        assert flow.rebase_requested is True
        assert flow.rebase_from_head is None
        assert seen == [(NEW_HEAD, "clean")]
        assert result.status is not MergeStatus.FAILED

    @pytest.mark.parametrize(
        ("live_head", "live_body", "awaited"),
        [
            (NEW_HEAD, None, None),
            (OLD_HEAD, "bump", None),
            (OLD_HEAD, NOTICE, OLD_HEAD),
            (OLD_HEAD, None, OLD_HEAD),
        ],
    )
    @pytest.mark.asyncio
    async def test_an_announced_rebase_is_reconciled_with_the_live_reading(
        self, live_head: str, live_body: str | None, awaited: str | None
    ) -> None:
        mgr, client = _manager()
        pr = _pr()
        pr.body = NOTICE
        flow = _flow(pr)
        reading = _payload(live_head, "blocked", mergeable=False)
        if live_body is not None:
            reading["body"] = live_body
        client.get = AsyncMock(return_value=reading)

        with patch.object(
            rebase_module,
            "perform_step5_rebase",
            AsyncMock(return_value=rebase_module.Step5Outcome(rebase_requested=True)),
        ):
            assert await mgr._run_step5_rebase(flow) is None

        assert flow.rebase_requested is True
        assert flow.rebase_from_head == awaited
        assert flow.rebase_baseline_unverified is False

    @pytest.mark.asyncio
    async def test_an_announced_rebase_reads_the_body_past_the_poller(
        self,
    ) -> None:
        # An earlier gate moved the snapshot to NEW_HEAD from the poller,
        # which carries no body, so the heads agree; only the REST body,
        # without the notice, shows the rebase is over.
        mgr, client = _manager()
        pr = _pr()
        pr.body = NOTICE
        pr.head_sha = NEW_HEAD
        flow = _flow(pr)
        poller = MagicMock()
        poller.fetch = AsyncMock(
            return_value=_payload(NEW_HEAD, "behind", mergeable=True)
        )
        mgr._pr_poller = poller
        client.get = AsyncMock(
            return_value={
                **_payload(NEW_HEAD, "behind", mergeable=True),
                "body": "bump",
            }
        )

        with patch.object(
            rebase_module,
            "perform_step5_rebase",
            AsyncMock(return_value=rebase_module.Step5Outcome(rebase_requested=True)),
        ):
            assert await mgr._run_step5_rebase(flow) is None

        poller.fetch.assert_not_awaited()
        assert flow.rebase_from_head is None


class TestTheLocalWorkspaceNamesThePushedCommit:
    @pytest.mark.parametrize(
        ("rev_parse", "expected"),
        [(f"{NEW_HEAD}\n", [NEW_HEAD]), (None, [])],
    )
    def test_the_commit_pushed_is_reported(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rev_parse: str | None,
        expected: list[str],
    ) -> None:
        from dependamerge.git_ops import GitError
        from dependamerge.git_ops.process import GitResult
        from dependamerge.rebase import local_workspace
        from dependamerge.rebase.local_plan import _RebasePlan

        def run_git(args: list[str], **_: object) -> GitResult:
            if rev_parse is None:
                raise GitError(
                    "no HEAD",
                    args=list(args),
                    returncode=128,
                    stdout="",
                    stderr="no HEAD",
                )
            return GitResult(0, rev_parse, "", tuple(args))

        rebased = GitResult(0, "", "", ("git", "rebase"))
        for name in ("clone", "fetch_branch", "checkout", "push_force_with_lease"):
            monkeypatch.setattr(local_workspace, name, MagicMock())
        monkeypatch.setattr(local_workspace, "rebase", MagicMock(return_value=rebased))
        monkeypatch.setattr(local_workspace, "run_git", run_git)
        plan = _RebasePlan(
            origin_url="https://github.com/o/r.git",
            upstream_url="https://github.com/o/r.git",
            head_branch="topic",
            base_branch="main",
            head_full="o/r",
            base_full="o/r",
            is_fork=False,
            html_url="https://github.com/o/r/pull/11",
        )
        pushed: list[str] = []

        assert local_workspace._rebase_and_push(
            plan=plan,
            workspace=MagicMock(),
            token="t",
            log=logging.getLogger("test"),
            on_pushed=pushed.append,
        )
        assert pushed == expected
