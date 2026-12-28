#!/bin/sh
# Starts a model server: the arguments are llama-server's command line
# (tokencrate/services.py). With LLM_DASHBOARD on, which only the llama
# service gets, together with the metrics directory, the metrics collector
# starts first; then the script replaces itself with llama-server, the
# container's main process as without the collector. The collector starts
# from a subshell that exits at once, so the container's init process is
# its parent and reaps it.
set -eu
case "${LLM_DASHBOARD:-false}" in
  1 | [Tt][Rr][Uu][Ee] | [Yy][Ee][Ss] | [Oo][Nn])
    (python3 -I /opt/tokencrate/collector.py /var/lib/tokencrate/metrics </dev/null &)
    ;;
esac
# llama-server does not start over a socket file that a killed one left.
rm -f -- "$TOKENCRATE_SOCKET"
exec "$@"
