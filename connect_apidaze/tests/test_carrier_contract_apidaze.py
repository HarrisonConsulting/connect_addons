# -*- coding: utf-8 -*-
"""APIdaze meets the carrier contract."""

from odoo.tests import tagged

from odoo.addons.connect.tests.carrier_contract import CarrierAnswersCase


@tagged('post_install', '-at_install')
class TestApidazeAnswers(CarrierAnswersCase):
    PROVIDER = 'apidaze'
