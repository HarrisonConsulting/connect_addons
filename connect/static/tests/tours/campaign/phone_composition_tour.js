/** @odoo-module **/
/**
 * The Callouts tab and its body, with one line and with two. The Python side,
 * which gives the person their rows, is
 * connect/tests/campaign/test_phone_composition.py.
 */

import { registry } from "@web/core/registry";
import { registerLoopbackProvider } from "@connect/../tests/helpers/loopback_transport";

registerLoopbackProvider("other_voice");

const PANEL = ".o_root_connect_phone:not(.o_hide):not(.o_collapsed)";
const ROW = `${PANEL} .o_phone_tabs + .o_phone_line_selector`;
const NO_ROW = `${PANEL}:not(:has(.o_phone_line_selector))`;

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
        {
            content: "The keypad is showing",
            trigger: `${PANEL} .o_keypad`,
        },
        rowStep,
        {
            content: "The Callouts tab comes straight after History",
            trigger: `${PANEL} .o_phone_tabs button[title='History'] + button[aria-label='Callouts']`,
            run: "click",
        },
        {
            content: "Its body lists the callout, straight after the History body",
            trigger: `${PANEL} .o_body_phone:has(.o_history_list) + .o_body_phone:not(.o_hide) .o_callouts_list:contains(Composition callout)`,
        },
        rowStep,
    ];
}

registry.category("web_tour.tours").add("connect_campaign_one_line_tour", {
    url: "/odoo",
    steps: () =>
        steps({
            content: "There is no From row",
            trigger: NO_ROW,
        }),
});

registry.category("web_tour.tours").add("connect_campaign_two_lines_tour", {
    url: "/odoo",
    steps: () =>
        steps({
            content: "There is a From row with both lines",
            trigger: `${ROW}:has(.o_phone_line_chip:contains(Desk)):has(.o_phone_line_chip:contains(Sales plan))`,
        }),
});
