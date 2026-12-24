/** @odoo-module **/
"use strict"

import {_t} from "@web/core/l10n/translation"
import {loadJS} from "@web/core/assets"
import {registry} from "@web/core/registry"
import {TelephonyTransport, TelephonyCall} from "@connect/components/phone/phone/transports/telephony_transport"

const MEDIA_DENIED = 'User Denied Media Access'
const SIP_DIAGNOSTIC_CAUSES = new Set([
    'Connection Error', 'Request Timeout', 'SIP Failure Code', 'Internal Error',
    'Busy', 'Rejected', 'Redirected', 'Unavailable', 'Not Found',
    'Address Incomplete', 'Incompatible SDP', 'Missing SDP',
    'Authentication Error', 'Canceled', 'No Answer', 'Terminated',
    'RTP Timeout', 'WebRTC Error', MEDIA_DENIED,
])
const SIP_DIAGNOSTIC_LIMIT = 32
const CANONICAL_CALL = /^CA[0-9a-f]{32}$/i
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
/**
 * VoiceML refuses a shorter registration with 423 and Min-Expires: 600. JsSIP
 * 3.10.1 answers a 423 with a second REGISTER while the first still counts as in
 * progress, so that retry is dropped and the line reports neither registered nor
 * failed.
 */
const REGISTER_EXPIRES = 600
/** Session-Expires offered on every call, in seconds. */
const SESSION_EXPIRES = 1800
/** How long a call waits for ICE candidates before it goes out with the ones it has. */
export const ICE_GATHER_TIMEOUT_MS = 2000
const AUDIO_LINE = /^m=audio /

/**
 * The SDP without G722: the payload type leaves the audio line and its rtpmap, fmtp
 * and rtcp-fb attributes go, so the far end never selects it.
 */
