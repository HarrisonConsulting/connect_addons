/** @odoo-module **/
"use strict"
/**
 * The VoiceTel transport against a stand-in SIP library. Nothing here registers
 * anywhere or carries audio: it proves what the transport asks JsSIP to do and what
 * it tells the panel, not what a carrier does with it.
 */

import {advanceTime, animationFrame, describe, expect, test} from "@odoo/hoot"
import {makeMockEnv, onRpc, patchWithCleanup} from "@web/../tests/web_test_helpers"
import {registry} from "@web/core/registry"
import {defineMailModels} from "@mail/../tests/mail_test_helpers"
import {mountLines} from "@connect/../tests/unit/helpers/single_line_phone"
import {callSidOf, ICE_GATHER_TIMEOUT_MS, normalizeDialed, VoiceTelCall, VoiceTelTransport, withoutG722} from "@connect_voicetel/transports/voicetel_transport"

describe.current.tags("desktop")
defineMailModels()

class Events {
    constructor() {
        this.handlers = {}
    }

    on(name, handler) {
        (this.handlers[name] ||= []).push(handler)
    }

    fire(name, data) {
        for (const handler of this.handlers[name] || []) {
            handler(data)
        }
    }
}

class FakeSession extends Events {
    constructor(direction = "incoming") {
        super()
        this.direction = direction
        this.remote_identity = {uri: {user: "+15550100"}, display_name: "Pat"}
        this.request = {call_id: "1f2e3d4c-0000-4000-8000-00000000abcd"}
        this.answered = []
        this.terminated = []
        this.dtmf = []
        this.muted = []
        this.held = false
        this.holdAnswer = true
    }

    answer(options) { this.answered.push(options) }
    terminate(options) { this.terminated.push(options) }
    mute(options) { this.muted.push(["mute", options]) }
    unmute(options) { this.muted.push(["unmute", options]) }
    sendDTMF(digits) { this.dtmf.push(digits) }
    isOnHold() { return {local: this.held, remote: false} }

    hold(_options, done) {
        if (!this.holdAnswer) return false
        this.pendingHold = () => {
            this.held = true
            done()
        }
        return true
    }

    unhold(_options, done) {
        if (!this.holdAnswer) return false
        this.pendingHold = () => {
            this.held = false
            done()
        }
        return true
    }
}

function fakeLibrary() {
    const agents = []
    class UA extends Events {
        constructor(config) {
            super()
            this.config = config
            this.started = 0
            this.stopped = 0
            this.registers = 0
            this.unregisters = 0
            this.calls = []
            agents.push(this)
        }

        start() { this.started++ }
        stop() { this.stopped++ }
        register() { this.registers++ }
        unregister() { this.unregisters++ }

        call(target, options) {
            const session = new FakeSession("outgoing")
            this.calls.push({target, options, session})
            return session
        }
    }
    patchWithCleanup(window, {
        JsSIP: {UA, WebSocketInterface: class {
            constructor(url) { this.url = url }
        }},
        Audio: class {
            constructor(url) {
                this.url = url
                this.paused = false
            }

            play() { return Promise.resolve() }
            pause() { this.paused = true }
        },
    })
    return agents
}

const TOKEN = {
    username: "pat",
    password: "digest",
    sip_uri: "pat@tenant.vml.voice.tel",
    wss_server: "wss://tenant.vml.voice.tel:8443",
    display_name: "pat",
    instance_id: "00000000-0000-5000-8000-000000000001",
    stun_server: "stun:stun.example.com",
    phone_ring_volume: 50,
}

function started(tokenData = TOKEN) {
    const agents = fakeLibrary()
    const transport = new VoiceTelTransport()
    transport.init(VoiceTelTransport.buildConnData(tokenData))
    return {agents, transport, ua: agents[0]}
}

function incoming(ua, transport) {
    const seen = []
    transport.on("incoming", (call) => seen.push(call))
    const session = new FakeSession("incoming")
    ua.fire("newRTCSession", {session, originator: "remote"})
    return {session, call: seen[0]}
}

async function outgoing(transport, ua, to = "+15550100") {
    const call = await transport.dial({To: to})
    const said = []
    call.on("callState", (state) => said.push(state))
    const ended = []
    for (const name of ["cancel", "reject", "disconnect", "accept"]) {
        call.on(name, () => ended.push(name))
    }
    return {call, said, ended, session: ua.calls.at(-1).session}
}

