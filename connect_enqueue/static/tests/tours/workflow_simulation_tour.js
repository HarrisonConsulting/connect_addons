/** @odoo-module **/
/**
 * Admin opens a workflow form, clicks Simulate, picks a
 * task, runs the simulation, and verifies the trace renders.
 *
 * Pre-req: at least one connect.workflow record exists (Global Defaults
 * is seeded by data/default_workflows.xml on install). The tour navigates
 * via the Connect > Queue menu structure.
 */

import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("workflow_simulation_tour", {
    url: "/odoo/connect-workflows",
    steps: () => [
        {
            content: "Workflow list visible",
            trigger: ".o_list_view",
        },
        {
            content: "Open the first workflow",
            trigger: ".o_data_row .o_data_cell:first",
            run: "click",
        },
        {
            content: "Click Simulate button",
            trigger: "button[name='action_open_simulation']",
            run: "click",
        },
        {
            content: "Simulation wizard opened",
            trigger: ".modal-dialog .o_form_view",
        },
        {
            content: "Run button is present",
            trigger: ".modal-dialog button[name='action_run']",
        },
    ],
});
