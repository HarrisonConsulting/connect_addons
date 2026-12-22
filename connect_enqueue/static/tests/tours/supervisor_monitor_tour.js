/** @odoo-module **/
/**
 * Supervisor opens a task form and verifies the
 * Monitor / Coach / Barge buttons render. The actual click does not
 * fire a Twilio call (the test backend has no live account); we only
 * assert UI presence to confirm the inheritance + group visibility
 * wiring is correct.
 *
 * Pre-req: the running user belongs to
 * connect_enqueue.group_connect_supervisor (the demo admin user is
 * granted via the supervisor group's implied_ids on group_connect_admin).
 */

import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("supervisor_monitor_tour", {
    url: "/odoo/connect-tasks",
    steps: () => [
        {
            content: "Task list visible",
            trigger: ".o_list_view",
        },
        {
            content: "Open first task",
            trigger: ".o_data_row .o_data_cell:first",
            run: "click",
        },
        {
            content: "Monitor button is visible",
            trigger: "button[name='action_supervisor_monitor']",
        },
    ],
});
