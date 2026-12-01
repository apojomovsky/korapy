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

export const NEEDS_YOU_KINDS = {
  "decision": "a question only the human can resolve",
  "agent-lost": "an agent is gone with no exit recorded",
  "agent-failed": "an agent exited with an error",
  "stuck": "a ticket waits past its usual time",
  "ci-failed": "checks report a failure",
  "limit-blocked": "a limit said no to a start",
  "doctor": "a fleet check needs a human",
};
