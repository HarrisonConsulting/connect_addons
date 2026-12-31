/** @odoo-module **/
"use strict"

import {_t} from "@web/core/l10n/translation"
import {registry} from "@web/core/registry"
import {TelephonyTransport, TelephonyCall} from "@connect/components/phone/phone/transports/telephony_transport"
import {WORDS} from "@connect_apidaze/transports/apidaze_words"
import {noteAnswered} from "@connect_apidaze/transports/apidaze_first_run_state"

const RING_NOTIFICATION = 'connect_apidaze_ring'
const READY_NOTIFICATION = 'connect_apidaze_ready'
// How long the microphone is listened to, and how long the socket is given to open, when a person gets ready.
const LEVEL_MS = 2000
const LEVEL_STEP_MS = 100
const SOCKET_CHECK_MS = 5000
const ICE_GATHER_CAP_MS = 4000
const RING_GRACE_SECONDS = 5
// The longest a pass lives on the server, and so the longest the carrier is given to answer a call frame.
const JOIN_SECONDS = 20
// How often the server is asked how a ringing or answered call stands. It reads the carrier at most this often.
const LOOK_SECONDS = 3
const STUN = [{urls: 'stun:stun.l.google.com:19302'}]
// The value of apiVersion that the carrier's browser protocol expects: the version of its own client.
const API_VERSION = '3.0.0'
const HANG_UP_ROUTE = '/web/dataset/call_kw/connect.settings/apidaze_hang_up'

/** Why a receive-only line does not dial, and what to do. `alone` is a person with no other number. */
export function noDialWords(alone = false) {
    return alone ? WORDS.ANSWERS_ONLY_ALONE : WORDS.ANSWERS_ONLY_DIAL
}

/** Whether a raw error from the phone service's socket or user agent is one a person can do nothing about. */
function isSocketError(error) {
    return /Failed to start the user agent|socket/i.test(error?.message || '')
}

/**
 * Whether this browser can be heard and can reach the phone service, said once and in words. It listens to
 * the microphone for a moment, reports its level as it goes, then opens the socket without sending anything,
 * so it asks the service for nothing and signs in to nothing. Every track and the socket are closed after.
 * @returns {Promise<{mic: boolean, socket: boolean, reason: ''|'mic_denied'|'mic_missing'|'socket'}>}
 */
export async function checkReadiness(wss, {onLevel = () => {}} = {}) {
    let stream = null
    let mic = false
    let reason = ''
    try {
        stream = await navigator.mediaDevices.getUserMedia({audio: true, video: false})
        mic = true
        try {
            await listen(stream, onLevel)
        } catch {
            // The microphone was allowed, so a browser that cannot measure it still passes, at level 0.
            onLevel(0)
        }
    } catch (error) {
        reason = error?.name === 'NotFoundError' || error?.name === 'OverconstrainedError' ? 'mic_missing' : 'mic_denied'
    } finally {
        for (const track of stream?.getTracks() || []) {
            track.stop()
        }
    }
    const socket = await canOpenSocket(wss)
    if (!socket && !reason) {
        reason = 'socket'
    }
    return {mic, socket, reason}
}

/** Reads the microphone's level for LEVEL_MS, as 0 to 1, through the browser's own analyser. */
async function listen(stream, onLevel) {
    const context = new AudioContext()
    try {
        const analyser = context.createAnalyser()
        context.createMediaStreamSource(stream).connect(analyser)
        const samples = new Uint8Array(analyser.fftSize)
        for (let waited = 0; waited < LEVEL_MS; waited += LEVEL_STEP_MS) {
            await new Promise((resolve) => setTimeout(resolve, LEVEL_STEP_MS))
            analyser.getByteTimeDomainData(samples)
            onLevel(Math.max(...samples.map((sample) => Math.abs(sample - 128))) / 128)
        }
    } finally {
        await context.close()
    }
}

/** Opens the socket and closes it at once. Nothing is sent, so the service is asked for nothing. */
function canOpenSocket(wss) {
    return new Promise((resolve) => {
        let socket
        const done = (opened) => {
            clearTimeout(timer)
            try {
                socket?.close()
            } catch {
                // The socket is already gone.
            }
            resolve(opened)
        }
        const timer = setTimeout(() => done(false), SOCKET_CHECK_MS)
        try {
            socket = new WebSocket(wss)
        } catch {
            done(false)
            return
        }
        socket.onopen = () => done(true)
        socket.onerror = () => done(false)
        socket.onclose = () => done(false)
    })
}

