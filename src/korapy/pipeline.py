"""The loop-owned pipeline stage model (docs/22, section 1).

Each store row carries `pipeline_stage`, a loop-owned field like the
claim and the agent, plus `pipeline_updated_at` and `fix_rounds`.
Unclaimed tickets carry no stage (null); claiming sets `working`.
`advance` is the one pure transition over plain data: it maps
`(stage, event)` to `(stage, action)` per the section 1 table and
raises on an impossible event instead of guessing. `derive_event`
is the one pure derivation: it maps one row's already-read facts to
exactly one event (or None for wait), in the section 1 precedence
order, scoped to the row's stage. No GitHub call happens here.
"""

#: Stages, in pipeline order (docs/22, section 1).
STAGES = (
    "working",
    "in_review",
    "sent_back",
    "verdict_ready",
    "merging",
    "done",
    "stuck",
    "needs_design",
)

#: Events, derived once per pass from reads the pass already makes.
EVENTS = (
    "worker_finished",
    "record_block",
    "record_approve",
    "checks_red",
    "checks_green",
    "merged_closed",
    "limit_fired",
    "budget_spent",
    "head_green",
    "decision_cleared",
    "design_due",
    "merge_refused",
)

#: Actions, a closed set. `request_design` is the one new action;
#: the rest the pass already performs.
ACTIONS = (
    "none",
    "request_review",
    "request_fix_round",
    "request_merge",
    "request_design",
    "release",
    "flag_stuck",
    "flag_stalled",
)

#: The section 1 transition table: (stage, event) to (stage, action).
#: `budget_spent` shares the `limit_fired` cell: the limit fires in
#: the transition while the budget refusal applies at execution, so
#: the two halves never race for one cell.
_TRANSITIONS = {
    ("working", "worker_finished"): ("in_review", "request_review"),
    ("working", "merged_closed"): ("done", "release"),
    ("in_review", "record_block"): ("sent_back", "request_fix_round"),
    ("in_review", "record_approve"): ("verdict_ready", "none"),
    ("in_review", "merged_closed"): ("done", "release"),
    ("sent_back", "worker_finished"): ("in_review", "request_review"),
    ("sent_back", "record_block"): ("sent_back", "request_fix_round"),
    ("sent_back", "record_approve"): ("verdict_ready", "none"),
    ("sent_back", "merged_closed"): ("done", "release"),
    ("sent_back", "limit_fired"): ("stuck", "flag_stuck"),
    ("sent_back", "budget_spent"): ("stuck", "flag_stuck"),
    ("verdict_ready", "record_block"): ("sent_back", "request_fix_round"),
    ("verdict_ready", "checks_red"): ("sent_back", "request_fix_round"),
    ("verdict_ready", "checks_green"): ("merging", "request_merge"),
    ("verdict_ready", "merged_closed"): ("done", "release"),
    ("merging", "checks_red"): ("verdict_ready", "none"),
    ("merging", "checks_green"): ("merging", "request_merge"),
    ("merging", "merged_closed"): ("done", "release"),
    ("merging", "merge_refused"): ("stuck", "flag_stuck"),
    ("stuck", "merged_closed"): ("done", "release"),
    ("stuck", "head_green"): ("sent_back", "none"),
    ("stuck", "decision_cleared"): ("sent_back", "request_fix_round"),
    ("needs_design", "worker_finished"): ("needs_design", "none"),
    ("needs_design", "merged_closed"): ("done", "release"),
    ("needs_design", "decision_cleared"): ("working", "none"),
    ("needs_design", "design_due"): ("needs_design", "request_design"),
}


def advance(stage, event):
    """The next `(stage, action)` for one row. Pure.

    Takes plain stage and event names; raises ValueError on an
    unknown stage, an unknown event, or an impossible event (a dash
    in the section 1 table), so a derivation bug stays visible
    instead of silently absorbed.
    """
    if stage not in STAGES:
        raise ValueError(f"unknown pipeline stage {stage!r}")
    if event not in EVENTS:
        raise ValueError(f"unknown pipeline event {event!r}")
    try:
        return _TRANSITIONS[(stage, event)]
    except KeyError:
        raise ValueError(f"impossible pipeline event {event!r} in stage {stage!r}") from None


