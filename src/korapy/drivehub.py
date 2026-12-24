"""The drive side of the hub: composition the read paths never reach.

The host read paths take state through `korapy.drivestate` (the
`serve` read through `snapshot` reaches `drivestate`, never `drive`),
so `drive` itself never names `korapy.hub`: the suite asserts the hub
client is unreachable from the host read paths. Everything that
touches the hub module therefore lives here, behind a facade the pass
only duck-types. `drive` catches the facade's drive-local signals
(`drive.HubGone`, `drive.HubConflict`, `drive.HubConfigError`) and
never the hub's own errors. Only CLI-side code imports `drivehub`
and `drive` (`cli`, `hubcli`, `why`).
"""

import argparse
import sqlite3
import sys
import time

from korapy import accounts, board, dashboardapi, diskcli, drive, drivestate, gc
from korapy import forge as forgeiface
from korapy import freeze, pause
from korapy import hub as hubmod
from korapy import merge
from korapy import mergerefusals
from korapy import paths, pipeline, projects, quota, settings, syncli, trackers
from korapy import tracker as trackeriface
from korapy.github import forge as ghforge
from korapy.github import gh
from korapy.github.gh import paced_run_with_reset_wait

#: The reset-wait bound for the pass's own forge: zero, so a merge
#: that trips a rate limit gives up at once and waits for the next
#: pass instead of holding the drive lock until the reset.
DRIVE_MERGE_BUDGET_S = 0


def in_pass_gh_run(
    args,
    *,
    caller="drive-merge",
    run=None,
    pacer=None,
    now=None,
    sleep=None,
    stop=None,
    **kwargs,
):
    """One `gh` call for the pass's own forge, with no reset wait.

    The same `paced_run_with_reset_wait` the other callers use, but
    with `DRIVE_MERGE_BUDGET_S`: a rate-limited merge is left for the
    next pass. Merges are forge actions, so they draw the agent class,
    spending the reserve the loop's own reads stop at. The call log
    tag is `drive-merge`, apart from the loop reads' `drive`, so
    `gh-calls` attributes pass merges on their own. `caller` is the
    call-log tag the runner logs (the pass's own forge merges as
    `drive-merge`; the pass's linked-pull label reads as `drive`).
    `run`, `pacer`, `now`, `sleep` and `stop` are injected for tests
    and default to the real ones. Any other keyword passes through to
    the paced runner, defaulting to the merge bound and class, so a
    caller that names one (a `priority=` or `budget_s=` override)
    paces instead of failing on the seam.
    """
    kwargs.setdefault("budget_s", DRIVE_MERGE_BUDGET_S)
    kwargs.setdefault("priority", gh.AGENT_PRIORITY)
    return paced_run_with_reset_wait(
        args,
        run=run,
        pacer=pacer,
        now=now,
        sleep=sleep,
        stop=stop,
        caller=caller,
        **kwargs,
    )


def in_pass_forge(resolved=None, carried=None):
    """The pass's own forge: merges through `in_pass_gh_run`.

    The one forge the dispatch pass merges with, so a rate-limited
    merge defers to the next pass instead of sleeping out the reset
    while holding the drive lock. `resolved` is the pass's already
    resolved host settings (None resolves live): the transport choice
    never costs the pass a second settings load. `carried` is the
    pass's shared transport; with one, the forge shares the entries'
    token subprocess and keep-alive set instead of building its own.
    Each gate read costs its own repo-object read: the pass reads
    each repository once, so no branch-name cache is kept.
    """
    from korapy.github import transport as ghtransport

    if ghtransport.http_selected(resolved):
        if carried is None:
            carried = ghtransport.HttpTransport()
        return ghforge.GithubForge(
            lambda args, **kwargs: in_pass_gh_run(args, run=carried, **kwargs),
            graphql_run=carried,
            caller="drive-merge",
            priority=gh.AGENT_PRIORITY,
        )
    return ghforge.GithubForge(
        in_pass_gh_run,
        caller="drive-merge",
        priority=gh.AGENT_PRIORITY,
    )


