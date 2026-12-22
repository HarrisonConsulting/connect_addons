#!/bin/bash
# usage: odoo_run.sh <label> <addons_path> <odoo args...>
# Runs in a separate network namespace, so nothing can reach a carrier or a
# licence server. The log goes to $TC_ROOT/run/<label>.log. TC_MAX limits the
# runtime in seconds (default 240). TC_DB picks the database; without it, the
# part of the label before the first underscore does: ce and ce_hoot use tc_ce.
# TC_SUBCOMMAND names an odoo-bin command such as shell, which must come first.
. "$(dirname "$(readlink -f "$0")")/env.sh"
label=$1; shift; AP=$1; shift
DBNAME=${TC_DB:-tc_${label%%_*}}
log=$TC_ROOT/run/$label.log; : > "$log"
start=$(date +%s%N)
systemd-run --user --wait --collect --quiet --pipe --working-directory="$TC_ROOT/pg" \
  -p PrivateUsers=yes -p PrivateNetwork=yes -p MemoryMax=16G -p RuntimeMaxSec="${TC_MAX:-240}" \
  --setenv=PATH=/usr/bin --setenv=PYTHONDONTWRITEBYTECODE=1 -p TemporaryFileSystem=/var/tmp --setenv=TMPDIR=/var/tmp --setenv=HOME="$TC_ROOT/run" \
  -- "$RT/bin/python" "$ODOO" ${TC_SUBCOMMAND:+"$TC_SUBCOMMAND"} -c "$TC_ROOT/run/odoo.conf" -d "$DBNAME" --addons-path="$AP" --logfile="$log" "$@"
rc=$?
end=$(date +%s%N)
echo "label=$label db=$DBNAME rc=$rc elapsed_s=$(( (end-start)/1000000000 ))"
exit $rc