test("it is the voicetel transport, it rings in the panel, and a password is its credential", () => {
    expect(registry.category("connect.telephony_transports").get("voicetel")).toBe(VoiceTelTransport)
    expect(VoiceTelTransport.ringsInApp).toBe(true)
    expect(VoiceTelTransport.hasCredential(TOKEN)).toBe(true)
    expect(VoiceTelTransport.hasCredential({token: false})).toBe(false)
})

test("the agent signs in with the instance the server gave and leaves the contact to the library", async () => {
    const {transport, ua} = started()
    expect(ua.config.instance_id).toBe(TOKEN.instance_id)
    expect(ua.config.uri).toBe("sip:pat@tenant.vml.voice.tel")
    expect(ua.config.authorization_user).toBe("pat")
    expect(ua.config.realm).toBe("tenant.vml.voice.tel")
    expect("contact_uri" in ua.config).toBe(false)
    const events = []
    transport.on("registered", () => events.push("registered"))
    transport.on("unregistered", () => events.push("unregistered"))
    await transport.register()
    expect(ua.started).toBe(1)
    await transport.register()
    expect(ua.started).toBe(1)
    expect(ua.registers).toBe(1)
    ua.fire("registered")
    expect(transport.state).toBe("registered")
    await transport.unregister()
    expect(ua.unregisters).toBe(1)
    ua.fire("unregistered")
    expect(events).toEqual(["registered", "unregistered"])
})

test("destroy stops the agent, and a stopped agent can no longer speak", () => {
    const {transport, ua} = started()
    const events = []
    transport.on("registered", () => events.push("registered"))
    transport.destroy()
    expect(ua.stopped).toBe(1)
    expect(transport.state).toBe("destroyed")
    ua.fire("registered")
    expect(events).toEqual([])
})

test("a refused sign-in is said in words and is not retried as a dead connection", async () => {
    await makeMockEnv()
    const {transport, ua} = started()
    const errors = []
    transport.on("error", (error) => errors.push(error))
    ua.fire("registrationFailed", {cause: "Authentication Error"})
    expect(errors[0].message).toInclude("refused this phone's sign-in")
    expect(VoiceTelTransport.classifyError(errors[0])).toBe("other")
    expect(transport.state).toBe("unregistered")
})

test("a dead connection is a transport fault unless a call is up", async () => {
    const {transport, ua} = started()
    const errors = []
    transport.on("error", (error) => errors.push(error))
    ua.fire("disconnected", {error: true})
    expect(VoiceTelTransport.classifyError(errors[0])).toBe("transport")
    ua.fire("disconnected", {error: false})
    expect(errors.length).toBe(1)
    await transport.dial({To: "100"})
    ua.fire("disconnected", {error: true})
    expect(errors.length).toBe(1)
})

test("an incoming call reaches the panel unanswered, with the server's name for it", () => {
    const {transport, ua} = started()
    const {call, session} = incoming(ua, transport)
    expect(call.params.From).toBe("+15550100")
    expect(call.params.CallerName).toBe("Pat")
    expect(call.params.CallSid).toBe("CA1f2e3d4c000040008000" + "00000000abcd")
    expect(call.params.autoAnswer).toBe(undefined)
    expect(session.answered).toEqual([])
})

test("a call of ours is not announced as incoming", async () => {
    const {transport, ua} = started()
    const seen = []
    transport.on("incoming", (call) => seen.push(call))
    ua.fire("newRTCSession", {session: new FakeSession("outgoing"), originator: "local"})
    expect(seen).toEqual([])
})

test("a Call-ID that is not a UUID stays as it is", () => {
    expect(callSidOf("abc@host")).toBe("abc@host")
    expect(callSidOf(undefined)).toBe(undefined)
})

test("answering sends the STUN server with audio only", () => {
    const {transport, ua} = started()
    const {call, session} = incoming(ua, transport)
    call.accept()
    expect(session.answered).toEqual([{
        mediaConstraints: {audio: true, video: false},
        pcConfig: {iceServers: [{urls: "stun:stun.example.com"}]},
        sessionTimersExpires: 1800,
    }])
})

test("no STUN server means none is sent", () => {
    const {transport, ua} = started({...TOKEN, stun_server: ""})
    const {call, session} = incoming(ua, transport)
    call.accept()
    expect(session.answered[0].pcConfig).toEqual({iceServers: []})
})

