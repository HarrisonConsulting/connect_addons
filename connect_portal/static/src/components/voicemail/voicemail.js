/** @odoo-module **/
import { Component, useState, onWillStart } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { rpc } from "@web/core/network/rpc";
import { PortalShell } from "../portal_shell/portal_shell";

const PAGE_SIZE = 25;

/**
 * Portal voicemail manager.
 *
 * Lists the agent's member-box voicemails (paginated), plays audio through the
 * membership-authorized serve route, shows transcripts, and lets the agent set
 * a stage, assign/unassign themselves, and toggle email-to-voicemail. Every
 * action surfaces failures via the notification service and reverts optimistic
 * UI on error.
 */
export class VoicemailManager extends Component {
    static template = "connect_portal.voicemail_manager";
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
        this.state = useState({
            loading: true,
            voicemails: [],
            stages: [],
            userName: "",
            mailbox: { box_name: "", email_enabled: false },
            expandedId: null,
            busyId: null, // row with an in-flight action (disables its controls)
            emailBusy: false,
            offset: 0,
            total: 0,
        });
        onWillStart(() => this.load());
    }

    get pageEnd() {
        return Math.min(this.state.offset + PAGE_SIZE, this.state.total);
    }

    async load() {
        this.state.loading = true;
        try {
            const [ctx, list] = await Promise.all([
                rpc("/connect-portal/agent/context", {}),
                rpc("/connect-portal/voicemail/list", {
                    offset: this.state.offset,
                    limit: PAGE_SIZE,
                }),
            ]);
            this.state.userName = ctx.name || "";
            this.state.mailbox = ctx.mailbox || { box_name: "", email_enabled: false };
            this.state.voicemails = list.voicemails || [];
            this.state.stages = list.stages || [];
            this.state.total = list.total || 0;
        } catch (e) {
            this.notification.add("Could not load your voicemails.", { type: "danger" });
            this.state.voicemails = [];
        }
        this.state.loading = false;
    }

    refresh() {
        this.load();
    }

    nextPage() {
        if (this.state.offset + PAGE_SIZE < this.state.total) {
            this.state.offset += PAGE_SIZE;
            this.load();
        }
    }

    prevPage() {
        if (this.state.offset > 0) {
            this.state.offset = Math.max(0, this.state.offset - PAGE_SIZE);
            this.load();
        }
    }

    audioUrl(vm) {
        return `/connect-portal/voicemail/audio/${vm.id}`;
    }

    toggleTranscript(id) {
        this.state.expandedId = this.state.expandedId === id ? null : id;
    }

    _replaceVoicemail(updated) {
        this.state.voicemails = this.state.voicemails.map((vm) =>
            vm.id === updated.id ? updated : vm
        );
    }

    async onStageChange(vm, ev) {
        const stageId = ev.target.value ? parseInt(ev.target.value, 10) : false;
        this.state.busyId = vm.id;
        try {
            const res = await rpc("/connect-portal/voicemail/update", {
                call_id: vm.id,
                stage_id: stageId,
            });
            if (res.error) {
                throw new Error(res.error);
            }
            if (res.voicemail) {
                this._replaceVoicemail(res.voicemail);
            }
        } catch (e) {
            this.notification.add("Could not update the stage.", { type: "danger" });
            await this.load(); // resync from the server
        } finally {
            this.state.busyId = null;
        }
    }

    async toggleAssign(vm) {
        this.state.busyId = vm.id;
        try {
            const res = await rpc("/connect-portal/voicemail/update", {
                call_id: vm.id,
                assigned: !vm.assigned_to_me,
            });
            if (res.error) {
                throw new Error(res.error);
            }
            if (res.voicemail) {
                this._replaceVoicemail(res.voicemail);
            }
        } catch (e) {
            this.notification.add("Could not change the assignment.", { type: "danger" });
            await this.load();
        } finally {
            this.state.busyId = null;
        }
    }

    async toggleEmail() {
        const previous = this.state.mailbox.email_enabled;
        this.state.emailBusy = true;
        try {
            const res = await rpc("/connect-portal/mailbox/config", {
                email_enabled: !previous,
            });
            if (res.error) {
                throw new Error(res.error);
            }
            this.state.mailbox = { ...this.state.mailbox, email_enabled: res.email_enabled };
        } catch (e) {
            this.notification.add("Could not update your mailbox settings.", { type: "danger" });
            this.state.mailbox = { ...this.state.mailbox, email_enabled: previous };
        } finally {
            this.state.emailBusy = false;
        }
    }
}

registry
    .category("public_components")
    .add("connect_portal.voicemail", VoicemailManager);
