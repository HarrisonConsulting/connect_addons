/** @odoo-module **/

/**
 * Cross-context CTI coordination bus.
 *
 * The frontend is multipage website: a full page reload destroys the JS context
 * and any live Twilio Device with it. To keep a phone available as the agent
 * navigates, the live call is hosted in ONE persistent context (a pop-out
 * console window on desktop, the in-tab console on mobile) and every other page
 * runs a thin mirror. This bus is the glue:
 *
 *   - Exactly one *leader* holds the Twilio Device. Leadership is elected with a
 *     single-writer token in localStorage + a heartbeat, so two console windows
 *     never both register a Device (which would fork Twilio call routing).
 *   - The leader broadcasts its state; followers (mirrors) reflect it and relay
 *     commands (answer / reject / hangup / mute / set_presence) back to it.
 *
 * Framework-neutral on purpose (no OWL): the host component and the floating
 * widget both drive it, and it is unit-tested by running two instances in one
 * realm. Timings and the channel/storage/clock are injectable for that reason.
 *
 * Precedent for BroadcastChannel coordination in core: mail RTC
 * (addons/mail/static/src/discuss/call/common/rtc_service.js) and POS customer
 * display (addons/point_of_sale/static/src/customer_display/).
 */

const DEFAULTS = {
    channelName: "connect_portal_cti",
    leaderKey: "connect_portal_cti_leader",
    heartbeatMs: 2000,
    // A leader is considered dead after this long without a heartbeat. Three
    // missed beats keeps re-election from firing on a single GC pause.
    staleMs: 6000,
    // Small delay between claiming the token and confirming we still hold it,
    // which resolves last-writer-wins races between two simultaneous claimers.
    claimConfirmMs: 60,
};

function randomId() {
    if (globalThis.crypto && globalThis.crypto.randomUUID) {
        return globalThis.crypto.randomUUID();
    }
    return `${Date.now()}-${Math.floor(Math.random() * 1e9)}`;
}

export class CtiBus {
    /**
     * @param {Object} opts
     * @param {boolean} [opts.canHost=false] true for the console (the only
     *   context that may become leader and register a Device). The floating
     *   widget passes false: it is always a pure mirror/relay.
     * @param {(state:Object)=>void} [opts.onState] follower hook: leader state arrived.
     * @param {(cmd:string,payload:Object,fromId:string)=>void} [opts.onCommand]
     *   leader hook: a follower asked us to do something.
     * @param {(role:'leader'|'standby'|'follower')=>void} [opts.onRole] role changed.
     * @param {(present:boolean)=>void} [opts.onLeader] whether a live leader
     *   exists anywhere. Lets a mirror fall back to "console offline" when the
     *   leader vanishes - including a crash, which 'bye' would miss.
     * @param {Object} [opts.transport] injectable {channel, storage, now,
     *   setInterval, clearInterval, setTimeout} for tests. Defaults to browser.
     */
    constructor(opts = {}) {
        this.opts = { ...DEFAULTS, ...opts };
        this.canHost = !!opts.canHost;
        this.peerId = randomId();
        this._onState = opts.onState || (() => {});
        this._onCommand = opts.onCommand || (() => {});
        this._onRole = opts.onRole || (() => {});
        this._onLeader = opts.onLeader || (() => {});
        // null (not false) so the first presence check always emits a baseline.
        this._sawLeader = null;

        const t = opts.transport || {};
        this._now = t.now || (() => Date.now());
        this._setInterval = t.setInterval || ((f, ms) => setInterval(f, ms));
        this._clearInterval = t.clearInterval || ((h) => clearInterval(h));
        this._setTimeout = t.setTimeout || ((f, ms) => setTimeout(f, ms));
        this._storage = t.storage || globalThis.localStorage;
        this._makeChannel = t.makeChannel
            || ((name) => (globalThis.BroadcastChannel
                ? new globalThis.BroadcastChannel(name)
                : null));

        this.isLeader = false;
        this._lastState = null;     // last state we sent (leader) or saw (follower)
        this._watchHandle = null;
        this._beatHandle = null;
        this._started = false;
    }

    // --- lifecycle ---------------------------------------------------------
    start() {
        if (this._started) {
            return;
        }
        this._started = true;
        this._channel = this._makeChannel(this.opts.channelName);
        if (this._channel) {
            this._channel.onmessage = (ev) => this._onMessage(ev.data);
        }
        // React fast to a leader appearing/disappearing in another context.
        this._storageListener = (ev) => {
            if (ev && ev.key && ev.key !== this.opts.leaderKey) {
                return;
            }
            if (this.canHost && !this.isLeader) {
                this._tryElect();
            }
        };
        if (globalThis.addEventListener) {
            globalThis.addEventListener("storage", this._storageListener);
        }
        // Periodic: leaders beat, eligible standbys watch for a stale leader.
        this._watchHandle = this._setInterval(
            () => this._tick(), this.opts.heartbeatMs);

        if (this.canHost) {
            this._tryElect();
        } else {
            this._onRole("follower");
        }
        // Ask whoever leads to (re)broadcast so a fresh page syncs immediately.
        this._post({ type: "whois" });
        this._refreshLeaderPresence();
    }

