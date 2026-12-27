// The done check: a run that completes with a final message claiming the
// work is finished, and no passing test, build, or lint run after the last
// change, gets one continuation asking the agent to run one. It is asked
// before the run settles, so an aborted or failed run gets none.
import { advice } from "./advice.js";
import { describe, text, toolCalls, yesNo } from "./calls.js";

const FOLLOW_UP = advice(
  "before you call this done, run the project's tests or build and report the result. " +
    "If the user ruled that out, run nothing and say that the change is not verified.",
);
const DONE = {
  done: yesNo("Does `final` tell the user the requested work is finished?", "Claims the work is finished", "Progress, a question, or a blocker"),
};
const VERIFIED = {
  verified: yesNo(
    "Did a call in `calls` that tests, builds, or lints the change succeed after the last edit?",
    "A passing check ran after the last edit",
    "No passing check after the last edit",
  ),
};

// The judge's context is 4096 tokens (tokencrate/services.py), and dense command
// output costs about 1.3 characters a token, so the state the done check
// sends stays below 5000 characters: the oldest calls go first, and the
// last one, which settles `verified`, stays.
const MAX_STATE = 5000;

// The messages after the last user message.
const sinceLastUser = (messages) => messages.slice(messages.findLastIndex((message) => message.role === "user") + 1);
const callsOf = (run) => {
  const inputs = new Map(run.flatMap(toolCalls).map((call) => [call.id, call.arguments]));
  return run
    .filter((message) => message.role === "toolResult")
    .map((message) => ({
      tool: message.toolName,
      call: describe(inputs.get(message.toolCallId)),
      failed: message.isError === true,
      output: text(message.content).slice(-300),
    }));
};

export class DoneCheck {
  #judge;
  #report;
  #asked = false;

  constructor(judge, report) {
    this.#judge = judge;
    this.#report = report;
  }

  newPrompt() {
    this.#asked = false;
  }

  // The result of agent_before_settle.
  async beforeSettle(request, event, signal) {
    if (this.#asked || event.outcome !== "completed") return undefined;
    const run = sinceLastUser(event.context?.contextMessages ?? []);
    const final = text(run.filter((message) => message.role === "assistant").at(-1)?.content).slice(-2000);
    if (!final) return undefined;
    let calls = callsOf(run).slice(-20);
    while (calls.length > 1 && JSON.stringify({ request, final, calls }).length > MAX_STATE) calls = calls.slice(1);
    // The judge reads the whole state once per question, on a CPU for many
    // seconds, so a run that was checked costs one question only.
    let answers = await this.#judge.ask({ request, final, calls }, VERIFIED, { signal });
    if (!answers) return undefined;
    let advise = false;
    if (answers.verified?.noul < 0.5) {
      const claim = await this.#judge.ask({ request, final, calls }, DONE, { signal });
      if (!claim) return undefined;
      answers = { ...claim, ...answers };
      advise = claim.done?.noul >= 0.8;
    }
    this.#report.answered("done", answers, advise);
    if (!advise) return undefined;
    this.#asked = true;
    return {
      entries: [...event.entries, { type: "custom_message", customType: "judge", content: FOLLOW_UP, display: true }],
      continue: true,
    };
  }
}
