/** @odoo-module **/
/**
 * The caller card on a ring and the chip on a waiting call, with one line and with
 * two. The Python side, which gives the person their rows and marks the callers, is
 * connect_caller_intel/tests/test_phone_composition.py.
 */

import { registry } from "@web/core/registry";
import {
    LoopbackCall,
    registerLoopbackProvider,
} from "@connect/../tests/helpers/loopback_transport";

registerLoopbackProvider("other_voice");

const PANEL = ".o_root_connect_phone:not(.o_hide):not(.o_collapsed)";

function ring(from, sid) {
    window.connectCallerIntelLoopback._emit(
        "incoming",
        new LoopbackCall({ From: from, CallSid: "CA" + sid.repeat(32) })
    );
}

function steps(rowStep) {
    return [
        {
            content: "Open the panel",
            trigger: ".connect-tray .toggle-phone",
            run: "click",
        },
        {
            content: "Go to the keypad",
            trigger: `${PANEL} .o_phone_tabs button[aria-label='Keypad']`,
            run: "click",
        },
        rowStep,
        {
            content: "A caller rings",
            trigger: `${PANEL} .o_keypad`,
            run: () => ring("+14155550199", "1"),
        },
        {
            content: "The ring shows the caller card",
            trigger: `${PANEL} .o_caller_intel_card[data-verdict='likely_spam']`,
        },
        {
            content: "Take the call",
            trigger: `${PANEL} button[aria-label='Take call']`,
            run: "click",
        },
        {
            content: "The card stays in the call, and a second caller rings",
            trigger: `${PANEL} .o_caller_intel_card[data-verdict='likely_spam']`,
            run: () => ring("+14155550198", "2"),
        },
        {
            content: "The waiting call shows the chip beside its caller",
            trigger: `${PANEL} .call-waiting-caller + .o_caller_intel_chip[data-verdict='likely_spam']`,
        },
        rowStep,
        {
            content: "Turn the waiting call away",
            trigger: `${PANEL} .o_call_waiting_panel button[title='Reject waiting call']`,
            run: "click",
        },
        {
            content: "End the call",
            trigger: `${PANEL}:not(:has(.o_call_waiting_panel)) button[aria-label='End Call']`,
            run: "click",
        },
    ];
}

registry.category("web_tour.tours").add("connect_caller_intel_one_line_tour", {
    url: "/odoo",
    steps: () =>
        steps({
            content: "There is no From row",
            trigger: `${PANEL}:not(:has(.o_phone_line_selector))`,
        }),
});

registry.category("web_tour.tours").add("connect_caller_intel_two_lines_tour", {
    url: "/odoo",
    steps: () =>
        steps({
            content: "There is a From row with both lines",
            trigger: `${PANEL} .o_phone_line_selector:has(.o_phone_line_chip:contains(Desk)):has(.o_phone_line_chip:contains(Sales plan))`,
        }),
});
