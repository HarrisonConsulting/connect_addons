/** @odoo-module **/
import { Component } from "@odoo/owl";

/**
 * Generic portal shell — topbar + content slot.
 *
 * Framework primitive (baked into connect_portal for now, written free of
 * connect specifics so it extracts cleanly later). Generalizes the
 * A dealer portal's PortalLayout: presentational chrome only, the page
 * component owns data fetching and drops its body into the default slot.
 *
 * Precedent: a dealer portal's portal_layout component
 */
export class PortalShell extends Component {
    static template = "connect_portal.portal_shell";
    static props = {
        title: { type: String, optional: true },
        userName: { type: String, optional: true },
        // [{ label, href, active }] — rendered as the topbar nav. The page
        // uses website.layout with no_header, so the shell must carry its own
        // navigation and logout (there is no website chrome to fall back on).
        navItems: { type: Array, optional: true },
        slots: { type: Object, optional: true },
    };
    static defaultProps = { title: "", userName: "", navItems: [] };
}