/** What the person is told when the server refuses a call action: its own words. */
function refusalWords(error) {
    return error?.data?.message || error?.message || _t("The call could not be answered.")
}

/**
 * One call through the carrier's browser protocol: a JSON frame protocol over a
 * WebSocket. The socket opens when the call rings, so that answering does not wait
 * for the handshake. The server answers the caller and holds the single-use join
 * token. This class carries the browser's own audio leg to the same conference.
 * Nothing here writes the api key, the join token or the SDP to a log.
 */
export class ApidazeCall extends TelephonyCall {
    constructor(transport, ring, onDone) {
        super()
        this._transport = transport
        this._ring = ring
        this._onDone = onDone
        this._callRef = ring.call_ref
        this._terminated = false
        this._accepting = false
        this._answeredAt = null
        this._passed = false
        this._serverEnded = false
        this._serverTold = false
        this._remoteSet = false
        this._callID = null
        this._socket = null
        this._socketOpen = null
        this._pc = null
        this._stream = null
        this._audioEl = null
        this._answerTimer = null
        this._looking = false
        this._ringTimer = setTimeout(() => {
            if (!this._accepting) {
                this._terminate('cancel')
            }
        }, ((Number(ring.ring_seconds) || 0) + RING_GRACE_SECONDS) * 1000)
        this._lookTimer = setInterval(() => this._look(), LOOK_SECONDS * 1000)
        this._onPageHide = () => this._hangUpServer()
        window.addEventListener('pagehide', this._onPageHide)
        this._openSocket().catch(() => {})
    }

    get params() {
        const ring = this._ring
        return {
            From: ring.from || '',
            CallerName: ring.caller_name || undefined,
            Partner: ring.partner_id ? String(ring.partner_id) : 'false',
            CallSid: this._callRef,
            autoAnswer: 'no',
            Origin: '',
        }
    }

    get elapsedSeconds() {
        return this._answeredAt ? Math.floor((Date.now() - this._answeredAt) / 1000) : 0
    }

    get _apiKey() {
        return this._transport.connData.apiKey
    }

    get _orm() {
        return this._transport.line.phone.orm
    }

    // ---- the socket ----

    _openSocket() {
        if (this._socketOpen) {
            return this._socketOpen
        }
        const socket = new WebSocket(this._transport.connData.wss)
        this._socket = socket
        this._socketOpen = new Promise((resolve, reject) => {
            socket.onopen = () => {
                socket.send(JSON.stringify({
                    wsp_version: '1',
                    method: 'ping',
                    params: {apiKey: this._apiKey, sessid: crypto.randomUUID(), userKeys: {}},
                }))
                resolve()
            }
            socket.onerror = () => reject(new Error('socket'))
            socket.onclose = () => {
                reject(new Error('socket'))
                this._onSocketClosed(socket)
            }
        })
        this._socketOpen.catch(() => {})
        socket.onmessage = (event) => this._onFrame(event.data)
        return this._socketOpen
    }

    _onSocketClosed(socket) {
        if (this._socket !== socket) {
            return
        }
        this._socket = null
        this._socketOpen = null
        if (this._accepting && !this._terminated) {
            this._transport._emit('error', {cause: 'Connection Error', message: _t("Lost the connection to the phone service.")})
            this._terminate(this._answeredAt ? 'disconnect' : 'cancel')
        }
    }

    /** Every frame the carrier's protocol sees carries its wire version. */
    _send(frame) {
        if (this._socket && this._socket.readyState === 1) {
            this._socket.send(JSON.stringify({wsp_version: '1', ...frame}))
        }
    }

    /** The call failed here: the person is told in words and the ring is dropped. */
    _fail(detail) {
        if (this._terminated) {
            return
        }
        this._emit('callState', {state: 'failed', reason_code: '', detail: detail || _t("The call could not be answered.")})
        this._terminate(this._answeredAt ? 'disconnect' : 'cancel')
    }

