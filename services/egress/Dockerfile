ARG NODE_TAG
ARG NODE_DIGEST

# The session proxy (services.proxy): Debian's Squid, upstream version
# SQUID_VERSION, on the base image of the agents, both pinned in pins.env;
# every proxied start has pulled that base image for its agent already. A
# prebuilt Squid image carries files owned by IDs outside the subordinate
# ID range of a default rootless Podman setup, which refuses to pull it.
# hadolint ignore=DL3006
FROM docker.io/library/node:${NODE_TAG}@sha256:${NODE_DIGEST}
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

LABEL org.opencontainers.image.title="TokenCrate session proxy" \
      org.opencontainers.image.description="Squid from the base image's Debian release, configured per session"

ARG SQUID_VERSION

# Distribution packages come from the base image's Debian release at build
# time. Squid and squid-common (which squid requires only at its version or
# newer) are pinned to the upstream version and take Debian's newest
# revision of it, which carries the security fixes; apt stops the build
# when the release serves another upstream version. Their other
# dependencies are unpinned, as in the agent images. The proxy runs as
# the host user on a read-only root; it writes nothing but its log, which
# the session binds.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        squid="${SQUID_VERSION}-*" squid-common="${SQUID_VERSION}-*" \
    && rm -rf /var/lib/apt/lists/* \
    && squid -v | head -n 1

# Squid finds a custom deny_info page in its templates directory.
COPY services/egress/ERR_TOKENCRATE_DENIED /usr/share/squid/errors/templates/ERR_TOKENCRATE_DENIED
