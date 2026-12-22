/** @odoo-module **/

import { PhoneSysTray } from "@connect/components/phone/tray/tray";
import {
    activityIcon,
    currentActivity,
} from "@connect_enqueue/core/common/activity/agent_activity_service";
import { useService } from "@web/core/utils/hooks";
import { useState } from "@odoo/owl";
import { patch } from "@web/core/utils/patch";

// In Enqueue the systray button opens the Work Console rather than the bare
// dialpad, so only the noun changes. Everything else about the button — the
// connection-state class, glyph and live region — is inherited, which keeps the
// agent's status light identical to the one plain Connect users read.
//
// What Enqueue adds is the corner badge. Plain Connect leaves it as a dot
// repeating the transport state; here it carries the agent's activity, which
// is the one thing the handset cannot say and the thing an agent most often
// forgets they are still in.
patch(PhoneSysTray.prototype, {
    setup() {
        super.setup(...arguments);
        this.agentActivity = useService("connect_agent_activity");
        this.activityState = useState(this.agentActivity.state);
        this.agentActivity.ensureLoaded();
    },

    get title() {
        return "Open Work Console";
    },

    get badgeIcon() {
        return activityIcon(currentActivity(this.activityState));
    },

    get badgeColor() {
        const act = currentActivity(this.activityState);
        return act ? act.color : null;
    },

    /** Tooltip and live region name the activity too, so the badge's colour is
     *  never the only place the status exists. */
    get statusLabel() {
        const label = super.statusLabel;
        const name = this.activityState.activity_name;
        return name ? `${label} — ${name}` : label;
    },
});
