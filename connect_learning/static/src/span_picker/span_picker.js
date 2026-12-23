/** @odoo-module **/
// Precedent: /mnt/19/odoo/addons/web/static/src/views/fields/text/text_field.js
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardFieldProps } from "@web/views/fields/standard_field_props";

import { Component, onWillStart, onWillUpdateProps, useState } from "@odoo/owl";

export class SpanPicker extends Component {
    static template = "connect_learning.SpanPicker";
    static props = { ...standardFieldProps };

    setup() {
        this.orm = useService("orm");
        this.notification = useService("notification");
        this.state = useState({ items: [], sha: "", first: null, last: null, kind: "pan" });
        this.kinds = [
            ["pan", _t("Card number")],
            ["pan_partial", _t("Partial card number")],
            ["cvc", _t("Security code")],
            ["expiry", _t("Expiry date")],
        ];
        onWillStart(() => this.load(this.props));
        onWillUpdateProps((next) => this.load(next));
    }

    async load(props) {
        const payload = await this.orm.call("connect.learning.feedback", "review_payload", [
            props.record.resModel,
            props.record.resId,
            props.name,
        ]);
        this.state.items = payload.items;
        this.state.sha = payload.sha;
        this.state.first = null;
        this.state.last = null;
    }

    isSelected(index) {
        return this.state.first !== null && index >= this.state.first && index <= this.state.last;
    }

    pick(index) {
        if (this.state.first === null || this.state.first !== this.state.last) {
            this.state.first = index;
            this.state.last = index;
        } else {
            this.state.first = Math.min(this.state.first, index);
            this.state.last = Math.max(this.state.last, index);
        }
    }

    async send(verdict) {
        const target =
            this.props.record.resModel === "connect.recording" ? "recording_id" : "call_id";
        await this.orm.create("connect.learning.feedback", [
            {
                [target]: this.props.record.resId,
                field: this.props.name,
                token_first: this.state.first,
                token_last: this.state.last,
                kind: this.state.kind,
                verdict,
                text_sha256: this.state.sha,
            },
        ]);
        this.notification.add(_t("Saved."), { type: "success" });
        await this.props.record.load();
        await this.load(this.props);
    }
}

registry.category("fields").add("connect_span_picker", {
    component: SpanPicker,
    supportedTypes: ["text"],
});
