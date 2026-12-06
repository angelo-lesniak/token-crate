ARG NODE_TAG
ARG NODE_DIGEST

# The session proxy (compose.yaml, session-proxy): Debian's Squid on the
# base image of the agents, pinned by tag and digest in pins.env, which
# every proxied start has pulled for its agent already. A prebuilt Squid
# image carries files owned by IDs outside the subordinate ID range of a
# default rootless Podman setup, which refuses to pull it.
# hadolint ignore=DL3006
FROM docker.io/library/node:${NODE_TAG}@sha256:${NODE_DIGEST}
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

LABEL org.opencontainers.image.title="TokenCrate session proxy" \
      org.opencontainers.image.description="Squid from the base image's Debian release, configured per session"

# Distribution packages come from the base image's Debian release at build
# time, without per-package pins, as in the agent images. The proxy runs as
# the host user on a read-only root; it writes nothing but its log, which
# the session binds.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends squid \
    && rm -rf /var/lib/apt/lists/* \
    && squid -v | head -n 1

# Squid finds a custom deny_info page in its templates directory.
COPY services/egress/ERR_TOKENCRATE_DENIED /usr/share/squid/errors/templates/ERR_TOKENCRATE_DENIED

ENTRYPOINT ["/usr/sbin/squid", "-N", "-f", "/etc/tokencrate/egress/squid.conf"]
