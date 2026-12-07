ARG LLAMA_CPP_TAG
ARG LLAMA_CPP_DIGEST

# The base image tag and its manifest digest are required build arguments:
# the pins of one backend (pins.env), which the Compose file of the
# service's device passes. The tag names an exact llama.cpp build, the
# digest is what the build pulls; the official server image runs
# llama-server.
# hadolint ignore=DL3006
FROM ghcr.io/ggml-org/llama.cpp:${LLAMA_CPP_TAG}@sha256:${LLAMA_CPP_DIGEST} AS runtime

ARG LLAMA_CPP_TAG

LABEL org.opencontainers.image.title="TokenCrate llama runtime" \
      org.opencontainers.image.description="llama-server in router mode from a pinned upstream image, prepared for a read-only root filesystem" \
      io.tokencrate.base-image="ghcr.io/ggml-org/llama.cpp:${LLAMA_CPP_TAG}"

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# The upstream CUDA image ships forward-compatibility driver libraries under
# /usr/local/cuda*/compat. Under CDI the host driver is injected instead, and
# the bundled libcuda breaks CUDA initialization on newer host drivers
# (ggml-org/llama.cpp issue 23111). The runtime root filesystem is read-only,
# so the directory is removed here, once; the other images have none. The
# build also asserts that the pulled tag still carries the llama.cpp build
# number (-b<N>) named by the pin, and that the build still refuses media
# URLs (image_url) of private addresses by default: llama sits on the ui
# network, and a terminal session that could make it fetch from there would
# reach it (tests/test_project_contracts.py pins the rest).
RUN rm -rf /usr/local/cuda*/compat \
    && ldconfig \
    && /app/llama-server --version 2>&1 | grep -E "build ${LLAMA_CPP_TAG##*-b}([^0-9]|$)" \
    && /app/llama-server --help 2>&1 | grep -A1 -E "^--media-allow-private-urls " \
        | grep -F "(default: disabled, only public addresses)"

# The metrics collector (LLM_DASHBOARD) runs on the image's own python3,
# which upstream installs only as another package's dependency: importing
# the collector here, with every module it needs, fails the build of a
# backend image that lacks the interpreter or one of them. The entrypoint
# starts the collector when asked and then execs llama-server; the
# collector's directory is the mount point of compose/llama-metrics.yaml.
COPY services/llama/entrypoint.sh services/llama/collector.py /opt/tokencrate/
RUN python3 -I -B -c "import sys; sys.path.insert(0, '/opt/tokencrate'); import collector" \
    && mkdir -p /var/lib/tokencrate/metrics

# Router mode: llama-server starts without a model, reads the profile file the
# wrapper renders and mounts at the path below, and spawns one child server
# per requested model (at most one loaded at a time). The runtime user is set
# by compose.yaml; every writable path lives on tmpfs or a host mount.
ENTRYPOINT ["/bin/sh", "/opt/tokencrate/entrypoint.sh", \
            "/app/llama-server", "--host", "0.0.0.0", "--port", "8080", \
            "--models-preset", "/etc/tokencrate/models.ini", "--models-max", "1", \
            "--ui-config-file", "/etc/tokencrate/ui-config.json"]
