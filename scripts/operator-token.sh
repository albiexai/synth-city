#!/usr/bin/env bash
# Sourced by the administrator's test and check scripts (#2975). The emergency operator key comes from a protected
# file and stays in this shell: it is never an argument, an environment variable or a line of output.
set +ax  # a trace would print the key; allexport would hand it to every child process
unset operator_token operator_token_file  # the caller's shell may have exported these names

operator_token=""
operator_token_file=""
script_arguments=()

# take_operator_token_file "$@": sets operator_token_file and puts the other arguments in script_arguments.
take_operator_token_file() {
  operator_token_file="" script_arguments=()
  while (($#)); do
    if [[ $1 == --operator-token-file ]]; then
      (($# > 1)) || { echo "--operator-token-file needs a file" >&2; return 1; }
      operator_token_file=$2
      shift 2
    else
      script_arguments+=("$1")
      shift
    fi
  done
}

# read_operator_token <file> <base-url>
read_operator_token() {
  # One test for a regular file (not a link) with mode 600 and no access list, on Linux and macOS.
  if [[ $(LC_ALL=C ls -ld -- "$1" 2>/dev/null) != -rw-------[!+]* ]]; then
    echo "the operator token file must be a regular file, not a link, with mode 600" >&2
    return 1
  fi
  operator_token=$(<"$1")
  if [[ -z $operator_token || $operator_token == *[$'\r\n']* ]]; then
    echo "invalid operator token: the file must hold the key on one line" >&2
    return 1
  fi
  if [[ $2 != https://* && ! $2 =~ ^http://(localhost|127\.0\.0\.1|\[::1\])(:[0-9]+)?(/|$) ]]; then
    echo "operator token requires HTTPS or loopback HTTP" >&2
    return 1
  fi
}

# curl, with the key on standard input when there is one. A loopback request with the key never goes to a proxy.
operator_curl() {
  if [[ -n $operator_token ]]; then
    local direct=${no_proxy:-${NO_PROXY:-}}
    curl --disable --noproxy "localhost,127.0.0.1,::1${direct:+,$direct}" --header @- "$@" \
      <<<"X-Synth-City-Operator-Token: $operator_token"
  else
    local code=0
    curl "$@" || code=$?
    ((code != 22)) || echo "if the controller answered 401, give --operator-token-file <file>" >&2
    return "$code"
  fi
}

# require_operator_token_when_signin_is_on <controller-url>: without a key, only a clear "sign-in is off" goes on.
require_operator_token_when_signin_is_on() {
  [[ -n $operator_token ]] && return 0
  local status
  status=$(operator_curl --silent --show-error --fail "$1/api/v1/auth/status") || {
    echo "could not read whether sign-in is on" >&2
    return 1
  }
  [[ $status =~ \"signin_enabled\"[[:space:]]*:[[:space:]]*false ]] && return 0
  echo "sign-in is on: give --operator-token-file <file>" >&2
  return 1
}
