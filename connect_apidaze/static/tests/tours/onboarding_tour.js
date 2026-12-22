/** @odoo-module **/
import { registry } from "@web/core/registry";

// Every phone service answer behind these tours comes from the fake. No call is placed.
function showing(selector, words) {
    return {
        trigger: `.modal ${selector}`,
        run() {
            const visible = [...document.querySelectorAll(".o_apidaze_step, .o_apidaze_person_step")]
                .filter((node) => node.getClientRects().length);
            if (visible.length !== 1 || !visible[0].matches(selector)) {
                throw new Error("Exactly one step must be visible: " + selector);
            }
            for (const part of words) {
                if (!visible[0].textContent.includes(part)) {
                    throw new Error(`Expected "${part}" on ${selector}`);
                }
            }
        },
    };
}
const click = (name) => ({ trigger: `.modal button[name='${name}']:not([disabled])`, run: "click" });
const openFromSettings = (buttonClass) => [
    { trigger: ".settings_tab .tab[data-key='connect']", run: "click" },
    { trigger: `button.${buttonClass}`, run: "click" },
];
const pick = (name, text) => [
    { trigger: `.modal .o_field_widget[name='${name}'] input`, run: `edit ${text}` },
    { trigger: `.modal .o_field_widget[name='${name}'] .o-autocomplete--dropdown-item:contains('${text}')`, run: "click" },
];
// Step 1 and step 2 of Set up calling, the same on every run.
const accountAndLine = () => [
    ...openFromSettings("o_apidaze_company_deck"),
    showing(".o_apidaze_step_1", ["comes from your phone service provider", "Only you or your provider type these", "Harrison Consulting staff never do"]),
    { trigger: ".modal .o_field_widget[name='plan_name'] input", run: "edit Tour plan" },
    { trigger: ".modal .o_field_widget[name='entered_by'] .o_select_menu input", run: "click" },
    { trigger: ".o_select_menu_item:contains('Someone at our company')", run: "click" },
    { trigger: ".modal .o_field_widget[name='api_key_input'] input[type='password']", run: "edit synthetic-tour-key" },
    { trigger: ".modal .o_field_widget[name='secret_input'] input[type='password']", run: "edit synthetic-tour-secret" },
    click("action_continue"),
    // The account is checked at once. The fake sends calls elsewhere, so Connect asks before changing that.
    { trigger: ".modal .o_field_widget[name='sms_shown']:contains('texts.invalid')" },
    {
        trigger: ".modal .o_field_widget[name='script_shown']:contains('[hidden]')",
        run() {
            const modal = document.querySelector(".modal");
            if (modal.textContent.includes("synthetic-tour-secret")) {
                throw new Error("The secret came back to the screen");
            }
            if (document.querySelector("button[name='action_connect_script']")?.getClientRects().length) {
                throw new Error("Connect must wait for the box");
            }
        },
    },
    { trigger: ".modal .o_field_widget[name='confirm_replace'] input", run: "click" },
    click("action_connect_script"),
    { trigger: ".o_notification:contains('shown only this once')" },
    { trigger: ".modal .o_field_widget[name='summary']:contains('calls come to this database')" },
    click("action_continue"),
    showing(".o_apidaze_step_2", ["Choose the number people see when you call"]),
    ...pick("caller_number_id", "+12025550199"),
    click("action_continue"),
];

const SIP = "tour5073@sip.connect.invalid";
// Step 3 of Set up calling: your SIP phone. It is typed, and Continue adds it without approving it.
const sipPhone = () => [
    showing(".o_apidaze_step_3", ["Connect rings your SIP phone first"]),
    { trigger: ".modal .o_field_widget[name='sip_address'] input", run: `edit ${SIP}` },
    click("action_continue"),
    { trigger: ".modal .o_field_widget[name='summary']:contains('Calls ring tour5073@sip.connect.invalid first')" },
];

// The last step turns calling on and approves the SIP phone.
registry.category("web_tour.tours").add("apidaze_company_deck", {
    steps: () => [
        ...accountAndLine(),
        ...sipPhone(),
        showing(".o_apidaze_step_4", ["lets people with a line"]),
        click("action_finish"),
        { trigger: ".modal .o_field_widget[name='summary']:contains('Calling is on')" },
    ],
});

registry.category("web_tour.tours").add("apidaze_person_deck", {
    steps: () => [
        ...openFromSettings("o_apidaze_person_deck"),
        showing(".o_apidaze_person_step_1", ["stays as it is"]),
        ...pick("user_id", "Tour Person"),
        click("action_continue"),
        showing(".o_apidaze_person_step_2", ["your provider has to assign it"]),
        ...pick("caller_number_id", "+12025550199"),
        click("action_continue"),
        showing(".o_apidaze_person_step_3", ["Connect rings their SIP phone first"]),
            { trigger: ".modal .o_field_widget[name='sip_address'] input", run: `edit ${SIP}` },
        click("action_continue"),
        { trigger: ".modal .o_field_widget[name='summary']:contains('Rings tour5073@sip.connect.invalid first')" },
        showing(".o_apidaze_person_step_4", ["Their SIP phone is set"]),
        click("action_finish"),
        { trigger: ".modal .o_field_widget[name='summary']:contains('is added')" },
        {
            trigger: ".modal .o_apidaze_person_step_4",
            run() {
                if (document.querySelector(".modal").textContent.includes("5550199")) {
                    throw new Error("The whole caller ID came back to the notes");
                }
            },
        },
        // The person is told how to try the line, and nothing has called yet.
        click("action_check_first_call"),
        {
            trigger: ".modal .o_field_widget[name='try_result']:contains('No call has reached Connect yet')",
            run() {
                if (/\d{5,}/.test(document.querySelector(".modal").textContent)) {
                    throw new Error("A whole number reached the screen");
                }
            },
        },
        click("action_open_outbound_switch"),
        { trigger: ".modal .o_field_widget[name='preview']:contains('Calls out today')" },
    ],
});