    /** Asks the server how the call stands, so that the caller hanging up ends the ring and the call here. */
    _look() {
        if (this._terminated || this._looking) {
            return
        }
        this._looking = true
        this._orm.call('connect.settings', 'apidaze_look', [this._callRef])
            .then((payload) => this.receive(payload))
            .catch((error) => {
                // A refusal in words says the call is no longer this person's. A dropped request says nothing.
                if (error?.data) {
                    this.receive({state: 'ended'})
                }
            })
            .finally(() => {
                this._looking = false
            })
    }

    /**
     * Tells the server this answered call is over for this person, without waiting on anything: the
     * request is sent even while the page is closing. The server ends the caller's leg.
     * Precedent: web/static/src/model/relational_model/record.js saves urgently the same way.
     */
    _hangUpServer() {
        if (!this._passed || this._serverEnded || this._serverTold) {
            return
        }
        this._serverTold = true
        const body = JSON.stringify({jsonrpc: '2.0', method: 'call', params: {
            model: 'connect.settings', method: 'apidaze_hang_up', args: [this._callRef], kwargs: {}}})
        if (!navigator.sendBeacon(HANG_UP_ROUTE, new Blob([body], {type: 'application/json'}))) {
            this._orm.call('connect.settings', 'apidaze_hang_up', [this._callRef])
                .catch((e) => console.warn('Connect: APIdaze: hanging up failed:', e?.name || e?.message))
        }
    }

    _onFrame(data) {
        let frame
        try {
            frame = JSON.parse(data)
        } catch {
            return
        }
        if (this._terminated || !frame) {
            return
        }
        const params = frame.params || {}
        const message = frame.result?.message
        const callID = frame.result?.callID || params.callID
        const ours = !callID || callID === this._callID
        if (frame.error) {
            // An error reply to a call frame. One that names another call is not ours.
            if (this._callID && (ours || frame.id === this._callID)) {
                this._fail(frame.error.message)
            }
            return
        }
        if (message === 'CALL ENDED') {
            if (ours && this._callID) {
                this._terminate(this._answeredAt ? 'disconnect' : 'cancel')
            }
            return
        }
        switch (frame.method) {
            case 'ringing':
            case 'media':
                if (ours && params.sdp) {
                    this._setRemote(params.sdp)
                }
                break
            case 'answer':
                if (ours && this._accepting) {
                    if (params.sdp) {
                        this._setRemote(params.sdp)
                    }
                    this._onAnswered()
                }
                break
            case 'hangup':
                if (ours && this._callID) {
                    this._terminate(this._answeredAt ? 'disconnect' : 'cancel')
                }
                break
            // pong, CALL CREATED, verto.attach and verto.clientReady need no action.
        }
    }

    _setRemote(sdp) {
        if (this._remoteSet || !this._pc) {
            return
        }
        this._remoteSet = true
        this._pc.setRemoteDescription({type: 'answer', sdp}).catch((e) => {
            console.warn('Connect: APIdaze: the far end audio could not be set up:', e?.name)
            this._terminate(this._answeredAt ? 'disconnect' : 'cancel')
        })
    }

    _onAnswered() {
        if (this._answeredAt) {
            return
        }
        this._answeredAt = Date.now()
        clearTimeout(this._answerTimer)
        noteAnswered(this._transport.line.key)
        this._emit('accept')
    }

    // ---- answering ----

    accept() {
        if (this._terminated || this._accepting) {
            return
        }
        this._accepting = true
        this._answer().catch((e) => {
            console.warn('Connect: APIdaze: answering failed:', e?.name || e?.message)
            this._terminate('cancel')
        })
    }

