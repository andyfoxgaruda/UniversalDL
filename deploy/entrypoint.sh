#!/bin/sh
set -eu
umask 027
case "${1:-web}" in
  web) exec python -m uvicorn unidl.api:app --host 0.0.0.0 --port 8787 --no-access-log --no-proxy-headers ;;
  worker) exec python -m unidl.worker ;;
  browser) exec python -m uvicorn unidl.browser:app --host 0.0.0.0 --port 8788 --no-access-log --no-proxy-headers ;;
  *) echo "Unknown UniversalDL service" >&2; exit 64 ;;
esac
