/** @odoo-module **/
import { Component, useState, onWillUnmount } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { PortalSoftphone } from "../console/softphone";

/**
 * Floating dialer.
 *
 * The always-present, compact CTI widget injected on every frontend page for a
 * portal agent. It is pure chrome around a mirror-mode {@link PortalSoftphone}:
 * a collapsible pill that shows live phone status and auto-expands on an
 * incoming call, plus a button to open the full console.
 *
 * The call host is the console (a pop-out window on desktop, the in-tab console
 * on mobile). This widget never owns a Twilio Device; it mirrors
 * the host and relays the agent's button presses over the shared CtiBus that
 * the embedded softphone manages. Opening the console is what brings a host
 * online when none exists yet.
 */
const CONSOLE_URL = "/connect-portal/console";
const POPOUT_NAME = "connect_portal_console";

export class FloatingDialer extends Component {
    static template = "connect_portal.floating_dialer";
    static components = { PortalSoftphone };
    static props = {};

    setup() {
        this.state = useState({
            collapsed: true,
            status: "no_host",
            caller: "",
        });
        this._origTitle = null;
        this._titleFlash = null;
        onWillUnmount(() => this._stopTitleFlash());
    }

    get isMobile() {
        // Feature/size test, not UA sniffing: a coarse pointer or a narrow
        // viewport means no reliable pop-out window. The window.open null-return
        // in openConsole() is the final fallback if this guesses wrong.
        return (window.matchMedia && window.matchMedia("(pointer: coarse)").matches)
            || window.innerWidth < 768;
    }

    get ringing() {
        return this.state.status === "ringing";
    }

    /** No call host is online, so the agent cannot receive calls yet. */
    get noHost() {
        return ["no_host", "offline", "error"].includes(this.state.status);
    }

    get statusDotClass() {
        return "o_cp_float_dot_" + (this.state.status || "no_host");
    }

    /** Short status text shown on the pill — status must not be color-only. */
    get pillLabel() {
        return {
            loading: "Connecting…",
            ready: "Ready",
            ringing: "Incoming call",
            incall: "On call",
            offline: "Phone offline",
            error: "Phone error",
            no_host: "Phone off",
        }[this.state.status] || "Phone";
    }

    get ariaLabel() {
        const verb = this.state.collapsed ? "Open" : "Collapse";
        return `${verb} agent phone — ${this.pillLabel}`;
    }

    /** Caller announcement for the persistent live region. */
    get announce() {
        if (this.state.status === "ringing") {
            return this.state.caller
                ? `Incoming call from ${this.state.caller}`
                : "Incoming call";
        }
        return "";
    }

    /** One-way status from the embedded softphone; drives the pill. */
    onStatus({ status, caller }) {
        const wasRinging = this.state.status === "ringing";
        this.state.status = status;
        this.state.caller = caller || "";
        if (status === "ringing" && !wasRinging) {
            this.state.collapsed = false; // pull attention on an incoming call
            this._startTitleFlash();      // and flash the tab the agent is viewing
        } else if (status !== "ringing") {
            this._stopTitleFlash();
        }
    }

    toggle() {
        this.state.collapsed = !this.state.collapsed;
    }

    openConsole() {
        if (this.isMobile) {
            this._navigateSameTab(); // no reliable popup on mobile
            return;
        }
        // Focus the existing named pop-out WITHOUT navigating it (empty URL).
        // window.open("", name) returns the live same-origin window if it
        // exists (no reload), else a fresh about:blank window we then load the
        // console into. This never reloads a live console — which would tear
        // down its Twilio Device and drop an in-progress call.
        // `features` are ignored when the named window already exists (we just
        // get it back, unnavigated); they size the window when it's freshly
        // created here.
        const features =
            "width=420,height=760,menubar=no,toolbar=no,location=no,status=no,resizable=yes";
        let win;
        try {
            win = window.open("", POPOUT_NAME, features);
        } catch (e) {
            win = null;
        }
        if (!win) {
            this._navigateSameTab(); // popup blocked
            return;
        }
        let href = "";
        try {
            href = win.location.href;
        } catch (e) {
            href = ""; // cross-origin (unexpected) → treat as fresh, load console
        }
        if (href === "about:blank" || !href.includes("/connect-portal/console")) {
            win.location.href = CONSOLE_URL + "?window=1"; // fresh window → open console
        }
        win.focus();
    }

    _navigateSameTab() {
        // Last resort (mobile, or pop-up blocked on desktop): replacing the
        // current page can lose unsaved work, so confirm on desktop first (L3).
        if (!this.isMobile
            && typeof window.confirm === "function"
            && !window.confirm(
                "Pop-ups are blocked, so the phone console will open in this tab. "
                + "Any unsaved work on this page may be lost. Continue?")) {
            return;
        }
        window.location.href = CONSOLE_URL;
    }

    // --- tab-title flash so a backgrounded agent notices a ringing call ---
    _startTitleFlash() {
        if (this._titleFlash || typeof document === "undefined") {
            return;
        }
        this._origTitle = document.title;
        let on = false;
        const tick = () => {
            on = !on;
            document.title = on ? "📞 Incoming call" : this._origTitle;
        };
        tick();
        this._titleFlash = window.setInterval(tick, 1000);
    }

    _stopTitleFlash() {
        if (this._titleFlash) {
            window.clearInterval(this._titleFlash);
            this._titleFlash = null;
        }
        if (this._origTitle !== null && typeof document !== "undefined") {
            document.title = this._origTitle;
            this._origTitle = null;
        }
    }
}

registry
    .category("public_components")
    .add("connect_portal.floating_dialer", FloatingDialer);
