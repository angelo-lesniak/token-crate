// Which bash commands hold a text search for one identifier: `rg` or `grep`
// with one pattern that is a plain name, a whole word (-w), or a name
// between \b or \< \> anchors, over paths of the project, printing the
// matching lines, optionally piped into `grep -v <word>` filters, `head`,
// or `cat`. The search may sit in a command list after a `cd`, as
// Qwen3.8-27B writes nearly every search (`cd <project> && fd -t f . src |
// sort && echo ---- && rg -n name src`); the first such search counts, and
// only when the commands before it surely let it run in that directory.
// A file filter that only excludes (rg `-g '!glob'`, grep `--exclude`,
// `--exclude-dir`) is kept, for the listing of the files a reference may
// lie in. Anything else, such as a regex, several patterns, an option not
// known to leave the searched files and lines alone, a pipe into `cut` or
// `wc`, a glob in a path, or a substitution anywhere in the line, is no
// such search, so the extension stays out of it: it adds no line the
// search was written to leave out.

// A name of three or more ASCII identifier characters: shorter ones and
// non-ASCII names are rare as symbols and common as text.
const NAME = /^[A-Za-z_][A-Za-z0-9_]{2,}$/;
// The pattern of a `grep -v` filter: letters, digits, and `_ - / .`, which
// mean the same in grep's and rg's regex dialects and in JavaScript's.
const DROP = /^[A-Za-z0-9_./][A-Za-z0-9_./-]*$/;
const REDIRECTS = new Set(["2>/dev/null", "2>&1"]);
// A grep exclusion glob: `*` and `?` over characters that mean the same in
// grep's fnmatch and in rg's globs, so the rg glob made of it excludes at
// least what grep does.
const GREP_GLOB = /^[A-Za-z0-9_.*?-][A-Za-z0-9_.*?/-]*$/;
const HEAD_LINES = 10;

// Per tool: the options known to change neither the files searched nor
// the lines shown, as short letters and long names without `--` that take
// no value (`short`, `long`) or one (`shortValues`, `longValues`), and the
// options among them that match whole words, take the pattern literally,
// or search directories. Every other option is refused: GNU grep takes
// any unambiguous prefix of a long name (`--inc` is `--include`) and rg
// has aliases (`--maxdepth`), so an unlisted name may select files or
// lines. A flag given a value (`--color=auto`) is grep's optional value,
// or an error.
const TOOLS = {
  rg: {
    short: new Set([..."nNHIwFsa"]),
    shortValues: new Set([..."eABCMjg"]),
    long: new Set([
      "line-number", "no-line-number", "with-filename", "no-filename", "heading", "no-heading", "word-regexp",
      "fixed-strings", "case-sensitive", "column", "no-column", "text", "no-messages", "line-buffered",
    ]),
    longValues: new Set([
      "regexp", "glob", "after-context", "before-context", "context", "max-columns", "threads", "color", "colors",
      "context-separator", "sort", "sortr", "type-add",
    ]),
    word: new Set(["w", "word-regexp"]),
    fixed: new Set(["F", "fixed-strings"]),
    recursive: true,
  },
  grep: {
    short: new Set([..."nHhsaIrRwFEG"]),
    shortValues: new Set([..."eABCD"]),
    long: new Set([
      "line-number", "with-filename", "no-filename", "no-messages", "text", "recursive", "dereference-recursive",
      "word-regexp", "fixed-strings", "basic-regexp", "extended-regexp", "no-ignore-case", "line-buffered",
      "no-group-separator", "color", "colour",
    ]),
    longValues: new Set([
      "regexp", "after-context", "before-context", "context", "binary-files", "devices", "label", "group-separator",
      "exclude", "exclude-dir",
    ]),
    word: new Set(["w", "word-regexp"]),
    fixed: new Set(["F", "fixed-strings"]),
    recursive: false,
    recursiveFlags: new Set(["r", "R", "recursive", "dereference-recursive"]),
  },
};

