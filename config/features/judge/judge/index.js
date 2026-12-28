// Advice from Nemotron-3.5-Decision-8B, a decision model on the judge
// service; it never blocks a call. client.js talks to the service, each
// check has its module (done.js, stall.js, and on-task.js), and report.js
// shows the user what the judge did.
//
// TOKENCRATE_JUDGE_URL is http://judge:4202, a loopback port of the
// session, and empty without the service; the extension registers nothing
// when it is empty or names any host other than `judge` or 127.0.0.1.
// TOKENCRATE_JUDGE_TIMEOUT_MS, how long one answer may take on the judge's
// device, is set for every session as well; the extension registers
// nothing without a positive number of milliseconds.
import { Judge } from "./client.js";
import { DoneCheck } from "./done.js";
import { OnTaskCheck } from "./on-task.js";
import { Report } from "./report.js";
import { StallCheck } from "./stall.js";

const BASE_URL = process.env.TOKENCRATE_JUDGE_URL ?? "";
const TIMEOUT_MS = Number(process.env.TOKENCRATE_JUDGE_TIMEOUT_MS ?? "");

function judgeOrigin(base) {
  try {
    const url = new URL(base);
    return url.protocol === "http:" && ["judge", "127.0.0.1"].includes(url.hostname) ? url.origin : "";
  } catch {
    return "";
  }
}

export default function (pi) {
  const origin = judgeOrigin(BASE_URL);
  if (!origin || !Number.isInteger(TIMEOUT_MS) || TIMEOUT_MS <= 0) return;
  const report = new Report(pi);
  const judge = new Judge(
    origin,
    TIMEOUT_MS,
    (type, data) => pi.appendEntry(type, data),
    (reason) => report.off(reason),
  );
  const done = new DoneCheck(judge, report);
  const stall = new StallCheck(judge, report);
  const onTask = new OnTaskCheck(judge, report);
  // The last request the user gave, as the run received it (templates and
  // skills expanded), not a follow-up an extension sent.
  let request = "";
  let typed = false;

  pi.on("session_start", (_event, ctx) => report.use(ctx, { count: true }));

  pi.on("input", (event, ctx) => {
    report.use(ctx);
    // A message to a running agent (a steer or a queued follow-up) starts no run.
    if (event.streamingBehavior) return;
    stall.newRun();
    typed = event.source !== "extension";
    if (!typed) return;
    request = String(event.text ?? "").slice(0, 2000);
    done.newPrompt();
    stall.newPrompt();
  });

  pi.on("before_agent_start", (event) => {
    if (typed && event.messageType === "user") request = String(event.prompt ?? "").slice(0, 2000);
    typed = false;
  });

  pi.on("tool_result", (event, ctx) => {
    report.use(ctx);
    // A call another tool issued (codemode) is not the model's attempt.
    if (!event.parentToolCallId) stall.observe(event);
    onTask.observe(request, event, ctx);
  });

  pi.on("turn_end", async (event, ctx) => {
    report.use(ctx);
    const advice = await stall.endTurn(request, event, ctx.signal);
    if (advice) pi.sendMessage({ customType: "judge", content: advice, display: true }, { deliverAs: "steer" });
  });

  // The last point at which pi takes one more continuation; it is not
  // reached after an abort, and the outcome says how the run ended.
  pi.on("agent_before_settle", (event, ctx) => {
    report.use(ctx);
    return done.beforeSettle(request, event, ctx.signal);
  });
}
