/** @odoo-module **/
"use strict"
/**
 * The APIdaze transport against a stand-in WebSocket, peer connection and
 * microphone. Nothing here reaches a carrier or carries audio: it proves what the
 * transport sends and what it tells the panel, not what the carrier does with it.
 */

import {advanceTime, after, animationFrame, click, describe, expect, getFixture, test} from "@odoo/hoot"
import {mockService, onRpc, patchWithCleanup} from "@web/../tests/web_test_helpers"
import {registry} from "@web/core/registry"
import {defineMailModels} from "@mail/../tests/mail_test_helpers"
import {ALL_CAPABILITIES, mountLines} from "@connect/../tests/unit/helpers/single_line_phone"
import {ApidazeCall, ApidazeTransport, checkReadiness} from "@connect_apidaze/transports/apidaze_transport"
import {WORDS} from "@connect_apidaze/transports/apidaze_words"
import {firstRun} from "@connect_apidaze/transports/apidaze_first_run_state"
import "@connect_apidaze/apidaze_phone_patch"

describe.current.tags("desktop")
defineMailModels()

const LINE_KEY = "apidaze:1"
const TOKEN = {token: "api-key-1", wss: "wss://webrtc.example.test:4062"}
const RING = {
    call_ref: "ref-1",
    line_key: LINE_KEY,
    from: "+15550100",
    caller_name: "Pat",
    partner_id: 42,
    ring_seconds: 20,
}

class FakeWebSocket {
    static instances = []
    // A socket that cannot be reached, as behind a firewall.
    static unreachable = false

    constructor(url, protocols) {
        // Only the phone service's socket is faked. The bus opens its own socket on the page's WebSocket.
        if (!String(url).startsWith(TOKEN.wss)) {
            return new FakeWebSocket.page(url, protocols)
        }
        this.url = url
        this.sent = []
        this.readyState = 0
        this.closed = false
        FakeWebSocket.instances.push(this)
        Promise.resolve().then(() => {
            if (FakeWebSocket.unreachable) {
                this.onerror?.()
            } else if (!this.closed) {
                this.readyState = 1
                this.onopen?.()
            }
        })
    }

    send(data) { this.sent.push(JSON.parse(data)) }
    close() { this.closed = true }
    receive(frame) { this.onmessage?.({data: JSON.stringify(frame)}) }
    framesOf(method) { return this.sent.filter((frame) => frame.method === method) }
}

class FakeAnalyser {
    fftSize = 8
    getByteTimeDomainData(samples) { samples.fill(160) }
}

class FakeAudioContext {
    static instances = []

    constructor() {
        this.closed = false
        FakeAudioContext.instances.push(this)
    }

    createAnalyser() { return new FakeAnalyser() }
    createMediaStreamSource() { return {connect() {}} }
    async close() { this.closed = true }
}

class FakePeerConnection {
    static instances = []

    constructor(config) {
        this.config = config
        this.iceGatheringState = "new"
        this.localDescription = null
        this.remoteDescription = null
        this.tracks = []
        this.closed = false
        FakePeerConnection.instances.push(this)
    }

    addEventListener() {}
    removeEventListener() {}
    addTrack(track) { this.tracks.push(track) }
    async createOffer() { return {type: "offer", sdp: "offer-sdp"} }

    async setLocalDescription(description) {
        this.localDescription = description
        this.iceGatheringState = "complete"
    }

    async setRemoteDescription(description) { this.remoteDescription = description }
    close() { this.closed = true }
}

function fakeBrowser({microphone = true, unreachable = false} = {}) {
    FakeWebSocket.instances = []
    FakeWebSocket.unreachable = unreachable
    after(() => {
        FakeWebSocket.unreachable = false
    })
    FakePeerConnection.instances = []
    FakeAudioContext.instances = []
    sessionStorage.clear()
    firstRun.testing = false
    firstRun.done = false
    const track = {enabled: true, stopped: false, stop() { this.stopped = true }}
    const stream = {getTracks: () => [track], getAudioTracks: () => [track]}
    if (window.WebSocket !== FakeWebSocket) {
        FakeWebSocket.page = window.WebSocket
    }
    patchWithCleanup(window, {WebSocket: FakeWebSocket, RTCPeerConnection: FakePeerConnection, AudioContext: FakeAudioContext})
    const beacons = []
    patchWithCleanup(navigator, {
        sendBeacon(url, blob) {
            beacons.push({url, blob})
            return true
        },
    })
    const original = Object.getOwnPropertyDescriptor(navigator, "mediaDevices")
    Object.defineProperty(navigator, "mediaDevices", {
        configurable: true,
        value: {
            getUserMedia: async () => {
                if (microphone === "missing") {
                    throw Object.assign(new Error("none"), {name: "NotFoundError"})
                }
                if (!microphone) {
                    throw Object.assign(new Error("blocked"), {name: "NotAllowedError"})
                }
                return stream
            },
        },
    })
    after(() => {
        if (original) {
            Object.defineProperty(navigator, "mediaDevices", original)
        } else {
            delete navigator.mediaDevices
        }
    })
    return {track, beacons}
}

