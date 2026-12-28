/** @odoo-module **/
import { Component, useState, useRef, useEffect, onMounted, onWillUnmount } from "@odoo/owl";
import { rpc } from "@web/core/network/rpc";
import { loadJS } from "@web/core/assets";
import { session } from "@web/session";
import { CtiBus } from "../cti/cti_bus";

/**
 * CTI-aware in-portal softphone.
 *
 * The same component runs in two modes, decided by leader election over the
 * shared CtiBus:
 *
 *   - HOST mode (this context is the elected leader, and `canHost` is true):
 *     owns the one Twilio Voice Device, registers it, answers / rejects /
 *     hangs up / mutes, and broadcasts its state to every mirror. This is the
 *     pop-out console window on desktop, or the in-tab console on mobile.
 *   - MIRROR mode (any other context): never touches a Device. It reflects the
 *     leader's broadcast state and relays the agent's button presses
 *     (accept / reject / hangup / mute) to the leader. This is what the
 *     floating dialer on every content page renders.
 *
 * One Device per agent is the invariant the election guarantees: two
 * registrations would fork Twilio's call routing. Audio only - the reservation
 * lifecycle stays with the WorkConsole + dispatcher. SDK usage mirrors
 * connect/static/src/components/phone/phone/phone.js. The Twilio Call object is
 * kept off reactive state (raw property) so OWL's proxy never wraps it.
 */
export class PortalSoftphone extends Component {
    static template = "connect_portal.softphone";
    static props = {
        // Whether this context may become the call host (leader). The console
        // passes true; the floating mirror passes false.
        canHost: { type: Boolean, optional: true },
        // Optional one-way notification ({status, caller, muted}) so a wrapper
        // (e.g. the floating dialer) can drive a collapsed pill / ring without
        // owning the bus. The softphone stays the single source of truth.
        onStatus: { type: Function, optional: true },
    };
    static defaultProps = { canHost: false };

    setup() {
        this.state = useState({
            role: "follower",       // 'leader' (host) | 'standby' | 'follower'
            hasLeader: false,       // is a live host present anywhere?
            // loading | offline | ready | ringing | incall | error | no_host
            status: "loading",
            error: "",
            muted: false,
            caller: "",
        });
        this.device = null;
        this.call = null;
        // Device error-recovery state (see _onDeviceError). The Twilio SDK fires
        // the whole 31009 -> AccessTokenInvalid -> AccessTokenExpired cascade at
        // once when a page is left open past the token TTL, and keeps retrying a
        // dead transport internally — we collapse that cascade, rebuild with a
        // fresh token, and back off so an expired session can never storm.
        this._errorRecoveryPending = false;
        this._recoveryFailures = 0;
        this._recoveryTimer = null;
        this._unloadHandler = null;
        this._ringAudio = null;
        this.acceptRef = useRef("accept");

        // Namespace the coordination bus per user. BroadcastChannel and
        // localStorage are origin-scoped, NOT session-scoped: without this, on a
        // shared browser profile a second agent's mirror could read the first
        // agent's leader token and relay call-control to their Twilio identity.
        // Frontend session_info exposes the id as `uid` (the backend key is
        // `user_id`); both the console and the floating widget are frontend
        // pages, so `uid` is the reliable, consistent namespace per user.
        const uid = session.uid || session.user_id || "anon";
        this._uid = uid;
        this.bus = new CtiBus({
            canHost: this.props.canHost,
            channelName: `connect_portal_cti_${uid}`,
            leaderKey: `connect_portal_cti_leader_${uid}`,
            onRole: (role) => this._onRole(role),
            onState: (s) => this._onLeaderState(s),
            onLeader: (present) => this._onLeaderPresence(present),
            onCommand: (cmd, payload) => this._onCommand(cmd, payload),
        });

        // Move focus to Accept the moment a call rings, so a keyboard / screen
        // reader agent can answer without hunting. Works in both host and
        // mirror mode (the mirror's Accept relays the command). When the call
        // ends, restore focus to wherever the agent was (the controls unmount,
        // which would otherwise drop focus to <body> mid-form — review M4).
        this._focusBeforeRing = null;
        useEffect(
            (status) => {
                if (status === "ringing" && this.acceptRef.el) {
                    const active = document.activeElement;
                    // Don't steal from an editable field; just remember it.
                    this._focusBeforeRing =
                        active && active !== document.body ? active : null;
                    this.acceptRef.el.focus();
                } else if (status !== "ringing" && status !== "incall") {
                    const prev = this._focusBeforeRing;
                    this._focusBeforeRing = null;
                    const onBodyOrGone = document.activeElement === document.body
                        || !document.activeElement;
                    if (prev && prev.isConnected && onBodyOrGone) {
                        prev.focus();
                    }
                }
            },
            () => [this.state.status],
        );

        onMounted(() => this.bus.start());
        onWillUnmount(() => {
            this._stopRing();
            this._teardown();
            this._removeUnloadGuard();
            this.bus.stop();
        });
    }