    stop() {
        if (!this._started) {
            return;
        }
        this._started = false;
        if (this._watchHandle) {
            this._clearInterval(this._watchHandle);
            this._watchHandle = null;
        }
        if (this._beatHandle) {
            this._clearInterval(this._beatHandle);
            this._beatHandle = null;
        }
        if (this.isLeader) {
            this._releaseToken();
        }
        this._post({ type: "bye" });
        if (globalThis.removeEventListener && this._storageListener) {
            globalThis.removeEventListener("storage", this._storageListener);
        }
        if (this._channel) {
            this._channel.onmessage = null;
            try {
                this._channel.close();
            } catch (e) {
                // ignore
            }
            this._channel = null;
        }
        this.isLeader = false;
    }

    // --- public API --------------------------------------------------------
    /** Leader: publish current state to all mirrors. No-op if not leader. */
    broadcastState(state) {
        if (!this.isLeader) {
            return;
        }
        this._lastState = state;
        this._post({ type: "state", state });
    }

    /** Follower (or anyone): ask the leader to perform a command. */
    sendCommand(cmd, payload = {}) {
        this._post({ type: "command", cmd, payload });
    }

    /** Last state seen (followers) or sent (leader); null before first sync. */
    get lastState() {
        return this._lastState;
    }

    // --- messaging ---------------------------------------------------------
    _post(msg) {
        if (!this._channel) {
            return;
        }
        try {
            this._channel.postMessage({ ...msg, peerId: this.peerId });
        } catch (e) {
            // A non-cloneable payload should never reach here; be defensive.
        }
    }

    _onMessage(data) {
        if (!data || data.peerId === this.peerId) {
            return; // ignore our own echoes (and BroadcastChannel won't echo)
        }
        switch (data.type) {
            case "state":
                if (!this.isLeader) {
                    this._lastState = data.state;
                    this._onState(data.state);
                    this._refreshLeaderPresence();
                }
                break;
            case "command":
                if (this.isLeader) {
                    this._onCommand(data.cmd, data.payload || {}, data.peerId);
                }
                break;
            case "whois":
                // A newcomer wants the current picture; only the leader answers.
                if (this.isLeader && this._lastState) {
                    this._post({ type: "state", state: this._lastState });
                }
                break;
            case "bye":
                // A peer left. If it was the leader, the heartbeat watcher will
                // notice the stale token and re-elect; nothing to do here.
                break;
            default:
                break;
        }
    }

    // --- election ----------------------------------------------------------
    _readToken() {
        try {
            const raw = this._storage.getItem(this.opts.leaderKey);
            return raw ? JSON.parse(raw) : null;
        } catch (e) {
            return null;
        }
    }

    _writeToken(ts) {
        try {
            this._storage.setItem(
                this.opts.leaderKey,
                JSON.stringify({ peerId: this.peerId, ts }));
        } catch (e) {
            // storage may be full/blocked; election simply won't progress.
        }
    }

    _releaseToken() {
        const tok = this._readToken();
        if (tok && tok.peerId === this.peerId) {
            try {
                this._storage.removeItem(this.opts.leaderKey);
            } catch (e) {
                // ignore
            }
        }
    }

    _isStale(tok) {
        return !tok || (this._now() - tok.ts) > this.opts.staleMs;
    }

    _tryElect() {
        if (!this.canHost || this.isLeader || !this._started) {
            return;
        }
        const tok = this._readToken();
        if (tok && tok.peerId !== this.peerId && !this._isStale(tok)) {
            // A live leader exists elsewhere — stand by and mirror it.
            this._onRole("standby");
            return;
        }
        // Claim, then confirm after a beat to resolve simultaneous claims.
        this._writeToken(this._now());
        this._setTimeout(() => {
            if (!this._started || this.isLeader) {
                return;
            }
            const confirm = this._readToken();
            if (confirm && confirm.peerId === this.peerId) {
                this._becomeLeader();
            } else {
                this._onRole("standby");
            }
        }, this.opts.claimConfirmMs);
    }

    _becomeLeader() {
        this.isLeader = true;
        this._writeToken(this._now());
        if (this._beatHandle) {
            this._clearInterval(this._beatHandle);
        }
        this._beatHandle = this._setInterval(
            () => this._writeToken(this._now()), this.opts.heartbeatMs);
        this._onRole("leader");
        this._refreshLeaderPresence();
        // Re-publish so mirrors that joined while leaderless catch up.
        if (this._lastState) {
            this._post({ type: "state", state: this._lastState });
        }
    }

    /** Fire onLeader(true/false) when a live leader appears or disappears. */
    _refreshLeaderPresence() {
        const present = this.isLeader || !this._isStale(this._readToken());
        if (present !== this._sawLeader) {
            this._sawLeader = present;
            this._onLeader(present);
        }
    }

    _tick() {
        if (!this._started) {
            return;
        }
        if (this.isLeader) {
            const tok = this._readToken();
            if (tok && tok.peerId !== this.peerId && !this._isStale(tok)) {
                // We stalled long enough that another host elected itself and is
                // beating the token. Two live leaders = two Devices, the exact
                // thing election must prevent — step down and let our Device go.
                this._demote();
            } else {
                this._writeToken(this._now());
            }
            this._refreshLeaderPresence();
            return;
        }
        if (this.canHost) {
            const tok = this._readToken();
            if (this._isStale(tok)) {
                this._tryElect();
            }
        }
        this._refreshLeaderPresence();
    }

    /** Step down from leadership (lost the token to a fresher peer). */
    _demote() {
        this.isLeader = false;
        if (this._beatHandle) {
            this._clearInterval(this._beatHandle);
            this._beatHandle = null;
        }
        // Don't clear the token — it belongs to the new leader now.
        this._onRole("standby");
    }
}