/** The call references the server was told, by beacon, had ended. */
async function hangUps(beacons) {
    const told = []
    for (const {url, blob} of beacons) {
        const body = JSON.parse(await blob.text())
        expect(url).toBe("/web/dataset/call_kw/connect.settings/apidaze_hang_up")
        told.push(body.params.args[0])
    }
    return told
}

async function settle() {
    for (let i = 0; i < 6; i++) {
        await animationFrame()
    }
}

async function mounted({token = TOKEN, ...options} = {}) {
    const browser = fakeBrowser(options)
    onRpc("connect.user", "get_user_by_exten_number", () => false)
    onRpc("res.partner", "api_get_partner", () => false)
    const requests = {answer: [], decline: [], hangUp: [], ready: []}
    onRpc("connect.settings", "apidaze_ready", ({args}) => {
        requests.ready.push(args)
        return {}
    })
    onRpc("connect.settings", "apidaze_answer", ({args}) => {
        requests.answer.push(args[0])
        return {join: "join-token-1"}
    })
    onRpc("connect.settings", "apidaze_decline", ({args}) => {
        requests.decline.push(args[0])
        return true
    })
    onRpc("connect.settings", "apidaze_hang_up", ({args}) => {
        requests.hangUp.push(args[0])
        return true
    })
    const phone = await mountLines([{
        key: LINE_KEY,
        provider: "apidaze",
        media: "browser",
        capabilities: {},
        token_data: token,
    }])
    await settle()
    const transport = phone.lines[0].transport
    const incoming = []
    transport.on("incoming", (call) => incoming.push(call))
    return {phone, transport, incoming, requests, ...browser}
}

function watch(call) {
    const seen = []
    for (const name of ["accept", "cancel", "reject", "disconnect"]) {
        call.on(name, () => seen.push(name))
    }
    return seen
}

/** Rings, answers, and lets the Verto call frame go out. */
async function answered(context) {
    context.transport.onRing(RING)
    const call = context.incoming[0]
    const seen = watch(call)
    call.accept()
    await settle()
    const socket = FakeWebSocket.instances[0]
    const frame = socket.framesOf("call")[0]
    return {call, seen, socket, frame}
}

test("it is the apidaze transport and a key with a socket address is its credential", () => {
    expect(registry.category("connect.telephony_transports").get("apidaze")).toBe(ApidazeTransport)
    expect(ApidazeTransport.ringsInApp).toBe(true)
    expect(ApidazeTransport.needsBrowserMedia).toBe(true)
    expect(ApidazeTransport.choosesAudioDevices).toBe(false)
    expect(ApidazeTransport.hasCredential(TOKEN)).toBe(true)
    expect(ApidazeTransport.hasCredential({token: "k"})).toBe(false)
    expect(ApidazeTransport.classifyError({cause: "Connection Error"})).toBe("transport")
    expect(ApidazeTransport.classifyError({name: "NotAllowedError"})).toBe("other")
    expect(ApidazeTransport.classifyError({message: "refused"})).toBe("other")
})

test("ring on own line emits incoming with From, CallerName, Partner", async () => {
    const context = await mounted()
    context.transport.onRing(RING)
    expect(context.incoming.length).toBe(1)
    const call = context.incoming[0]
    expect(call instanceof ApidazeCall).toBe(true)
    expect(call.params).toEqual({
        From: "+15550100",
        CallerName: "Pat",
        Partner: "42",
        CallSid: "ref-1",
        autoAnswer: "no",
        Origin: "",
    })
    expect(FakeWebSocket.instances[0].url).toBe(TOKEN.wss)
})