    // --- CTI role / state plumbing ----------------------------------------
    _onRole(role) {
        this.state.role = role;
        if (role === "leader") {
            if (!this.device) {
                this._init(); // become host → register the Device
            }
        } else if (this.device) {
            // Relinquished leadership → drop our Device; mirror from now on.
            this._teardown();
            this.device = null;
            this.call = null;
            this._removeUnloadGuard();
            this.state.status = this.state.hasLeader ? "loading" : "no_host";
            this._notifyStatus();
        }
    }

    _onLeaderState(s) {
        if (this.state.role === "leader" || !s) {
            return; // we are the source of truth, ignore echoes
        }
        this.state.status = s.status || "no_host";
        this.state.caller = s.caller || "";
        this.state.muted = !!s.muted;
        this.state.error = s.error || "";
        this._notifyStatus();
    }

    _onLeaderPresence(present) {
        this.state.hasLeader = present;
        if (this.state.role === "leader") {
            return;
        }
        if (!present) {
            this.state.status = "no_host";
            this.state.caller = "";
            this.state.error = "";
        } else if (this.state.status === "no_host") {
            this.state.status = "loading"; // a host exists; await its state
        }
        this._notifyStatus();
    }

    /** Surface status to an optional wrapper (the floating dialer pill). */
    _notifyStatus() {
        if (this.props.onStatus) {
            this.props.onStatus({
                status: this.state.status,
                caller: this.state.caller,
                muted: this.state.muted,
            });
        }
    }

    _onCommand(cmd, payload = {}) {
        // The bus only delivers commands to the leader; act on the real Device.
        if (this.state.role !== "leader") {
            return;
        }
        if (cmd === "accept" && this.call) {
            this.call.accept();
        } else if (cmd === "reject" && this.call) {
            this.call.reject();
            this._resetCall();
        } else if (cmd === "hangup" && this.call) {
            this.call.disconnect();
        } else if (cmd === "setMute" && this.call) {
            this.state.muted = !!payload.muted;
            this.call.mute(this.state.muted);
            this._afterStateChange();
        }
    }

    /** Host only: publish current state to mirrors + refresh the unload guard. */
    _afterStateChange() {
        if (this.state.role === "leader") {
            this.bus.broadcastState({
                status: this.state.status,
                caller: this.state.caller,
                muted: this.state.muted,
                error: this.state.error,
            });
        }
        this._updateUnloadGuard();
        this._updateRing();
        this._notifyStatus();
    }

    get statusLabel() {
        return {
            loading: "Connecting…",
            offline: "Offline",
            ready: "Ready",
            ringing: "Incoming call",
            incall: "On call",
            error: "Error",
            no_host: "Console offline",
        }[this.state.status] || this.state.status;
    }

    get isHost() {
        return this.state.role === "leader";
    }

    // --- Twilio Device (host mode only) -----------------------------------
    async _fetchToken() {
        // Gated portal route (not a raw call_kw) — same access check as every
        // other portal endpoint; the portal group needs no connect.user ACL.
        return rpc("/connect-portal/softphone/token", {});
    }

    async _init() {
        // Re-entrancy guard: _init awaits a token fetch + loadJS before
        // assigning this.device, so a second call (e.g. double-click Retry)
        // could otherwise race to a second registered Device.
        if (this._initing) {
            return;
        }
        this._initing = true;
        try {
            await this._initInner();
        } finally {
            this._initing = false;
        }
    }