    async _answer() {
        // The microphone comes first, so a blocked one costs the caller nothing.
        try {
            this._stream = await navigator.mediaDevices.getUserMedia({audio: true, video: false})
        } catch (e) {
            if (!this._terminated) {
                const blocked = new Error(_t("Your browser blocked the microphone, so the call could not be answered."), {cause: e})
                blocked.name = e?.name || 'NotAllowedError'
                this._transport._emit('error', blocked)
                this._terminate('cancel')
            }
            return
        }
        if (this._terminated) {
            this._stopStream()
            return
        }
        let join
        try {
            const answer = await this._orm.call('connect.settings', 'apidaze_answer', [this._callRef])
            join = answer.join
            this._passed = true
        } catch (e) {
            if (!this._terminated) {
                this._emit('callState', {state: 'failed', reason_code: '', detail: refusalWords(e)})
                this._terminate('cancel')
            }
            return
        }
        if (this._terminated) {
            return
        }
        const pc = new RTCPeerConnection({iceServers: STUN})
        this._pc = pc
        pc.addEventListener('track', (event) => this._attachRemoteAudio(event))
        for (const track of this._stream.getTracks()) {
            pc.addTrack(track, this._stream)
        }
        await pc.setLocalDescription(await pc.createOffer())
        await this._iceGathered(pc)
        await this._openSocket()
        if (this._terminated) {
            return
        }
        this._callID = crypto.randomUUID()
        this._send({
            method: 'call',
            params: {
                apiKey: this._apiKey,
                apiVersion: API_VERSION,
                userKeys: {connect_join: join},
                callID: this._callID,
                sdp: pc.localDescription.sdp,
            },
        })
        // The pass is good for this long, so a carrier that has said nothing by then will not answer.
        this._answerTimer = setTimeout(() => {
            if (!this._answeredAt) {
                this._fail(_t("The call did not connect."))
            }
        }, JOIN_SECONDS * 1000)
    }

    _iceGathered(pc) {
        if (pc.iceGatheringState === 'complete') {
            return Promise.resolve()
        }
        return new Promise((resolve) => {
            const done = () => {
                clearTimeout(timer)
                pc.removeEventListener('icegatheringstatechange', onChange)
                resolve()
            }
            const onChange = () => {
                if (pc.iceGatheringState === 'complete') {
                    done()
                }
            }
            const timer = setTimeout(done, ICE_GATHER_CAP_MS)
            pc.addEventListener('icegatheringstatechange', onChange)
        })
    }

    _attachRemoteAudio(event) {
        const stream = event.streams?.[0] || new MediaStream([event.track])
        if (!this._audioEl) {
            this._audioEl = document.createElement('audio')
            this._audioEl.autoplay = true
            this._audioEl.style.display = 'none'
            document.body.appendChild(this._audioEl)
        }
        this._audioEl.srcObject = stream
    }

    // ---- ending ----

    /** Tells the server this person turned the call down, then drops the ring here. */
    reject() {
        if (this._terminated) {
            return
        }
        this._orm.call('connect.settings', 'apidaze_decline', [this._callRef])
            .catch((e) => console.warn('Connect: APIdaze: declining failed:', e?.name || e?.message))
            .finally(() => this._terminate('reject'))
    }

    /** Stops ringing here and says nothing to the server, so other devices ring on. */
    ignore() {
        this._terminate(null)
    }

    /**
     * Only the tab that answered ends the call for everyone. A ring that was never
     * answered here stops locally and leaves the caller to the other seats.
     */
    disconnect() {
        if (this._terminated) {
            return
        }
        if (this._accepting) {
            if (this._callID) {
                this._send({method: 'hangup', params: {apiKey: this._apiKey, callID: this._callID}})
            }
            this._hangUpServer()
        }
        this._terminate(this._answeredAt ? 'disconnect' : 'cancel')
    }

    mute(shouldMute) {
        for (const track of this._stream?.getAudioTracks() || []) {
            track.enabled = !shouldMute
        }
    }

    /** Send a tone from the browser's leg into the conference. */
    sendDigits(digits) {
        if (this._callID && this._answeredAt) {
            this._send({method: 'modify', params: {callID: this._callID, action: 'sendDTMF', digits}})
        }
    }

    /** What the server published about this call. */
    receive(payload) {
        if (this._terminated) {
            return
        }
        if (payload.state === 'in_call') {
            if (!this._accepting) {
                this._terminate('cancel')
            }
        } else if (payload.state === 'ended' || payload.state === 'failed') {
            this._serverEnded = true
            this._terminate(this._answeredAt ? 'disconnect' : 'cancel')
        }
    }

    _stopStream() {
        for (const track of this._stream?.getTracks() || []) {
            track.stop()
        }
        this._stream = null
    }