class HubMode:
    """One pass's hub conversation: propose first, short-circuit when down.

    `client` is the injected hub seam (a `hub.HubClient` or a fake with
    the same methods); `host_id` is this host's operator-assigned id.
    The first `HubUnreachable` flips `down` and every later call raises
    `drive.HubGone` without touching the client, so a dead hub costs
    one failed call per pass. A hub conflict surfaces as
    `drive.HubConflict` carrying the holder, and a hub usage error as
    `drive.HubConfigError`, so callers never name the hub module. Hub
    mode is the presence of this object: with no hub configured the
    pass never builds one and makes zero hub calls (single-host
    behavior is the absence of the step, not a client pointed at
    localhost).
    """

    def __init__(self, client, host_id):
        self.client = client
        self.host_id = host_id
        self.down = False
        self.table: dict = {}

    def epoch_of(self, repo, number):
        """The hub's fencing epoch for (`repo`, `number`), for the stuck check.

        `None` when the hub shows no row; raises `drive.HubGone` when
        the hub is down, which the stuck sweep reports as unreadable
        and skips. The pass refreshes `table` from the reconnect, so
        this never serves an epoch a re-grant just replaced.
        """
        if self.down:
            raise drive.HubGone("hub unreachable")
        return self.table.get((repo, number))

    def _call(self, call):
        if self.down:
            raise drive.HubGone("hub unreachable")
        try:
            return call()
        except hubmod.HubUnreachable as err:
            self.down = True
            raise drive.HubGone(str(err)) from None
        except hubmod.HubVersionError as err:
            raise drive.HubConfigError(str(err)) from None
        except hubmod.HubError as err:
            raise drive.HubConfigError(str(err)) from None

    def _proposing(self, call):
        try:
            return self._call(call)
        except hubmod.Conflict as err:
            raise drive.HubConflict(err.holder) from None

    def fetch(self):
        """Every hub claim row plus the hub clock, for the reconnect compare.

        Returns ``(rows, hub_now)``: ``hub_now`` is the hub's clock, or
        None when an older hub answers without one. The verdict compares
        ``lease_expires`` (hub clock) against it, never the local clock.
        """
        return self._call(lambda: self.client.claims_with_now())

    def propose(self, repo, number, agent):
        """Grant or refuse one claim: the receipt, or `HubConflict`."""
        return self._proposing(lambda: self.client.propose(repo, number, agent))

    def renew(self, repo, number, agent, epoch):
        """Extend a live lease without changing its epoch, or `HubConflict`."""
        return self._proposing(lambda: self.client.renew(repo, number, agent, epoch))

    def release(self, repo, number, agent, epoch):
        """Release a hub row the host holds nothing for. Returns the kept epoch."""
        return self._proposing(lambda: self.client.release(repo, number, agent, epoch))

    def heartbeat(self, store, *, stop_unit, out, err, now):
        """One beat: renew every locally held managed claim.

        Builds one renewal entry per locally held managed claim and
        posts the batch through the client, so a lease never lapses
        while its agent runs even when passes run minutes apart. A
        refused entry naming a live other holder fences through
        `drive.drop_stale_claim` (stop, drop locally, never touch the
        hub row), exactly like the reconnect rule: either the foreign
        refusal with no holder key, or a holder naming another owner.
        A refusal with an empty holder (the hub shows no row) or
        naming this host (a lapsed self lease the pass re-grants) is
        kept with a log line, matching the reconnect rule. A beat
        racing a concurrent pass re-reads the local claim first and
        leaves a claim whose epoch moved past the refused entry
        held: the refusal answers an older epoch, not the live one. A
        reply without a renewals list is `drive.HubConfigError` (exit
        4); a down hub is `drive.HubGone` (exit 3, retry later).
        Returns the hub clock from the reply, or None when an older
        hub answers without one. Steps are idempotent, so a beat cut
        mid-loop is safe to re-run.
        """
        try:
            items = store.items()
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"korapy heartbeat: hub renewals unreadable ({problem}), skipped", file=err)
            return None
        entries = []
        for item in items:
            try:
                claim = store.claim_of(item.repo, item.number)
            except (board.StoreError, sqlite3.Error):
                continue
            if claim is None or not claim.agent:
                continue
            if not drive.is_managed_agent(claim.agent):
                continue
            entries.append(hubmod.renewal_entry(claim.repo, claim.number, claim.agent, claim.epoch))
        reply = self._call(lambda: self.client.heartbeat(entries))
        if not isinstance(reply, dict) or not isinstance(reply.get("renewals"), list):
            raise drive.HubConfigError("hub heartbeat answered without a renewals list")
        hub_now = hubmod.as_hub_now(reply.get("now"))
        answers = reply["renewals"]
        by_ticket = {}
        for answer in answers:
            if not isinstance(answer, dict):
                continue
            try:
                by_ticket[(answer["repo"], answer["number"])] = answer
            except KeyError:
                continue
        for entry in entries:
            answer = by_ticket.get((entry["repo"], entry["number"]))
            if answer is None:
                print(
                    f"{entry['repo']}#{entry['number']}: heartbeat answered nothing, left held",
                    file=out,
                )
                continue
            if answer.get("ok"):
                continue
            ref = f"{entry['repo']}#{entry['number']}"
            try:
                current = store.claim_of(entry["repo"], entry["number"])
            except (board.StoreError, sqlite3.Error) as problem:
                print(f"{ref}: heartbeat re-read unreadable ({problem}), left held", file=out)
                continue
            if current is None or current.epoch != entry["epoch"]:
                print(
                    f"{ref}: local claim moved past the refused beat entry, left held",
                    file=out,
                )
                continue
            holder = answer.get("holder")
            if isinstance(holder, dict) and holder.get("agent"):
                if holder.get("host_id") == self.host_id and holder.get("agent") == entry["agent"]:
                    print(
                        f"{ref}: hub holder is this host, left held for the pass to re-grant",
                        file=out,
                    )
                    continue
            elif answer.get("status") != 409 or "holder" in answer:
                print(f"{ref}: hub shows no live holder, claim kept", file=out)
                continue
            drive.drop_stale_claim(
                store,
                entry["repo"],
                entry["number"],
                stop_unit=stop_unit,
                out=out,
                now=now,
            )
        return hub_now

    def reconcile(self, store, *, stop_unit, out, err, now):
        """Section-3 steps 2-4: fetch, fence the stale, re-adopt the live.

        Compares the hub claims table against locally held claims,
        ticket by ticket, in store order. The live-or-lapsed verdict
        compares `lease_expires` (hub clock) against the hub clock
        from the fetch, never the local clock, so a skewed local clock
        changes nothing; with no hub clock (an older hub) the verdict
        falls back to `now`. A local claim the hub shows
        under a newer epoch or a different holder is fenced through
        `drive.drop_stale_claim` (stop, drop locally, never touch the
        hub row). A live row renews a live lease or re-grants a lapsed
        one, adopting the bumped epoch locally; a hub 409 in either
        case fences instead. Hub rows naming this host with no local
        record are released unconditionally. A local claim the hub
        shows no row for, or an older epoch for, is kept with a log
        line, as is any foreign local claim: the pass never touches
        those. Raises `drive.HubGone` when the hub is down. Returns
        the post-reconcile hub epoch table {(repo, number): epoch} for
        the stuck check and stores it as `table`: re-grants update it,
        so the sweep never reads an epoch it just replaced. A failing
        row defers that ticket instead of aborting the loop. Steps are
        idempotent, so a pass cut mid-reconcile is safe to re-run.
        """
        remote, hub_now = self.fetch()
        if hub_now is None:
            hub_now = now
        by_ticket = {(row["repo"], row["number"]): row for row in remote}
        table = {key: row["epoch"] for key, row in by_ticket.items()}
        self.table = table
        try:
            items = store.items()
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"korapy drive: hub reconcile unreadable ({problem}), skipped", file=err)
            return table
        held: set = set()
        for item in items:
            ref = f"{item.repo}#{item.number}"
            try:
                claim = store.claim_of(item.repo, item.number)
            except (board.StoreError, sqlite3.Error) as problem:
                print(f"{ref}: hub reconcile unreadable ({problem}), left held", file=out)
                continue
            if claim is None or not claim.agent:
                continue
            held.add((claim.repo, claim.number))
            row = by_ticket.get((claim.repo, claim.number))
            if row is None:
                print(f"{ref}: hub shows no row, claim kept", file=out)
                continue
            if not drive.is_managed_agent(claim.agent):
                print(f"{ref}: foreign local claim by `{claim.agent}`, never touched", file=out)
                continue
            if (
                row["host_id"] == self.host_id
                and row["agent"] == claim.agent
                and row["epoch"] == claim.epoch
            ):
                if row["lease_expires"] > hub_now:
                    try:
                        self.renew(claim.repo, claim.number, claim.agent, claim.epoch)
                    except drive.HubConflict:
                        drive.drop_stale_claim(
                            store, claim.repo, claim.number, stop_unit=stop_unit, out=out, now=now
                        )
                    continue
                try:
                    receipt = self.propose(claim.repo, claim.number, claim.agent)
                except drive.HubConflict:
                    drive.drop_stale_claim(
                        store, claim.repo, claim.number, stop_unit=stop_unit, out=out, now=now
                    )
                    continue
                try:
                    store.claim(
                        claim.repo,
                        claim.number,
                        claim.agent,
                        claim.host,
                        now=now,
                        epoch=receipt.epoch,
                    )
                except (
                    board.Claimed,
                    board.ExternalItem,
                    board.StoreError,
                    sqlite3.Error,
                ) as problem:
                    print(f"{ref}: re-grant adoption refused ({problem}), left held", file=out)
                    continue
                table[(claim.repo, claim.number)] = receipt.epoch
                print(
                    f"{ref}: re-granted on reconnect, adopted hub epoch {receipt.epoch}",
                    file=out,
                )
                continue
            if (
                row["host_id"] == self.host_id
                and row["agent"] == claim.agent
                and row["epoch"] < claim.epoch
            ):
                print(
                    f"{ref}: hub epoch {row['epoch']} is older than local epoch"
                    f" {claim.epoch}, claim kept",
                    file=out,
                )
                continue
            drive.drop_stale_claim(
                store, claim.repo, claim.number, stop_unit=stop_unit, out=out, now=now
            )
        for (repo, number), row in by_ticket.items():
            if row["host_id"] != self.host_id or not row["agent"]:
                continue
            if (repo, number) in held:
                continue
            ref = f"{repo}#{number}"
            try:
                self.release(repo, number, row["agent"], row["epoch"])
            except drive.HubConflict as problem:
                print(f"{ref}: hub release raced ({problem}), left to lapse", file=out)
                continue
            print(f"{ref}: released a hub row with no local claim", file=out)
        return table


