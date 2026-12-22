/** @odoo-module **/
import { registry } from "@web/core/registry";

// Everything VoiceTel would answer here comes from a stand-in in the Python test.
function showing(selector, words) {
    return {
        trigger: `.modal ${selector}`,
        run() {
            const visible = [...document.querySelectorAll(".o_voicetel_step, .o_voicetel_person_step")]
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
const openTab = { trigger: ".settings_tab .tab[data-key='connect']", run: "click" };

registry.category("web_tour.tours").add("voicetel_settings_block", {
    steps: () => [
        openTab,
        { trigger: "[name='connect_voicetel_key_state'] :contains('An older value from before this screen is in use')" },
        { trigger: "[name='connect_voicetel_api_key_input'] input[type='password']", run: "edit synthetic-tour-key" },
        { trigger: ".o_control_panel button:contains('Save')", run: "click", expectUnloadPage: true },
        { trigger: "[name='connect_voicetel_key_state'] :contains('it is not being used')" },
        {
            trigger: "[name='connect_voicetel_api_key_input'] input[type='password']",
            run() {
                if (this.anchor.value) {
                    throw new Error("The key came back to the screen");
                }
                if (document.body.textContent.includes("synthetic-tour-key")) {
                    throw new Error("The key came back to the screen");
                }
            },
        },
    ],
});

registry.category("web_tour.tours").add("voicetel_company_deck", {
    steps: () => [
        openTab,
        { trigger: "button.o_voicetel_company_deck", run: "click" },
        showing(".o_voicetel_step_1", ["Only someone at your company types these"]),
        click("action_continue"),
        showing(".o_voicetel_step_2", ["It only reads"]),
        click("action_check_connection"),
        { trigger: ".modal .o_field_widget[name='summary'] :contains('VoiceTel accepted your Account SID and API key')" },
        click("action_continue"),
        showing(".o_voicetel_step_3", ["points your numbers at this database"]),
        { trigger: ".modal .o_field_widget[name='confirm_sync'] input", run: "click" },
        click("action_bring_in_account"),
        { trigger: ".modal .o_field_widget[name='summary'] :contains('Your account was brought in')" },
        click("action_continue"),
        showing(".o_voicetel_step_4", []),
        { trigger: ".modal .o_field_widget[name='system_name'] input", run: "edit Tour phones" },
        click("action_continue"),
        showing(".o_voicetel_step_5", ["does not place a call"]),
        click("action_finish"),
        { trigger: ".modal .o_field_widget[name='summary'] :contains('Not checked here')" },
        { trigger: ".modal button:contains('Close')", run: "click" },
    ],
});

registry.category("web_tour.tours").add("voicetel_person_deck", {
    steps: () => [
        openTab,
        { trigger: "button.o_voicetel_person_deck", run: "click" },
        showing(".o_voicetel_person_step_1", ["stays as it is"]),
        { trigger: ".modal .o_field_widget[name='user_id'] input", run: "edit Tour Person" },
        { trigger: ".modal .o_field_widget[name='user_id'] .o-autocomplete--dropdown-item:contains('Tour Person')", run: "click" },
        click("action_continue"),
        showing(".o_voicetel_person_step_2", ["Connect makes the password"]),
        click("action_continue"),
        showing(".o_voicetel_person_step_3", ["number people see"]),
        click("action_continue"),
        showing(".o_voicetel_person_step_4", ["Nothing has been saved yet"]),
        click("action_finish"),
        { trigger: ".modal .o_voicetel_person_step_4:contains('This person is added')" },
        { trigger: ".modal button:contains('Close')", run: "click" },
    ],
});