    _terminate(eventName) {
        if (this._terminated) {
            return
        }
        this._hangUpServer()
        this._terminated = true
        clearTimeout(this._ringTimer)
        clearTimeout(this._answerTimer)
        clearInterval(this._lookTimer)
        window.removeEventListener('pagehide', this._onPageHide)
        const socket = this._socket
        this._socket = null
        this._socketOpen = null
        try {
            socket?.close()
        } catch {
            // The socket is already gone.
        }
        try {
            this._pc?.close()
        } catch {
            // The connection is already gone.
        }
        this._pc = null
        this._stopStream()
        if (this._audioEl) {
            this._audioEl.srcObject = null
            this._audioEl.remove()
            this._audioEl = null
        }
        this._onDone(this)
        if (eventName) {
            this._emit(eventName)
        }
    }
}

/**
 * ITelephonyTransport for an APIdaze browser seat. connData is what
 * connect.user get_client_token answers for the line. The server rings this seat
 * on the person's private bus channel and the call's audio rides the carrier's
 * WebSocket protocol, so registering is only listening for that ring. Placing a
 * call from the browser is not offered.
 */
export class ApidazeTransport extends TelephonyTransport {
    static ringsInApp = true
    static needsBrowserMedia = true
    static choosesAudioDevices = false

    static hasCredential(tokenData) {
        return !!(tokenData.token && tokenData.wss)
    }

    static buildConnData(tokenData) {
        return {apiKey: tokenData.token, wss: tokenData.wss}
    }

    static classifyError(error) {
        if (error.cause === 'Connection Error' || isSocketError(error) || isSocketError(error.cause)) {
            return 'transport'
        }
        return super.classifyError(error)
    }

    constructor(line) {
        super()
        this.line = line
        this.connData = null
        this._state = 'destroyed'
        this._calls = new Map()
        this._subscribed = false
        this.onRing = this.onRing.bind(this)
        this.onReady = this.onReady.bind(this)
    }

    /** A socket or user agent failure is said in words a person can act on. The rest goes through as it is. */
    _emit(event, ...args) {
        if (event === 'error' && isSocketError(args[0])) {
            args = [new Error(WORDS.SOCKET_BLOCKED, {cause: args[0]})]
        }
        return super._emit(event, ...args)
    }

    _subscribe() {
        if (!this._subscribed) {
            this._subscribed = true
            this.line.phone.busService.subscribe(RING_NOTIFICATION, this.onRing)
            this.line.phone.busService.subscribe(READY_NOTIFICATION, this.onReady)
        }
    }

    _unsubscribe() {
        if (this._subscribed) {
            this._subscribed = false
            this.line.phone.busService.unsubscribe(RING_NOTIFICATION, this.onRing)
            this.line.phone.busService.unsubscribe(READY_NOTIFICATION, this.onReady)
        }
    }

    init(connData) {
        this.connData = connData
        this._state = 'unregistered'
        this._subscribe()
    }

    async register() {
        this._subscribe()
        this._state = 'registered'
        this._emit('registered')
    }

    async unregister() {
        this._release()
        this._state = 'unregistered'
    }

    destroy() {
        this._release()
        this._state = 'destroyed'
    }

    _release() {
        this._unsubscribe()
        for (const call of [...this._calls.values()]) {
            call._terminate(null)
        }
    }

    updateAuth(connData) {
        this.connData = connData
    }

    get state() {
        return this._state
    }

    /** A ring that is not for this line, or that this tab already holds, changes nothing. */
    onRing(ring) {
        if (this._state === 'destroyed' || ring.line_key !== this.line.key || this._calls.has(ring.call_ref)) {
            return
        }
        const call = new ApidazeCall(this, ring, (done) => this._calls.delete(done._callRef))
        this._calls.set(ring.call_ref, call)
        this._emit('incoming', call)
    }

    /** The administrator added this person: fetch the line again so it reads as ready to set up. Another line's message changes nothing. */
    onReady(message) {
        if (this._state !== 'destroyed' && message.line_key === this.line.key) {
            this.line.updateToken()
        }
    }

    receiveCallState(payload) {
        this._calls.get(payload.call_ref)?.receive(payload)
    }

    /** The panel disables the call button on this line and says why. A call that gets here is refused. */
    async dial() {
        throw new Error(noDialWords())
    }

    setIncomingAudio() {}

    setAudioDevices() {}
}

registry.category("connect.telephony_transports").add("apidaze", ApidazeTransport)
