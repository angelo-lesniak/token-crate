#!/usr/bin/env bash
# Git credential helper of a session with Git tokens: the entrypoint sets
# it as credential.helper in the session's global Git configuration, with
# the mounted copy of the session's token lines as its argument. The copy
# holds GIT_TOKEN_<HOST>=<token> lines (the host upper-cased, with . and -
# as _), written by the wrapper for the hosts the session's allowlists
# admit. `get` answers an https request for such a host with a fixed user
# name and the token as the password, and nothing for any other request;
# `store` and `erase` do nothing. No token is printed anywhere else.
set -Eeuo pipefail

readonly USERNAME=tokencrate
tokens=${1:?the Git tokens copy}
[[ "${2:-}" == get ]] || exit 0
protocol=
host=
while IFS= read -r line && [[ -n "$line" ]]; do
  case "$line" in
    protocol=*) protocol=${line#protocol=} ;;
    host=*) host=${line#host=} ;;
  esac
done
# A host with a port, or anything but a DNS name, has no token line.
[[ "$protocol" == https && "$host" =~ ^[A-Za-z0-9.-]+$ && -f "$tokens" ]] || exit 0
name=${host^^}
name=GIT_TOKEN_${name//[.-]/_}
while IFS= read -r line || [[ -n "$line" ]]; do
  if [[ "${line%%=*}" == "$name" ]]; then
    printf 'username=%s\npassword=%s\n' "$USERNAME" "${line#*=}"
    exit 0
  fi
done < "$tokens"
