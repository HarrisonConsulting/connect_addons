# -*- coding: utf-8 -*-
"""FreeSWITCH meets the carrier contract."""

from odoo.tests import tagged

from odoo.addons.connect.tests.carrier_contract import CarrierAnswersCase


@tagged('post_install', '-at_install')
class TestFreeSwitchAnswers(CarrierAnswersCase):
    PROVIDER = 'freeswitch'
