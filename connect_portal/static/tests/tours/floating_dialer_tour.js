/** @odoo-module **/
import { registry } from "@web/core/registry";

/**
 * Proves the floating dialer actually mounts and runs on an ordinary frontend
 * page for a portal agent: the pill renders, expanding shows the mirror-mode
 * softphone, and the CtiBus has run (the mirror reports "Console offline"
 * because no host/leader exists on a bare content page). No Twilio needed - a
 * mirror never registers a Device.
 */
registry.category("web_tour.tours").add("connect_portal_floating_dialer", {
    url: "/my",
    steps: () => [
        {
            content: "Floating dialer pill is present on a frontend page",
            trigger: ".o_cp_float_pill",
            run: "click",
        },
        {
            content: "Expanding reveals the mirror-mode softphone",
            trigger: ".o_cp_float_body .o_cp_softphone",
        },
        {
            content: "The mirror ran and sees no host (console offline)",
            trigger: ".o_cp_float_body .o_cp_sp_status:contains(Console offline)",
        },
        {
            content: "The open-console action is available",
            trigger: ".o_cp_float_open",
        },
    ],
});
