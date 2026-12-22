/** @odoo-module **/
/**
 * Email agent panel for connect_enqueue.
 *
 * Renders email reservations + provides mark_read / mark_done
 * controls. Inbound mail flows via Odoo's mail.thread infrastructure;
 * the panel is a status display + transition affordance.
 *
 * RPC: jsonrpc to /connect_enqueue/email/{mark_read,mark_done,link_thread}.
 */

import { Component, useState, onWillStart, onWillUnmount } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";
import { rpc } from "@web/core/network/rpc";

export class EmailPanel extends Component {
    static template = "connect_enqueue.EmailPanel";
    static props = {};

    setup() {
        this.notification = useService("notification");
        this.bus = useService("bus_service");
        this.state = useState({
            agent_id: null,
            tasks: [],
        });
        this._busHandler = this._onReservationChanged.bind(this);
        this._busSubscribed = false;

        onWillStart(async () => {
            await this._loadAgent();
            this._subscribeBus();
        });

        onWillUnmount(() => {
            this._unsubscribeBus();
        });
    }

    async _loadAgent() {
        try {
            const r = await rpc("/connect_enqueue/agent/state", {});
            if (r && r.agent_id) {
                this.state.agent_id = r.agent_id;
            }
        } catch (e) {
            // ignore
        }
    }

    _subscribeBus() {
        if (this._busSubscribed || !this.state.agent_id) {
            return;
        }
        const channel = `connect_agent_${this.state.agent_id}`;
        this.bus.addChannel(channel);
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

    _onReservationChanged(payload) {
        if (!payload || payload.channel !== "email") {
            return;
        }
        this.state.tasks = [
            ...this.state.tasks.filter(
                (t) => t.reservation_id !== payload.reservation_id),
            payload,
        ];
    }

    async markRead(taskId) {
        try {
            await rpc("/connect_enqueue/email/mark_read",
                      { task_id: taskId });
        } catch (e) {
            this.notification.add("Failed to mark email read", {
                type: "danger" });
        }
    }

    async markDone(taskId) {
        try {
            const r = await rpc("/connect_enqueue/email/mark_done",
                                { task_id: taskId });
            if (r && r.success) {
                this.state.tasks = this.state.tasks.filter(
                    (t) => t.task_id !== taskId);
            }
        } catch (e) {
            this.notification.add("Failed to mark email done", {
                type: "danger" });
        }
    }
}