    async _initInner() {
        this.state.status = "loading";
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
            this._fail("This browser does not support in-page calling (WebRTC).");
            return;
        }
        let tokenData;
        try {
            tokenData = await this._fetchToken();
        } catch (e) {
            this._fail("Could not request a telephony token.");
            return;
        }
        // Leadership may have moved while we awaited the token; bail if so.
        if (this.state.role !== "leader") {
            return;
        }
        if (!tokenData || !tokenData.token) {
            this.state.status = "offline";
            this.state.error = (tokenData && tokenData.error)
                || "Telephony is not enabled for your account.";
            this._afterStateChange();
            return;
        }
        // The agent's provider names its scripts with the token, so this module
        // loads nothing from a provider that is not installed.
        try {
            for (const url of tokenData.scripts || []) {
                await loadJS(url);
            }
        } catch (e) {
            this._fail("Could not load the telephony library.");
            return;
        }
        if (this.state.role !== "leader") {
            return;
        }
        this._setupDevice(tokenData);
    }

    _setupDevice(tokenData) {
        const Device = window.Twilio && window.Twilio.Device;
        if (!Device) {
            this._fail("Telephony library unavailable.");
            return;
        }
        // Idempotent: never leave a previously-created Device orphaned and
        // registered if we reach here twice.
        if (this.device) {
            try {
                this.device.destroy();
            } catch (e) {
                // best effort
            }
            this.device = null;
        }
        try {
            this.device = new Device(tokenData.token, {
                edge: tokenData.edge || undefined,
                logLevel: 4,  // 'error' only — quiet the SDK's transport chatter
                codecPreferences: ["opus", "pcmu"],
                allowIncomingWhileBusy: false,
            });
        } catch (e) {
            this._fail(e.message || "Could not initialise the telephony device.");
            return;
        }
        this.device.on("registered", () => {
            // Healthy again — clear the reconnect backoff ladder.
            this._recoveryFailures = 0;
            if (!["ringing", "incall"].includes(this.state.status)) {
                this.state.status = "ready";
                this._afterStateChange();
            }
        });
        this.device.on("unregistered", () => {
            if (this.state.status === "ready") {
                this.state.status = "offline";
                this._afterStateChange();
            }
        });
        this.device.on("error", (err) => this._onDeviceError(err));
        this.device.on("tokenWillExpire", async () => {
            const dev = this.device;
            let fresh;
            try {
                fresh = await this._fetchToken();
            } catch (e) {
                return; // Non-fatal: the device retries on the next expiry tick.
            }
            // The Device may have been torn down while we awaited (role change /
            // unmount) — don't touch a stale reference.
            if (!this.isHost || this.device !== dev || !fresh) {
                return;
            }
            // A different session answered the token request: this softphone is
            // a pop-out that outlived a logout. Tear down rather than silently
            // re-registering the Device as whoever is now logged in.
            if (fresh.uid !== undefined && this._uid !== "anon"
                && String(fresh.uid) !== String(this._uid)) {
                this._teardown();
                this.device = null;
                this.call = null;
                this.bus.stop();
                this._fail("Your session ended. Please sign in again to use the phone.");
                return;
            }
            if (fresh.token) {
                this.device.updateToken(fresh.token);
            }
        });
        this.device.on("incoming", (call) => this._onIncoming(call));
        this.device.register();
    }

    // --- resilient error recovery (page left open past the token TTL) ------
    // The SDK fires 31009 -> AccessTokenInvalid -> AccessTokenExpired together
    // and keeps retrying a dead transport on its own — which is what produced
    // the console error-storm. We collapse the cascade into ONE controlled
    // cycle, rebuild with a fresh token, and back off: self-healing, never
    // storming. Mirrors connect/.../phone.js's hardened handler.
    _onDeviceError(err) {
        const code = err && err.code;
        const name = err && err.name;
        const isTransport = code === 31009 || code === 31005;
        const isToken =
            name === "AccessTokenExpired" || name === "AccessTokenInvalid"
            || code === 20101 || code === 20103 || code === 20104;

        if (!isTransport && !isToken) {
            // Genuine device fault (browser / config) — surface it once.
            console.error(
                "Connect portal softphone: device error",
                (err && err.message) || err
            );
            this._fail((err && err.message) || "Telephony error.");
            return;
        }
        if (this._errorRecoveryPending) {
            return; // debounce the cascade into a single recovery cycle
        }
        this._errorRecoveryPending = true;
        console.warn(
            "Connect portal softphone: connection lost, reconnecting…",
            (err && err.message) || err
        );
        if (!["ringing", "incall"].includes(this.state.status)) {
            this.state.status = "loading";
            this.state.error = "";
            this._afterStateChange();
        }
        const backoff = Math.min(2000 * 2 ** this._recoveryFailures, 60000);
        this._clearRecoveryTimer();
        this._recoveryTimer = window.setTimeout(
            () => this._attemptReconnect(), backoff);
    }

    async _attemptReconnect() {
        this._errorRecoveryPending = false;
        this._recoveryTimer = null;
        if (!this.isHost) {
            return; // role changed while we waited — nothing to own
        }
        let tokenData;
        try {
            tokenData = await this._fetchToken();
        } catch (e) {
            this._reconnectFailed(null); // server/session unreachable → back off
            return;
        }
        if (!this.isHost) {
            return;
        }
        if (!tokenData || !tokenData.token) {
            this._reconnectFailed(tokenData);
            return;
        }
        // Session rolled to a different user on this shared origin → terminal.
        if (tokenData.uid !== undefined && this._uid !== "anon"
            && String(tokenData.uid) !== String(this._uid)) {
            this._teardown();
            this.device = null;
            this.call = null;
            this.bus.stop();
            this._fail("Your session ended. Please sign in again to use the phone.");
            return;
        }
        // Rebuild with the fresh token. _setupDevice destroys the old (storming)
        // Device first, so the SDK's own retry loop stops here; _recoveryFailures
        // clears only once the new Device fires 'registered'.
        this._setupDevice(tokenData);
    }

    _reconnectFailed(tokenData) {
        this._recoveryFailures += 1;
        // Kill the dead Device so the SDK can't keep storming in the background;
        // every retry from here is ours, spaced by the backoff timer.
        this._teardown();
        this.device = null;
        if (this._recoveryFailures <= 6) {
            if (!["ringing", "incall"].includes(this.state.status)) {
                this.state.status = "loading";
                this._afterStateChange();
            }
            const backoff = Math.min(2000 * 2 ** this._recoveryFailures, 60000);
            this._clearRecoveryTimer();
            this._recoveryTimer = window.setTimeout(
                () => this._attemptReconnect(), backoff);
        } else {
            // After ~a few minutes of failure, stop the automatic loop and hand
            // control back to the agent — never an unbounded background storm.
            this._fail(
                (tokenData && tokenData.error)
                || "Phone disconnected. Click retry to reconnect."
            );
        }
    }

    _clearRecoveryTimer() {
        if (this._recoveryTimer) {
            window.clearTimeout(this._recoveryTimer);
            this._recoveryTimer = null;
        }
    }

    _onIncoming(call) {
        this.call = call;
        const named = call.customParameters && call.customParameters.get("CallerName");
        this.state.caller = named || call.parameters.From || "";
        this.state.status = "ringing";
        call.on("accept", () => {
            this.state.status = "incall";
            this.state.muted = false;
            this._afterStateChange();
        });
        call.on("disconnect", () => this._resetCall());
        call.on("cancel", () => this._resetCall());
        call.on("reject", () => this._resetCall());
        this._afterStateChange();
    }

    _resetCall() {
        this.call = null;
        this.state.caller = "";
        this.state.muted = false;
        this.state.status = this.device ? "ready" : "offline";
        this._afterStateChange();
    }

    _fail(message) {
        this.state.status = "error";
        this.state.error = message;
        this._afterStateChange();
    }

    async retry() {
        // Host only — a mirror's status is driven by the leader, nothing to retry.
        if (!this.isHost) {
            return;
        }
        this._teardown();
        this._recoveryFailures = 0;   // manual retry resets the backoff ladder
        this.device = null;
        this.call = null;
        this.state.error = "";
        this.state.caller = "";
        this.state.status = "loading";
        await this._init();
    }

    // --- agent actions (act when host, relay when mirror) -----------------
    accept() {
        if (this.isHost) {
            if (this.call) {
                this.call.accept();
            }
        } else {
            this.bus.sendCommand("accept");
        }
    }

    reject() {
        if (this.isHost) {
            if (this.call) {
                this.call.reject();
                this._resetCall();
            }
        } else {
            this.bus.sendCommand("reject");
        }
    }

    hangup() {
        if (this.isHost) {
            if (this.call) {
                this.call.disconnect();
            }
        } else {
            this.bus.sendCommand("hangup");
        }
    }

    toggleMute() {
        if (this.isHost) {
            if (this.call) {
                this.state.muted = !this.state.muted;
                this.call.mute(this.state.muted);
                this._afterStateChange();
            }
        } else {
            this.bus.sendCommand("setMute", { muted: !this.state.muted });
        }
    }

    // --- navigation guard while hosting a live call -----------------------
    _updateUnloadGuard() {
        const active = this.isHost
            && ["ringing", "incall"].includes(this.state.status);
        if (active) {
            this._addUnloadGuard();
        } else {
            this._removeUnloadGuard();
        }
    }

    _addUnloadGuard() {
        if (this._unloadHandler || typeof window === "undefined") {
            return;
        }
        // Warns before a reload/close drops the live WebRTC call. The browser
        // shows its own generic prompt; returnValue must be set for it to fire.
        this._unloadHandler = (ev) => {
            ev.preventDefault();
            ev.returnValue = "";
            return "";
        };
        window.addEventListener("beforeunload", this._unloadHandler);
    }

    _removeUnloadGuard() {
        if (this._unloadHandler && typeof window !== "undefined") {
            window.removeEventListener("beforeunload", this._unloadHandler);
        }
        this._unloadHandler = null;
    }

    // --- audible ring on the host while a call is offered -----------------
    // The host already gets Twilio's native incoming sound; this is a
    // best-effort backup so the agent hears the call from the (possibly
    // background) console window. Mirrors stay silent — they have no Device.
    _updateRing() {
        if (this.isHost && this.state.status === "ringing") {
            this._startRing();
        } else {
            this._stopRing();
        }
    }

    _startRing() {
        if (this._ringAudio || typeof window === "undefined") {
            return;
        }
        try {
            const Ctx = window.AudioContext || window.webkitAudioContext;
            if (!Ctx) {
                return;
            }
            const ctx = new Ctx();
            // A backgrounded window may start the context suspended; resume so
            // the ring is actually audible while the agent is on another tab.
            if (ctx.state === "suspended" && ctx.resume) {
                ctx.resume();
            }
            const beat = () => {
                const osc = ctx.createOscillator();
                const gain = ctx.createGain();
                osc.type = "sine";
                osc.frequency.value = 480;
                gain.gain.setValueAtTime(0.0001, ctx.currentTime);
                gain.gain.exponentialRampToValueAtTime(0.2, ctx.currentTime + 0.05);
                gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.6);
                osc.connect(gain);
                gain.connect(ctx.destination);
                osc.start();
                osc.stop(ctx.currentTime + 0.65);
            };
            beat();
            this._ringAudio = { ctx, interval: window.setInterval(beat, 1500) };
        } catch (e) {
            // Autoplay blocked or no WebAudio — Twilio's own ring covers it.
        }
    }

    _stopRing() {
        if (!this._ringAudio) {
            return;
        }
        try {
            window.clearInterval(this._ringAudio.interval);
            this._ringAudio.ctx.close();
        } catch (e) {
            // best effort
        }
        this._ringAudio = null;
    }

    _teardown() {
        this._clearRecoveryTimer();
        this._errorRecoveryPending = false;
        try {
            if (this.call) {
                this.call.disconnect();
            }
            if (this.device) {
                this.device.destroy();
            }
        } catch (e) {
            // best-effort cleanup on unmount / role change
        }
    }
}
