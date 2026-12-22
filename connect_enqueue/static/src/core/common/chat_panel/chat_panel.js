/** @odoo-module **/
/**
 * Chat / SMS agent panel for connect_enqueue.
 *
 * Renders an offered chat reservation, lets the agent send messages
 * into the Twilio Conversation, and closes (mark resolved) the task.
 *
 * Bus pattern: subscribes to `connect_agent_{id}` for
 * `reservation_changed` events emitted by the activity widget's bus
 * surface.
 *
 * RPC: jsonrpc to existing endpoints — the chat panel does not own a
 * new write surface because Twilio Conversations carries the message
 * stream; the panel is a thin status display + accept/close affordance.
 */

import { Component, useState, onWillStart, onWillUnmount } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";
import { rpc } from "@web/core/network/rpc";

export class ChatPanel extends Component {
    static template = "connect_enqueue.ChatPanel";
    static props = {};

    setup() {
        this.notification = useService("notification");
        this.bus = useService("bus_service");
        this.state = useState({
            agent_id: null,
            // Replace arrays/objects, never mutate.
            sessions: [],
        });
        this._busHandler = this._onReservationChanged.bind(this);
        this._busSubscribed = false;

        onWillStart(async () => {
            await this._loadAgent();
            await this._loadSessions();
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
            // Log per-task at DEBUG, never block UI.
        }
    }

    async _loadSessions() {
        // Pull sessions for the agent's open chat/sms reservations.
        // Replacement (not push), per the reactivity rule above.
        try {
            const r = await rpc("/connect_enqueue/chat/sessions", {});
            if (r && Array.isArray(r.sessions)) {
                this.state.sessions = r.sessions;
            } else {
                this.state.sessions = [];
            }
        } catch (e) {
            // Log per-call at DEBUG, never block UI.
            this.state.sessions = [];
        }
    }

    /**
     * S11: agent clicked "Mark Resolved" on a chat/sms session — close
     * the reservation server-side, then drop the row from the panel.
     */
    async onResolveClick(session) {
        if (!session || !session.task_id) {
            return;
        }
        try {
            const r = await rpc(
                "/connect_enqueue/chat/resolve", { task_id: session.task_id });
            if (r && r.success) {
                this.state.sessions = this.state.sessions.filter(
                    (s) => s.task_id !== session.task_id);
                this.notification.add(
                    `Chat resolved (task #${session.task_id}).`,
                    { type: "success" });
            } else {
                this.notification.add(
                    `Could not resolve: ${r && r.error}`,
                    { type: "warning" });
            }
        } catch (e) {
            this.notification.add(
                "Network error resolving chat.",
                { type: "danger" });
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
        // Only show reservations on chat/sms channels.
        if (!payload || !["chat", "sms"].includes(payload.channel)) {
            return;
        }
        // Replace sessions array (no mutation).
        this.state.sessions = [
            ...this.state.sessions.filter(
                (s) => s.reservation_id !== payload.reservation_id),
            payload,
        ];
    }
}