def advance_counted(
    stage,
    event,
    *,
    stored_head,
    stored_rounds,
    observed_head,
    max_fix_rounds,
):
    """One atomic fix-round step. Pure.

    Returns `(new_stage, action, new_rounds, limit_fired)`: the
    `advance` move for `(stage, event)` plus the `fix_rounds` counter
    after the reset-then-increment on (observed head, event), in that
    order, never the reverse. A new observed head resets the count to
    zero first (the rounds were spent against another head), then an
    event whose action orders a fix round (`request_fix_round`)
    increments once; any other event keeps the reset base, so a head
    change racing a send-back neither evades (reset without the
    increment) nor double-counts (increment without the reset) the
    limit. `limit_fired` reads whether the new count runs past
    `max_fix_rounds`. Heads compare opaquely with `!=`, so a new
    head shape resets rather than crashing the pass. The caller stores
    `observed_head` as the new
    stored head on every step. `stored_rounds` must be an integer of
    zero or more and `max_fix_rounds` a positive integer, else
    ValueError; unknown stages, events and impossible events raise
    through `advance`.
    """
    if isinstance(stored_rounds, bool) or not isinstance(stored_rounds, int) or stored_rounds < 0:
        raise ValueError(f"unusable stored fix_rounds {stored_rounds!r}")
    if (
        isinstance(max_fix_rounds, bool)
        or not isinstance(max_fix_rounds, int)
        or max_fix_rounds < 1
    ):
        raise ValueError(f"unusable max_fix_rounds {max_fix_rounds!r}")
    new_stage, action = advance(stage, event)
    base = 0 if observed_head != stored_head else stored_rounds
    new_rounds = base + 1 if action == "request_fix_round" else base
    return new_stage, action, new_rounds, new_rounds > max_fix_rounds


def _truthy(value) -> bool:
    """Whether a derivation input fires: exactly True."""
    return value is True


def derive_event(
    stage,
    *,
    merged_closed=False,
    held=False,
    decision_cleared=False,
    record_block=False,
    record_approve=False,
    checks_red=False,
    checks_green=False,
    checks_pending=False,
    worker_finished=False,
    design_due=False,
    limit_fired=False,
    budget_spent=False,
    merge_refused=False,
    stuck_head=None,
    observed_head=None,
):
    """Exactly one event for one row, or None for wait. Pure.

    Inputs are already-read plain facts: `merged_closed` a merged
    or closed ticket, `held` the maintainer hold label,
    `decision_cleared` a recorded decision plus the removed
    `needs-decision` label, the record grade, the linked-pull
    checks state, `worker_finished` a finished worker round (a
    recorded design in `needs_design`), `design_due` a design round
    owed, the fix-round limit, the execution results
    `budget_spent` (the launch path refusing a fix round the pass
    just ordered) and `merge_refused` (a refused `merging` merge),
    and the stuck release (`stuck_head` the head recorded when the
    row got stuck, `observed_head` the linked pull's head now).
    The last three never derive from reads alone: the caller hands
    in what execution just reported (`budget_spent`, `merge_refused`)
    or compares the two heads, so the two halves of the shared cell
    never race. Precedence follows section 1: merged/closed first
    (it releases even when held), then the hold check (a held row
    derives no event), then decision cleared, then the stuck release
    (a new green head), then the record
    grade, then the checks state, then worker finished (or design
    due), then the limit and the execution results. A pending
    checks read derives no event only in a stage with a checks
    cell (`verdict_ready`, `merging`); elsewhere it falls through
    so an unrelated pending read never masks the row's own event.
    Derivation is scoped to the row's stage: only events with a
    non-dash cell in that row are derived, so an impossible event
    reaching `advance` means a derivation bug. An unknown stage
    raises ValueError, like `advance`.
    """
    if stage not in STAGES:
        raise ValueError(f"unknown pipeline stage {stage!r}")
    if _truthy(merged_closed) and (stage, "merged_closed") in _TRANSITIONS:
        return "merged_closed"
    if _truthy(held):
        return None
    if _truthy(decision_cleared) and (stage, "decision_cleared") in _TRANSITIONS:
        return "decision_cleared"
    if (
        _truthy(checks_green)
        and observed_head
        and stuck_head
        and observed_head != stuck_head
        and (stage, "head_green") in _TRANSITIONS
    ):
        return "head_green"
    if _truthy(record_block) and (stage, "record_block") in _TRANSITIONS:
        return "record_block"
    if _truthy(record_approve) and (stage, "record_approve") in _TRANSITIONS:
        return "record_approve"
    if _truthy(checks_red) and (stage, "checks_red") in _TRANSITIONS:
        return "checks_red"
    if _truthy(checks_green) and (stage, "checks_green") in _TRANSITIONS:
        return "checks_green"
    if _truthy(checks_pending) and (
        (stage, "checks_red") in _TRANSITIONS or (stage, "checks_green") in _TRANSITIONS
    ):
        return None
    if _truthy(worker_finished) and (stage, "worker_finished") in _TRANSITIONS:
        return "worker_finished"
    if _truthy(design_due) and (stage, "design_due") in _TRANSITIONS:
        return "design_due"
    if _truthy(limit_fired) and (stage, "limit_fired") in _TRANSITIONS:
        return "limit_fired"
    if _truthy(budget_spent) and (stage, "budget_spent") in _TRANSITIONS:
        return "budget_spent"
    if _truthy(merge_refused) and (stage, "merge_refused") in _TRANSITIONS:
        return "merge_refused"
    return None
