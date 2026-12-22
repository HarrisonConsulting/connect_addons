/** @odoo-module **/

/*
 * Phase B (1.7.21) — supervisor dashboard live refresh.
 *
 * Custom kanban view registered as `connect_queue_dashboard_kanban`.
 * Extends the standard kanban view and patches its Controller (NOT
 * the Renderer — controllers own data lifecycle). On mount, subscribes
 * to a single bus channel + notification type. On receive, calls
 * `this.model.load()` to refetch the kanban cards.
 *
 * Core precedents:
 *   - Custom kanban view registration:
 *     /mnt/odoo/19.0/enterprise/planning/static/src/views/planning_kanban/planning_kanban.js:8
 *   - bus_service `addChannel` / `subscribe` / `unsubscribe`:
 *     /mnt/odoo/19.0/odoo/addons/bus/static/src/services/bus_service.js:182,215,229
 *   - Refresh-via-bus pattern:
 *     /mnt/odoo/19.0/enterprise/iap_extract/static/src/components/status_header/status.js:44-52
 *   - `this.model.load()` from KanbanController:
 *     /mnt/odoo/19.0/odoo/addons/web/static/src/views/kanban/kanban_controller.js:140
 */

import { kanbanView } from "@web/views/kanban/kanban_view";
import { KanbanController } from "@web/views/kanban/kanban_controller";
import { useService } from "@web/core/utils/hooks";
import { onMounted, onWillUnmount } from "@odoo/owl";
import { registry } from "@web/core/registry";

const CHANNEL = "connect_enqueue.queue_dashboard";
const NOTIFICATION_TYPE = "queue_dashboard_changed";

class QueueDashboardKanbanController extends KanbanController {
    setup() {
        super.setup();
        this.busService = useService("bus_service");
        // Bind once so add/remove use the same function reference —
        // bus_service stores wrappers keyed by callback in a Map
        // (bus_service.js:220), so passing a fresh arrow each time
        // would leak listeners.
        this._onDashboardChanged = () => this.model.load();
        onMounted(() => {
            this.busService.addChannel(CHANNEL);
            this.busService.subscribe(
                NOTIFICATION_TYPE, this._onDashboardChanged);
        });
        onWillUnmount(() => {
            this.busService.unsubscribe(
                NOTIFICATION_TYPE, this._onDashboardChanged);
            // Intentionally do NOT call deleteChannel — other tabs or
            // views (form view drill-down for the same supervisor) may
            // still rely on the channel being subscribed.
        });
    }
}

registry.category("views").add("connect_queue_dashboard_kanban", {
    ...kanbanView,
    Controller: QueueDashboardKanbanController,
});