def hub_client_for(resolved: settings.Resolved, *, token_path):
    """The hub client for this pass, or None in single-host mode.

    Pure except for storing the token path: with no `hub.url` there
    is no client and the pass makes zero hub calls. With one but no
    `hub.host_id` the pass is refused (`drive.HubConfigError`, exit
    4): a host that cannot name itself must never propose. The client
    reads the token at call time, so construction touches no file.
    """
    url = str(resolved["hub.url"] or "").strip()
    if not url:
        return None
    host_id = str(resolved["hub.host_id"] or "").strip()
    if not host_id:
        raise drive.HubConfigError(
            "hub.url is set but hub.host_id is empty: register this host first"
        )
    return hubmod.HubClient(url, host_id, token_path)


def hub_mode_for(resolved: settings.Resolved, *, token_path):
    """The pass's hub conversation, or None in single-host mode.

    One place for the CLI entry: builds the client and wraps it in a
    `HubMode`, so the pass proposes through the hub and reconciles on
    reconnect. With no `hub.url` there is no mode and the pass makes
    zero hub calls.
    """
    client = hub_client_for(resolved, token_path=token_path)
    if client is None:
        return None
    return HubMode(client, str(resolved["hub.host_id"] or "").strip())


def _forget_refusal(repo, pr, err=None) -> None:
    """Forget one PR's refusal record; a broken record never fails the pass."""
    try:
        mergerefusals.clear(repo, pr)
    except (OSError, ValueError) as problem:
        if err is not None:
            print(
                f"korapy drive: cannot clear the merge refusal record: {problem}",
                file=err,
            )


def _note_refusal(repo, pr, checks, now, err=None, max_age_s=None) -> None:
    """Record one refused evaluation per PR and reason; never fails the pass.

    A closed or merged PR clears the record instead of recording, and
    a refusal with no failing row (a pure wait) records nothing. A
    broken record warns on `err` where the caller has one, and is
    silent otherwise: recording never changes the merge verdict.
    `max_age_s` is the configured refusal window when the caller owns
    it, else the record prunes at the default.
    """
    if merge.closed_pr_state(checks) is not None:
        _forget_refusal(repo, pr, err)
        return
    reason = mergerefusals.reason_from_checks(checks)
    if not reason:
        return
    try:
        mergerefusals.record(repo, pr, reason, now=now, max_age_s=max_age_s)
    except (OSError, ValueError) as problem:
        if err is not None:
            print(f"korapy drive: cannot record the merge refusal: {problem}", file=err)


def merge_candidate_run(candidate, forge, *, max_age_s=None) -> drive.MergeOutcome:
    """One auto-merge attempt through the serialized merge path.

    The drive owns the candidate and the outcome; this adapter owns
    the merge verb and its errors, so the drive never imports the
    forge. A landing becomes a merged outcome (clearing the PR's
    refusal record), a refused evaluation becomes its blocking rows
    (recording the refusal per PR and reason), and a lost lock race, a
    refused or unreachable forge, or a usage error becomes the error:
    the pass logs each and never fails on any of them. A forge timeout
    is unreachable, never a refusal, so it records nothing, and a lost
    race records nothing either (the contention belongs to the lock
    holder, not the PR). `max_age_s` is the pass's resolved
    `merge.refusal_max_age_s` window, so pruning keeps what the
    snapshot still pages; without it the record prunes at the default.
    """
    try:
        result = merge.run_merge(
            candidate.ticket_repo,
            candidate.number,
            candidate.forge_repo,
            candidate.pr_number,
            head_sha=candidate.pin,
            forge=forge,
        )
    except (merge.MergeError, forgeiface.ForgeError) as problem:
        return drive.MergeOutcome(merged=False, merge_sha=None, error=str(problem))
    if result.merged:
        _forget_refusal(candidate.forge_repo, candidate.pr_number)
        return drive.MergeOutcome(merged=True, merge_sha=result.merge_sha)
    if result.exit_code == merge.RACE:
        # Lost the merge-lock race: the attempt never evaluated, so it
        # records nothing. A "lock" refusal would page the PR for a
        # contention that belongs to the lock holder, not the PR; the
        # next pass retries, like the pipeline merge step.
        return drive.MergeOutcome(merged=False, merge_sha=None, error="merge lock held; try later")
    blocked = tuple(
        f"{check.name}: {check.detail}" for check in result.checks if check.status != "ok"
    )
    _note_refusal(
        candidate.forge_repo, candidate.pr_number, result.checks, time.time(), max_age_s=max_age_s
    )
    return drive.MergeOutcome(merged=False, merge_sha=None, blocked=blocked)


