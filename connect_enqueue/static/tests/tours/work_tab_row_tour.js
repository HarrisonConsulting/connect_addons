/** @odoo-module **/
/**
 * Where the Work body, the activity bar and the From row sit in one panel. The
 * Python side, which gives the person their rows, is
 * connect_enqueue/tests/test_work_tab_row.py.
 */

import { registry } from "@web/core/registry";
import { registerLoopbackProvider } from "@connect/../tests/helpers/loopback_transport";

registerLoopbackProvider("other_voice");

const PANEL = ".o_root_connect_phone:not(.o_hide):not(.o_collapsed)";
const TABS = `${PANEL} .o_phone_tabs`;
const NO_ROW = `${PANEL}:not(:has(.o_phone_line_selector))`;
const ONE_LINE_HEIGHT = 526;
const TWO_LINE_HEIGHT = 612;

function assertHeight(expected) {
    const { height } = document.querySelector(".o_root_connect_phone").getBoundingClientRect();
    if (height !== expected) {
        throw new Error(`The panel is ${height}px high, not ${expected}px.`);
    }
}

function tab(label) {
    return {
        content: `Go to ${label}`,
        trigger: `${TABS} button[aria-label='${label}']`,
        run: "click",
    };
}

function openOnWork(height) {
    return [
        {
            content: "Open the panel",
            trigger: ".connect-tray .toggle-phone",
            run: "click",
        },
        {
            content: "It opens on Work, with the activity bar under the header",
            trigger: `${PANEL}:has(button[aria-label='Work Console'].active) .o_header_phone + .o_connect_activity_toggle`,
        },
        {
            content: "The Work body comes straight after the tabs, and there is no row",
            trigger: `${NO_ROW} .o_phone_tabs + .o_body_phone .o_connect_work_console`,
            run: () => assertHeight(height),
        },
    ];
}

registry.category("web_tour.tours").add("connect_enqueue_work_tab_one_line_tour", {
    url: "/odoo",
    steps: () => [
        ...openOnWork(ONE_LINE_HEIGHT),
        tab("Keypad"),
        {
            content: "The keypad has the same height, and still no row",
            trigger: `${NO_ROW} .o_keypad`,
            run: () => assertHeight(ONE_LINE_HEIGHT),
        },
    ],
});

registry.category("web_tour.tours").add("connect_enqueue_work_tab_two_lines_tour", {
    url: "/odoo",
    steps: () => [
        ...openOnWork(TWO_LINE_HEIGHT),
        tab("Keypad"),
        {
            content: "The keypad has the row straight after the tabs",
            trigger: `${TABS} + .o_phone_line_selector`,
            run: () => assertHeight(TWO_LINE_HEIGHT),
        },
        tab("Audio Settings"),
        {
            content: "Audio Settings has no row",
            trigger: `${NO_ROW} .o_audio_settings:not(.o_hide)`,
        },
        tab("Work Console"),
        {
            content: "Work has no row",
            trigger: `${NO_ROW} .o_phone_tabs + .o_body_phone .o_connect_work_console`,
            run: () => assertHeight(TWO_LINE_HEIGHT),
        },
        tab("Keypad"),
        {
            content: "The row comes back on the keypad",
            trigger: `${TABS} + .o_phone_line_selector`,
        },
    ],
});
