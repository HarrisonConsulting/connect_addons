/** @odoo-module **/
import { Component, useState, onWillStart } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { rpc } from "@web/core/network/rpc";
import { PortalShell } from "../portal_shell/portal_shell";

/**
 * Single-voicemail detail page (/connect-portal/voicemail/<id>).
 * Reads the id from the URL, fetches the scoped record, and offers the same
 * play / transcript / stage / assign actions as the list, larger.
 */
export class VoicemailDetail extends Component {
    static template = "connect_portal.voicemail_detail";
    static components = { PortalShell };
    static props = {};

    get navItems() {
        return [
            { label: "Agent Console", href: "/connect-portal/console", active: false },
            { label: "Voicemail", href: "/connect-portal/voicemail", active: true },
        ];
    }

    setup() {
        this.notification = useService("notification");
        this.callId = parseInt(window.location.pathname.split("/").pop(), 10);
        this.state = useState({
            loading: true, vm: null, stages: [], busy: false, userName: "",
        });
        onWillStart(() => this.load());
    }

    get audioUrl() {
        return this.state.vm ? `/connect-portal/voicemail/audio/${this.state.vm.id}` : "";
    }

    async load() {
        this.state.loading = true;
        try {
            const [ctx, res] = await Promise.all([
                rpc("/connect-portal/agent/context", {}),
                rpc("/connect-portal/voicemail/get", { call_id: this.callId }),
            ]);
            this.state.userName = ctx.name || "";
            if (res.error || !res.voicemail) {
                this.state.vm = null;
            } else {
                this.state.vm = res.voicemail;
                this.state.stages = res.stages || [];
            }
        } catch (e) {
            this.notification.add("Could not load this voicemail.", { type: "danger" });
            this.state.vm = null;
        }
        this.state.loading = false;
    }

    async onStageChange(ev) {
        const stageId = ev.target.value ? parseInt(ev.target.value, 10) : false;
        await this._update({ stage_id: stageId }, "Could not update the stage.");
    }

    async toggleAssign() {
        await this._update(
            { assigned: !this.state.vm.assigned_to_me },
            "Could not change the assignment."
        );
    }

    async _update(params, errMsg) {
        this.state.busy = true;
        try {
            const res = await rpc("/connect-portal/voicemail/update", {
                call_id: this.state.vm.id,
                ...params,
            });
            if (res.error) {
                throw new Error(res.error);
            }
            if (res.voicemail) {
                this.state.vm = res.voicemail;
            }
        } catch (e) {
            this.notification.add(errMsg, { type: "danger" });
            await this.load();
        } finally {
            this.state.busy = false;
        }
    }
}

registry
    .category("public_components")
    .add("connect_portal.voicemail_detail", VoicemailDetail);