def pipeline_merge_step(
    store,
    repo,
    number,
    *,
    now,
    head_sha,
    forge_repo,
    pr_number,
    ticket_repo,
    claim,
    forge,
    tracker=None,
    out=None,
    err=None,
    events=None,
    checks_state,
    merged_closed,
    cwd=None,
    max_age_s=None,
) -> str:
    """One `merging` pipeline row's merge step; returns the resulting stage.

    The loop-owned half of the docs/22 section 2 merge rule: the pass
    derives the row's event through `pipeline.derive_event` from reads
    it already made (the hand-merged ticket, the linked pull's checks
    state), then executes through `pipeline.advance` and the existing
    seams. A pending checks read derives no event, so the stage is kept
    and nothing is called; a failing checks read moves the row back to
    `verdict_ready` with no merge attempt. A green read merges
    in-process through the same serialized `merge.run_merge` path as
    `korapy merge` (the per-repo lock, the head pinned to the approved
    review head): a landing moves the row to `done` and releases the
    claim, a lost lock race (exit 2) keeps `merging` for the next pass,
    and a refusal (a moved head, a failed precondition on the approved
    head) moves the row to `stuck` with the refused head recorded,
    one journal line naming the cause, and the `needs-decision`
    label routed to the maintainer. A
    hand-merged ticket moves straight to `done` and releases the claim.

    `forge` is the pass's own forge and is required, so a missing seam
    fails closed instead of silently skipping the merge; `claim` is the
    live claim the `done` move releases and is required too. The two
    reads are required keywords with no defaults, so a caller that
    omits them fails instead of merging on an assumed state:
    `checks_state` is one of `"passing"`, `"pending"` or `"failing"`
    (anything else raises `ValueError`), and `merged_closed` says
    whether the ticket already merged by hand. `max_age_s` is the
    pass's resolved `merge.refusal_max_age_s` window, so pruning keeps
    what the snapshot still pages; without it the record prunes at the
    default. With no tracker a refusal
    keeps `merging` (the routing write is deferred, never dropped
    silently), as does an unreachable forge or a usage error, and a
    lost release race leaves the recorded `done` stage in place. A
    refusal that names only the checks row is the same fact the
    `checks_red` cell owns with a later timestamp (CI flipped, or fell
    back to pending, between the pass read and the in-lock re-read),
    so it routes the same way: failing back to `verdict_ready` with no
    label, pending keeping `merging`. Every move goes through
    `pipeline.advance`: the table stays the one decider. Only the
    section 1 `merging` row cells move here (`checks_red`,
    `checks_green`, `merged_closed`, `merge_refused`); any other stored
    stage is a caller bug and raises ValueError.
    """
    if forge is None:
        raise TypeError("pipeline_merge_step needs a forge seam")
    if claim is None:
        raise TypeError("pipeline_merge_step needs a claim to release")
    if checks_state not in ("passing", "pending", "failing"):
        raise ValueError(f"pipeline_merge_step needs a known checks_state, not {checks_state!r}")
    row = store.pipeline_get(repo, number)
    stage = row["stage"] if row is not None else None
    if stage != "merging":
        raise ValueError(
            f"pipeline_merge_step needs a merging row for {repo}#{number}, not {stage!r}"
        )
    fix_rounds = row["fix_rounds"]
    ref = f"{repo}#{number}"
    if checks_state == "passing":
        event = pipeline.derive_event("merging", merged_closed=merged_closed, checks_green=True)
    elif checks_state == "pending":
        event = pipeline.derive_event("merging", merged_closed=merged_closed, checks_pending=True)
    else:
        event = pipeline.derive_event("merging", merged_closed=merged_closed, checks_red=True)
    if event is None:
        if err is not None:
            print(
                f"korapy drive: not merged {forge_repo}#{pr_number} for {ref}: "
                "checks pending; stage kept",
                file=err,
            )
        return "merging"
    if event in ("merged_closed", "checks_red"):
        next_stage, _ = pipeline.advance("merging", event)
        store.pipeline_set(repo, number, next_stage, now=now, fix_rounds=fix_rounds)
        if event == "merged_closed":
            _forget_refusal(forge_repo, pr_number, err)
            _release_merged(store, repo, number, claim, now=now, out=out)
            if err is not None:
                print(f"korapy drive: {ref} already merged; released the claim", file=err)
            return next_stage
        if err is not None:
            print(
                f"korapy drive: not merged {forge_repo}#{pr_number} for {ref}: "
                "checks failing; back to verdict_ready",
                file=err,
            )
        return next_stage
    try:
        result = merge.run_merge(
            ticket_repo,
            number,
            forge_repo,
            pr_number,
            head_sha=head_sha,
            forge=forge,
            cwd=cwd,
        )
    except merge.MergeError as problem:
        if err is not None:
            print(f"korapy drive: cannot merge {ref}: {problem}; stage kept", file=err)
        return "merging"
    except forgeiface.ForgeError as problem:
        if err is not None:
            print(
                f"korapy drive: cannot merge {ref}: forge unreachable ({problem}); stage kept",
                file=err,
            )
        return "merging"
    if result.merged:
        next_stage, _ = pipeline.advance("merging", "merged_closed")
        store.pipeline_set(repo, number, next_stage, now=now, fix_rounds=fix_rounds)
        _forget_refusal(forge_repo, pr_number, err)
        _release_merged(store, repo, number, claim, now=now, out=out)
        if err is not None:
            print(
                f"korapy drive: merged {forge_repo}#{pr_number} for {ref} at {result.merge_sha}",
                file=err,
            )
        return next_stage
    if result.exit_code == merge.RACE:
        if err is not None:
            print(
                f"korapy drive: not merged {forge_repo}#{pr_number} for {ref}: "
                "merge lock held; stage kept",
                file=err,
            )
        return "merging"
    failing = [check for check in result.checks if check.status != merge.OK_S]
    cause = "; ".join(f"{check.name}: {check.detail}" for check in failing) or "merge refused"
    if failing and all(check.name == "checks" for check in failing):
        if all(check.status == merge.PENDING for check in failing):
            if err is not None:
                print(
                    f"korapy drive: not merged {forge_repo}#{pr_number} for {ref}: "
                    "checks pending at merge time; stage kept",
                    file=err,
                )
            return "merging"
        back, _ = pipeline.advance("merging", "checks_red")
        store.pipeline_set(repo, number, back, now=now, fix_rounds=fix_rounds)
        _note_refusal(forge_repo, pr_number, result.checks, now, err, max_age_s=max_age_s)
        if err is not None:
            print(
                f"korapy drive: not merged {forge_repo}#{pr_number} for {ref}: "
                "checks failed at merge time; back to verdict_ready",
                file=err,
            )
        return back
    refused = pipeline.derive_event("merging", merge_refused=True)
    if refused is None:
        raise ValueError("merging must derive merge_refused")
    _note_refusal(forge_repo, pr_number, result.checks, now, err, max_age_s=max_age_s)
    next_stage, _ = pipeline.advance("merging", refused)
    if tracker is None:
        if err is not None:
            print(
                f"korapy drive: merge refused for {ref} ({cause}); no tracker, stage kept",
                file=err,
            )
        return "merging"
    try:
        tracker.add_label(repo, number, trackeriface.NEEDS_DECISION)
    except trackeriface.TrackerError as problem:
        if err is not None:
            print(f"korapy drive: {ref}: needs-decision write failed ({problem})", file=err)
        return "merging"
    store.pipeline_set(
        repo, number, next_stage, now=now, fix_rounds=fix_rounds, stuck_head=head_sha
    )
    if events is not None:
        events.append({"event": "merge_refused", "at": now, "ticket": ref, "cause": cause})
    if err is not None:
        print(f"korapy drive: merge refused for {ref} ({cause}); moved to stuck", file=err)
    return next_stage