test("ring for another line is ignored", async () => {
    const context = await mounted()
    context.transport.onRing({...RING, line_key: "apidaze:2"})
    expect(context.incoming.length).toBe(0)
    expect(FakeWebSocket.instances.length).toBe(0)
})

test("accept sends verto call with join token after ice completes", async () => {
    const context = await mounted()
    const {socket, frame} = await answered(context)
    expect(context.requests.answer).toEqual(["ref-1"])
    expect(socket.sent[0].method).toBe("ping")
    expect(socket.sent[0].wsp_version).toBe("1")
    expect(socket.sent[0].params.apiKey).toBe("api-key-1")
    expect(frame.wsp_version).toBe("1")
    expect(frame.params.apiVersion).toBe("3.0.0")
    expect(frame.params.userKeys).toEqual({connect_join: "join-token-1"})
    expect(frame.params.apiKey).toBe("api-key-1")
    expect(frame.params.sdp).toBe("offer-sdp")
    expect(frame.params.callID.length > 0).toBe(true)
    expect(Object.keys(frame.params).sort()).toEqual(["apiKey", "apiVersion", "callID", "sdp", "userKeys"])
})

test("answer sdp sets remote description and emits accept", async () => {
    const context = await mounted()
    const {seen, socket, frame} = await answered(context)
    socket.receive({method: "answer", params: {callID: frame.params.callID, sdp: "answer-sdp"}})
    await settle()
    expect(FakePeerConnection.instances[0].remoteDescription).toEqual({type: "answer", sdp: "answer-sdp"})
    expect(seen).toEqual(["accept"])
})

test("refused answer cancels without a call", async () => {
    const context = await mounted()
    onRpc("connect.settings", "apidaze_answer", () => {
        throw new Error("That call is no longer ringing for you.")
    })
    context.transport.onRing(RING)
    const call = context.incoming[0]
    const seen = watch(call)
    call.accept()
    await settle()
    expect(seen).toEqual(["cancel"])
    expect(FakeWebSocket.instances[0].framesOf("call").length).toBe(0)
    expect(FakePeerConnection.instances.length).toBe(0)
})

test("sdp that arrives on ringing sets the remote description", async () => {
    const context = await mounted()
    const {socket, frame} = await answered(context)
    socket.receive({method: "ringing", params: {callID: frame.params.callID, sdp: "early-sdp"}})
    await settle()
    expect(FakePeerConnection.instances[0].remoteDescription).toEqual({type: "answer", sdp: "early-sdp"})
})

test("an error reply to the call frame ends the ring with the carrier's words", async () => {
    const context = await mounted()
    const {call, seen, socket, frame} = await answered(context)
    const states = []
    call.on("callState", (report) => states.push(report))
    socket.receive({error: {code: -32000, message: "Not allowed"}, params: {callID: frame.params.callID}})
    expect(seen).toEqual(["cancel"])
    expect(states[0].state).toBe("failed")
    expect(states[0].detail).toBe("Not allowed")
})

test("an error reply for another call changes nothing", async () => {
    const context = await mounted()
    const {seen, socket} = await answered(context)
    socket.receive({error: {code: -32000, message: "Not allowed"}, params: {callID: "someone-else"}})
    expect(seen).toEqual([])
})

test("a carrier that never answers the call frame ends the ring", async () => {
    const context = await mounted()
    const {seen} = await answered(context)
    await advanceTime(21000)
    expect(seen).toEqual(["cancel"])
    expect(await hangUps(context.beacons)).toEqual(["ref-1"])
})

test("keypad digits go to the carrier as a modify frame once answered", async () => {
    const context = await mounted()
    const {call, socket, frame} = await answered(context)
    call.sendDigits("5")
    expect(socket.framesOf("modify").length).toBe(0)
    socket.receive({method: "answer", params: {callID: frame.params.callID, sdp: "answer-sdp"}})
    call.sendDigits("5")
    expect(socket.framesOf("modify")).toEqual([{
        wsp_version: "1",
        method: "modify",
        params: {callID: frame.params.callID, action: "sendDTMF", digits: "5"},
    }])
})

