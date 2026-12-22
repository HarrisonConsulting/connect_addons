# Connect test rails

Runs Connect tests with `odoo-bin` directly, against a private Postgres, from
`git archive` exports, in a network namespace with no route out. Nothing started
here can reach a carrier, a licence server or the shared Postgres cluster.

## State directory

`TC_ROOT` is any private directory, usually a session scratch folder. Everything
lives under it: `pg` (cluster), `run` (config, logs), `x` (exports), `data`
(filestore), `shots` (browser screenshots).

```sh
export TC_ROOT=/path/to/private/state
export RUN="$PWD/scripts/connect_test/odoo_run.sh"
. scripts/connect_test/env.sh
```

## Private Postgres

No TCP and no network. The socket sits in the data directory. Odoo reaches it
through `db_host=/proc/self/cwd`, because a long `TC_ROOT` exceeds the
107-character socket path limit and the wrapper runs from `$TC_ROOT/pg`.

Create it once:

```sh
mkdir -p "$TC_ROOT"/{run,x,data,shots}
echo 55432 > "$TC_ROOT/run/pgport"
echo 18069 > "$TC_ROOT/run/httpport"
head -c 24 /dev/urandom | base64 -w0 | tr -dc 'A-Za-z0-9' > "$TC_ROOT/run/pgpw"
chmod 600 "$TC_ROOT/run/pgpw"
. scripts/connect_test/env.sh
"$PGBIN/initdb" -D "$TC_ROOT/pg" -U tc --auth=scram-sha-256 \
  --pwfile="$TC_ROOT/run/pgpw" -E UTF8 --locale=C.UTF-8
cat > "$TC_ROOT/run/odoo.conf" <<CONF
[options]
db_host = /proc/self/cwd
db_port = $PGPORT
db_user = tc
db_password = $(cat "$TC_ROOT/run/pgpw")
data_dir = $TC_ROOT/data
http_interface = 127.0.0.1
http_port = $HTTPPORT
screenshots = $TC_ROOT/shots
CONF
chmod 600 "$TC_ROOT/run/odoo.conf"
```

Start it when `systemctl --user is-active "$TC_UNIT"` is not `active`. Set
`TC_UNIT` first if you need a unit name of your own:

```sh
systemd-run --user --unit="$TC_UNIT" --collect --quiet -p Type=notify \
  -p PrivateUsers=yes -p PrivateNetwork=yes --working-directory="$TC_ROOT/pg" \
  -- "$PGBIN/postgres" -D "$TC_ROOT/pg" -c listen_addresses= -c port="$PGPORT" \
  -c unix_socket_directories=. -c fsync=off -c synchronous_commit=off \
  -c full_page_writes=off -c max_connections=200
```

Odoo creates a database that does not exist on the first `-i`.

## Exports

After committing:

```sh
X=$TC_ROOT/x; rm -rf "$X/ce"; mkdir -p "$X/ce" "$X/oca"
git -C <lane> archive HEAD | tar -x -C "$X/ce"
cp -r <path to OCA queue>/queue_job "$X/oca/"
CEP=/mnt/19/odoo/addons,$X/ce
EEP=/mnt/19/odoo/addons,$X/ce,$X/oca
```

`connect_caller_intel` and `connect_enqueue` depend on OCA `queue_job`, which is
neither in this repository nor in Odoo, so `EEP` carries a copy of it.

Before committing, export the working tree instead:

```sh
git -C <lane> ls-files -z -co --exclude-standard \
  | (cd <lane> && tar --null -T - -c) | tar -x -C "$X/ce"
```

## Running

`RUN <label> <addons_path> <odoo args>`. The log is `$TC_ROOT/run/<label>.log`
and a run overwrites its label's log, so give each run its own label. The part
of the label before the first underscore picks the database (`ce_hoot` uses
`tc_ce`); `TC_DB` overrides it. `TC_MAX` is the runtime limit in seconds.

Install, once per database, as its own command, because `-i` limits tests to the
modules it updates:

```sh
TC_MAX=1800 $RUN ce $CEP -i connect --with-demo --test-enable \
  --test-tags=/connect_none_nomatch --stop-after-init
TC_MAX=1800 $RUN inst $EEP -i product,connect_twilio,connect_voicetel,connect_apidaze,connect_pbx,connect_enterprise,connect_endpoint,connect_textable,connect_enqueue,connect_callout,connect_caller_intel \
  --with-demo --test-enable --test-tags=/connect_none_nomatch --stop-after-init
```

Python tests and Hoot suites:

```sh
$RUN ce_py $CEP --test-enable --test-tags=/connect:TestSingleLineFreeze --stop-after-init
$RUN ce_hoot $CEP --test-enable --test-tags='/web:WebSuite.test_unit_desktop[@connect]' --stop-after-init
```

Odoo shell, with the script on standard input. This is how
`connect_apidaze/tests/disposable_cursors.py` runs, on a database of its own
whose name starts `test_apidaze_disposable_`:

```sh
TC_DB=test_apidaze_disposable_1 TC_MAX=1800 $RUN inst_disp1 $EEP -i connect_apidaze \
  --with-demo --test-enable --test-tags=/connect_none_nomatch --stop-after-init
TC_SUBCOMMAND=shell TC_DB=test_apidaze_disposable_1 $RUN inst_disp2 $EEP --no-http \
  < "$X/ce/connect_apidaze/tests/disposable_cursors.py"
```

Its unittest report goes to standard error, not to the log. It commits, so drop
the database afterwards.

## Reading a result

Never trust the return code. A browser that fails to start still reports
`0 failed` and rc 0. On every log:

```sh
grep -E ': skipped |Socket path too long|of 0 tests|Failed to detect chrome devtools port' "$log"
```

must print nothing, except in a whole-module run, where the skips in
`baselines/skips.txt` already appear. A
tour needs `browser: tour succeeded`, a Hoot run a `[HOOT] Passed N tests` line
and no `[HOOT] Failed` line. The words `Test suite succeeded` are no evidence:
they also appear in a failing log, where the traceback prints the signal the
runner was waiting for.

`baselines/<module>.txt` lists the tests that already fail per module, one
`FAIL name` or `ERROR name` a line. Most of the suite is red, so compare names,
not counts:

```sh
sed -nE 's/^\S+ \S+ [0-9]+ \S+ \S+ \S+: (FAIL|ERROR): (.+\S)\s*$/\1 \2/p' "$log" | sort -u \
  | comm -23 - <(sort -u scripts/connect_test/baselines/<module>.txt)
```

prints the new failures, and must print nothing. The baselines were captured
with `--test-tags=/<module>` on one database holding connect_twilio,
connect_voicetel, connect_apidaze, connect_pbx, connect_enterprise,
connect_endpoint and connect_textable, so they apply to the `inst` database, not
to a database with connect alone. The baselines for connect_enqueue,
connect_callout and connect_caller_intel were captured the same way on a fresh
database holding those three as well, from connect_addons 34438931 and this
repository at 64aae12.

Static gate, per export:

```sh
WORKSPACE_PATH=$X/ce gdo preflight --strict --source bundled --root "$X/ce" --version 19 --json
```

## Cleaning up

```sh
systemctl --user stop "$TC_UNIT"
```

then remove `TC_ROOT`.