def pipeline_stuck_step(
    store,
    repo,
    number,
    *,
    now,
    observed_head,
    checks_state,
    merged_closed=False,
    decision_cleared=False,
    out=None,
    err=None,
    events=None,
) -> str:
    """One `stuck` pipeline row's head-green release; returns the resulting stage.

    The loop-owned half of the ticket 2235 rule: a stuck ticket whose
    pull head changed and whose CI is green at the new head leaves
    `stuck` for `sent_back` with the fix-round count reset, so the
    next pass looks at it again (a review, or a resume for
    conflicts). A new red head, a pending read, the same head, or no
    pull at all keeps `stuck`. A ticket stuck on review findings
    stays stuck at the same head: only a new head releases it.

    `observed_head` is the linked pull's head now (None when the pass
    read no pull) and `checks_state` one of `"passing"`, `"pending"`
    or `"failing"` (anything else raises `ValueError`); both are
    reads the pass already makes, so the step takes plain data and
    the caller injects the CI read. The row must carry `stuck`
    (anything else is a caller bug and raises ValueError). A release
    moves through `pipeline.advance`, clears the recorded stuck head,
    logs once with the head, and appends one `unstick` journal entry:
    the stage move itself makes the log fire-once per head under the
    single-pass assumption (two overlapping passes could both derive
    the release before either moves the stage). Any other derived
    event (a hand merge, a clearing decision) is left for its owner
    with the stage kept.
    """
    if checks_state not in ("passing", "pending", "failing"):
        raise ValueError(f"pipeline_stuck_step needs a known checks_state, not {checks_state!r}")
    row = store.pipeline_get(repo, number)
    stage = row["stage"] if row is not None else None
    if stage != "stuck":
        raise ValueError(
            f"pipeline_stuck_step needs a stuck row for {repo}#{number}, not {stage!r}"
        )
    ref = f"{repo}#{number}"
    checks = {
        "passing": {"checks_green": True},
        "pending": {"checks_pending": True},
        "failing": {"checks_red": True},
    }[checks_state]
    event = pipeline.derive_event(
        "stuck",
        merged_closed=merged_closed,
        decision_cleared=decision_cleared,
        stuck_head=row.get("stuck_head"),
        observed_head=observed_head,
        **checks,
    )
    if event != "head_green":
        if (
            row.get("stuck_head") is None
            and observed_head
            and not merged_closed
            and not decision_cleared
        ):
            # A row that predates the recording has no head to compare
            # against, so it cannot tell a review-findings stick from a
            # checks stick. Adopt the head seen now as its baseline and
            # keep the stage; only a later new head releases it.
            store.pipeline_set(
                repo,
                number,
                "stuck",
                now=now,
                fix_rounds=row["fix_rounds"],
                stuck_head=observed_head,
            )
            if err is not None:
                print(
                    f"korapy drive: {ref} stuck head recorded at {observed_head}; stage kept",
                    file=err,
                )
        return "stuck"
    next_stage, _ = pipeline.advance("stuck", event)
    store.pipeline_set(repo, number, next_stage, now=now, fix_rounds=0)
    if events is not None:
        events.append({"event": "unstick", "at": now, "ticket": ref, "head": observed_head})
    if out is not None:
        print(f"{ref}: unstuck at {observed_head}; back to sent_back", file=out)
    if err is not None:
        print(f"korapy drive: {ref} unstuck at {observed_head}; back to sent_back", file=err)
    return next_stage


def _release_merged(store, repo, number, claim, *, now, out=None) -> None:
    """Release the claim behind a merged ticket; a lost race stays held.

    The `done` stage is already recorded, so a release refused by a
    re-claim only logs: the stage is the truth and the next pass reads
    it.
    """
    if claim is None:
        raise TypeError("_release_merged needs a claim to release")
    ref = f"{repo}#{number}"
    try:
        store.release(repo, number, claim.agent, claim.epoch, now=now)
    except board.Claimed:
        if out is not None:
            print(f"{ref}: done release raced a re-claim, left held", file=out)


def cmd_drive_reclaim(args: argparse.Namespace) -> int:
    """Run the loop's bounded hygiene sweep on demand (the `drive reclaim` verb)."""
    try:
        host_settings = settings.load(root=None)
    except settings.SettingsError as problem:
        print(f"korapy drive reclaim: {problem}", file=sys.stderr)
        return drive.USAGE
    try:
        registered = projects.load_all()
    except projects.ProjectsError as problem:
        print(f"korapy drive reclaim: {problem}", file=sys.stderr)
        return drive.USAGE
    moment = time.time()
    max_paths = getattr(args, "max_paths", None)
    if max_paths is None:
        max_paths = host_settings["reclaim.max_paths"]
    return drive.manual_reclaim(
        [project.root for project in registered],
        now=moment,
        out=sys.stdout,
        err=sys.stderr,
        max_paths=max_paths,
        make_remove=diskcli.production_remove,
        remove_image=diskcli.production_remove_image,
        scan=diskcli.production_scan,
        list_images=diskcli.production_list_images,
        list_containers=diskcli.production_list_containers,
        resolve_tags=diskcli.production_live_tags,
        entries=drive.production_registry_entries(),
        live=diskcli.production_live(),
        entries_fn=drive.production_registry_entries,
        live_fn=diskcli.production_live,
        list_worktrees=lambda root, setting: diskcli.ticket_worktrees(root, setting, run=gc.git),
        worktrees_setting=host_settings["git.worktrees"],
        state_path=drive.reclaim_stamp_path(),
        as_json=bool(getattr(args, "json", False)),
        gc_plan=gc.plan,
        pr_index_fn=diskcli.production_pr_index,
        git_run=gc.git,
    )