test("declining says 486, so a desk phone on the same sign-in rings on", () => {
    const {transport, ua} = started()
    const {call, session} = incoming(ua, transport)
    const events = []
    call.on("reject", () => events.push("reject"))
    call.reject()
    expect(session.terminated).toEqual([{status_code: 486, reason_phrase: "Busy Here"}])
    expect(events).toEqual(["reject"])
})

test("ignoring puts nothing on the wire and tells the panel nothing more", () => {
    const {transport, ua} = started()
    const {call, session} = incoming(ua, transport)
    const events = []
    for (const name of ["cancel", "reject", "disconnect"]) {
        call.on(name, () => events.push(name))
    }
    call.ignore()
    expect(session.terminated).toEqual([])
    session.fire("failed", {cause: "Canceled"})
    expect(events).toEqual([])
})

test("an incoming call the far end gave up on is a cancel", () => {
    const {transport, ua} = started()
    const {call, session} = incoming(ua, transport)
    const events = []
    call.on("cancel", () => events.push("cancel"))
    session.fire("failed", {cause: "Canceled"})
    expect(events).toEqual(["cancel"])
})

test("a microphone refused on answering is said in words", async () => {
    await makeMockEnv()
    const {transport, ua} = started()
    const errors = []
    transport.on("error", (error) => errors.push(error))
    const {session} = incoming(ua, transport)
    session.fire("failed", {cause: "User Denied Media Access"})
    expect(errors[0].message).toInclude("microphone")
    expect(VoiceTelTransport.classifyError(errors[0])).toBe("other")
})

test("486 on an outgoing call says busy", async () => {
    const {transport, ua} = started()
    const {said, ended, session} = await outgoing(transport, ua)
    session.fire("failed", {cause: "Busy", message: {status_code: 486}})
    expect(said).toEqual([{state: "failed", reason_code: "busy", detail: ""}])
    expect(ended).toEqual(["reject"])
})

test("603 on an outgoing call says they declined", async () => {
    await makeMockEnv()
    const {transport, ua} = started()
    const {said, ended, session} = await outgoing(transport, ua)
    session.fire("failed", {cause: "Rejected", message: {status_code: 603}})
    expect(said[0].state).toBe("failed")
    expect(said[0].detail.toString()).toBe("They declined the call.")
    expect(ended).toEqual(["reject"])
})

test("no answer, a bad number and a blocked microphone are each said", async () => {
    await makeMockEnv()
    const {transport, ua} = started()
    const first = await outgoing(transport, ua)
    first.session.fire("failed", {cause: "No Answer"})
    expect(first.said[0].reason_code).toBe("no_answer")
    const second = await outgoing(transport, ua)
    second.session.fire("failed", {cause: "Not Found"})
    expect(second.said[0].detail.toString()).toBe("That number could not be reached.")
    const third = await outgoing(transport, ua)
    third.session.fire("failed", {cause: "User Denied Media Access"})
    expect(third.said[0].detail.toString()).toInclude("microphone")
})

test("pressing End Call on an unanswered call is not reported as a failure", async () => {
    const {transport, ua} = started()
    const {call, said, ended, session} = await outgoing(transport, ua)
    call.disconnect()
    expect(session.terminated).toEqual([undefined])
    session.fire("failed", {cause: "Canceled"})
    expect(said).toEqual([])
    expect(ended).toEqual(["cancel"])
})

test("an answered call ends with a plain terminate, and a drop after answer is a hang up", async () => {
    const {transport, ua} = started()
    const one = await outgoing(transport, ua)
    one.session.fire("accepted")
    one.call.disconnect()
    expect(one.session.terminated).toEqual([undefined])
    expect(one.ended).toEqual(["accept", "disconnect"])
    const two = await outgoing(transport, ua)
    two.session.fire("accepted")
    two.session.fire("failed", {cause: "RTP Timeout"})
    expect(two.said).toEqual([])
    expect(two.ended).toEqual(["accept", "disconnect"])
})

test("dialling strips the formatting and sends the STUN server", async () => {
    const {transport, ua} = started()
    await transport.dial({To: "+1 (555) 010-0.100"})
    expect(ua.calls[0].target).toBe("sip:+15550100100@tenant.vml.voice.tel")
    expect(ua.calls[0].options.pcConfig).toEqual({iceServers: [{urls: "stun:stun.example.com"}]})
})

test("an outgoing call offers a 1800 second session timer", async () => {
    const {transport, ua} = started()
    await transport.dial({To: "100"})
    expect(ua.calls[0].options.sessionTimersExpires).toBe(1800)
})

