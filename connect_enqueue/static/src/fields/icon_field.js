/** @odoo-module **/
/**
 * A char field that draws what it names.
 *
 * connect.agent.activity.icon holds a FontAwesome class, and the catalog
 * screen is where an admin decides which one a status gets. A bare text input
 * makes that a guess: "fa-cutlery" is only obviously a lunch tray to someone
 * who already knows the set. Rendering the glyph beside the input turns the
 * field into what it configures — and shows at a glance which status the
 * server's own inference has just chosen for a name being typed.
 *
 * Read-only — a list column, a locked form — is the glyph alone: the class name
 * is a means to it, not a thing worth a column of its own. It stays on the
 * tooltip for whoever needs to copy it.
 */

import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { standardFieldProps } from "@web/views/fields/standard_field_props";
import { useInputField } from "@web/views/fields/input_field_hook";
import { Component } from "@odoo/owl";

export class ConnectIconField extends Component {
    static template = "connect_enqueue.IconField";
    static props = {
        ...standardFieldProps,
        placeholder: { type: String, optional: true },
    };

    setup() {
        useInputField({
            getValue: () => this.props.record.data[this.props.name] || "",
        });
    }

    get value() {
        return this.props.record.data[this.props.name] || "";
    }
}

export const connectIconField = {
    component: ConnectIconField,
    displayName: _t("Icon"),
    supportedTypes: ["char"],
    extractProps: ({ placeholder }) => ({ placeholder }),
};

registry.category("fields").add("connect_icon", connectIconField);
