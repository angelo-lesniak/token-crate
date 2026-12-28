// Every session loads this extension, roles children included.
//
// When llama-server cannot parse the tool call a model wrote, it ends the
// stream with an error (about 1 in 100 tool calls of gpt-oss-20b). pi
// decides on the error's text alone whether to try again, and this text has
// none of the words it looks for, so the run would end there.
// With "server error" in the text, pi retries as settings.json's `retry` says.
const UNPARSED = /model produced output that does not match the expected .*format/i;

export default function (pi) {
  pi.on("message_end", ({ message }) => {
    if (message.role !== "assistant" || message.stopReason !== "error") return undefined;
    if (!UNPARSED.test(message.errorMessage ?? "")) return undefined;
    return { message: { ...message, errorMessage: `llama-server error: ${message.errorMessage}` } };
  });
}
