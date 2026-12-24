#!/bin/bash
set -eo pipefail
cd "$(dirname "$0")"
if ! command -v idf.py >/dev/null && [[ -f ../.local/env.sh ]]; then
  pushd .. >/dev/null; source .local/env.sh; popd >/dev/null
fi
role=${1:?client1 or client2}; shift
[[ $role == client1 || $role == client2 ]] || exit 2
if ! command -v idf.py >/dev/null; then source ../.local/idf/export.sh; fi
umask 077
mkdir -p build-$role
python3 provision.py "$role"
idf.py -B build-$role -DROLE=$role -DSDKCONFIG=$PWD/sdkconfig.$role "$@"
if [[ -f build-$role/$role.bin && " $* " == *" build "* ]]; then
  python3 manifest.py "$role"
fi
