// korapy /next UI: the one table of UI words (spec section 2).
//
// Stages, agent statuses and needs-you kinds. Each entry carries its
// section-2 meaning, so the views never invent their own wording.
// Words the redesign retired have no entry here and must stay out.

export const STAGES = [
  "queued",
  "blocked",
  "working",
  "in review",
  "fixing",
  "shipping",
  "merged",
];

export const AGENT_STATUSES = {
  "running": "output within the quiet threshold",
  "quiet": "no output for a while, still present",
  "lost": "process gone, no exit recorded",
  "failed": "exited with an error or timed out",
  "ended": "exited cleanly",
};

// Seconds in stage before a ticket reads as stuck, per stage. A copy
// of tickets.STUCK_AFTER_S on the server, pinned equal by the suite;
// merged rows never stick, so no entry here.
export const STUCK_AFTER_S = {
  "queued": 86400,
  "blocked": 172800,
  "working": 28800,
  "in review": 7200,
  "fixing": 28800,
  "shipping": 14400,
};

// Seconds without agent output before a live agent reads as quiet.
// UI-only: the server ships raw idle seconds, the view draws the word.
export const QUIET_AFTER_S = 900;

// Tracker mode per project, as the snapshot's `projects` section
// names it ("labels" or "board"). The lane head shows the mode word
// from here, never the raw enum.
export const PROJECT_MODES = {
  "labels": "issue mode",
  "board": "board mode",
};

export const NEEDS_YOU_KINDS = {
  "decision": "a question only the human can resolve",
  "agent-lost": "an agent is gone with no exit recorded",
  "agent-failed": "an agent exited with an error",
  "stuck": "a ticket waits past its usual time",
  "ci-failed": "checks report a failure",
  "limit-blocked": "a limit said no to a start",
  "doctor": "a fleet check needs a human",
};