test("the agent registers for 600 seconds", () => {
    const {ua} = started()
    expect(ua.config.register_expires).toBe(600)
})

test("US numbers are dialled in +1 E.164 form and other input is left alone", () => {
    expect(normalizeDialed("(434) 555-0137")).toBe("+14345550137")
    expect(normalizeDialed("4345550137")).toBe("+14345550137")
    expect(normalizeDialed("1 434 555 0137")).toBe("+14345550137")
    expect(normalizeDialed("+14345550137")).toBe("+14345550137")
    expect(normalizeDialed("+44 20 7946 0958")).toBe("+442079460958")
    expect(normalizeDialed("101")).toBe("101")
    expect(normalizeDialed("0123456789")).toBe("0123456789")
    expect(normalizeDialed("1234567890")).toBe("1234567890")
    expect(normalizeDialed("11234567890")).toBe("11234567890")
    expect(normalizeDialed("14345550137")).toBe("+14345550137")
})

test("dialling a ten digit number sends the +1 form", async () => {
    const {transport, ua} = started()
    await transport.dial({To: "434-555-0137"})
    expect(ua.calls[0].target).toBe("sip:+14345550137@tenant.vml.voice.tel")
})

test("G722 leaves the offer and every other codec stays", () => {
    const sdp = [
        "v=0",
        "m=audio 9 UDP/TLS/RTP/SAVPF 111 9 0 8",
        "a=rtpmap:111 opus/48000/2",
        "a=rtpmap:9 G722/8000",
        "a=fmtp:9 foo=1",
        "a=rtpmap:0 PCMU/8000",
        "a=rtpmap:8 PCMA/8000",
        "",
    ].join("\r\n")
    expect(withoutG722(sdp)).toBe([
        "v=0",
        "m=audio 9 UDP/TLS/RTP/SAVPF 111 0 8",
        "a=rtpmap:111 opus/48000/2",
        "a=rtpmap:0 PCMU/8000",
        "a=rtpmap:8 PCMA/8000",
        "",
    ].join("\r\n"))
    expect(withoutG722("v=0\r\n")).toBe("v=0\r\n")
})

test("a local description is sent without G722", async () => {
    const {transport, ua} = started()
    const {session} = await outgoing(transport, ua)
    const data = {originator: "local", sdp: "m=audio 9 RTP/AVP 9 0\r\na=rtpmap:9 G722/8000\r\na=rtpmap:0 PCMU/8000\r\n"}
    session.fire("sdp", data)
    expect(data.sdp).toBe("m=audio 9 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n")
})

test("the answer to an incoming call is sent without G722 and the remote offer is left as received", () => {
    const {transport, ua} = started()
    const {session} = incoming(ua, transport)
    const sdp = "m=audio 9 RTP/AVP 9 0\r\na=rtpmap:9 G722/8000\r\na=rtpmap:0 PCMU/8000\r\n"
    const answer = {originator: "local", type: "answer", sdp}
    session.fire("sdp", answer)
    expect(answer.sdp).toBe("m=audio 9 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n")
    const offer = {originator: "remote", type: "offer", sdp}
    session.fire("sdp", offer)
    expect(offer.sdp).toBe(sdp)
})

test("a call goes out after a bounded wait for ICE candidates", async () => {
    const {transport, ua} = started()
    const {session} = await outgoing(transport, ua)
    let ready = 0
    session.fire("icecandidate", {candidate: {}, ready: () => ready++})
    expect(ready).toBe(0)
    await advanceTime(ICE_GATHER_TIMEOUT_MS)
    expect(ready).toBe(1)
})

test("the ringback stops when the call is answered", async () => {
    const {transport, ua} = started()
    const {call, session} = await outgoing(transport, ua)
    const ringback = call._ringback
    expect(ringback.url).toInclude("outgoing-call.mp3")
    expect(ringback.volume).toBe(0.5)
    session.fire("accepted")
    expect(ringback.paused).toBe(true)
})

test("the keypad and mute reach the session", async () => {
    const {transport, ua} = started()
    const {call, session} = await outgoing(transport, ua)
    call.mute(true)
    call.mute(false)
    call.sendDigits(5)
    expect(session.muted.map(([op]) => op)).toEqual(["mute", "unmute"])
    expect(session.dtmf).toEqual(["5"])
})