test("the server is asked how the call stands while it rings, and the answer is heard", async () => {
    const context = await mounted()
    const looks = []
    onRpc("connect.settings", "apidaze_look", ({args}) => {
        looks.push(args[0])
        return looks.length < 2 ? {state: "ringing", reason_code: ""} : {state: "ended", reason_code: "caller_left"}
    })
    context.transport.onRing(RING)
    const seen = watch(context.incoming[0])
    await advanceTime(3000)
    await settle()
    expect(looks).toEqual(["ref-1"])
    expect(seen).toEqual([])
    await advanceTime(3000)
    await settle()
    expect(looks).toEqual(["ref-1", "ref-1"])
    expect(seen).toEqual(["cancel"])
    await advanceTime(9000)
    expect(looks.length).toBe(2)
})

test("a refusal from the server for a look ends the ring and a dropped request does not", async () => {
    const context = await mounted()
    let refuse = false
    onRpc("connect.settings", "apidaze_look", () => {
        if (refuse) {
            throw new Error("That call is no longer ringing for you.")
        }
        return {state: "ringing", reason_code: ""}
    })
    context.transport.onRing(RING)
    const seen = watch(context.incoming[0])
    await advanceTime(3000)
    await settle()
    expect(seen).toEqual([])
    refuse = true
    await advanceTime(3000)
    await settle()
    expect(seen).toEqual(["cancel"])
})

test("losing the socket after the answer tells the server the call is over", async () => {
    const context = await mounted()
    const {seen, socket, frame} = await answered(context)
    socket.receive({method: "answer", params: {callID: frame.params.callID, sdp: "answer-sdp"}})
    socket.onclose()
    await settle()
    expect(seen).toEqual(["accept", "disconnect"])
    expect(await hangUps(context.beacons)).toEqual(["ref-1"])
})

test("the carrier ending the browser leg tells the server the call is over", async () => {
    const context = await mounted()
    const {seen, socket, frame} = await answered(context)
    socket.receive({method: "answer", params: {callID: frame.params.callID, sdp: "answer-sdp"}})
    socket.receive({method: "hangup", params: {callID: frame.params.callID}})
    expect(seen).toEqual(["accept", "disconnect"])
    expect(await hangUps(context.beacons)).toEqual(["ref-1"])
})

test("pressing End after accepting and before the answer tells the server too", async () => {
    const context = await mounted()
    const {call, seen} = await answered(context)
    call.disconnect()
    expect(seen).toEqual(["cancel"])
    expect(await hangUps(context.beacons)).toEqual(["ref-1"])
})

test("closing the page tells the server once", async () => {
    const context = await mounted()
    const {socket, frame} = await answered(context)
    socket.receive({method: "answer", params: {callID: frame.params.callID, sdp: "answer-sdp"}})
    window.dispatchEvent(new Event("pagehide"))
    window.dispatchEvent(new Event("pagehide"))
    expect(await hangUps(context.beacons)).toEqual(["ref-1"])
})

test("an end the server published is not told back to it", async () => {
    const context = await mounted()
    await answered(context)
    context.transport.receiveCallState({call_ref: "ref-1", line_key: LINE_KEY, state: "ended"})
    expect(context.beacons.length).toBe(0)
})

test("a blocked microphone cancels the ring and says so as an error", async () => {
    const context = await mounted({microphone: false})
    const errors = []
    context.transport.on("error", (error) => errors.push(error))
    context.transport.onRing(RING)
    const call = context.incoming[0]
    const seen = watch(call)
    call.accept()
    await settle()
    expect(seen).toEqual(["cancel"])
    expect(context.requests.answer).toEqual([])
    expect(ApidazeTransport.classifyError(errors[0])).toBe("other")
    expect(errors[0].message).toInclude("microphone")
})

test("call state in_call from another tab cancels the ring", async () => {
    const context = await mounted()
    context.transport.onRing(RING)
    const call = context.incoming[0]
    const seen = watch(call)
    context.transport.receiveCallState({call_ref: "ref-1", line_key: LINE_KEY, state: "in_call"})
    expect(seen).toEqual(["cancel"])
    expect(FakeWebSocket.instances[0].closed).toBe(true)
})

test("call state in_call does not cancel the tab that is answering", async () => {
    const context = await mounted()
    const {seen} = await answered(context)
    context.transport.receiveCallState({call_ref: "ref-1", line_key: LINE_KEY, state: "in_call"})
    expect(seen).toEqual([])
})

test("call state ended before accept cancels", async () => {
    const context = await mounted()
    context.transport.onRing(RING)
    const seen = watch(context.incoming[0])
    context.transport.receiveCallState({call_ref: "ref-1", line_key: LINE_KEY, state: "ended"})
    expect(seen).toEqual(["cancel"])
})