// The commands that may come before the search. Each is a builtin that
// changes nothing or a program, which as a child process cannot change
// the directory, variables, functions, or traps of the shell the search
// runs in; `cd`, `eval`, `source`, `.`, `exec`, `export`, `set`, `trap`,
// an alias, or a function definition could.
const HARMLESS = new Set(["echo", "printf", "pwd", "true", ":", "ls", "cat", "head", "tail", "wc", "sort", "fd", "find", "rg", "grep"]);
// After the first stage of a pipeline, programs that only read their
// standard input when every word is an option or a number.
const FILTERS = new Set(["cat", "head", "tail", "wc", "sort"]);

// The commands of a command list, as { text, next }: the text between
// unquoted `&&`, `||`, `;`, and line ends, and the separator after it
// (`;` for a line end, undefined for the last), or undefined when the line
// has a substitution, a subshell, a here-document, a background `&`, or
// an unterminated quote, any of which could hide a separator or run what
// the list does not show.
export function commands(line) {
  const result = [];
  let start = 0;
  for (let i = 0; i < line.length; i++) {
    const char = line[i];
    if (char === "'") {
      i = line.indexOf("'", i + 1);
      if (i < 0) return undefined;
    } else if (char === '"') {
      for (i++; i < line.length && line[i] !== '"'; i++) {
        if (line[i] === "`" || (line[i] === "$" && line[i + 1] === "(")) return undefined;
        if (line[i] === "\\") i++;
      }
      if (i >= line.length) return undefined;
    } else if (char === "\\") {
      i++;
    } else if (char === "`" || char === "(" || char === ")" || line.startsWith("<<", i)) {
      return undefined;
    } else if (line.startsWith("&&", i) || line.startsWith("||", i)) {
      result.push({ text: line.slice(start, i), next: line.slice(i, i + 2) });
      start = ++i + 1;
    } else if (char === "&" && line[i - 1] !== ">") {
      return undefined;
    } else if (char === ";" || char === "\n") {
      result.push({ text: line.slice(start, i), next: ";" });
      start = i + 1;
    }
  }
  result.push({ text: line.slice(start) });
  return result.map(({ text, next }) => ({ text: text.trim(), next })).filter(({ text }) => text);
}

// The words of one command as pipeline stages, each word as { text, glob }
// where glob says it has an unquoted *, ?, or [, or undefined when the
// command holds anything but plain words, quotes, pipes, and the two
// harmless redirections: no variable, brace or tilde expansion, or other
// redirection.
export function stages(command) {
  const result = [[]];
  let word;
  let quoted = false; // the current word holds a quoted part, so "" is a word
  let glob = false;
  const end = () => {
    if (word !== undefined || quoted) result.at(-1).push({ text: word ?? "", glob });
    word = undefined;
    quoted = false;
    glob = false;
  };
  for (let i = 0; i < command.length; i++) {
    const char = command[i];
    if (char === "'") {
      const close = command.indexOf("'", i + 1);
      if (close < 0) return undefined;
      word = (word ?? "") + command.slice(i + 1, close);
      quoted = true;
      i = close;
    } else if (char === '"') {
      let text = "";
      for (i++; i < command.length && command[i] !== '"'; i++) {
        if ("$`".includes(command[i])) return undefined;
        if (command[i] === "\\" && '"\\$`'.includes(command[i + 1] ?? "")) i++;
        text += command[i];
      }
      if (i >= command.length) return undefined;
      word = (word ?? "") + text;
      quoted = true;
    } else if (char === "\\") {
      if (i + 1 >= command.length) return undefined;
      word = (word ?? "") + command[++i];
    } else if (char === " " || char === "\t") {
      end();
    } else if (char === "|") {
      end();
      if (command[i + 1] === "|" || result.at(-1).length === 0) return undefined;
      result.push([]);
    } else if (char === "2" && word === undefined && REDIRECTS.has(command.slice(i).split(/[\s|]/, 1)[0])) {
      i += command.slice(i).split(/[\s|]/, 1)[0].length - 1;
    } else if ("*?[]".includes(char)) {
      word = (word ?? "") + char;
      glob = true;
    } else if (";&<>()$`{}~\n\r#".includes(char)) {
      return undefined;
    } else {
      word = (word ?? "") + char;
    }
  }
  end();
  return result.at(-1).length === 0 ? undefined : result;
}

