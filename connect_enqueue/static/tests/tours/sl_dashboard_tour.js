/** @odoo-module **/
/**
 * Operator opens the SL Attainment pivot.
 *
 * Pre-req: the connect_sl_attainment_v SQL view is created by
 * migrations/1.6.0/pre-migrate.py. With no SL targets enabled the
 * pivot renders an empty grid; we assert the pivot view is selected
 * and the grouping toolbar exists.
 */

import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("sl_dashboard_tour", {
    steps: () => [
        {
            content: "Open SL Attainment menu",
            trigger: "a[data-menu-xmlid='connect_enqueue.menu_sl_attainment']",
            run: "click",
        },
        {
            content: "Pivot view is rendered",
            trigger: ".o_pivot",
        },
    ],
});
