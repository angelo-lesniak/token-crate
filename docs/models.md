# Models and profiles

**Weights** are what you download: one GGUF quantization of one model
(one file, or the parts of a split file), pinned to a Hugging Face commit
with byte sizes and SHA-256 checksums. A **profile** is how llama-server
runs downloaded weights: context size, slots, KV cache types, speculative
decoding, reasoning effort, sampling, and the host memory it needs. The
same weights can serve several profiles, or none. Every profile declares the GPU memory it needs in
`[requires] vram_gib`, and the system memory in `ram_gib` when it keeps
expert weights there (`n_cpu_moe`); `doctor --profile` compares both with
the host. The shipped profiles declare 15 to 32 GiB; if none fits your
card, [write your own](#write-a-profile-for-another-card).

## Included weights

The manifests under `config/weights/` hold the files and sources of
each; `bash bin/tokencrate weights list` prints them with their
descriptions.

| Weights | Download | Notes |
| --- | ---: | --- |
| `qwen3.8-27b-ud-q4-k-xl` | 18.6 GB | includes the 0.9 GB [vision](#vision) projector |
| `qwen3.8-27b-ud-q6-k-xl` | 26.2 GB | quality tier; the same projector file as the Q4 weights, downloaded once for both |
| `qwen3.8-27b-ud-q3-k-xl` | 13.1 GB | intended for a 16 GB card, not measured on one |
| `gpt-oss-20b-mxfp4` | 12.1 GB | |
| `qwen3.8-27b-huihui-abliterated-ud-q4-k-xl` | 18.3 GB | [uncensored](#uncensored-profiles); includes its own 0.9 GB projector |
| `glm-5.3-flash-ud-q2-k-xl` | 108.7 GB | [96 GB RAM tier](#the-96-gb-ram-tier) |
| `glm-5.3-flash-orcarouter-uncensored-q2-k` | 116.9 GB | uncensored; 96 GB RAM tier; [gated](#hugging-face-access-and-storage); [build gate](#build-gate) |
| `qwen3.8-flash-next-ud-q4-k-xl` | 112.2 GB | 96 GB RAM tier; includes the 0.9 GB projector |
| `qwen3.8-flash-next-orcarouter-uncensored-q4-k-s` | 112.7 GB | uncensored; 96 GB RAM tier; gated; includes its own 0.9 GB projector |
| `kev-4b-q4-k-m` | 3.0 GB | no profile; the [judge service](configuration.md#memory-server-and-judge-service) serves it |

`weights fetch` prints every license and model card before it writes
files; review them yourself. The repository's MIT license does not
cover weights.

## Included profiles

The profile files under `config/profiles/` hold every setting; `bash
bin/tokencrate profiles list` prints each profile's weights,
`[requires]`, build wait, and description. A profile id ends in its
context per slot, in units of 1,024 tokens, with the slot count in
front when there is more than one: `-128k` is one 128K slot, `-2x112k`
two 112K slots.

| Profile | Context | Slots | `[requires]` | Generation, short / long prompt (tokens/s) | Generation in a full slot (tokens/s) | Use it for |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `qwen3.8-27b-q4-mtp-240k` (default) | 240K | 1 | 32 GiB | not measured | not measured | a single agent |
| `qwen3.8-27b-q4-mtp-128k` | 128K | 1 | 27 GiB | ~170 / ~130 | ~80 | a single agent beside the judge service on the card |
| `qwen3.8-27b-q4-mtp-256k` | 256K | 1 | 31 GiB | ~160 / ~120 | ~50 | the longest sessions, at the model's trained context, without [vision](#vision) |
| `qwen3.8-27b-q4-mtp-2x112k` | 224K total, 112K per slot | 2 | 31 GiB | ~160 / ~140 | not measured | two clients, such as the built-in chat UI and an agent, on one loaded model |
| `qwen3.8-27b-q4-mtp-2x96k` | 192K total, 96K per slot | 2 | 30 GiB | ~170 / ~140 | ~90 | two clients, with more GPU memory left free |
| `qwen3.8-27b-q4-mtp-3x72k` | 216K total, 72K per slot | 3 | 31 GiB | ~170 / ~140 | not measured | three clients |
| `qwen3.8-27b-q4-mtp-4x48k` | 192K total, 48K per slot | 4 | 31 GiB | ~170 / ~140 | not measured | four clients |
| `qwen3.8-27b-q4-mtp-2x64k` | 128K total, 64K per slot | 2 | 27 GiB | ~170 / ~140 | not measured | two clients beside the judge service on the card |
| `qwen3.8-27b-q4-mtp-3x48k` | 144K total, 48K per slot | 3 | 27 GiB | ~170 / ~140 | not measured | three clients beside the judge service on the card, without vision |
| `qwen3.8-27b-q4-mtp-f16kv-128k` | 128K | 1 | 30 GiB | ~160 / ~130 | ~110 | the 128K profile with an unquantized KV cache, for long documents and tool calls; keeps more speed in a full slot |
| `qwen3.8-27b-q6-mtp-80k` | 80K | 1 | 31 GiB | ~110 / ~110 | not measured | the larger Q6 quantization |
| `qwen3.8-27b-q3-32k` | 32K | 1 | 15 GiB | ~90 / ~90 | ~80 | smaller cards with the 27B; answer quality is not measured |
| `gpt-oss-20b-2x128k` | 256K total, 128K per slot | 2 | 23 GiB | ~360 / ~330 | ~170 | fast chat and a tool-calling fallback |
| `gpt-oss-20b-32k` | 32K | 1 | 15 GiB | ~360 / ~330 | ~230 | [smaller cards](#write-a-profile-for-another-card) |
| `gpt-oss-20b-igpu-32k` | 32K | 1 | 15 GiB | ~8 / ~7 | not measured | testing `LLM_DEVICE=amd` on an integrated GPU; chat and `bench`, not agent work |
| `qwen3.8-27b-q4-uncensored-mtp-128k` | 128K | 1 | 27 GiB | ~140 / ~150 | ~80 | the 128K profile, [uncensored](#uncensored-profiles) |
| `qwen3.8-27b-q4-uncensored-mtp-240k` | 240K | 1 | 31 GiB | ~140 / ~140 | not measured | the default, uncensored |
| `glm-5.3-flash-q2-128k` | 128K | 1 | 30 GiB and 96 GiB RAM | ~10 / ~20 | ~20 | the [96 GB RAM tier](#the-96-gb-ram-tier) |
| `glm-5.3-flash-q2-uncensored-64k` | 64K | 1 | 30 GiB and 96 GiB RAM | not measured | not measured | uncensored, no memory margin; waits behind the [build gate](#build-gate) |
| `qwen3.8-flash-next-q4-128k` | 128K | 1 | 29 GiB and 96 GiB RAM | ~30 / ~30 | ~30 | the 96 GB RAM tier |
| `qwen3.8-flash-next-q4-uncensored-128k` | 128K | 1 | 29 GiB and 96 GiB RAM | ~30 / ~30 | not measured | the 96 GB RAM tier, uncensored |

The `[requires]` memory and the speeds were measured with CUDA on an
RTX 5090, except those of `gpt-oss-20b-igpu-32k`, measured through
Vulkan on a Radeon 610M (gfx1036, 2 compute units); on any other
[device](configuration.md#devices) neither is measured. The `[requires]`
of `qwen3.8-27b-q4-mtp-240k` is an estimate from the uncensored 240K
profile and the size of the two files, which its profile comments give. The
generation speeds are for one request at a time, rounded to the
nearest ten, or below ten to a whole number: the short and the long run of `bench
--long`, a prompt of about 260 and of about 6,000 tokens, and in the
full-slot column a reply of about 175 tokens that runs to the end of
the slot. A prompt that fills the slot and shares no prefix with the
previous request takes about 70 seconds at 128K and 3.5 minutes at 256K before the first token;
an agent's next request reuses the cached prefix and processes only its
new part. In a nearly full slot, the Qwen3.8-27B profiles and
Flash-Next found every fact placed at any depth, GLM missed one of
eight, and gpt-oss one in five, so prefer the Qwen profiles for work
that relies on a long prompt.

A declared `[requires]` value is a ceiling that includes headroom:
llama-server allocates the KV cache when the profile loads, so a full
slot holds no more than an empty one. The Qwen profiles for a 32 GB
card leave at least 1.5 GiB of it free after an image request, beside a
desktop that holds about 0.9 GiB, and declare as `vram_gib` the memory
then in use plus 1.5 GiB, rounded up to a whole GiB; each profile's
comments give its measurement. The ones of 28 GiB or less keep that
margin beside the judge service on the card.

The default profile gives a single agent one 240K slot; a second client
waits for it. A profile with several slots splits `ctx_size` evenly. On
the Qwen3.8-27B ones, two, three, and four requests generating at once
total about 240, 320, and 370 tokens/s. Long prompts are processed one
after another, and meanwhile the other slots generate only a few
tokens/s. A request takes the idle slot whose cached prompt matches
best, otherwise the least recently used one. A prompt that leaves its
slot goes to a cache in system memory (8 GiB): with two 128K slots, prompts of
11K to 118K returned within a second after two requests of up to 50K
had taken both slots, so two slots can serve an orchestrator and two
subagents it waits for. A full cache drops its oldest prompts, and a 118K prompt
takes several GiB of it.

The profiles with a `[requires]` of 28 GiB or less leave room for the
[judge service](configuration.md#memory-server-and-judge-service) on the
card (`LLM_JUDGE_DEVICE=nvidia`). One
profile is loaded at a time: a request that names another profile waits
for the running request, then the router unloads the loaded model and
reads the other one's file from disk, so keep one profile for a session.

Any OpenAI-compatible client on the host can use the running model server at
`http://127.0.0.1:4207/v1` (port `LLM_PORT`). Every request names a
profile id from `/v1/models` in its `model` field, and the router loads
that profile on first use. A client on the host is outside the
containment of the agent containers ([Privacy and
containment](privacy.md#defaults-and-their-limits)).

## Reasoning effort

Qwen3.8, gpt-oss, and GLM-5.3-Flash think before answering and read
their effort from the request. The effort is an instruction to the
model, not a token budget. Higher effort means longer turns, and the
Qwen template keeps earlier reasoning in the prompt, so a slot fills
sooner. A client that sends no effort gets the profile's default:
`xhigh` for Qwen, the default of the [model
card](https://huggingface.co/Qwen/Qwen3.8-27B), and `medium` for gpt-oss,
whose purpose is speed.

The profiles declare these efforts: Qwen3.8 27B and Flash-Next `low`,
`medium`, and `xhigh`, with thinking switchable off; gpt-oss `low`,
`medium`, and `high`; GLM-5.3-Flash `low`, `high`, and `max`. Choose
another effort without reloading the model:

- **In pi and oh-my-pi**, use the thinking level: `/thinking low` in the
  session, `--thinking low` on the command line, or
  `defaultThinkingLevel` in the agent settings. Both agents start at
  `xhigh` and send the level with every request. pi offers only the
  declared levels, plus `off` where thinking can be switched off;
  oh-my-pi sends an undeclared level as the nearest declared effort,
  upward when one exists. On gpt-oss, pi's starting `xhigh` is not a
  declared level; the effort pi then sends is a [known
  gap](validation.md#known-gaps).
- **In any other client**, send `reasoning_effort` at the top level of
  the chat completion body, or `chat_template_kwargs` with
  `reasoning_effort` and, for Qwen, `enable_thinking`.

## Vision

A profile on weights with a multimodal projector, the file with
`role = "mmproj"`, loads it and then accepts images in chat requests;
the notes of [Included weights](#included-weights) name the weights
that carry one. `mmproj` in `[server]` overrides this default:

- `mmproj = false` keeps a profile text-only and frees the projector's
  GPU memory. `qwen3.8-27b-q4-mtp-256k` sets it, because its 256K slot
  would leave about 0.8 GiB of a 32 GB card free with the projector, and
  `qwen3.8-27b-q4-mtp-3x48k`, because beside the judge service on the
  card three slots with the projector fit only 40K each, 8K more than a
  turn of `n_predict` tokens.
- `mmproj = true` states the default; `profiles check` refuses it for
  weights without a projector.

The agents' model lists declare image input only for a profile that
loads the projector, so pi's `read` tool sends an image file (PNG,
JPEG, GIF, WebP) to the model; with any other profile, pi leaves the
image out of the request. pi's `/model` selector and pi-web's model menu
show the profile's description, not its input types, so each shipped
description ends in `with vision` or `text-only`; a test checks it. A
profile that loads the projector is skipped until the file is
downloaded; `weights fetch` downloads it with the model file.

On an RTX 5090 the projector and its image-encoding buffer stay on the
card: about 1.1 GiB more GPU memory when the profile loads and 0.2 GiB
more after the first image. Generation is as fast as without it, in a
request with an image too, where the Qwen3.8-27B profiles accepted 70
to 80 percent of the MTP drafts. The projectors of the Q4, uncensored
Q4, Q6, and both Flash-Next weights each judged 12 of 12 rendered test
pages correctly: correct pages and five kinds of fault, such as a
missing sprite or a wrong colour. On a larger page set without the
image, from each page's specification alone, Qwen3.8-27B called every
page correct. MTP drafting in the turns after an image turn is not
measured; llama-server warns that its drafts get no rows for image
embeddings.

## Uncensored profiles

The uncensored profiles appear wherever the other profiles do; their
descriptions carry the word "uncensored" and the method.

- `qwen3.8-27b-q4-uncensored-mtp-128k` and
  `qwen3.8-27b-q4-uncensored-mtp-240k` run
  [huihui-ai's abliteration](https://huggingface.co/huihui-ai/Huihui-Qwen3.8-27B-abliterated-GGUF)
  of the default's file with the settings of `qwen3.8-27b-q4-mtp-128k` and
  `qwen3.8-27b-q4-mtp-240k`; both load the
  repository's own projector. Abliterated builds can loop in their
  reasoning; the `reply terminates` check of `smoke` shows such a loop
  (the reply ends with `length` instead of `stop`), and `n_predict`
  ends it.
- `qwen3.8-flash-next-q4-uncensored-128k` and `glm-5.3-flash-q2-uncensored-64k`
  run orcarouter's abliterations. The GLM files drop the MTP head, so
  that profile does not draft, and its plain 2-bit experts leave no
  memory margin on a 96 GB host: its first run decides whether the 64K
  slot fits, and if it does not, it is expected to swap through the
  memory map rather than crash.

## The 96 GB RAM tier

Qwen3.8-Flash-Next and GLM-5.3-Flash keep most of their expert weights
in system memory (`n_cpu_moe`) and the rest on the card, so their
profiles need a host with 96 GB of RAM besides a 32 GB card.

The weights in system memory are memory-mapped, so the host counts them
as page cache, not as used memory. The first Flash-Next request after a
load waits for the page faults of the memory map before the first word,
an estimated 25 to 45 seconds on an RTX 5090 host. Prompts are slow on
this tier: a 128K prompt with no cached prefix takes about 3 minutes on
Flash-Next and 16 minutes on GLM. The profile comments
([Flash-Next](../config/profiles/qwen3.8-flash-next-q4-128k.toml),
[GLM](../config/profiles/glm-5.3-flash-q2-128k.toml)) break down the memory
on the card and in system memory, and say what `load-mode` does to each.

The orcarouter GLM weights wait behind the [build gate](#build-gate) as
`unreleased`: its files declare the pre-release architecture name
`glm5next`, which no llama.cpp release loads; its profile is untested, a
[known gap](validation.md#known-gaps).

## Build gate

Weights whose architecture the pinned llama.cpp build does not know
declare `[requires] llama_build`: the first build that loads them, as
`pins.env` spells it (`b12200`), or `unreleased`. The gate compares that
build with the build number the `LLAMA_CPP_*_TAG` pins share;
`unreleased` weights wait for every pin. While weights wait, each of their profiles:

- is listed as waiting by `profiles check` and `profiles list` (`waits for
  llama.cpp build b12200 (pinned: b12182)`); `doctor --profile` warns,
  and `pins check` names the waiting weights;
- stays out of llama.cpp's preset file (`models.ini`) and the agent
  model lists that `up` renders;
- is refused, with the same reason, as `LLM_DEFAULT_PROFILE` (by
  `profiles check` and `up`), as `--profile` of `smoke`, `agent`, and
  `ui`, and in `--profiles` of `bench`.

`weights fetch` downloads waiting weights all the same. When a
llama.cpp release loads the model, write its build number into the
weights manifest and raise the pin to that build or later ([Upgrade a
pin](configuration.md#upgrade-a-pin)).

## The patched chat template

The template embedded in the Qwen GGUF files raises `System message must
be at the beginning.` for a system or developer message after the first
turn, which some clients send mid-conversation. The Qwen weights, the
Flash-Next and abliterated ones included, therefore use a copy under
`config/chat-templates/` that renders such a message as a normal system
turn and is otherwise identical; the header of [the template
file](../config/chat-templates/qwen3.8-27b-agent.jinja) names the
upstream source and the reasons. `smoke` checks it on the running
server.

## Add a model

1. Print a manifest draft for the GGUF file and save it under
   `config/weights/` with a `<name>` that `weights list` does not
   show:

   ```bash
   bash bin/tokencrate weights draft hf:<owner>/<repository>:<file>.gguf \
     > config/weights/<name>.toml
   ```

   The draft pins the repository's current commit, fills sizes and
   checksums from the Hub, and sets `mtp` from the GGUF header, whose
   architecture it names in a comment. Each GGUF file of the repository
   with `mmproj` in its name follows as a commented-out `mmproj` row;
   uncomment one, and every profile of the weights loads it
   ([vision](#vision)). Replace the `TODO` markers, point
   the license `url` at the license file when the repository has one (the
   draft uses the pinned README), and add `chat_template_file` when the
   model needs the patched template. A model whose architecture the
   pinned llama.cpp build cannot load also gets `[requires] llama_build`.
   [Manifest keys](#manifest-keys) lists every key.

2. Copy the closest profile under `config/profiles/`, point its
   `weights = "<name>"` at the new weights, and adjust the context size
   and `[requires] vram_gib`. The profile id is the file name without
   `.toml`. Profiles express
   llama-server settings through typed keys; the `[server.extra]` table
   passes a short list of further options through as `name = value`, and
   another option joins the list by a code change in
   `tokencrate/profiles.py`. Run `profiles check` after every edit; it
   names what it rejects, such as an unknown key, an option outside the
   list, an invalid combination (MTP drafting on weights without
   `mtp = true`), or a value the router would cut at a `;` or `#`.

3. Check, fetch, start, and measure:

   ```bash
   bash bin/tokencrate profiles check                    # validates every manifest and profile
   bash bin/tokencrate doctor --profile <profile>         # compares [requires] with the host
   bash bin/tokencrate weights fetch <name>              # downloads and verifies the weights' files
   LLM_DEFAULT_PROFILE=<profile> bash bin/tokencrate up   # starts the model server with the profile loaded
   bash bin/tokencrate smoke --profile <profile>          # checks the running profile, writes a report
   bash bin/tokencrate bench --profiles <profile>         # measures speed, writes a report
   ```

Attach the `smoke` and `bench` reports to the change; a shipped profile
also gets its generation estimate in the [profile table](#included-profiles),
as [Validation](validation.md#record-a-run) describes.

### Manifest keys

A weights manifest is `config/weights/<name>.toml`; `profiles check`
refuses any key not listed here.

| Key | Required | Meaning |
| --- | --- | --- |
| `schema` | yes | `1` |
| `description` | yes | One line; `weights list` prints it |
| `model_card` | yes | The README of the Hugging Face repository at a commit: `https://huggingface.co/<owner>/<repository>/blob/<commit>/README.md` |
| `upstream_model` | no | The `owner/repository` the quantization or abliteration derives from |
| `mtp` | no | `true` when the GGUF has multi-token-prediction heads (default `false`) |
| `chat_template_file` | no | A `<name>.jinja` under `config/chat-templates/` that replaces the template embedded in the GGUF |
| `[requires] llama_build` | no | `b<N>` or `unreleased`; see [Build gate](#build-gate) |
| `[[license]] name`, `url` | yes, one or more | The license name and an immutable URL: a `blob/<commit>` path on huggingface.co or github.com, or `https://cdn.jsdelivr.net/gh/<owner>/<repository>@<commit>/<path>` |
| `[[file]] role` | yes | `main`, `split`, or `mmproj` |
| `[[file]] repository`, `revision`, `source` | yes | The Hugging Face repository (owner and name, neither `.` nor `..`), its full 40-character commit, and the file's path in it; the library keeps the file at `<repository>/<source>` |
| `[[file]] size`, `sha256` | yes | The byte size and the lowercase SHA-256 of the file |

Exactly one file has `role = "main"`. A main file named
`*-00001-of-NNNNN.gguf` needs NNNNN−1 `split` rows with the same stem,
one for each of the parts `00002` to `NNNNN`; a `-00001-of-00001` file
needs none. At most one file has `role = "mmproj"`, the projector that
the weights' profiles load ([vision](#vision)).

## Write a profile for another card

The smallest shipped profiles, `gpt-oss-20b-32k` and
`qwen3.8-27b-q3-32k` at 15 GiB, are measured on a 32 GB card, not on a
16 GB one ([known gaps](validation.md#known-gaps)). `[requires]
vram_gib` is what `doctor --profile` compares with the memory of the
model server's device; nothing else in TokenCrate is tied to a card
size:

| `LLM_DEVICE` | `vram_gib` is compared with |
| --- | --- |
| `nvidia`, or `amd` with a discrete card | the card's memory |
| `amd` with an integrated GPU | VRAM and GTT together, and system memory, from which both come |
| `cpu` | system memory |

System memory holds `ram_gib`, plus `vram_gib` on `cpu` and on an
integrated GPU, plus the judge service's memory on those devices. An
AMD GPU is integrated when the kernel's kfd topology gives it no local
memory (`local_mem_size`), or, on a host without kfd, when it has less
than 4 GiB of VRAM; without kfd, an integrated GPU with a larger
firmware carve-out, such as a Strix Halo set that way, counts as a
card, and its GTT is not counted.

1. Copy the closest shipped profile under `config/profiles/` and shrink
   the slot count (`parallel`) and the context (`ctx_size`) first,
   since the size of the weights is fixed. If their download is
   larger than the card, nothing is left for the cache: add a smaller
   quantization with `weights draft`.
2. Set `[requires] vram_gib` to the card's size for the first run, and
   name the memory class in the description, as the shipped ones do.
3. Check, start, and measure with the commands of [Add a
   model](#add-a-model), step 3.
4. Set `vram_gib` to what `nvidia-smi` shows in use on the card after
   `smoke` and, when the profile loads a projector, one chat request with
   an image, plus 1.5 GiB, rounded up to a whole GiB, as the shipped
   profiles do, and attach the reports to the change. On an AMD GPU,
   read the bytes in use from `mem_info_vram_used` in
   `/sys/class/drm/renderD<N>/device/`, and on an integrated GPU add
   `mem_info_gtt_used`.

## Hugging Face access and storage

Gated repositories need a read token. Accept the license on Hugging Face,
create a token, and add `HF_TOKEN=hf_...` to the uncommitted `.env`. The
wrapper keeps it out of every subprocess and sends it to huggingface.co
only ([What leaves the machine](privacy.md#what-leaves-the-machine)).

Files download into a hidden staging directory beside their destination
and become visible only after the size and checksum match. An
interrupted download resumes on the next run. `fetch` refuses to start
when the bytes still to download exceed the free space, naming both
figures. A file at the same destination with different content is never
overwritten, and a file another tool downloaded into the library layout
([Storage layout](configuration.md#storage-layout)) is reused when its
checksum matches. [`weights`](cli.md#weights) says how `weights status`
verifies files without network access.
