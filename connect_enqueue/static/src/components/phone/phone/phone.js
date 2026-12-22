/** @odoo-module **/

import { Phone } from "@connect/components/phone/phone/phone";
import { ActivityToggle } from "@connect_enqueue/core/common/activity/activity";
import {
    activityIcon,
    currentActivity,
} from "@connect_enqueue/core/common/activity/agent_activity_service";
import { WorkConsole } from "@connect_enqueue/core/common/work_console/work_console";
import { useService } from "@web/core/utils/hooks";
import { useState } from "@odoo/owl";
import { patch } from "@web/core/utils/patch";

Phone.components = { ...Phone.components, ActivityToggle, WorkConsole };

patch(Phone.prototype, {
    setup() {
        super.setup(...arguments);
        this.tabs.work = "work";
        // Minimised, the whole activity bar is hidden with the rest of the
        // dialer's chrome. The agent is still in a status, so the collapsed
        // circle carries it as a badge.
        this.agentActivity = useService("connect_agent_activity");
        this.activityState = useState(this.agentActivity.state);
    },

    get collapsedActivityIcon() {
        return activityIcon(currentActivity(this.activityState));
    },

    get collapsedActivityColor() {
        const act = currentActivity(this.activityState);
        return act ? act.color : null;
    },

    get collapsedActivityTitle() {
        return this.activityState.activity_name || "";
    },

    _connectEnqueueActivateWorkTab() {
        this.state.activeTab = this.tabs.work;
        this.setLastActiveTab();
        this.state.isAudioSettings = false;
        this.state.isKeypad = false;
        this.state.isContacts = false;
        this.state.isContactList = false;
        this.state.isFavorites = false;
        this.state.isCalls = false;
        this.state.isDialingPanel = false;
    },

    _busPhoneToggleDisplay() {
        super._busPhoneToggleDisplay(...arguments);
        if (this.state.isDisplay && !this.state.inCall) {
            this._connectEnqueueActivateWorkTab();
        }
    },

    _onClickWork() {
        this._connectEnqueueActivateWorkTab();
    },
});
