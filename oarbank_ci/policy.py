"""Who may run code on your machines: the trust policy, as one pure function.

The watcher and the coordinator both call `decide`, so the checks GitHub shows and the jobs Oarbank runs always agree.

- Private repositories run every open pull request and every push to the configured branches.
- Public repositories run pushes to the configured branches, which someone with write access already merged.
  A pull request runs only if it comes from a branch of the same repository and its author is the owner, a member or
  a collaborator, or if a user with write access approved its exact head commit (`/ci approve` or the console). A new
  push needs a new approval. Pull requests from forks never run on their own.
- Public repositories may use only the lanes in `public_lanes` (default: linux containers and throwaway VMs): never
  a host session, whose account is shared between jobs.
"""
from __future__ import annotations

from dataclasses import dataclass

TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
WRITE_ROLES = frozenset({"admin", "maintain", "write"})
DEFAULT_PUBLIC_LANES = ("linux", "vm")


@dataclass(frozen=True)
class Head:
    repo: str                    # owner/name
    private: bool
    sha: str
    event: str                   # pull_request | push | schedule | manual
    ref: str                     # branch name (the PR's head branch for pull requests)
    pr: int | None = None
    head_repo: str | None = None  # the PR's head repository (owner/name); differs from repo for forks
    author_association: str | None = None
    approved_shas: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Decision:
    run: bool
    reason: str                  # shown on GitHub
    needs_approval: bool = False


def decide(head: Head, public_trust: str = "collaborators") -> Decision:
    """public_trust: "collaborators" (default: same-repo PRs by trusted authors run, others need approval) or
    "approval" (every public PR needs an approval)."""
    if head.event in ("push", "schedule"):
        return Decision(True, "branch push" if head.event == "push" else "scheduled run")
    if head.event == "manual":
        return Decision(True, "started by a maintainer")
    if head.event != "pull_request":
        return Decision(False, f"unknown event {head.event}")
    if head.private:
        return Decision(True, "pull request in a private repository")
    if head.sha in head.approved_shas:
        return Decision(True, "approved by a maintainer for this commit")
    same_repo = head.head_repo == head.repo
    if public_trust == "collaborators" and same_repo and head.author_association in TRUSTED_ASSOCIATIONS:
        return Decision(True, f"pull request by a trusted author ({head.author_association.lower()})")
    why = "from a fork" if not same_repo else "by an outside contributor"
    if public_trust == "approval" and same_repo:
        why = "in a public repository"
    return Decision(False, f"Pull request {why}: waiting for a maintainer to comment `/ci approve` on this commit",
                    needs_approval=True)


def lane_allowed(private: bool, lane: str, public_lanes: tuple[str, ...] = DEFAULT_PUBLIC_LANES) -> bool:
    return private or lane in public_lanes
