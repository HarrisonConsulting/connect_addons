/** @odoo-module **/
/**
 * One call from the keypad and one from a click, on a line that rings the person's
 * own phone. The carrier is fake and the Python side is tests/test_line_tour.py.
 */
import { registry } from "@web/core/registry";
import { rpc } from "@web/core/network/rpc";
// The Twilio line's transport, in this bundle, never leaves the browser.
import "@connect/../tests/helpers/loopback_transport";

const NUMBER = "+12025550102";
const PANEL = ".o_root_connect_phone:not(.o_hide):not(.o_collapsed)";
const ROW = `${PANEL} .o_phone_line_selector`;
// A line's chip is a radio button whose aria-label starts with the line's name.
const chip = (line, state = "") => `.o_phone_line_selector button[role='radio']${state}[aria-label^='${line}']`;
const chosen = (line) => `${PANEL} ${chip(line, "[aria-checked='true']")}`;
const option = (line) => `${PANEL} ${chip(line)}`;
const SAID = `${PANEL} .o_call_state_text`;

const step = (name) => rpc("/web/dataset/call_kw/connect.user/apidaze_tour_step", {
    model: "connect.user", method: "apidaze_tour_step", args: [name], kwargs: {},
});

/** Ask the server for STEP until it is ready, then give the panel what it published. */
const server = (name) => ({
    content: `The server: ${name}`,
    trigger: PANEL,
    async run() {
        for (let tries = 0; tries < 100; tries++) {
            const { ready, told } = await step(name);
            for (const message of told) {
                window.connectBus.trigger("busPhoneCallState", message);
            }
            if (ready) {
                return;
            }
            await new Promise((resolve) => setTimeout(resolve, 100));
        }
        throw new Error(`The server never got to ${name}.`);
    },
});

const endCall = () => ({
    content: "End the call",
    trigger: `${PANEL} .o_dial_panel_position button[aria-label='End Call']`,
    run: "click",
});

registry.category("web_tour.tours").add("connect_apidaze_bridge_call_tour", {
    url: "/odoo",
    steps: () => [
        { content: "Open the panel", trigger: ".connect-tray .toggle-phone", run: "click" },
        { content: "Go to the keypad", trigger: `${PANEL} .o_phone_tabs button[aria-label='Keypad']`, run: "click" },
        {
            content: "Two lines, by name, the Twilio one first and in this browser",
            trigger: chosen("Desk"),
        },
        { content: "It uses the microphone", trigger: `${ROW} .o_phone_line_how:contains(microphone)` },
        { content: "Choose the plan", trigger: option("Tour plan"), run: "click" },
        {
            content: "It says it rings the person's phone first, and shows no number",
            trigger: `${ROW} .o_phone_line_how:contains(Rings your phone first)`,
        },
        { content: "It shows the caller ID", trigger: `${ROW} .o_phone_line_caller_id_value:contains(+12025550101)` },
        { content: "The line has signed in", trigger: `${chosen("Tour plan")}[aria-label$='ready']` },
        {
            content: "Type the number",
            trigger: `${PANEL} .o_phone_number_input`,
            async run() {
                this.anchor.value = NUMBER;
                this.anchor.dispatchEvent(new Event("input", { bubbles: true }));
                // The panel searches for suggestions after its own 400ms debounce.
                await new Promise((resolve) => setTimeout(resolve, 500));
            },
        },
        { content: "Call", trigger: `${PANEL} .o_dial_panel_position button[aria-label='Call']:not(.o_hide)`, run: "click" },
        { content: "The person's phone is called", trigger: `${SAID}:contains(Calling your phone)` },
        server("first_call"),
        server("answer"),
        { content: "They picked up", trigger: `${SAID}:contains(You picked up, connecting)` },
        server("look"),
        { content: "Nothing claims the far end answered", trigger: `${SAID}:contains(Connected from your phone)` },
        {
            content: "The timer says what it counts, and the controls say where they are",
            trigger: `${PANEL} .o_call_state:contains(since you picked up):contains(Mute and keypad are on your phone)`,
        },
        {
            content: "No mute or keypad here, and the row is read-only on this line",
            trigger: `${PANEL}:not(:has(button[aria-label='Mute Microphone'])):not(:has(button[aria-label='DTMF'])) ${chip("Tour plan", "[aria-checked='true']")}:disabled`,
        },
        endCall(),
        { content: "It ended, in words", trigger: `${SAID}:contains(Call ended)` },
        server("closed"),
        { content: "The row comes back on the same line", trigger: `${chosen("Tour plan")}:enabled` },
        {
            content: "A click on a phone field goes through the panel on this line",
            trigger: ROW,
            run() {
                if (!window.connectBus.clickToCallLocal) {
                    throw new Error("A click on a bridge line must go through the panel.");
                }
                window.connectBus.trigger("busPhoneMakeCall", { phone: NUMBER });
            },
        },
        { content: "The person's phone is called again", trigger: `${SAID}:contains(Calling your phone)` },
        server("second_call"),
        endCall(),
        server("fenced"),
        {
            content: "Nothing names that call yet, so the person is told their phone may still ring",
            trigger: `${SAID}:contains(Your phone may ring until it times out. Answering will not connect.)`,
        },
    ],
});
