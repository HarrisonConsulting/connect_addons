/** @odoo-module **/
import { registry } from "@web/core/registry";

// Walks the set-up wizard up to the verification text, which it never sends.
function checkStep(step, mustInclude) {
    return {
        trigger: `.o_textable_step_${step}`,
        run() {
            const visible = [...document.querySelectorAll(".o_textable_step")]
                .filter((node) => node.getClientRects().length);
            if (visible.length !== 1 || !visible[0].classList.contains(`o_textable_step_${step}`)) {
                throw new Error("Exactly one step must be visible");
            }
            const progress = document.querySelector(".o_field_widget[name='step']");
            if (!progress || !progress.textContent.includes("Install in Textable")) {
                throw new Error("The step progress must stay visible");
            }
            for (const text of mustInclude || []) {
                if (!visible[0].textContent.includes(text)) {
                    throw new Error(`Step ${step} must say: ${text}`);
                }
            }
        },
    };
}
const click = (name) => ({ trigger: `.modal button[name='${name}']:not(:disabled)`, run: "click" });

registry.category("web_tour.tours").add("textable_onboarding_setup", {
    steps: () => [
        checkStep(1, ["Which number are you setting up?"]),
        { trigger: ".o_field_widget[name='number_id'] input", run: "edit Tour sender" },
        { trigger: ".o-autocomplete--dropdown-item:contains('Tour sender')", run: "click" },
        { trigger: ".o_field_widget[name='intended_account']:contains('synthetic-user')" },
        click("action_continue"),
        checkStep(2, ["Where should Textable send your texts?"]),
        {
            trigger: ".o_field_widget[name='relay_origin'] input[type='radio']:checked",
            run() {
                const options = document.querySelector(".o_field_widget[name='relay_origin']");
                if (!options.textContent.includes("odoo.example.com")) {
                    throw new Error("The database address must be offered");
                }
                if (document.querySelector(".o_field_widget[name='relay_origin'] input[type='text']")) {
                    throw new Error("The address must not be typed");
                }
            },
        },
        click("action_continue"),
        checkStep(3, ["done by hand in Textable"]),
        click("action_issue_relay"),
        {
            trigger: ".o_textable_install .o_field_widget[name='relay_url']:contains('/textable/webhook/relay/')",
            run() {
                const list = document.querySelector(".o_textable_install");
                if (list.querySelectorAll(":scope > li").length !== 4) {
                    throw new Error("The install must be four numbered steps");
                }
                for (const text of ["Integrations", "Message Relay", "synthetic-user",
                                    "https://odoo.example.com/textable/webhook/relay/"]) {
                    if (!list.textContent.includes(text)) {
                        throw new Error("The install must name: " + text);
                    }
                }
                if (!list.querySelector(".o_field_widget[name='relay_url'] .o_clipboard_button")) {
                    throw new Error("The relay URL needs a copy button");
                }
            },
        },
        click("action_continue"),
        checkStep(4, ["Check that texts reach Odoo"]),
        { trigger: ".modal button[name='action_verify_relay']" },
        { trigger: ".o_field_widget[name='test_recipient'] input" },
        click("action_back"),
        checkStep(3, ["already has a relay URL"]),
        {
            trigger: ".modal button[name='action_issue_relay']:contains('Replace relay URL')",
            run() {
                if (document.querySelector(".o_textable_install")?.getClientRects().length) {
                    throw new Error("The relay URL is shown only once");
                }
            },
        },
    ],
});