test("hold answers when the far end has, and a refused one answers false", async () => {
    const {transport, ua} = started()
    const {call, session} = await outgoing(transport, ua)
    let answer = "waiting"
    const holding = call.hold(true).then((moved) => (answer = moved))
    await animationFrame()
    expect(answer).toBe("waiting")
    session.pendingHold()
    await holding
    expect(answer).toBe(true)
    expect(await call.hold(true)).toBe(true)
    const resuming = call.hold(false)
    session.pendingHold()
    expect(await resuming).toBe(true)
    session.holdAnswer = false
    expect(await call.hold(true)).toBe(false)
})

test("a call that ends during a hold answers false, and an ended call cannot hold", async () => {
    const {transport, ua} = started()
    const {call, session} = await outgoing(transport, ua)
    session.fire("accepted")
    const holding = call.hold(true)
    session.fire("ended")
    expect(await holding).toBe(false)
    expect(await call.hold(true)).toBe(false)
})

test("the same sign-in changes nothing, and a new one waits for the call to end", async () => {
    const {agents, transport, ua} = started()
    transport.updateAuth(VoiceTelTransport.buildConnData(TOKEN))
    expect(agents.length).toBe(1)
    const {call, session} = await outgoing(transport, ua)
    expect(call).toBeInstanceOf(VoiceTelCall)
    transport.updateAuth(VoiceTelTransport.buildConnData({...TOKEN, password: "new"}))
    expect(agents.length).toBe(1)
    session.fire("accepted")
    session.fire("ended")
    expect(agents.length).toBe(2)
    expect(ua.stopped).toBe(1)
    expect(agents[1].config.password).toBe("new")
})

test("registration diagnostics distinguish successful sign-in from final authentication failures", () => {
    const {transport, ua} = started()
    // JsSIP consumes normal digest challenges internally. Only its final event is a failure.
    ua.fire("registered", {response: {status_code: 200}})
    expect(transport.diagnostics[0].phase).toBe("registered")
    expect(transport.diagnostics[0].sip_status).toBe(200)
    for (const status of [401, 403, 404, 407, 408]) {
        ua.fire("registrationFailed", {cause: "Authentication Error", response: {status_code: status}})
        const event = transport.diagnostics.at(-1)
        expect(event.phase).toBe("registration_failed")
        expect(event.sip_status).toBe(status)
        expect(event.cause).toBe("Authentication Error")
    }
})

test("SIP diagnostics retain only fixed safe fields and canonical call references", async () => {
    const {transport, ua} = started()
    const {session} = await outgoing(transport, ua)
    session.fire("progress", {
        originator: "remote", cause: "Busy", password: "private-secret",
        response: {status_code: 183, body: "private-sdp", headers: {Authorization: "private-auth"}, reason_phrase: "private-reason"},
    })
    const event = transport.diagnostics[0]
    expect(Object.keys(event).sort()).toEqual(["call_ref", "cause", "observed_at", "originator", "phase", "sip_status"])
    expect(event.call_ref).toBe("CA1f2e3d4c00004000800000000000abcd")
    expect(event.sip_status).toBe(183)
    expect(event.originator).toBe("remote")
    expect(event.cause).toBe("Busy")
    expect(new Date(event.observed_at).toISOString()).toBe(event.observed_at)
    expect(JSON.stringify(event).includes("private-")).toBe(false)
    expect(Object.isFrozen(event)).toBe(true)
    expect(Object.isFrozen(transport.diagnostics)).toBe(true)
    const copy = [...transport.diagnostics]
    copy.length = 0
    expect(transport.diagnostics.length).toBe(1)
    session.request.call_id = "sip:private-user@private-host"
    session.fire("progress", {cause: "private-cause", originator: "private-origin", response: {status_code: "180"}})
    expect(transport.diagnostics.at(-1).call_ref).toBe(null)
    expect(transport.diagnostics.at(-1).cause).toBe(null)
    expect(transport.diagnostics.at(-1).originator).toBe(null)
    expect(transport.diagnostics.at(-1).sip_status).toBe(null)
})

test("diagnostic status validation rejects malformed values and accepts canonical CA references", async () => {
    const {transport, ua} = started()
    const {session} = await outgoing(transport, ua)
    session.request.call_id = "CAABCDEF0123456789ABCDEF0123456789"
    for (const status of [null, "180", 99, 700, 180.5, NaN, Infinity, {}]) {
        session.fire("progress", {response: {status_code: status}})
        expect(transport.diagnostics.at(-1).sip_status).toBe(null)
    }
    expect(transport.diagnostics.at(-1).call_ref).toBe("CAabcdef0123456789abcdef0123456789")
    session.fire("progress", null)
    expect(transport.diagnostics.at(-1).sip_status).toBe(null)
})