def cmd_drive(args: argparse.Namespace) -> int:
    """Run one dispatch pass over the board store (the `drive` verb)."""
    if getattr(args, "drive_verb", None) == "reclaim":
        if getattr(args, "plan", False):
            print(
                "korapy drive: --plan changes nothing, reclaim reclaims; pick one",
                file=sys.stderr,
            )
            return drive.USAGE
        return cmd_drive_reclaim(args)
    if getattr(args, "json", False) and not getattr(args, "plan", False):
        print("korapy drive: --json prints the plan as JSON; use it with --plan", file=sys.stderr)
        return drive.USAGE
    if getattr(args, "drive_verb", None) == "install-timer":
        if getattr(args, "plan", False):
            print(
                "korapy drive: --plan changes nothing, install-timer installs; pick one",
                file=sys.stderr,
            )
            return drive.USAGE
        return drive.cmd_install_timer(args)
    if getattr(args, "drive_verb", None) == "note-failure":
        if getattr(args, "plan", False):
            print(
                "korapy drive: --plan changes nothing, note-failure records; pick one",
                file=sys.stderr,
            )
            return drive.USAGE
        return drive.cmd_note_failure(args)
    try:
        held = pause.hard_holds(drivestate.hard_pause_path())
    except paths.PathError as problem:
        print(f"korapy drive: {problem}", file=sys.stderr)
        return drive.USAGE
    except OSError as problem:
        print(f"korapy drive: cannot read the hard pause file: {problem}", file=sys.stderr)
        return drive.USAGE
    if held is not None:
        print(f"korapy drive: hard paused: {held}", file=sys.stderr)
        return drive.OK
    try:
        store = board.open_store()
    except board.StoreError as problem:
        print(f"korapy drive: {problem}", file=sys.stderr)
        return drive.USAGE
    with store:
        try:
            host_settings = settings.load(root=None)
            max_starts = host_settings["drive.max_starts_per_day"]
            hold_label = host_settings["board.hold_label"]
            hub_url = host_settings["hub.url"]
            refusal_max_age_s = host_settings["merge.refusal_max_age_s"]
            quota_refresh_override = quota.refresh_override(host_settings)
        except settings.SettingsError as problem:
            print(f"korapy drive: {problem}", file=sys.stderr)
            return drive.USAGE
        try:
            load_per_cpu, max_load_factor, max_unknown_passes = drive.production_load_inputs(
                host_settings
            )
        except drive.admission.LimitsError as problem:
            print(f"korapy drive: {problem}", file=sys.stderr)
            return drive.USAGE
        streak_path = drive.unknown_streak_path()
        hub = None
        if not args.plan and str(hub_url or "").strip():
            try:
                hub = hub_mode_for(host_settings, token_path=paths.hub_token_path())
            except (drive.HubConfigError, paths.PathError) as problem:
                print(f"korapy drive: {problem}", file=sys.stderr)
                return drive.USAGE
        if args.plan:
            moment = time.time()
            inputs, note, problem = drive.production_plan_inputs(now=moment, git=syncli.git)
            if problem is not None:
                print(f"korapy drive: {problem}", file=sys.stderr)
                return drive.USAGE
            if note is not None:
                print(f"korapy drive: {note}", file=sys.stderr)
            registered = inputs["registered"]
            backfill_config, backfill_problem = drive.backfill_config_for_pass(
                registered, inputs["driven"], host_settings
            )
            if backfill_problem is not None:
                print(f"korapy drive: {backfill_problem}", file=sys.stderr)
                return drive.USAGE
            triage_release_config, triage_release_problem = drive.triage_release_config_for_pass(
                registered, inputs["driven"], host_settings
            )
            if triage_release_problem is not None:
                print(f"korapy drive: {triage_release_problem}", file=sys.stderr)
                return drive.USAGE
            # The plan lists pulls read-only through the same per-repo
            # trackers as the claiming pass, so its rows gate on the
            # same open-pull check instead of deciding on less. No
            # store: the listing revalidates against a pass-local
            # memory etag map, so the plan changes nothing.
            index_for, problem = drive.production_pull_index(
                registered, inputs["resolved"], git=syncli.git
            )
            if problem is not None:
                print(f"korapy drive: {problem}", file=sys.stderr)
                return drive.USAGE
            return drive.run_pass(
                plan=True,
                index_for=index_for,
                store=store,
                lock_path=drive.lock_path(),
                out=sys.stdout,
                err=sys.stderr,
                hold_label=hold_label,
                pause_path=drive.pause_path(),
                hard_pause_path=drive.hard_pause_path(),
                freeze_path=freeze.freeze_path(),
                projects_fn=lambda: registered,
                agent_states=inputs["agent_states"],
                finished_for=inputs["finished_for"],
                agent_roles=inputs["agent_roles"],
                agent_tickets=inputs["agent_tickets"],
                live_units=inputs["live_units"],
                repo_map=inputs["repo_map"],
                review_reader=inputs["review_reader"],
                driven=inputs["driven"],
                as_json=getattr(args, "json", False),
                forge=in_pass_forge(resolved=host_settings),
                held_worktrees=inputs["held_worktrees"],
                load_per_cpu=load_per_cpu,
                max_load_factor=max_load_factor,
                max_unknown_passes=max_unknown_passes,
                unknown_streak_path=streak_path,
                worker_resumes=inputs.get("worker_resumes"),
                operators=inputs.get("operators"),
                worker_resume_max=host_settings["drive.worker_resume_max"],
                worker_resume_backoff_s=host_settings["drive.worker_resume_backoff_s"],
                project_order=drive.ordered_projects(
                    [project.name for project in registered],
                    orders=drive.sync_order_for(registered),
                ),
                read_starvation_path=drive.read_starvation_path(),
                pacer_starvation_path=drive.pacer_starvation_path(),
                backfill_config=backfill_config,
                backfill_day_path=drive.backfill_day_path(),
                backfill_today=drivestate._day_string(moment),
                triage_release_config=triage_release_config,
                triage_release_day_path=drive.triage_release_day_path(),
                triage_release_today=drivestate._day_string(moment),
            )
        try:
            registered = projects.load_all()
        except projects.ProjectsError as problem:
            print(f"korapy drive: {problem}", file=sys.stderr)
            return drive.USAGE
        resolved = {}
        for project in registered:
            try:
                names = settings.repo_names(project.root)
            except settings.SettingsError as err:
                print(f"korapy drive: {err}", file=sys.stderr)
                return drive.USAGE
            entries, problem = syncli.repo_operators(project.root, names, syncli.git)
            if problem is not None:
                print(f"korapy drive: {problem}", file=sys.stderr)
                return drive.USAGE
            resolved[project.root] = entries
        operators, problem = drive.production_operators(registered, syncli.git, resolved=resolved)
        if problem is not None:
            print(f"korapy drive: {problem}", file=sys.stderr)
            return drive.USAGE
        problem = drive.shared_hold_label_problem(registered, syncli.git, resolved=resolved)
        if problem is not None:
            print(f"korapy drive: {problem}", file=sys.stderr)
            return drive.USAGE
        from korapy.github import transport as ghtransport

        # One shared transport for the whole pass: every entry and the
        # pass forge read through it, so the pass costs one token
        # subprocess and one keep-alive set. The host settings already
        # resolve the transport choice, so building it costs no extra
        # load; on the `gh` fallback there is nothing to share.
        # `spent`/`revalidated` aggregate on it for the pass.
        pass_transport = (
            ghtransport.HttpTransport(etags=store)
            if ghtransport.http_selected(host_settings)
            else None
        )
        # The pass's REST allowance, divided between the registered
        # projects by [resources] weight: each project's entries spend
        # their own slice, so the first project can no longer starve
        # the second. Idle projects (no driven repos) lend their share
        # to the active ones. The pass's own forge stays outside it:
        # merges are forge actions on the reserved share.
        driven = {
            project.name: drive.driven_repos(project, resolved=resolved) for project in registered
        }
        backfill_config, backfill_problem = drive.backfill_config_for_pass(
            registered, driven, host_settings
        )
        if backfill_problem is not None:
            print(f"korapy drive: {backfill_problem}", file=sys.stderr)
            return drive.USAGE
        triage_release_config, triage_release_problem = drive.triage_release_config_for_pass(
            registered, driven, host_settings
        )
        if triage_release_problem is not None:
            print(f"korapy drive: {triage_release_problem}", file=sys.stderr)
            return drive.USAGE
        by_name = {project.name: project for project in registered}
        active = {name for name, repos in driven.items() if repos}
        shares = drive.read_allowance_shares(
            {name: projects.weight_of(by_name[name]) for name in active if name in by_name},
            host_settings["drive.rest_max_calls"],
        )
        project_budgets = {
            name: trackers.RestBudget(share, project=name) for name, share in shares.items()
        }
        project_order = drive.ordered_projects(
            [project.name for project in registered],
            orders=drive.sync_order_for(registered),
        )
        by_repo: dict = {}
        for project in registered:
            root_entries = drive.resolved_entries(resolved, project.root)
            mapping, problem = trackers.production_trackers(
                project.root,
                list(root_entries),
                git=syncli.git,
                entries=root_entries,
                etags=store,
                carried=pass_transport,
                rest_budget=project_budgets.get(project.name),
            )
            if problem is not None:
                print(f"korapy drive: {problem}", file=sys.stderr)
                return drive.USAGE
            for entry in mapping.values():
                by_repo.setdefault(entry.tracker_repo, entry.tracker)

        def tracker_factory(repo, _by_repo=by_repo):
            return _by_repo[repo]

        moment = time.time()
        try:
            repo_map = drive.production_repo_maps(registered, resolved=resolved)
            stuck_states, stuck_stale, stuck_tickets = drive.production_stuck_inputs(
                registered, now=moment, mapping=repo_map
            )
            finished_for = drive.production_finished_for(registered, now=moment, mapping=repo_map)
            agent_roles = drive.production_agent_roles(now=moment)
            review_reader = drive.production_review_reader(
                registered, git=syncli.git, mapping=repo_map
            )
        except settings.SettingsError as problem:
            print(f"korapy drive: {problem}", file=sys.stderr)
            return drive.USAGE
        try:
            quota_pool, _ = accounts.pool()
        except accounts.AccountsError as problem:
            print(f"korapy drive: {problem}", file=sys.stderr)
            return drive.USAGE
        quota_refresh_after_s = quota.refresh_after_for(
            drive.union_quota_chains(registered, quota_pool),
            quota_pool,
            override=quota_refresh_override,
        )
        forge = in_pass_forge(resolved=host_settings, carried=pass_transport)
        hold_labels, hold_disagreements = drive.hold_labels_for(registered)

        # Board-backed item reads target issues. PR labels always live on the repository.
        # Each pull runner spends its own project's slice like every
        # entry runner, so linked-pull reads count toward
        # `drive.rest_max_calls` and stop early once the slice is spent.
        def pull_run(args, run=pass_transport, **kwargs):
            kwargs.setdefault("caller", "drive")
            return in_pass_gh_run(args, run=run, **kwargs)

        pull_trackers = {
            name: trackers.production_tracker(run=budget.wrap(pull_run))
            for name, budget in project_budgets.items()
        }
        pull_fallback = trackers.production_tracker(run=pull_run)

        def pull_labels(repo, number):
            name = drive.driving_project(driven, repo)
            tracker = pull_trackers.get(name, pull_fallback)
            return list(tracker.item(repo, number).labels)

        def record_research_event(project, repo, number, findings_body):
            from korapy import coordevents
            from korapy.coord import project_root

            coordevents.record(
                [
                    {
                        "kind": "research",
                        "ref": f"{repo}#{number}",
                        "evidence": drive.research.first_line(findings_body),
                        "state": findings_body,
                    }
                ],
                root=project_root(project),
                kinds=[],
                now=moment,
            )

        # One labels tracker for the whole pass: board repos read answer
        # comments and restore `needs-decision` through the issues API,
        # which works whatever variant the repo's own tracker uses.
        board_labels_tracker = trackers.build_tracker(variant="labels", board=None, max_pages=1)
        code = drive.run_pass(
            plan=False,
            store=store,
            lock_path=drive.lock_path(),
            out=sys.stdout,
            err=sys.stderr,
            hold_label=hold_label,
            read_labels=drive.store_labels(store, moment, pull_labels=pull_labels),
            projects_fn=lambda: registered,
            tracker_factory=tracker_factory,
            operators=operators,
            launcher=drive.production_launcher(
                registered,
                store=store,
                hold_label=hold_label,
                hold_labels=hold_labels,
                hold_disagreements=hold_disagreements,
            ),
            agent_states=stuck_states,
            stale_s=stuck_stale,
            stop_unit=drive.production_stopper(registered, mapping=repo_map),
            restarts_path=drive.restarts_path(),
            stuck_project=lambda repo, number: drive.production_stuck_project(
                registered, repo, mapping=repo_map
            ),
            agent_roles=agent_roles,
            agent_tickets=stuck_tickets,
            finished_for=finished_for,
            journal_path=drive.journal_path(),
            pause_path=drive.pause_path(),
            hard_pause_path=drive.hard_pause_path(),
            freeze_path=freeze.freeze_path(),
            day_path=drive.day_path(),
            max_starts=max_starts,
            hub=hub,
            repo_map=repo_map,
            review_reader=review_reader,
            index_for=drive.pulls_index_for(tracker_factory),
            driven=driven,
            pool=quota_pool,
            quota_refresh_after_s=quota_refresh_after_s,
            merge_run=lambda candidate: merge_candidate_run(
                candidate, forge, max_age_s=refusal_max_age_s
            ),
            forge=forge,
            reprompt_resume=drive.production_reprompt_resume(
                registered,
                store=store,
                hold_label=hold_label,
                now=moment,
                hold_labels=hold_labels,
                hold_disagreements=hold_disagreements,
            ),
            comments_for=drive.research_comments_for(tracker_factory),
            labels_tracker_factory=lambda repo: board_labels_tracker,
            record_event=record_research_event,
            project_order=project_order,
            project_budgets=project_budgets,
            read_starvation_path=drive.read_starvation_path(),
            pacer_starvation_path=drive.pacer_starvation_path(),
            backfill_config=backfill_config,
            triage_release_config=triage_release_config,
            reclaim_make_remove=diskcli.production_remove,
            reclaim_remove_image=diskcli.production_remove_image,
            reclaim_scan=diskcli.production_scan,
            reclaim_list_images=diskcli.production_list_images,
            reclaim_list_containers=diskcli.production_list_containers,
            reclaim_resolve_tags=diskcli.production_live_tags,
            reclaim_entries_fn=drive.production_registry_entries,
            reclaim_live_fn=diskcli.production_live,
            reclaim_list_worktrees=lambda root, setting: diskcli.ticket_worktrees(
                root, setting, run=gc.git
            ),
            reclaim_worktrees_setting=host_settings["git.worktrees"],
            reclaim_max_paths=host_settings["reclaim.max_paths"],
            reclaim_every_s=host_settings["reclaim.every_s"],
            reclaim_state_path=drive.reclaim_stamp_path(),
            reclaim_gc_plan=gc.plan,
            reclaim_pr_index_fn=diskcli.production_pr_index,
            reclaim_git_run=gc.git,
            load_per_cpu=load_per_cpu,
            max_load_factor=max_load_factor,
            max_unknown_passes=max_unknown_passes,
            unknown_streak_path=streak_path,
            starve_log=drive.starve_path(),
            starve_state=drive.starve_state_path(),
            dashboard_api_addr=(
                host_settings["serve.bind"],
                host_settings["serve.port"],
            ),
            dashboard_api_installed=dashboardapi.production_installed(),
            dashboard_api_state_path=drive.dashboard_api_state_path(),
            dashboard_api_alert_after_s=host_settings["drive.dashboard_api_alert_after_s"],
            starve_passes=host_settings["starvation.passes"],
            starve_renotify_s=host_settings["starvation.renotify"],
            worker_resume_max=host_settings["drive.worker_resume_max"],
            worker_resume_backoff_s=host_settings["drive.worker_resume_backoff_s"],
            answered_max_age_s=host_settings["drive.answered_max_age_s"],
            no_checks_grace_s=host_settings["drive.no_checks_grace_s"],
            worker_resume_state_path=drive.worker_resume_path(),
            refused_backoff_max_s=host_settings["drive.refused_backoff_max_s"],
            refused_state_path=drive.refused_resume_path(),
            push_notice_state_path=drivestate.push_notice_path(),
            resume_worktree_of=drive.production_resume_worktree_of(registered, driven, repo_map),
            review_tip_of=drive.production_review_tip_of(registered, driven, repo_map),
        )
        if pass_transport is not None:
            # The pass owned its keep-alive set; drop it now rather
            # than leaving the sockets for the collector. The
            # spent/revalidated split prints with the pass summary,
            # so the 304 saving stays visible beside the REST spend.
            print(
                f"korapy drive: revalidated {pass_transport.revalidated} call(s) "
                "(304, served from cache)",
                file=sys.stderr,
            )
            pass_transport.close()
        return code


