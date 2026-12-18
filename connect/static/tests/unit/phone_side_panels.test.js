/** @odoo-module **/
"use strict"
/**
 * Panels registered in connect.phone_side_panels sit beside the call details
 * while a call is up and get the call as a plain object. With none registered
 * the dialer renders nothing extra.
 */

import {after, animationFrame, describe, expect, test} from "@odoo/hoot"
import {onRpc} from "@web/../tests/web_test_helpers"
import {registry} from "@web/core/registry"
import {Component, xml} from "@odoo/owl"
import {defineMailModels} from "@mail/../tests/mail_test_helpers"
import {TwilioCall} from "@connect/components/phone/phone/transports/twilio_transport"
import {LoopbackCall, LoopbackTransport} from "@connect/../tests/helpers/loopback_transport"
import {ALL_CAPABILITIES, mountLines} from "@connect/../tests/unit/helpers/single_line_phone"

describe.current.tags("desktop")
defineMailModels()

const FAKE = "side_panel_provider"
const PANELS = "connect.phone_side_panels"

const seen = []

class ProbePanel extends Component {
    static template = xml`<div class="o_probe_panel" t-out="props.call.direction"/>`
    static props = ["call"]
    setup() {
        seen.push(this.props.call)
    }
}

async function inCall() {
    const transports = registry.category("connect.telephony_transports")
    transports.add(FAKE, LoopbackTransport, {force: true})
    after(() => transports.remove(FAKE))
    onRpc("res.partner", "api_get_partner", () => false)
    onRpc("connect.user", "get_user_by_exten_number", () => false)
    onRpc("connect.channel", "get_softphone_recording_state", () => ({}))
    const phone = await mountLines([{
        key: FAKE,
        provider: FAKE,
        media: "browser",
        capabilities: ALL_CAPABILITIES,
        token_data: {token: "t"},
    }])
    await phone.makeCall({phone: "+15550100"})
    phone.session.accept()
    await animationFrame()
    await animationFrame()
    return phone
}

test("nothing renders beside the call details while the registry is empty", async () => {
    const phone = await inCall()
    expect(phone.state.inCall).toBe(true)
    expect(".o_phone_side_panels").toHaveCount(0)
})

test("a registered panel is given the call as a plain object", async () => {
    seen.length = 0
    registry.category(PANELS).add("probe", {Component: ProbePanel})
    after(() => registry.category(PANELS).remove("probe"))
    await inCall()
    expect(".o_phone_side_panels .o_probe_panel").toHaveCount(1)
    expect(".o_probe_panel").toHaveText("outbound")
    const call = seen.at(-1)
    expect(Object.keys(call).sort()).toEqual(
        ["direction", "getMediaStreams", "lineId", "partnerId", "partnerName", "sid"])
    expect(call.sid).toBe("CA" + "0".repeat(32))
    expect(call.lineId).toBe(FAKE)
    expect(call.getMediaStreams()).toEqual({local: null, remote: null})
})

test("a call without media answers null streams", () => {
    expect(new LoopbackCall().getMediaStreams()).toEqual({local: null, remote: null})
})

test("the Twilio call hands over the SDK's local and remote streams", () => {
    const local = {id: "local"}
    const remote = {id: "remote"}
    const sdkCall = {
        on() {},
        getLocalStream: () => local,
        getRemoteStream: () => remote,
    }
    expect(new TwilioCall(sdkCall).getMediaStreams()).toEqual({local, remote})
    expect(new TwilioCall({on() {}}).getMediaStreams()).toEqual({local: null, remote: null})
})

test("switching answered calls replaces the previous panel", async () => {
    seen.length = 0
    registry.category(PANELS).add("probe", {Component: ProbePanel})
    after(() => registry.category(PANELS).remove("probe"))
    const phone = await inCall()
    const previous = seen.at(-1)
    phone.session._params.CallSid = "CA" + "1".repeat(32)
    phone.state.callerId.partnerName = "Second caller"
    await animationFrame()
    expect(".o_probe_panel").toHaveCount(1)
    expect(seen.at(-1).sid).toBe("CA" + "1".repeat(32))
    expect(previous.sid).toBe("CA" + "0".repeat(32))
})
