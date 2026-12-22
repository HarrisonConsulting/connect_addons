/** @odoo-module **/
/**
 * The agent's current activity, once, for everything that shows it.
 *
 * Three surfaces read this state and none of them can own it: the activity bar
 * inside the softphone, the systray phone badge (a sibling component in the
 * navbar) and the minimised dialer. Holding it in the widget meant only the
 * widget could see it — and meant a second RPC and a second bus subscription
 * for every extra surface that wanted it.
 *
 * Bus pattern (precedent: connect/services/actions/actions.js:19-22):
 *   bus.addChannel(channel)  -- subscribe to the channel
 *   bus.subscribe(type, cb)  -- listen for messages of this *type*
 * The backend emits via _sendone(channel, type, payload). Both pieces are
 * required; subscribing to a channel without addChannel() means the websocket
 * never carries the messages, and addChannel() without a matching
 * type-subscription means the messages arrive but no listener is wired.
 *
 * Loading is deferred to the first consumer rather than done at start(): this
 * service is compiled into the portal's frontend bundle too, where a public
 * page must not fire an agent RPC just because the bundle is present.
 */

import { registry } from "@web/core/registry";
import { reactive } from "@odoo/owl";
import { rpc } from "@web/core/network/rpc";

// The floor under connect.agent.activity.icon, which the server infers from
// each status's name. A catalog row whose icon an admin has cleared still has
// to render as something, and its category is the one thing every row has.
const CATEGORY_ICONS = {
    available: "fa-check-circle",
    unavailable: "fa-minus-circle",
    busy: "fa-phone",
    transitory: "fa-hourglass-half",
    offline: "fa-power-off",
};

/**
 * Resolve the agent's status out of the catalog.
 *
 * Read `state` through the caller's own useState() proxy, so the component
 * doing the reading is the component that re-renders when it changes.
 */
export function currentActivity(state) {
    return (state.catalog || []).find((a) => a.id === state.activity_id) || null;
}

export function activityIcon(activity) {
    if (!activity) {
        return "";
    }
    return activity.icon || CATEGORY_ICONS[activity.category] || "fa-circle-o";
}

export const agentActivityService = {
    dependencies: ["bus_service", "notification"],

    start(env, { bus_service: bus, notification }) {
        const state = reactive({
            agent_id: null,
            activity_id: null,
            activity_name: null,
            started_at: null,
            reason_id: null,
            catalog: [],
            // Seconds left on a timed status (Reserved / Ringing / ACW), or
            // null when the current status is not timed. One ticker here
            // rather than one per surface showing the countdown.
            countdownSeconds: null,
        });

        let countdownTimer = null;
        let loading = null;

        function refreshCountdown() {
            if (countdownTimer) {
                clearInterval(countdownTimer);
                countdownTimer = null;
            }
            const act = currentActivity(state);
            if (!act || !act.timeout_seconds || !state.started_at) {
                state.countdownSeconds = null;
                return;
            }
            const startedMs = new Date(state.started_at).getTime();
            const recompute = () => {
                const elapsed = Math.floor((Date.now() - startedMs) / 1000);
                const remaining = (act.timeout_seconds || 0) - elapsed;
                state.countdownSeconds = remaining > 0 ? remaining : 0;
            };
            recompute();
            countdownTimer = setInterval(recompute, 1000);
        }

        function onActivityNotification(payload) {
            // bus_service.subscribe passes the payload directly — not wrapped
            // in a {payload: ...} envelope. Defensively unwrap if a future
            // Odoo refactor changes that shape.
            if (!payload) {
                return;
            }
            const data = payload.payload || payload;
            if (!data || data.agent_id !== state.agent_id) {
                // Multi-agent leak guard: only react to our own agent's events.
                return;
            }
            Object.assign(state, {
                activity_id: data.activity_id,
                activity_name: data.activity_name,
                started_at: data.started_at,
                reason_id: data.reason_id || null,
            });
            refreshCountdown();
        }

        async function load() {
            let res;
            try {
                res = await rpc("/connect_enqueue/agent/state", {});
            } catch {
                // Network / server fault — silently no-op so non-agent users
                // never see a softphone error toast on every page load.
                return;
            }
            if (!res || !res.success) {
                return;
            }
            Object.assign(state, {
                agent_id: res.agent_id,
                activity_id: res.activity_id,
                activity_name: res.activity_name,
                started_at: res.started_at,
                reason_id: res.reason_id,
                catalog: res.catalog || [],
            });
            if (res.agent_id) {
                bus.addChannel(`connect_agent_${res.agent_id}`);
                bus.subscribe("activity_changed", onActivityNotification);
            }
            refreshCountdown();
        }

        async function setActivity(activityId, reasonId) {
            let res;
            try {
                res = await rpc("/connect_enqueue/agent/set_activity", {
                    activity_id: activityId,
                    reason_id: reasonId,
                });
            } catch {
                notification.add("Activity change failed", { type: "danger" });
                return false;
            }
            if (!res || !res.success) {
                notification.add(
                    (res && res.error) || "Activity change failed",
                    { type: "danger" },
                );
                return false;
            }
            // Optimistic update: the bus echo can be missed, so reflect the
            // confirmed transition immediately from the RPC result + catalog.
            const act = state.catalog.find((a) => a.id === activityId);
            Object.assign(state, {
                activity_id: activityId,
                activity_name: act ? act.name : state.activity_name,
                reason_id: reasonId || null,
                started_at: new Date().toISOString(),
            });
            refreshCountdown();
            return true;
        }

        async function extendAcw() {
            let res;
            try {
                res = await rpc("/connect_enqueue/agent/extend_acw", { seconds: 30 });
            } catch {
                notification.add("Extend failed", { type: "danger" });
                return;
            }
            if (!res || !res.success) {
                notification.add((res && res.error) || "Extend failed", { type: "danger" });
            }
        }

        async function exitAcw() {
            // Single-click exit — minimize friction between calls.
            const ready = state.catalog.find((a) => a.category === "available");
            if (ready) {
                await setActivity(ready.id, null);
            }
        }

        return {
            state,
            /** Fetch once per session, however many surfaces ask. */
            ensureLoaded() {
                loading ||= load();
                return loading;
            },
            setActivity,
            extendAcw,
            exitAcw,
        };
    },
};

registry.category("services").add("connect_agent_activity", agentActivityService);
