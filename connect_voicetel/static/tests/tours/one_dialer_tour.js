/** @odoo-module **/
/**
 * The one panel with a VoiceTel line. The VoiceTel sign-in is the server's real
 * answer, and the transport here is a loopback that takes that password, so nothing
 * leaves the browser. The Python side is tests/test_one_dialer.py.
 */
import { registry } from "@web/core/registry";
import { LoopbackTransport } from "@connect/../tests/helpers/loopback_transport";

class SignInLoopback extends LoopbackTransport {
    static hasCredential(tokenData) {
        return !!tokenData.password;
    }
}
registry.category("connect.telephony_transports").add("voicetel", SignInLoopback, { force: true });

const PANEL = ".o_root_connect_phone:not(.o_hide):not(.o_collapsed)";
const ROW = `${PANEL} .o_phone_line_selector`;
const open = [
    { content: "Open the panel", trigger: ".connect-tray .toggle-phone", run: "click" },
    { content: "Go to the keypad", trigger: `${PANEL} .o_phone_tabs button[aria-label='Keypad']`, run: "click" },
    { content: "The keypad is up", trigger: `${PANEL} .o_phone_number_input` },
];
const onlyOnePhone = {
    content: "There is one phone on the page",
    trigger: PANEL,
    run() {
        if (document.querySelectorAll(".o_root_connect_phone").length !== 1) {
            throw new Error("More than one phone panel is mounted.");
        }
    },
};

registry.category("web_tour.tours").add("connect_voicetel_two_lines", {
    url: "/odoo",
    steps: () => [
        ...open,
        onlyOnePhone,
        { content: "Their Twilio line stays first", trigger: `${ROW} .o_phone_line_chip.active:contains(Desk)` },
        { content: "VoiceTel is the other line", trigger: `${ROW} .o_phone_line_chip:contains(VoiceTel)`, run: "click" },
        { content: "The choice is theirs and it holds", trigger: `${ROW} .o_phone_line_chip.active:contains(VoiceTel)` },
    ],
});

registry.category("web_tour.tours").add("connect_voicetel_one_line", {
    url: "/odoo",
    steps: () => [
        ...open,
        onlyOnePhone,
        {
            content: "One line has no From row",
            trigger: `${PANEL} .o_phone_number_input`,
            run() {
                if (document.querySelector(".o_phone_line_selector")) {
                    throw new Error("A person with one line was shown a From row.");
                }
            },
        },
    ],
});

registry.category("web_tour.tours").add("connect_voicetel_click_stays_here", {
    steps: () => [
        ...open,
        {
            content: "The panel takes a click on a phone field",
            trigger: PANEL,
            async run() {
                for (let tries = 0; tries < 100 && !window.connectBus?.clickToCallLocal; tries++) {
                    await new Promise((resolve) => setTimeout(resolve, 50));
                }
                if (!window.connectBus?.clickToCallLocal) {
                    throw new Error("A click on a phone field would not stay in this browser.");
                }
            },
        },
        { content: "Click the number", trigger: ".o_field_phone .o_phone_form_link", run: "click" },
        { content: "The call is up in this panel", trigger: `${PANEL} .o_dial_panel_position button[aria-label='End Call']` },
        { content: "End it", trigger: `${PANEL} .o_dial_panel_position button[aria-label='End Call']`, run: "click" },
        { content: "It ended", trigger: `${PANEL} .o_dial_panel_position button[aria-label='Call']` },
    ],
});

registry.category("web_tour.tours").add("connect_voicetel_no_phone_tel_link", {
    steps: () => [
        { content: "The number is on the form", trigger: ".o_field_phone a[href^='tel:']" },
        {
            content: "With no phone it stays a plain tel link",
            trigger: ".o_field_phone a[href^='tel:']",
            run() {
                if (window.connectBus) {
                    throw new Error("A person with no line has a phone on the page.");
                }
            },
        },
    ],
});
