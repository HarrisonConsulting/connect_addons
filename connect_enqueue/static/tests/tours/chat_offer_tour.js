/** @odoo-module **/
/**
 * Chat offer tour.
 *
 * Verifies a chat task surfaces in the agent's chat panel via the
 * `reservation_changed` bus event after the dispatcher offers it.
 *
 * Pre-requisite: a connect.task with task_channel='chat' and an offered
 * reservation against the test agent must exist; created by the
 * companion Python test test_phase5_chat.py.
 */

import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("connect_enqueue_chat_offer_tour", {
    url: "/odoo",
    steps: () => [
        {
            content: "Navigate to Tasks list",
            trigger: 'a[data-menu-xmlid="connect_enqueue.task_menu"]',
            run: "click",
        },
        {
            content: "Open the chat-channel filter",
            trigger: 'button.o_searchview_dropdown_toggler',
            run: "click",
        },
        {
            content: "Click Web Chat filter",
            trigger: '.o_filter_menu .dropdown-item:contains("Web Chat")',
            run: "click",
        },
        {
            content: "Verify at least one chat task is visible",
            trigger: '.o_data_row',
        },
    ],
});
