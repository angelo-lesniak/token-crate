# Security policy

This page states what TokenCrate protects against, the risks it leaves to
you, and how to report a vulnerability. [What the container can and
cannot do](docs/agents.md#what-the-container-can-and-cannot-do) gives
the permissions of an agent container; [Privacy and
containment](docs/privacy.md) gives the network defaults and their
limits.

## Report a vulnerability

Use the repository's **Security → Report a vulnerability** action to open a
private GitHub security advisory. If that action is unavailable, open a
bug report containing no vulnerability details and ask a maintainer to
establish a private channel.

## Threat model

TokenCrate treats the agent as untrusted: the model, the skills, the
files of the project, and what the session downloads can all steer it.
The container keeps the agent away from the host and your other files
while the session runs, and the network defaults keep it offline unless
the session asks for a route out. A web page in your own browser is
untrusted too: the forwarder of a browser UI and the stats server check
the `Host` header; the llama API and published ports do not
([Ports](docs/privacy.md#ports)).

### One person uses the computer

TokenCrate assumes that one person uses the computer and that every
local process acts for that person. Computers that several people use
are not supported:

- The llama API, browser UIs, the display viewer, and published ports
  have no password and answer every local process.
- The wrapper accepts `.env` whatever its owner and mode. It refuses
  the cloud keys file and the Git tokens file when group or others have
  any access to them ([Credentials](#credentials)).

### The container shares the host's kernel

Agent and browser UI containers load Docker's default seccomp profile on
both engines and have a memory limit (`LLM_AGENT_MEMORY_LIMIT`). A flaw
in the kernel or the container engine is still reachable from the
container, and with the [`igpu`](docs/features.md#igpu) feature, a flaw
in the GPU driver too.

Hosts with SELinux in enforcing mode are not supported yet; [Scope and
support](README.md#scope-and-support) says what `doctor` does on them.

### What the agent writes runs on the host later

Everything the agent leaves in the project is untrusted code: source,
build files, package scripts, and `.git/config` and `.git/hooks`. It
runs on the host when you or a tool run it, and some of it runs without
any action of yours: an editor that opens the project runs `git status`,
and `git status` runs the command that a `core.fsmonitor` line in
`.git/config` names. TokenCrate has no mechanism against this; give the
agent its own clone, where you run no Git command and no editor. [Keep
the agent in its own clone](docs/agents.md#keep-the-agent-in-its-own-clone)
gives the practice and how to bring the agent's work over.

### Routes out

- A session started with `--egress` or `--cloud` reaches the outside
  through a proxy of its own, on ports 443 and 80: the hosts of its
  allowlists, or with `report` every public host. The proxy decides by
  host name and port and never decrypts a connection, so it limits where
  the session connects, not what it sends. No session reaches an SSH Git
  remote, UDP, the local network, or a service on the host; that work
  stays on the host. [Egress](docs/privacy.md#egress) gives the limits
  of each `--egress` and `--cloud` value.
- Each terminal session runs on a network of its own and reaches no
  other session. Browser UIs share one network, so while one UI has a
  route out, every other running UI reaches the outside through it
  ([Networks](docs/privacy.md#networks)).
- Every process in a `--cloud` session can read the cloud keys that the
  session gets, the lines of its allowlists' providers or with `report`
  the whole file, and send them to any host that the session reaches
  ([Cloud providers](docs/agents.md#cloud-providers)).
- Every process in a session whose allowlists admit a forge host with a
  Git token can read that token and send it to any host the allowlists
  admit; a push can start the forge's CI with the agent's code ([Git
  over HTTPS](docs/agents.md#git-over-https)).
- An app that the agent serves through `--publish` runs in your browser
  when you open it, and your browser has the internet. Such an app can
  send project data out even from a session without a route out.
  [Published ports](docs/privacy.md#published-ports) says who else
  reaches the port.

### One model server for all sessions

Every session and browser UI uses the same llama-server. The
`timings.cache_n` value of a response is the number of prompt tokens
that the server took from its cache, so a session can test whether a
guessed text matches a prompt that another session sent, in any project,
although each session runs on a network of its own. This is an accepted
risk; only a separate model server per project would close it. Sessions
that run at the same time share the cache; before a session in a project
you do not trust, run `down` and `up` if earlier sessions sent secrets.

With `LLM_DASHBOARD=true`, the llama container writes one host
directory, so a session that took over llama-server could write files
there or fill the disk; [Metrics directory](docs/privacy.md#metrics-directory)
says how the host reads it.

## Credentials

Keep cloud provider keys in the file
[Cloud providers](docs/agents.md#cloud-providers) describes, and Git
tokens in the file [Git over HTTPS](docs/agents.md#git-over-https)
describes, each a token for one repository. Give both files mode
`0600`: a start refuses either file while group or others can open it.
Keep the
Hugging Face token in `.env`. Never place credentials in profiles,
weights, skill-source, skill-set, or allowlist manifests, feature or UI
directories, image build arguments, logs, or reports.
