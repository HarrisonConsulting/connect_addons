/** @odoo-module **/

import { Component, useState, onWillStart, onWillUnmount } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";
import { rpc } from "@web/core/network/rpc";

export class WorkConsole extends Component {
    static template = "connect_enqueue.WorkConsole";
    static props = {};

    setup() {
        this.notification = useService("notification");
        this.bus = useService("bus_service");
        // Optional: the webclient "action" service exists in the backend
        // bundle but not on portal/frontend pages. Read it directly (rather
        // than useService, which throws when absent) so this component mounts
        // in both contexts. Opening a backend record is a no-op on the portal.
        this.action = this.env.services.action || null;
        this.state = useState({
            agent_id: null,
            items: [],
            counts: {},
            loading: true,
        });
        this._busHandler = this._onReservationChanged.bind(this);
        this._busSubscribed = false;
        this._dateFormatter = new Intl.DateTimeFormat(undefined, {
            dateStyle: "medium",
            timeStyle: "short",
        });

        onWillStart(async () => {
            await this._loadState();
            this.state.loading = false;
            this._subscribeBus();
        });

        onWillUnmount(() => {
            this._unsubscribeBus();
        });
    }

    get countEntries() {
        return Object.entries(this.state.counts || {});
    }

    get hasItems() {
        return this.state.items.length > 0;
    }

    formatDate(value) {
        if (!value) {
            return "";
        }
        try {
            return this._dateFormatter.format(new Date(value));
        } catch (e) {
            return value;
        }
    }

    async _loadState() {
        try {
            const result = await rpc("/connect_enqueue/work/console_state", {});
            this.state.agent_id = result.agent_id || null;
            this.state.items = Array.isArray(result.items) ? result.items : [];
            this.state.counts = result.counts || {};
        } catch (e) {
            this.state.items = [];
            this.state.counts = {};
        }
    }

    _subscribeBus() {
        if (this._busSubscribed || !this.state.agent_id) {
            return;
        }
        this.bus.addChannel(`connect_agent_${this.state.agent_id}`);
        this.bus.subscribe("reservation_changed", this._busHandler);
        this._busSubscribed = true;
    }

    _unsubscribeBus() {
        if (!this._busSubscribed) {
            return;
        }
        this.bus.unsubscribe("reservation_changed", this._busHandler);
        this._busSubscribed = false;
    }

    _recomputeCounts() {
        const counts = {};
        for (const item of this.state.items) {
            const key =
                item.channel_label || item.channel || item.provider_key || "Work";
            counts[key] = (counts[key] || 0) + 1;
        }
        this.state.counts = counts;
    }

    _onReservationChanged(payload) {
        if (!payload || !payload.reservation_id) {
            return;
        }
        const withoutCurrent = this.state.items.filter(
            (item) => item.reservation_id !== payload.reservation_id
        );
        if (payload.state === "closed") {
            this.state.items = withoutCurrent;
            this._recomputeCounts();
            return;
        }
        this.state.items = [payload, ...withoutCurrent];
        this._recomputeCounts();
    }

    async onActionClick(item, actionName) {
        try {
            const result = await rpc("/connect_enqueue/work/action", {
                task_id: item.task_id,
                action: actionName,
            });
            if (!result || !result.success) {
                this.notification.add(
                    (result && result.error) || "Work action failed",
                    { type: "danger" }
                );
                return;
            }
            if (actionName !== "mark_read") {
                this.state.items = this.state.items.filter(
                    (entry) => entry.task_id !== item.task_id
                );
                this._recomputeCounts();
            }
        } catch (e) {
            this.notification.add("Work action failed", { type: "danger" });
        }
    }

    async onOpenClick(item) {
        const target = item.open_target;
        if (!target || target.type !== "odoo_record") {
            return;
        }
        if (!this.action) {
            // Portal context: no backend action service / no backend forms.
            return;
        }
        await this.action.doAction({
            type: "ir.actions.act_window",
            res_model: target.res_model,
            res_id: target.res_id,
            views: [[false, "form"]],
            target: "current",
        });
    }
}