test("diagnostics preserve ringing, early media and terminal SIP failure status without late events", async () => {
    const {transport, ua} = started()
    const observed = []
    transport.on("diagnostic", (event) => observed.push(event))
    for (const status of [403, 404, 408, 486, 603]) {
        const {session} = await outgoing(transport, ua)
        session.fire("progress", {originator: "remote", response: {status_code: 180}})
        session.fire("progress", {originator: "remote", response: {status_code: 183, body: "v=0"}})
        session.fire("failed", {cause: "SIP Failure Code", message: {status_code: status}})
        expect(transport.diagnostics.at(-1).sip_status).toBe(status)
        expect(transport.diagnostics.at(-1).phase).toBe("failed")
        const count = observed.length
        session.fire("failed", {message: {status_code: 500}})
        session.fire("progress", {response: {status_code: 180}})
        session.fire("accepted")
        session.fire("ended")
        expect(observed.length).toBe(count)
    }
    expect(observed.length).toBe(15)
})

test("diagnostics retain the last 32 local events and reset when the agent stops or changes", async () => {
    const {transport, ua, agents} = started()
    for (let index = 0; index < 40; index++) {
        ua.fire("registrationFailed", {response: {status_code: 400 + index}})
    }
    expect(transport.diagnostics.length).toBe(32)
    expect(transport.diagnostics[0].sip_status).toBe(408)
    const {session} = await outgoing(transport, ua)
    transport.destroy()
    expect(transport.diagnostics).toEqual([])
    ua.fire("registrationFailed", {response: {status_code: 403}})
    session.fire("failed", {cause: "Busy", message: {status_code: 486}})
    expect(transport.diagnostics).toEqual([])
    transport.init(VoiceTelTransport.buildConnData(TOKEN))
    ua.fire("registered", {response: {status_code: 200}})
    expect(transport.diagnostics).toEqual([])
    agents.at(-1).fire("registered", {response: {status_code: 200}})
    expect(transport.diagnostics.length).toBe(1)
    transport.updateAuth(VoiceTelTransport.buildConnData({...TOKEN, password: "new"}))
    expect(transport.diagnostics).toEqual([])
})

test("in the panel: a call goes out on the agent, Hold moves the audio, and End Call ends it", async () => {
    const agents = fakeLibrary()
    patchWithCleanup(VoiceTelTransport, {loadDependencies: async () => {}})
    onRpc("res.partner", "api_get_partner", () => false)
    onRpc("connect.user", "get_user_by_exten_number", () => false)
    const steps = []
    onRpc("connect.channel", "hold_softphone_call", ({args}) => {
        steps.push(args[0].provider)
        return {success: true}
    })
    const phone = await mountLines([{
        key: "voicetel",
        provider: "voicetel",
        media: "browser",
        capabilities: {hold: true, resume: true},
        token_data: TOKEN,
    }])
    agents[0].fire("registered")
    await animationFrame()
    await phone.makeCall({phone: "+15550100"})
    const {session} = agents[0].calls[0]
    session.fire("accepted")
    await animationFrame()
    const holding = phone._onClickHold()
    await animationFrame()
    session.pendingHold?.()
    await holding
    expect(steps).toEqual(["voicetel"])
    expect(session.held).toBe(true)
    expect(phone.state.isOnHold).toBe(true)
    phone.session.disconnect()
    await animationFrame()
    expect(session.terminated).toEqual([undefined])
})

test("in the panel: a busy far end is said in words", async () => {
    const agents = fakeLibrary()
    patchWithCleanup(VoiceTelTransport, {loadDependencies: async () => {}})
    onRpc("res.partner", "api_get_partner", () => false)
    onRpc("connect.user", "get_user_by_exten_number", () => false)
    const phone = await mountLines([{
        key: "voicetel",
        provider: "voicetel",
        media: "browser",
        capabilities: {},
        token_data: TOKEN,
    }])
    agents[0].fire("registered")
    await animationFrame()
    await phone.makeCall({phone: "+15550100"})
    agents[0].calls[0].session.fire("failed", {cause: "Busy", message: {status_code: 486}})
    await animationFrame()
    expect(phone.state.callStateText.toString()).toBe("Line busy")
    expect(phone.state.phone_status).toBe(phone.status.ended)
})
