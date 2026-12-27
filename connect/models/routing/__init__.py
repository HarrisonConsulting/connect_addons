# -*- coding: utf-8 -*-
"""The routing shape every voice provider shares.

A provider's `connect.<provider>.<noun>` model inherits the matching mixin
and keeps only what is its own: destination selections, markup rendering
and carrier identifiers.
"""
from . import exten
from . import callflow
from . import number
from . import callerid
from . import user_callflow
from . import message_configuration
