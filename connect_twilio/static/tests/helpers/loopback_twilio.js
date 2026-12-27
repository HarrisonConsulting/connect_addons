/** @odoo-module **/
"use strict"
/**
 * Tours that mount a Twilio line must not reach Twilio: in web.assets_tests the
 * loopback answers under the 'twilio' key.
 */

import {registry} from "@web/core/registry"
// The real transport registers first, so the forced entry below replaces it.
import "@connect_twilio/transports/twilio_transport"
import {LoopbackTransport} from "@connect/../tests/helpers/loopback_transport"

registry.category("connect.telephony_transports").add("twilio", LoopbackTransport, {
    force: true,
})
