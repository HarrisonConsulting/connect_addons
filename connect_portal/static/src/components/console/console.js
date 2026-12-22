/** @odoo-module **/
import { Component, useState, onWillStart } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { rpc } from "@web/core/network/rpc";
import { PortalShell } from "../portal_shell/portal_shell";
import { ActivityToggle } from "@connect_enqueue/core/common/activity/activity";
import { WorkConsole } from "@connect_enqueue/core/common/work_console/work_console";
import { ChatPanel } from "@connect_enqueue/core/common/chat_panel/chat_panel";
import { EmailPanel } from "@connect_enqueue/core/common/email_panel/email_panel";
import { PortalSoftphone } from "./softphone";

/**
 * Portal agent console — presence + work panes, no audio.
 *
 * Mounts the SAME ActivityToggle and WorkConsole components that the backend
 * softphone uses (relocated to connect_enqueue/static/src/core/common and
 * compiled into both bundles). They self-fetch via the existing
 * /connect_enqueue/agent/* and /work/* jsonrpc routes and subscribe to the
 * connect_agent_{id} bus channel — all reused unchanged. This component only
 * provides the portal shell + layout around them.
 */
export class PortalConsole extends Component {
    static template = "connect_portal.console_manager";
    static components = {
        PortalShell, ActivityToggle, WorkConsole, PortalSoftphone,
        ChatPanel, EmailPanel,
    };
    static props = {};

    get navItems() {
        // When opened as a pop-out phone window (?window=1) the console is a
        // focused call host, not a place to navigate from — drop the nav.
        if (this.windowed) {
            return [];
        }
        return [
            { label: "Agent Console", href: "/connect-portal/console", active: true },
            { label: "Voicemail", href: "/connect-portal/voicemail", active: false },
        ];
    }

    setup() {
        this.windowed = new URLSearchParams(window.location.search).get("window") === "1";
        this.state = useState({ userName: "" });
        onWillStart(async () => {
            try {
                const ctx = await rpc("/connect-portal/agent/context", {});
                this.state.userName = ctx.name || "";
            } catch (e) {
                console.error("Console context load failed", e);
            }
        });
    }
}

registry
    .category("public_components")
    .add("connect_portal.console", PortalConsole);