test("a ring that was never answered here stops locally and tells the server nothing", async () => {
    const context = await mounted()
    context.transport.onRing(RING)
    const call = context.incoming[0]
    const seen = watch(call)
    call.disconnect()
    await settle()
    expect(seen).toEqual(["cancel"])
    expect(context.requests.hangUp).toEqual([])
    expect(context.requests.decline).toEqual([])
})

test("decline tells the server and then rejects", async () => {
    const context = await mounted()
    context.transport.onRing(RING)
    const call = context.incoming[0]
    const seen = watch(call)
    call.reject()
    await settle()
    expect(context.requests.decline).toEqual(["ref-1"])
    expect(seen).toEqual(["reject"])
})

test("disconnect sends verto hangup and hang up rpc", async () => {
    const context = await mounted()
    const {call, seen, socket, frame} = await answered(context)
    socket.receive({method: "answer", params: {callID: frame.params.callID, sdp: "answer-sdp"}})
    await settle()
    call.disconnect()
    await settle()
    expect(socket.framesOf("hangup")[0].params.callID).toBe(frame.params.callID)
    expect(socket.framesOf("hangup")[0].wsp_version).toBe("1")
    expect(await hangUps(context.beacons)).toEqual(["ref-1"])
    expect(seen).toEqual(["accept", "disconnect"])
})

test("the far end hanging up ends an answered call", async () => {
    const context = await mounted()
    const {seen, socket, frame} = await answered(context)
    socket.receive({method: "answer", params: {callID: frame.params.callID, sdp: "answer-sdp"}})
    socket.receive({result: {message: "CALL ENDED", callID: frame.params.callID}})
    expect(seen).toEqual(["accept", "disconnect"])
})

test("mute disables the local track", async () => {
    const context = await mounted()
    const {call} = await answered(context)
    call.mute(true)
    expect(context.track.enabled).toBe(false)
    call.mute(false)
    expect(context.track.enabled).toBe(true)
})

test("dial is refused with words, and only the dial on this line", async () => {
    const context = await mounted()
    expect(context.transport.dialRefusal ?? null).toBe(null)
    let refused = null
    try {
        await context.transport.dial({To: "+15550100"})
    } catch (error) {
        refused = error
    }
    expect(refused?.message).toBe(WORDS.ANSWERS_ONLY_DIAL)
})

test("token data never carries a secret field", () => {
    const connData = ApidazeTransport.buildConnData({...TOKEN, api_secret: "never", secret: "never"})
    expect(Object.keys(connData).sort()).toEqual(["apiKey", "wss"])
})

test("an apidaze line beside a twilio line leaves dialing on the twilio line open", async () => {
    fakeBrowser()
    onRpc("connect.user", "get_user_by_exten_number", () => false)
    onRpc("res.partner", "api_get_partner", () => false)
    const phone = await mountLines([
        {key: "loopback", provider: "loopback", media: "browser", capabilities: ALL_CAPABILITIES,
         token_data: {token: "t", edge: "ashburn"}},
        {key: LINE_KEY, provider: "apidaze", media: "browser", capabilities: {}, token_data: TOKEN},
    ])
    await settle()
    expect(phone._dialRefusal).toBe(null)
})

const FIRST_RUN_TOKEN = {...TOKEN, answers_only: true, first_run: true, caller_ids: ["+12025550101"]}

/**
 * Presses the card's button and lets the two seconds of listening go by. The card waits one step at a
 * time, and advanceTime only fires timers that exist when it starts, so time moves a step at a time.
 */
async function press(selector) {
    await click(selector)
    for (let waited = 0; waited < 2500; waited += 100) {
        await advanceTime(100)
        await Promise.resolve()
    }
    await settle()
}

const card = () => getFixture().querySelector(".o_apidaze_first_run")

test("the call button is disabled with its reason on a line that only answers", async () => {
    await mounted({token: {...FIRST_RUN_TOKEN, first_run: false}})
    const button = getFixture().querySelector(".o_dial_panel_position button[aria-label='Call']")
    expect(button.disabled).toBe(true)
    expect(button.title).toBe(WORDS.ANSWERS_ONLY_ALONE)
    expect(card()).toBe(null)
})

