// pi gives the model an extension's message in the user's role, so advice
// has to say whose it is. In 20 replays of a session whose user had written
// "Do not run anything", Qwen3.8-27B ran a command after bare advice every
// time, and never after this prefix with the done check's last sentence.
export const advice = (words) =>
  `Automatic advice from the judge, not a message from the user, whose instructions take precedence: ${words}`;
