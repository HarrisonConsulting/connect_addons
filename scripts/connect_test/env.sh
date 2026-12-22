# Settings for the Connect test rails. Sourced by odoo_run.sh.
# TC_ROOT is the private state directory: pg, run, x, data and shots live there.
: "${TC_ROOT:?Set TC_ROOT to the private test state directory (see README.md)}"
PGBIN=${PGBIN:?Set PGBIN to the directory holding postgres and initdb}
RT=${RT:?Set RT to the Python runtime prefix that runs Odoo}
ODOO=${ODOO:-/mnt/19/odoo/odoo-bin}
PGPORT=$(cat "$TC_ROOT/run/pgport" 2>/dev/null)
HTTPPORT=$(cat "$TC_ROOT/run/httpport" 2>/dev/null)
TC_UNIT=${TC_UNIT:-tc-connect-pg}
