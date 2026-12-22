"""Legacy columns were retained by pre-migrate; custody migration is shared-owned."""


def migrate(cr, version):
    # No import, credential read, ICP write, or removal of preserved columns.
    pass
