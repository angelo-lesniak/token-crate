ARG LLAMA_CPP_TAG
ARG LLAMA_CPP_DIGEST

# The base image tag and its manifest digest are required build arguments:
# the pins of the backend of the service's device (pins.env,
# images.llama). The tag names an exact llama.cpp build, the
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
# number (-b<N>) named by the pin.
RUN rm -rf /usr/local/cuda*/compat \
    && ldconfig \
    && /app/llama-server --version 2>&1 | grep -E "build ${LLAMA_CPP_TAG##*-b}([^0-9]|$)"

# The metrics collector (LLM_DASHBOARD) runs on the image's own python3,
# which upstream installs only as another package's dependency: importing
# the collector here, with every module it needs, fails the build of a
# backend image that lacks the interpreter or one of them. The entrypoint
# starts the collector when asked and then execs llama-server; the
# collector's directory is where services.llama mounts the host's.
COPY services/llama/entrypoint.sh services/llama/collector.py /opt/tokencrate/
RUN python3 -I -B -c "import sys; sys.path.insert(0, '/opt/tokencrate'); import collector" \
    && mkdir -p /var/lib/tokencrate/metrics
