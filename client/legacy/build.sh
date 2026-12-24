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
python3 - "$role" <<'PY'
import sys,json,pathlib
role=sys.argv[1]
def env(p):
 return dict(l.split('=',1) for l in pathlib.Path(p).read_text().splitlines() if '=' in l and not l.startswith('#'))
c=env('.env'); s=env('../server/.env') if pathlib.Path('../server/.env').exists() else {}
token=c.get('DEVICE_TOKEN') or s[role.upper()+'_TOKEN']
with open('build-'+role+'/local.h','w') as f:
 for k,v in dict(ROLE_NAME=role,TOKEN=token,ENDPOINT=c['ENDPOINT'],WIFI_SSID=c['WIFI_SSID'],WIFI_PASSWORD=c['WIFI_PASSWORD'],WIFI2=c.get('WIFI2',''),PASS2=c.get('PASS2',''),AP_PASS=token[:12]).items():
  print('#define',k,json.dumps(v,ensure_ascii=False),file=f)
 print('#define STORY_ENABLED',int(role=='client1'),file=f)
PY
idf.py -B build-$role -DROLE=$role -DSDKCONFIG=$PWD/sdkconfig.$role "$@"