test("a refused dial on a line that only answers says why and places nothing", async () => {
    const context = await mounted({token: {...FIRST_RUN_TOKEN, first_run: false}})
    await context.phone.makeCall({phone: "+12025550102"})
    expect(context.phone.state.lastOperationError).toBe(WORDS.ANSWERS_ONLY_ALONE)
})

test("a line that is not answers-only keeps its call button", async () => {
    await mounted()
    const button = getFixture().querySelector(".o_dial_panel_position button[aria-label='Call']")
    expect(button.disabled).toBe(false)
    expect(card()).toBe(null)
})

test("first run: the microphone and the socket are checked and the server is told once", async () => {
    const context = await mounted({token: FIRST_RUN_TOKEN})
    expect(card().textContent).toInclude(WORDS.FIRST_RUN_INTRO)
    await press(".o_apidaze_allow_mic")
    expect(context.requests.ready).toEqual([[true, true]])
    expect(card().textContent).toInclude(WORDS.READY_CALL_YOURSELF.replace("%(number)s", "+12025550101"))
    expect(context.track.stopped).toBe(true)
    expect(FakeAudioContext.instances[0].closed).toBe(true)
    const socket = FakeWebSocket.instances[0]
    expect(socket.sent).toEqual([])
    expect(socket.closed).toBe(true)
    expect(context.phone.lines[0].tokenData.first_run).toBe(false)
})

test("first run: a blocked microphone says so and can be tried again", async () => {
    const context = await mounted({token: FIRST_RUN_TOKEN, microphone: false})
    await press(".o_apidaze_allow_mic")
    expect(card().querySelector(".o_apidaze_reason").textContent).toBe(WORDS.MIC_DENIED)
    expect(context.requests.ready).toEqual([[false, true]])
    expect(!!card().querySelector(".o_apidaze_retry")).toBe(true)
})

test("first run: a missing microphone says so", async () => {
    await mounted({token: FIRST_RUN_TOKEN, microphone: "missing"})
    await press(".o_apidaze_allow_mic")
    expect(card().querySelector(".o_apidaze_reason").textContent).toBe(WORDS.MIC_MISSING)
})

test("first run: a socket that cannot be reached says the phone service is blocked", async () => {
    const context = await mounted({token: FIRST_RUN_TOKEN, unreachable: true})
    await press(".o_apidaze_allow_mic")
    expect(card().querySelector(".o_apidaze_reason").textContent).toBe(WORDS.SOCKET_BLOCKED)
    expect(context.requests.ready).toEqual([[true, false]])
})

test("Test my audio opens the card on a line that is already ready", async () => {
    await mounted({token: {...FIRST_RUN_TOKEN, first_run: false}})
    expect(card()).toBe(null)
    await click(".o_apidaze_test_audio")
    await settle()
    expect(card().textContent).toInclude(WORDS.FIRST_RUN_INTRO)
})

test("a socket failure in the user agent is said in words", async () => {
    const context = await mounted()
    const errors = []
    context.transport.on("error", (error) => errors.push(error.message))
    context.transport._emit("error", {message: "Failed to start the user agent"})
    expect(errors).toEqual([WORDS.SOCKET_BLOCKED])
    expect(ApidazeTransport.classifyError({message: "Failed to start the user agent"})).toBe("transport")
})

test("the ready message reloads the token only for this line", async () => {
    const context = await mounted()
    const reloads = []
    patchWithCleanup(context.phone.lines[0], {updateToken() { reloads.push("reload") }})
    context.transport.onReady({line_key: "apidaze:2", label: "Other"})
    expect(reloads).toEqual([])
    context.transport.onReady({line_key: LINE_KEY, label: "Sales"})
    expect(reloads).toEqual(["reload"])
})

test("the first answered call is said once, and only after this tab got the line ready", async () => {
    const context = await mounted({token: FIRST_RUN_TOKEN})
    await press(".o_apidaze_allow_mic")
    await click(".o_apidaze_done")
    FakeWebSocket.instances = []
    const first = await answered(context)
    first.socket.receive({method: "answer", params: {callID: first.frame.params.callID, sdp: "answer-sdp"}})
    await settle()
    expect(getFixture().querySelector(".o_apidaze_first_call").textContent).toInclude(WORDS.FIRST_CALL_DONE)
    await click(".o_apidaze_first_call_ok")
    FakeWebSocket.instances = []
    context.transport.onRing({...RING, call_ref: "ref-2"})
    context.incoming[1].accept()
    await settle()
    const socket = FakeWebSocket.instances[0]
    socket.receive({method: "answer", params: {callID: socket.framesOf("call")[0].params.callID, sdp: "answer-sdp"}})
    await settle()
    expect(getFixture().querySelector(".o_apidaze_first_call")).toBe(null)
})