def add_parser(sub) -> None:
    """Register `drive` on the top-level subparsers."""
    p = sub.add_parser("drive", help="run one dispatch pass over the board store")
    p.add_argument(
        "--plan",
        action="store_true",
        help="print the candidate table and change nothing",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="print the plan as JSON (with --plan only)",
    )
    verbs = p.add_subparsers(dest="drive_verb", required=False)
    install = verbs.add_parser(
        "install-timer",
        help="install and enable the user timer that repeats the pass",
    )
    # SUPPRESS keeps a verb-last `--plan` intact: a plain default here
    # would overwrite it when the subparser runs.
    install.add_argument(
        "--plan",
        action="store_true",
        default=argparse.SUPPRESS,
        help="refused: installing changes the host, so there is no dry run",
    )
    note = verbs.add_parser(
        "note-failure",
        help="record one failed pass (the failure hook's verb, not a pass)",
    )
    # SUPPRESS keeps a verb-last `--plan` intact, like install-timer above.
    note.add_argument(
        "--plan",
        action="store_true",
        default=argparse.SUPPRESS,
        help="refused: noting a failure changes state, so there is no dry run",
    )
    reclaim = verbs.add_parser(
        "reclaim",
        help="run the loop's bounded hygiene sweep now (same bound and stamp as the pass)",
    )
    # SUPPRESS keeps a verb-last `--plan` intact, like install-timer above.
    reclaim.add_argument(
        "--plan",
        action="store_true",
        default=argparse.SUPPRESS,
        help="refused: reclaiming changes the host, so there is no dry run",
    )
    reclaim.add_argument(
        "--json",
        action="store_true",
        help="print the sweep outcome as JSON",
    )
    reclaim.add_argument(
        "--max-paths",
        type=int,
        default=None,
        metavar="N",
        help="reclaim at most N paths (default: reclaim.max_paths; 0 disables)",
    )
    p.set_defaults(func=cmd_drive)
