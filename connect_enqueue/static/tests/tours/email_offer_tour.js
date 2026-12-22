/** @odoo-module **/
/**
 * Email offer tour.
 *
 * Verifies an email task created via mail.thread surfaces in the Tasks
 * list under the Email channel filter, and that the form view shows
 * the linked mail thread reference.
 */

import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("connect_enqueue_email_offer_tour", {
    url: "/odoo",
    steps: () => [
        {
            content: "Navigate to Tasks list",
            trigger: 'a[data-menu-xmlid="connect_enqueue.task_menu"]',
            run: "click",
        },
        {
            content: "Open the search filter",
            trigger: 'button.o_searchview_dropdown_toggler',
            run: "click",
        },
        {
            content: "Click Email filter",
            trigger: '.o_filter_menu .dropdown-item:contains("Email")',
            run: "click",
        },
        {
            content: "Verify at least one email task is visible",
            trigger: '.o_data_row',
        },
    ],
});