// The identifier a pattern searches for, and whether as a whole word, or
// undefined for any other pattern.
function identifier(pattern, fixed) {
  if (NAME.test(pattern)) return { name: pattern, word: false };
  if (fixed) return undefined;
  const anchored = /^\\b([A-Za-z0-9_]+)\\b$/.exec(pattern) ?? /^\\<([A-Za-z0-9_]+)\\>$/.exec(pattern);
  return anchored && NAME.test(anchored[1]) ? { name: anchored[1], word: true } : undefined;
}

// The first identifier search of a bash command line, as { tool, name,
// word, paths, drops, excludes, limit, cd }, where `paths` are the paths
// as written (an empty list is the directory it runs in), `drops` the
// patterns of its `grep -v` filters, `excludes` its exclusions as rg globs
// (`!glob`), `limit` the lines a `head` keeps, and `cd` the directory a
// leading `cd` names; the last three are left out when the command has
// none. The commands between the `cd` and the search are HARMLESS ones,
// none followed by `||`, so the search runs where the `cd` left it; and
// one followed by `&&` must not plausibly fail (`cannotFail`) unless a `;`
// comes before the search, since a failure there skips the search, whose
// exit status 1 would then come from that command.
export function parseSearch(line) {
  const list = commands(String(line ?? ""));
  if (!list || list.length === 0) return undefined;
  let cd;
  const first = stages(list[0].text);
  if (first?.length === 1 && first[0][0].text === "cd") {
    const [, target, ...more] = first[0];
    if (!target || target.glob || more.length > 0 || list[0].next === "||") return undefined;
    cd = target.text;
    list.shift();
  }
  let mayFail = false; // a command before the search, chained to it by `&&`, may fail
  for (const { text, next } of list) {
    const pipeline = stages(text);
    // A command the parser cannot read, such as `cd "$HOME/p"`, leaves
    // what runs, and where, unknown.
    if (!pipeline) return undefined;
    const search = parseCommand(pipeline);
    if (search) return mayFail ? undefined : { ...search, cd };
    if (next === "||" || !pipeline.every(([program]) => HARMLESS.has(program.text) && !program.glob)) return undefined;
    mayFail = next === ";" ? false : mayFail || !cannotFail(pipeline);
  }
  return undefined;
}

// Whether a pipeline of HARMLESS commands cannot plausibly fail: without
// pipefail, as pi's bash runs it, its status is the last stage's, which
// here prints text, lists the directory it runs in, or reads standard
// input only.
function cannotFail(pipeline) {
  const [program, ...words] = pipeline.at(-1);
  const options = words.every((word) => /^-|^\d+$/.test(word.text));
  if (["echo", "pwd", "true", ":"].includes(program.text)) return true;
  if (program.text === "ls") return pipeline.length === 1 && options;
  return pipeline.length > 1 && FILTERS.has(program.text) && options;
}

// What a stage after the search does to its lines: { drop } for a `grep -v
// <word>` or `rg -v <word>` filter, { limit } for `head`, {} for `cat`, or
// undefined for any other stage.
function filter([program, ...words]) {
  const args = words.map((word) => word.text);
  if (program.glob || words.some((word) => word.glob)) return undefined;
  if (
    ["grep", "rg"].includes(program.text) &&
    args.length === 2 &&
    ["-v", "--invert-match"].includes(args[0]) &&
    DROP.test(args[1])
  )
    return { drop: args[1] };
  if (program.text === "cat" && (args.length === 0 || (args.length === 1 && args[0] === "-"))) return {};
  if (program.text !== "head") return undefined;
  const count = args.length === 0 ? HEAD_LINES : Number(/^(?:-n ?|--lines=|-)(\d+)$/.exec(args.join(" "))?.[1]);
  return count > 0 ? { limit: count } : undefined;
}

