# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""
The state shared by every step of a GitHub merge run.

``_MergeContext`` carries the command's options plus the objects and
findings each step contributes, so the steps exchange one value rather
than a growing parameter list.
"""

from dataclasses import dataclass, field
from pathlib import Path

# Names substituted at ``dependamerge.cli.<name>`` are read from
# the package at call time, so one substitution reaches every
# caller rather than only the module that bound the name.
import dependamerge.cli as _pkg

from ..bot_policy import BotPolicy
from ..bot_policy_files import PolicyFiles
from ..merge_manager import (
    DEFAULT_REBASE_COOLDOWN_HOURS,
    ConfirmedHead,
    MergeResult,
)
from ..models import ComparisonResult, PullRequestInfo
from ..progress_tracker import MergeProgressTracker
from ..repo_selection import RepoSelection
from ._app import DEFAULT_MAX_WAIT
from ._title_scope import TitleFilter


@dataclass
class _MergeContext:
    """Shared state threaded through the merge sub-routines."""

    # CLI parameters
    pr_url: str
    no_confirm: bool
    similarity_threshold: float
    merge_method: str
    token: str | None
    override: str | None
    no_fix: bool
    merge_timeout: float
    show_progress: bool
    debug_matching: bool
    dismiss_copilot: bool
    force: str
    verbose: bool
    no_netrc: bool
    netrc_file: Path | None
    netrc_optional: bool
    github2gerrit_mode: str
    include_human_prs: bool = False
    # The major version bump gate: --allow-major turns it off, and
    # --gate-zero-minor extends it to 0.x minor bumps.
    allow_major: bool = False
    gate_zero_minor: bool = False
    # Optional behaviour flag; defaulted so a context can be built
    # without every construction site opting in explicitly.
    fix_semantic_title: bool = True
    rebase_local: bool = True
    # Dry-run: perform the full analysis and preview but never merge,
    # approve, rebase, or close anything.  Because no write occurs, the
    # write-permission pre-flight check is skipped so the command can run
    # under a read-only token (e.g. in CI).  Implies preview-only and
    # suppresses the interactive confirmation prompt.
    dry_run: bool = False
    # Owner-wide global wait ceiling (seconds).  Default 900 (15 min);
    # 0 = fire-and-forget (arm auto-merge, report pending, never block).
    # Applies to owner/user-wide runs; ignored for single-PR and
    # single-repository merges.
    max_wait: float = DEFAULT_MAX_WAIT
    # Hours between ``@dependabot rebase`` requests on one PR; 0 = none.
    rebase_cooldown: float = DEFAULT_REBASE_COOLDOWN_HOURS
    # Owner-wide only: the repositories --include-repos or --exclude-repos
    # name.  ``None`` acts on every in-scope repository of the owner.
    repo_selection: RepoSelection | None = None
    # Optional exact and substring PR titles that scope owner- and
    # repository-wide runs.
    title_filter: TitleFilter | None = None
    # What the target names: ``owner``, ``repository`` or ``pull_request``.
    # Recorded for the results document, which a CI step renders.
    scope: str = ""
    # The GitHub Apps this run may act on, from --include-bots,
    # --exclude-bots and the user's config.json; without any, only the
    # built-in Apps.
    bot_policy: BotPolicy = field(default_factory=BotPolicy)
    # PRs set aside before the merge pass (drafts, and major version
    # bumps an unattended run holds back), recorded as skipped so the
    # results document reports them.
    set_aside_results: list[MergeResult] = field(default_factory=list)
    # The head commit of each PR a person confirmed (a gated major bump,
    # or a human PR under --override), keyed by lowercased ``owner/repo``
    # and number.  The real pass approves and merges each only at that
    # commit, and leaves out a gated one that moved before it starts.
    confirmed_heads: dict[tuple[str, int], ConfirmedHead] = field(default_factory=dict)
    # The repository and owner bot policy files the run has read.
    policy_files: PolicyFiles = field(default_factory=PolicyFiles)
    # The kinds of unreadable variable the run has warned about.
    policy_variables_warned: frozenset[str] = frozenset()

    # Derived / mutable state
    github_client: _pkg.GitHubClient | None = None
    # The GitHub host this run addresses, taken from the parsed target.
    # Empty until the target is parsed, at which point every client and
    # service built from this context inherits it --- a GitHub
    # Enterprise Server install serves its API from different base URLs,
    # so a run that loses the host silently addresses github.com.
    host: str = ""
    owner: str = ""
    repo_name: str = ""
    pr_number: int = 0
    # ``owner/repo`` the token pre-flight check passed against, or
    # ``None`` when it did not run or did not pass.
    preflight_repository: str | None = None
    comparator: _pkg.PRComparator | None = None
    # Worker count for the owner-wide striped merge, derived from the
    # number of distinct repositories in scope.  Carried on the context so
    # the preview/confirm handoff does not have to thread it through as a
    # parameter of its own.
    merge_concurrency: int = 1
    source_pr: PullRequestInfo | None = None
    progress_tracker: MergeProgressTracker | None = None
    all_similar_prs: list[tuple[PullRequestInfo, ComparisonResult]] = field(
        default_factory=list
    )
    # Owner-wide only: one message per repository that could not be
    # scanned, kept for the results document.
    scan_errors: list[str] = field(default_factory=list)
