/** @odoo-module **/
"use strict"
/** The Twilio transport: its registry entry, error codes and media streams. */

import {describe, expect, test} from "@odoo/hoot"
import {registry} from "@web/core/registry"
import {TwilioCall, TwilioTransport} from "@connect_twilio/transports/twilio_transport"

describe.current.tags("desktop")

test("the Twilio transport is registered under 'twilio'", () => {
    const transports = registry.category("connect.telephony_transports")
    expect(transports.contains("twilio")).toBe(true)
    expect(transports.get("twilio")).toBe(TwilioTransport)
})

test("Twilio's dead-connection codes are Twilio's", () => {
    const classify = (error) => TwilioTransport.classifyError(error)
    expect(classify({code: 31009})).toBe("transport")
    expect(classify({code: 31005})).toBe("transport")
    expect(classify({code: 31000})).toBe("other")
    expect(classify({name: "AccessTokenInvalid"})).toBe("auth")
    expect(classify({name: "NotSupportedError"})).toBe("unsupported")
})

test("the Twilio transport uses browser media", () => {
    expect(TwilioTransport.needsBrowserMedia).toBe(true)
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