export function withoutG722(sdp) {
    const types = [...sdp.matchAll(/^a=rtpmap:(\d+) G722\//gim)].map((match) => match[1])
    if (!types.length) return sdp
    const attribute = new RegExp(`^a=(?:rtpmap|fmtp|rtcp-fb):(?:${types.join("|")}) `)
    return sdp
        .split("\r\n")
        .filter((line) => !attribute.test(line))
        .map((line) => {
            if (!AUDIO_LINE.test(line)) return line
            const [media, port, proto, ...payloads] = line.split(" ")
            return [media, port, proto, ...payloads.filter((type) => !types.includes(type))].join(" ")
        })
        .join("\r\n")
}

/**
 * A dialed number in +1 E.164 form when it is a valid NANP number: ten digits with
 * a first digit 2-9, or eleven digits starting 1 followed by 2-9. An
 * extension, an international number already carrying its + and anything else stay
 * as typed, minus the formatting.
 */
export function normalizeDialed(raw) {
    const cleaned = String(raw).replace(/[\s().-]/g, "")
    if (cleaned.startsWith("+")) return cleaned
    if (/^[2-9]\d{9}$/.test(cleaned)) return "+1" + cleaned
    if (/^1[2-9]\d{9}$/.test(cleaned)) return "+" + cleaned
    return cleaned
}

/**
 * What the server knows a call by. VoiceML's raw UUID and its CA identifier name
 * the same call, so a SIP Call-ID in that form maps across, as
 * connect_voicetel.tools.canonical_call_sid does on the webhook. Any other Call-ID
 * stays as it is, and the server then looks for the person's live leg.
 */
export function callSidOf(callId) {
    return callId && UUID.test(callId) ? 'CA' + callId.replace(/-/g, '').toLowerCase() : callId
}

/** A fixed-shape local observation; SIP messages and arbitrary strings stay out. */
function sipDiagnostic(phase, data, callId) {
    const status = data?.response?.status_code ?? data?.message?.status_code
    const callRef = typeof callId === 'string' && (UUID.test(callId) || CANONICAL_CALL.test(callId))
        ? callSidOf(callId).toLowerCase().replace(/^ca/, 'CA') : null
    return Object.freeze({
        phase,
        originator: ['local', 'remote', 'system'].includes(data?.originator) ? data.originator : null,
        observed_at: new Date().toISOString(),
        sip_status: Number.isInteger(status) && status >= 100 && status <= 699 ? status : null,
        cause: SIP_DIAGNOSTIC_CAUSES.has(data?.cause) ? data.cause : null,
        call_ref: callRef,
    })
}

/** What the panel says about an outgoing call that ended before it was answered. */
function outgoingEnding({cause, message}) {
    const status = message?.status_code
    if (status === 486 || cause === 'Busy') {
        return {reason_code: 'busy'}
    }
    if (status === 603 || cause === 'Rejected') {
        return {detail: _t("They declined the call.")}
    }
    if (cause === 'Unavailable' || cause === 'No Answer') {
        return {reason_code: 'no_answer'}
    }
    if (cause === MEDIA_DENIED) {
        return {detail: _t("Your browser blocked the microphone, so the call was not placed.")}
    }
    if (cause === 'Not Found' || cause === 'Address Incomplete') {
        return {detail: _t("That number could not be reached.")}
    }
    return {}
}

/**
 * Wraps a JsSIP 3.10 RTCSession behind TelephonyCall. An incoming session reaches
 * the panel unanswered: JsSIP sends 180 Ringing when it creates the session, and
 * answers only when the person does. Nothing on the INVITE answers the microphone
 * on anyone's behalf, so autoAnswer stays empty.
 */
export class VoiceTelCall extends TelephonyCall {
    constructor(session, {pcConfig, ringback} = {}) {
        super()
        this._session = session
        this._incoming = session.direction === 'incoming'
        this._pcConfig = pcConfig
        this._ringback = ringback || null
        this._terminated = false
        this._answered = false
        this._remoteAudioEl = null
        this._holdWaiters = []
        this._iceTimer = null
        this._wireSession()
    }

    _wireSession() {
        const session = this._session
        session.on('accepted', (data) => {
            if (this._terminated) return
            this._diagnose('accepted', data)
            this._answered = true
            this._stopRingback()
            this._attachRemoteAudio()
            this._emit('accept')
        })
        session.on('confirmed', () => this._attachRemoteAudio())
        // The offer or answer leaves after gathering finishes, or after a bounded wait
        // when it does not, so a call always starts.
        session.on('icecandidate', ({ready}) => {
            this._iceTimer ||= setTimeout(ready, ICE_GATHER_TIMEOUT_MS)
        })
        session.on('sdp', (data) => {
            if (data.originator === 'local') {
                data.sdp = withoutG722(data.sdp)
            }
        })
        session.on('progress', (data) => {
            if (this._terminated || this._answered) return
            this._diagnose('progress', data)
            this._emit('progress')
        })
        // JsSIP creates an outgoing session's connection before this runs, and an
        // incoming one's when it is answered.
        this._watchTracks()
        session.on('peerconnection', () => this._watchTracks())
        session.on('ended', (data) => {
            if (this._terminated) return
            this._diagnose('ended', data)
            this._terminate(this._answered ? 'disconnect' : 'cancel')
        })
        session.on('failed', (data) => this._onFailed(data || {}))
    }

    _watchTracks() {
        const pc = this._session.connection
        if (pc && pc !== this._watchedConnection) {
            this._watchedConnection = pc
            pc.addEventListener('track', () => this._attachRemoteAudio())
        }
    }

    _diagnose(phase, data) {
        this._emit('diagnostic', sipDiagnostic(phase, data, this._session.request?.call_id))
    }

    _onFailed(data) {
        if (this._terminated) return
        this._diagnose('failed', data)
        if (this._answered) {
            this._terminate('disconnect')
            return
        }
        if (this._incoming) {
            if (data.cause === MEDIA_DENIED) {
                this._emit('mediaDenied')
            }
            this._terminate('cancel')
            return
        }
        const ending = outgoingEnding(data)
        // A press of End Call has already let this call go.
        if (!this._terminated && data.cause !== 'Canceled') {
            this._emit('callState', {state: 'failed', reason_code: '', detail: '', ...ending})
        }
        this._terminate(ending.reason_code === 'busy' || data.message?.status_code === 603 || data.cause === 'Rejected' ? 'reject' : 'cancel')
    }

    _terminate(eventName) {
        if (this._terminated) return
        this._terminated = true
        clearTimeout(this._iceTimer)
        this._stopRingback()
        this._teardownRemoteAudio()
        for (const waiter of this._holdWaiters.splice(0)) {
            waiter(false)
        }
        this._emit(eventName)
    }

    _stopRingback() {
        if (this._ringback) {
            this._ringback.pause()
            this._ringback = null
        }
    }

    _safeSessionOp(op, terminalEvent) {
        if (this._terminated) return
        try {
            op()
        } catch (e) {
            console.warn('Connect: VoiceTel: a session operation failed, so the call ended:', e)
            this._terminate(terminalEvent)
        }
    }

    get params() {
        const identity = this._session.remote_identity
        const uri = identity && identity.uri
        const request = this._session.request || this._session._request
        return {
            From: (uri && uri.user) || '',
            CallerName: (identity && identity.display_name) || undefined,
            Partner: 'false',
            autoAnswer: undefined,
            CallSid: request && callSidOf(request.call_id),
        }
    }

    accept() {
        this._safeSessionOp(() => this._session.answer({
            mediaConstraints: {audio: true, video: false},
            pcConfig: this._pcConfig,
            sessionTimersExpires: SESSION_EXPIRES,
        }), 'cancel')
    }

    /** 486 ends the ring on this browser only. A desk phone on the same sign-in rings on. */
    reject() {
        this._safeSessionOp(() => {
            this._session.terminate({status_code: 486, reason_phrase: 'Busy Here'})
            this._terminate('reject')
        }, 'reject')
    }

    /**
     * Says nothing on the wire, because any answer here could end the ring on other
     * devices. The session stays until the far end cancels or JsSIP's answer timer
     * closes it, and the panel never hears of it again.
     */
    ignore() {
        this._terminated = true
        this._stopRingback()
    }

    disconnect() {
        // An answered dialog ends with BYE and an unanswered incoming one is a
        // decline. A bare terminate on an early incoming dialog would send 480, and
        // on an outgoing one it sends CANCEL.
        const answered = this._answered
        const eventName = answered ? 'disconnect' : (this._incoming ? 'reject' : 'cancel')
        this._safeSessionOp(() => {
            if (!answered && this._incoming) {
                this._session.terminate({status_code: 486, reason_phrase: 'Busy Here'})
            } else {
                this._session.terminate()
            }
            this._terminate(eventName)
        }, eventName)
    }

    mute(shouldMute) {
        if (this._terminated) return
        if (shouldMute) {
            this._session.mute({audio: true})
        } else {
            this._session.unmute({audio: true})
        }
    }

    sendDigits(digits) {
        if (this._terminated) return
        this._session.sendDTMF(String(digits), {duration: 100, interToneGap: 70})
    }

    /**
     * Holds this call's own audio with a re-INVITE. Answers whether the audio moved.
     * A re-INVITE that fails makes JsSIP end the call, which also answers false.
     */
    hold(on) {
        if (this._terminated) {
            return Promise.resolve(false)
        }
        if (this._session.isOnHold().local === on) {
            return Promise.resolve(true)
        }
        return new Promise((resolve) => {
            this._holdWaiters.push(resolve)
            const settle = (moved) => {
                this._holdWaiters = this._holdWaiters.filter((waiter) => waiter !== resolve)
                resolve(moved)
            }
            try {
                const sent = on ? this._session.hold({}, () => settle(true)) : this._session.unhold({}, () => settle(true))
                if (!sent) {
                    settle(false)
                }
            } catch (e) {
                console.warn('Connect: VoiceTel: hold failed:', e)
                settle(false)
            }
        })
    }

    _attachRemoteAudio() {
        const pc = this._session.connection
        if (!pc) return
        let remoteStream = null
        if (typeof pc.getRemoteStreams === 'function' && pc.getRemoteStreams().length) {
            remoteStream = pc.getRemoteStreams()[0]
        } else if (typeof pc.getReceivers === 'function') {
            remoteStream = new MediaStream()
            pc.getReceivers().forEach((receiver) => {
                if (receiver.track) remoteStream.addTrack(receiver.track)
            })
        }
        if (!remoteStream) return
        if (!this._remoteAudioEl) {
            this._remoteAudioEl = document.createElement('audio')
            this._remoteAudioEl.autoplay = true
            this._remoteAudioEl.style.display = 'none'
            document.body.appendChild(this._remoteAudioEl)
        }
        this._remoteAudioEl.srcObject = remoteStream
    }

    _teardownRemoteAudio() {
        if (this._remoteAudioEl) {
            this._remoteAudioEl.srcObject = null
            this._remoteAudioEl.remove()
            this._remoteAudioEl = null
        }
    }
}

/**
 * ITelephonyTransport over JsSIP 3.10. connData is what connect.user
 * get_client_token answers for a VoiceTel line. The sign-in is the same one a desk
 * phone uses and it does not expire, so nothing here asks for a new one on a timer.
 * No contact_uri: JsSIP's generated contact carries transport=ws, which is how the
 * server reaches this browser. instance_id comes from the server, stable per tab,
 * so a reload replaces this tab's registration and two tabs keep two.
 */
export class VoiceTelTransport extends TelephonyTransport {
    static ringsInApp = true

    static async loadDependencies() {
        await loadJS('/connect_voicetel/static/src/lib/jssip.min.js')
    }

    static hasCredential(tokenData) {
        return !!tokenData.password
    }

    static buildConnData(tokenData) {
        return {
            sip_uri: tokenData.sip_uri,
            username: tokenData.username,
            password: tokenData.password,
            wss_server: tokenData.wss_server,
            display_name: tokenData.display_name,
            instance_id: tokenData.instance_id,
            stun_server: tokenData.stun_server,
            ring_volume: tokenData.phone_ring_volume,
        }
    }

    /**
     * A dead connection rebuilds the line. A refused sign-in does not, unlike an
     * expired token: the same password would be refused again every few seconds,
     * which can lock it out, so it stays an error in words until someone presses
     * Retry, and that fetches the password afresh.
     */
    static classifyError(error) {
        if (error.cause === 'Connection Error' || error.cause === 'Request Timeout') {
            return 'transport'
        }
        return super.classifyError(error)
    }

    constructor() {
        super()
        this._ua = null
        this._connData = null
        this._started = false
        this._sipState = 'destroyed'
        this._activeCalls = new Set()
        this._pendingConnData = null
        this._diagnostics = []
    }

    /** A detached, immutable snapshot for local inspection; nothing is stored or sent. */
    get diagnostics() {
        return Object.freeze([...this._diagnostics])
    }

    _recordDiagnostic(event) {
        this._diagnostics.push(event)
        if (this._diagnostics.length > SIP_DIAGNOSTIC_LIMIT) {
            this._diagnostics.shift()
        }
        this._emit('diagnostic', event)
    }

    _domain(connData) {
        const sipUri = connData.sip_uri || ''
        const at = sipUri.indexOf('@')
        return at >= 0 ? sipUri.slice(at + 1) : sipUri
    }

    get _pcConfig() {
        const stun = this._connData.stun_server
        return {iceServers: stun ? [{urls: stun}] : []}
    }

    _registrationError(cause) {
        if (cause === 'Authentication Error') {
            return {cause, message: _t("The phone service refused this phone's sign-in. Ask your administrator to check it.")}
        }
        return {cause, message: _t("The phone could not sign in (%s).", cause || _t("no reason given"))}
    }

    _buildUA(connData) {
        if (typeof JsSIP === "undefined") {
            throw new Error('The VoiceTel phone library did not load.')
        }
        this._diagnostics = []
        this._connData = connData
        JsSIP.debug?.disable('JsSIP:*')
        const socket = new JsSIP.WebSocketInterface(connData.wss_server)
        const ua = new JsSIP.UA({
            sockets: [socket],
            uri: 'sip:' + connData.sip_uri,
            authorization_user: connData.username,
            password: connData.password,
            realm: this._domain(connData),
            display_name: connData.display_name,
            instance_id: connData.instance_id,
            register: true,
            register_expires: REGISTER_EXPIRES,
            user_agent: 'ConnectVoiceTel/1.0 JsSIP',
        })
        this._ua = ua
        this._sipState = 'unregistered'
        this._started = false
        // Each handler checks it is still this agent's turn: a stopped one can still report.
        ua.on('registered', (data) => {
            if (this._ua !== ua) return
            this._recordDiagnostic(sipDiagnostic('registered', data))
            this._sipState = 'registered'
            this._emit('registered')
        })
        ua.on('unregistered', () => {
            if (this._ua !== ua) return
            this._sipState = 'unregistered'
            this._emit('unregistered')
        })
        ua.on('registrationFailed', (data = {}) => {
            if (this._ua !== ua) return
            const cause = data?.cause
            this._recordDiagnostic(sipDiagnostic('registration_failed', data))
            this._sipState = 'unregistered'
            this._emit('error', this._registrationError(cause))
        })
        // During a call the media does not need the socket, and JsSIP reconnects it.
        ua.on('disconnected', ({error} = {}) => {
            if (this._ua === ua && error && !this._activeCalls.size) {
                this._emit('error', {cause: 'Connection Error', message: _t("Lost the connection to the phone service.")})
            }
        })
        ua.on('newRTCSession', ({session, originator}) => {
            if (this._ua !== ua || originator !== 'remote') return
            this._emit('incoming', this._trackCall(new VoiceTelCall(session, {pcConfig: this._pcConfig})))
        })
    }

    init(connData) {
        this._buildUA(connData)
    }

    async register() {
        if (!this._ua) {
            throw new Error('The VoiceTel phone is not started.')
        }
        if (!this._started) {
            this._started = true
            this._ua.start()
        } else {
            this._ua.register()
        }
    }

    async unregister() {
        if (this._ua) {
            this._ua.unregister()
        }
    }

    destroy() {
        const ua = this._ua
        this._ua = null
        this._started = false
        this._sipState = 'destroyed'
        this._diagnostics = []
        this._activeCalls.clear()
        this._pendingConnData = null
        if (ua) {
            try {
                ua.stop()
            } catch (e) {
                console.warn('Connect: VoiceTel: stopping the phone failed:', e)
            }
        }
    }

    /** The same sign-in needs no new agent. A changed one waits for the call to end. */
    updateAuth(connData) {
        if (!this._ua) {
            throw new Error('The VoiceTel phone is not started.')
        }
        if (connData.password === this._connData.password && connData.sip_uri === this._connData.sip_uri) {
            return
        }
        if (this._activeCalls.size) {
            this._pendingConnData = connData
            return
        }
        this._rebuildUA(connData)
    }

    _rebuildUA(connData) {
        const wasRegistered = this._sipState === 'registered'
        const ua = this._ua
        this._ua = null
        try {
            ua.stop()
        } catch (e) {
            console.warn('Connect: VoiceTel: stopping the phone for a new sign-in failed:', e)
        }
        this._buildUA(connData)
        if (wasRegistered) {
            this.register().catch((e) => console.warn('Connect: VoiceTel: signing in again failed:', e))
        }
    }

    _trackCall(call) {
        const ua = this._ua
        this._activeCalls.add(call)
        call.on('diagnostic', (event) => {
            if (this._ua === ua && this._activeCalls.has(call)) {
                this._recordDiagnostic(event)
            }
        })
        const release = () => {
            this._activeCalls.delete(call)
            if (this._pendingConnData && !this._activeCalls.size && this._ua) {
                const pending = this._pendingConnData
                this._pendingConnData = null
                this._rebuildUA(pending)
            }
        }
        call.on('disconnect', release)
        call.on('cancel', release)
        call.on('reject', release)
        call.on('mediaDenied', () => {
            this._emit('error', {cause: MEDIA_DENIED, message: _t("Your browser blocked the microphone, so the call could not be answered.")})
        })
        return call
    }

    get state() {
        return this._sipState
    }

    _startRingback() {
        const player = new Audio('/connect_voicetel/static/src/sounds/outgoing-call.mp3')
        player.loop = true
        player.volume = Math.min(Math.max((this._connData.ring_volume ?? 100) / 100, 0), 1)
        player.play().catch(() => {})
        return player
    }

    async dial(params) {
        const number = normalizeDialed(params.To)
        const pcConfig = this._pcConfig
        const session = this._ua.call('sip:' + number + '@' + this._domain(this._connData), {
            mediaConstraints: {audio: true, video: false},
            pcConfig,
            sessionTimersExpires: SESSION_EXPIRES,
        })
        return this._trackCall(new VoiceTelCall(session, {pcConfig, ringback: this._startRingback()}))
    }

    /** The panel rings this provider and checks its own mute, so there is nothing to set here. */
    setIncomingAudio() {}
}

registry.category("connect.telephony_transports").add("voicetel", VoiceTelTransport)
