/** @odoo-module **/
/**
 * Tour tests for the softphone activity widget.
 *
 * Three tours:
 *   - agent_activity_change_tour: pick Lunch (no reason) — verify the name, the
 *     inferred glyph, and the systray badge that shares the same state all
 *     follow the transition.
 *   - agent_reason_picker_tour: pick a status that requires a reason — verify
 *     the picker intercepts the transition and the reason completes it.
 *   - agent_acw_extend_tour: in ACW, click Extend; countdown still showing.
 *
 * The widget renders inside the softphone Phone component (patched via
 * connect_enqueue/static/src/components/phone/phone/phone.js), which mounts
 * globally but starts hidden — so every tour opens the panel first, straight
 * off connect's own bus rather than through the tray button, whose click means
 * "reconnect" whenever the transport is unhappy. Selectors target stable
 * data-activity-id attributes the template emits.
 */

import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("agent_activity_change_tour", {
    url: "/odoo",
    steps: () => [
        {
            content: "Open the softphone — the widget lives inside it, and a "
                + "hidden panel is a panel a tour cannot read",
            trigger: ".connect-tray .toggle-phone",
            run: () => window.connectBus.trigger("busPhoneToggleDisplay"),
        },
        {
            content: "Activity widget visible inside the softphone",
            trigger: ".o_connect_activity_toggle",
        },
        {
            content: "Expand activity list",
            trigger: ".o_connect_activity_expand",
            run: "click",
        },
        {
            content: "Click Lunch button",
            trigger: ".o_connect_activity_btn:contains('Lunch')",
            run: "click",
        },
        {
            content: "Lunch is now the current activity",
            trigger: ".o_connect_activity_name:contains('Lunch')",
        },
        {
            content: "It draws the glyph inferred from its name",
            trigger: ".o_connect_activity_toggle .o_connect_activity_icon.fa-cutlery",
        },
        {
            content: "The systray badge carries the same glyph",
            trigger: ".connect-tray .connect-tray-badge.has-icon .fa-cutlery",
        },
    ],
});

registry.category("web_tour.tours").add("agent_reason_picker_tour", {
    url: "/odoo",
    steps: () => [
        {
            content: "Open the softphone — the widget lives inside it, and a "
                + "hidden panel is a panel a tour cannot read",
            trigger: ".connect-tray .toggle-phone",
            run: () => window.connectBus.trigger("busPhoneToggleDisplay"),
        },
        {
            content: "Activity widget visible",
            trigger: ".o_connect_activity_toggle",
        },
        {
            content: "Expand activity list",
            trigger: ".o_connect_activity_expand",
            run: "click",
        },
        {
            content: "Click Not Ready — a status that requires a reason",
            trigger: ".o_connect_activity_btn:contains('Not Ready')",
            run: "click",
        },
        {
            content: "Reason picker appears instead of an immediate transition",
            trigger: ".o_connect_activity_reason_picker",
        },
        {
            content: "Pick a reason",
            trigger: ".o_connect_activity_reason_btn",
            run: "click",
        },
        {
            content: "Not Ready is now the current activity",
            trigger: ".o_connect_activity_name:contains('Not Ready')",
        },
    ],
});

registry.category("web_tour.tours").add("agent_acw_extend_tour", {
    url: "/odoo",
    steps: () => [
        {
            content: "Open the softphone — the widget lives inside it, and a "
                + "hidden panel is a panel a tour cannot read",
            trigger: ".connect-tray .toggle-phone",
            run: () => window.connectBus.trigger("busPhoneToggleDisplay"),
        },
        {
            content: "ACW state visible (data-category='busy')",
            trigger: ".o_connect_activity_toggle[data-category='busy']",
        },
        {
            content: "Click Extend +30s",
            trigger: ".o_connect_activity_acw_actions button[data-action='extend-acw']",
            run: "click",
        },
        {
            content: "Countdown still showing after extend",
            trigger: ".o_connect_activity_countdown",
        },
    ],
});