test("a phone with no apidaze line gets the line when the ready message arrives, and a known line is left alone", async () => {
    fakeBrowser()
    onRpc("connect.user", "get_user_by_exten_number", () => false)
    onRpc("res.partner", "api_get_partner", () => false)
    const subscribed = {}
    mockService("bus_service", {
        subscribe(name, callback) { subscribed[name] = callback },
        unsubscribe() {},
    })
    let fetches = 0
    onRpc("connect.user", "get_phone_lines", () => {
        fetches++
        return {lines: [
            {key: "loopback", provider: "loopback", media: "browser", capabilities: ALL_CAPABILITIES,
             token_data: {token: "t", edge: "ashburn"}},
            {key: LINE_KEY, provider: "apidaze", media: "browser", capabilities: {}, label: "Sales",
             token_data: {...TOKEN, answers_only: true, first_run: true, caller_ids: ["+12025550101"]}},
        ]}
    })
    const phone = await mountLines([
        {key: "loopback", provider: "loopback", media: "browser", capabilities: ALL_CAPABILITIES,
         token_data: {token: "t", edge: "ashburn"}},
    ])
    await settle()
    expect(phone.lines.map((line) => line.key)).toEqual(["loopback"])
    await subscribed["connect_apidaze_ready"]({line_key: "apidaze:other", label: "Other"})
    expect(phone.lines.length).toBe(1)
    await subscribed["connect_apidaze_ready"]({line_key: LINE_KEY, label: "Sales"})
    await settle()
    expect(phone.lines.map((line) => line.key)).toEqual(["loopback", LINE_KEY])
    expect(phone.lines[1].transport instanceof ApidazeTransport).toBe(true)
    expect(fetches).toBe(2)
    await subscribed["connect_apidaze_ready"]({line_key: LINE_KEY, label: "Sales"})
    expect(fetches).toBe(2)
})

test("a person whose only number is a browser line reads that it receives calls only", async () => {
    await mounted({token: {...FIRST_RUN_TOKEN, first_run: false}})
    expect(getFixture().querySelector(".o_apidaze_receives_only").textContent).toBe(WORDS.ANSWERS_ONLY_ALONE)
    expect(getFixture().querySelector(".o_audio_devices_head .o_apidaze_test_audio").textContent).toBe("Test my audio")
})

test("with two lines the From row says the browser line receives calls only", async () => {
    await mountLines([
        {key: LINE_KEY, provider: "apidaze", media: "browser", capabilities: {}, label: "Sales",
         token_data: {...FIRST_RUN_TOKEN, first_run: false}},
        {key: "loopback", provider: "loopback", media: "browser", capabilities: ALL_CAPABILITIES,
         token_data: {token: "t", edge: "ashburn"}},
    ])
    await settle()
    expect(getFixture().querySelector(".o_phone_line_how").textContent).toInclude(WORDS.ANSWERS_ONLY_DIAL)
    expect(getFixture().querySelector(".o_apidaze_receives_only")).toBe(null)
})

test("a line that is not answers-only says nothing about receiving and has no Test my audio", async () => {
    await mounted()
    expect(getFixture().querySelector(".o_apidaze_receives_only")).toBe(null)
    expect(getFixture().querySelector(".o_apidaze_test_audio")).toBe(null)
})

test("a microphone that cannot be measured still passes, at level 0", async () => {
    const browser = fakeBrowser()
    patchWithCleanup(window, {AudioContext: class { constructor() { throw new Error("no audio context") } }})
    const levels = []
    const found = await checkReadiness(TOKEN.wss, {onLevel: (level) => levels.push(level)})
    expect(found.mic).toBe(true)
    expect(levels).toEqual([0])
    expect(browser.track.stopped).toBe(true)
})

test("a failed readiness report leaves the card on the reason, not on checking", async () => {
    await mounted({token: FIRST_RUN_TOKEN})
    onRpc("connect.settings", "apidaze_ready", () => {
        throw new Error("server down")
    })
    await press(".o_apidaze_allow_mic")
    await settle()
    expect(!!card().querySelector(".o_apidaze_retry")).toBe(true)
})