// Whether grep skips a path named on its command line: it does when a name
// suffix of the path (the whole path, or a part after a slash) matches an
// --exclude or --exclude-dir glob, which rg's listing does not mirror.
function skipsNamed(written, globs) {
  const forms = [written, written.replace(/\/+$/, "")];
  const suffixes = forms.flatMap((form) => [
    form,
    ...[...form.matchAll(/\/(?=[^/])/g)].map((slash) => form.slice(slash.index + 1)),
  ]);
  return globs.some((glob) => {
    const pattern = new RegExp(`^${glob.replaceAll(".", "\\.").replaceAll("*", ".*").replaceAll("?", ".")}$`);
    return suffixes.some((suffix) => pattern.test(suffix));
  });
}

// One pipeline's search, as parseSearch returns it without `cd`.
function parseCommand(pipeline) {
  const [[program, ...words], ...stages] = pipeline;
  const tool = TOOLS[program.text];
  const filters = stages.map(filter);
  if (!tool || program.glob || filters.includes(undefined)) return undefined;
  const drops = filters.flatMap((stage) => (stage.drop ? [stage.drop] : []));
  const limits = filters.flatMap((stage) => (stage.limit ? [stage.limit] : []));
  const args = words.map((word) => word.text);
  const patterns = [];
  const excludes = [];
  const grepGlobs = [];
  // Takes an option's value: keeps an exclusion as an rg glob, and refuses
  // (false) a file filter that selects, which the listing cannot mirror.
  const take = (name, value) => {
    if (name === "g" || name === "glob") {
      if (!value.startsWith("!") || value === "!") return false;
      excludes.push(value);
    } else if (name === "exclude" || name === "exclude-dir") {
      const glob = name === "exclude-dir" ? value.replace(/\/+$/, "") : value;
      if (!GREP_GLOB.test(glob)) return false;
      grepGlobs.push(glob);
      excludes.push(name === "exclude-dir" ? `!${glob}/` : `!${glob}`);
    }
    return true;
  };
  const positional = [];
  let word = false;
  let fixed = false;
  let recursive = tool.recursive;
  let options = true;
  for (let i = 0; i < args.length; i++) {
    const arg = args[i];
    if (!options || arg === "-" || !arg.startsWith("-")) {
      // The shell would expand a glob into paths of its own.
      if (words[i].glob) return undefined;
      positional.push(arg);
    } else if (arg === "--") {
      options = false;
    } else if (arg.startsWith("--")) {
      const [name, value] = arg.slice(2).split(/=(.*)/s, 2);
      if (tool.longValues.has(name)) {
        const taken = value ?? args[++i];
        if (taken === undefined || !take(name, taken)) return undefined;
        if (name === "regexp") patterns.push(taken);
      } else if (!tool.long.has(name)) return undefined;
      if (tool.word.has(name)) word = true;
      if (tool.fixed.has(name)) fixed = true;
      if (tool.recursiveFlags?.has(name)) recursive = true;
    } else if (/^-\d+$/.test(arg)) {
      // grep's -NUM, lines of context.
    } else {
      for (let j = 1; j < arg.length; j++) {
        const letter = arg[j];
        if (tool.shortValues.has(letter)) {
          const taken = j + 1 < arg.length ? arg.slice(j + 1) : args[++i];
          if (taken === undefined || !take(letter, taken)) return undefined;
          if (letter === "e") patterns.push(taken);
          break;
        }
        if (!tool.short.has(letter)) return undefined;
        if (tool.word.has(letter)) word = true;
        if (tool.fixed.has(letter)) fixed = true;
        if (tool.recursiveFlags?.has(letter)) recursive = true;
      }
    }
  }
  if (patterns.length === 0 && positional.length > 0) patterns.push(positional.shift());
  if (patterns.length !== 1) return undefined;
  const found = identifier(patterns[0], fixed);
  if (!found) return undefined;
  // grep without -r reads its standard input when it names no file.
  if (!recursive && positional.length === 0) return undefined;
  if ((positional.length > 0 ? positional : ["."]).some((written) => skipsNamed(written, grepGlobs))) return undefined;
  return {
    tool: program.text,
    name: found.name,
    word: word || found.word,
    paths: positional,
    drops,
    ...(excludes.length > 0 ? { excludes } : {}),
    ...(limits.length > 0 ? { limit: Math.min(...limits) } : {}),
  };
}
