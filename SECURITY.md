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
untrusted too: the forwarder of a browser UI, the stats server, and
Grafana check the `Host` header; the llama API and published ports do
not ([Ports](docs/privacy.md#ports)).

### One person uses the computer

TokenCrate assumes that one person uses the computer and that every
local process acts for that person. Computers that several people use
are not supported:

- The llama API, browser UIs, the display viewer, and published ports
  have no password and answer every local process.
- The wrapper accepts `.env` and the cloud keys file whatever their
  owner and mode.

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
`.git/config` names. TokenCrate has no mechanism against this. Give the
agent its own clone of the repository, not a `git worktree`, which
shares `.git/config` with your copy. Run no Git command and no editor in
that clone. To bring the agent's work into your own copy and review it
there, run `git fetch <agent-checkout> <branch>` in your copy. That
fetch runs Git's upload-pack on the agent's repository, which runs
fewer of its options and hooks but still carries some risk. A remote
that the agent pushes to avoids that risk; TokenCrate sets up no Git
credential in a session. [What the container can and cannot
do](docs/agents.md#what-the-container-can-and-cannot-do) lists the files
that run on the host.

### Routes out

- A session started with allowlists connects only to their hosts,
  through a proxy of its own. The proxy decides by host name and port
  and never decrypts a connection, so it limits where the session
  connects, not what it sends. [Egress](docs/privacy.md#egress) gives
  the limits of each `--egress` and `--cloud` value, `report` and `all`
  included.
- Every process in a `--cloud` session can read every key in the cloud
  keys file and send it to any host that the session reaches ([Cloud
  providers](docs/agents.md#cloud-providers)).
- An app that the agent serves through `--publish` runs in your browser
  when you open it, and your browser has the internet. Such an app can
  send project data out even from a session without a route out.
  [Published ports](docs/privacy.md#published-ports) says who else
  reaches the port.

### One model server for all sessions

Every session and browser UI uses the same llama-server. The
`timings.cache_n` value of a response is the number of prompt tokens
that the server took from its cache, so a session can test whether a
guessed text matches a prompt that another session sent, in another
project or with `--no-peers` too. This is an accepted risk; only a
separate model server per project would close it. Sessions that run at
the same time share the cache; before a session in a project you do not
trust, run `down` and `up` if earlier sessions sent secrets.

## Credentials

Keep cloud provider keys in the file
[Cloud providers](docs/agents.md#cloud-providers) describes. Keep the
Hugging Face token in `.env`. Never place credentials in profiles,
weights, skill-source, skill-set, or allowlist manifests, feature or UI
directories, image build arguments, logs, or reports.
