/** @odoo-module **/
/**
 * Softphone activity widget for connect_enqueue.
 *
 * Renders the agent's current activity, lets them transition, prompts
 * for a reason when the target activity requires_reason, and counts
 * down on timed activities (Reserved / Ringing / ACW).
 *
 * The state itself — catalog, current activity, countdown — belongs to the
 * connect_agent_activity service, because the systray badge and the minimised
 * dialer show the same thing and must show the same thing. What lives here is
 * only what is true of this widget: whether its picker is open, and which
 * activity is waiting on a reason.
 */

import { Component, useState, onWillStart } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";
import { activityIcon, currentActivity } from "./agent_activity_service";

export class ActivityToggle extends Component {
    static template = "connect_enqueue.ActivityToggle";
    static props = {};

    setup() {
        this.agentActivity = useService("connect_agent_activity");
        this.shared = useState(this.agentActivity.state);
        this.state = useState({
            showReasonPicker: false,
            pendingActivityId: null,
            // Action list collapsed by default to keep the dialer compact —
            // the agent's current activity stays visible; the chevron expands
            // the available-activity buttons on demand.
            isExpanded: false,
        });

        onWillStart(() => this.agentActivity.ensureLoaded());
    }

    // Computed accessors — null-safe for the template so we don't sprinkle
    // optional-chaining inside t-attribute expressions (OWL traps render
    // exceptions but the templates become illegible).

    get currentActivity() {
        return currentActivity(this.shared);
    }

    get currentCategory() {
        const act = this.currentActivity;
        return act ? act.category : "";
    }

    get currentColor() {
        const act = this.currentActivity;
        return act ? act.color : null;
    }

    get currentIcon() {
        return activityIcon(this.currentActivity);
    }

    get isAcwActive() {
        const act = this.currentActivity;
        return Boolean(act && act.timeout_seconds && act.category === "busy");
    }

    // The picker offers only what an agent may legitimately choose. The
    // catalog itself stays complete, because currentActivity resolves the
    // agent's present status out of it — including machine states like
    // Talking and ACW that must render but must never be a button.
    // agent_selectable is server-side data (connect.agent.activity), so a
    // site retunes the picker without touching this code. Older payloads
    // without the flag fall back to the previous category test.
    get availableActivities() {
        return (this.shared.catalog || []).filter((a) =>
            a.agent_selectable === undefined
                ? !["transitory"].includes(a.category)
                : a.agent_selectable);
    }

    get shouldRender() {
        return Boolean(
            this.shared.agent_id
            && (this.currentActivity
                || this.availableActivities.length
                || this.state.showReasonPicker
                || this.currentReasons.length)
        );
    }

    get currentReasons() {
        const act = (this.shared.catalog || []).find(
            (a) => a.id === this.state.pendingActivityId);
        return (act && act.reasons) || [];
    }

    get displayActivityName() {
        return this.shared.activity_name || "—";
    }

    /** The glyph an activity shows in the picker, so the button reads as the
     *  same status the agent will then see in the bar and the systray. */
    iconOf(activity) {
        return activityIcon(activity);
    }

    onActivityClick(activityId) {
        const act = (this.shared.catalog || []).find((a) => a.id === activityId);
        if (!act) {
            return;
        }
        if (act.requires_reason) {
            this.state.pendingActivityId = activityId;
            this.state.showReasonPicker = true;
            return;
        }
        this.agentActivity.setActivity(activityId, null);
    }

    onReasonClick(reasonId) {
        if (!this.state.pendingActivityId) {
            return;
        }
        this.agentActivity.setActivity(this.state.pendingActivityId, reasonId);
        this.state.pendingActivityId = null;
        this.state.showReasonPicker = false;
    }

    onCancelReason() {
        this.state.pendingActivityId = null;
        this.state.showReasonPicker = false;
    }

    onToggleExpand() {
        this.state.isExpanded = !this.state.isExpanded;
    }

    onExtendAcw() {
        return this.agentActivity.extendAcw();
    }

    onExitAcw() {
        return this.agentActivity.exitAcw();
    }
}
