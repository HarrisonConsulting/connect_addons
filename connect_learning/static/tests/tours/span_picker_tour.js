/** @odoo-module **/
import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("connect_learning_span_picker_tour", {
    steps: () => [
        {
            content: "Select the first word of the number",
            trigger: ".o_connect_span_word:contains(banana)",
            run: "click",
        },
        {
            content: "Extend the selection",
            trigger: ".o_connect_span_word:contains(split)",
            run: "click",
        },
        {
            content: "Mask it",
            trigger: ".o_connect_span_add:enabled",
            run: "click",
        },
        {
            content: "The selection is masked",
            trigger: ".o_connect_span_word.o_label",
        },
    ],
});
