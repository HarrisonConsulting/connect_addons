/** @odoo-module **/
/**
 * Tours for the two Connect systray surfaces.
 *
 *   connect_phone_tray_state_tour
 *       The phone button carries its connection state as a class + status dot
 *       instead of raising toasts. Asserts the state markup renders and that no
 *       connection toast is raised while the transport is coming up (in a
 *       headless test it never registers — the path that would otherwise
 *       spray "Reconnecting to phone service..." across the screen).
 *
 *   connect_active_calls_empty_tour / connect_active_calls_tour
 *       The active-calls button opens and closes a panel that lists the calls
 *       in progress, or says that there are none. A row opens its call.
 */

import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("connect_phone_tray_state_tour", {
    url: "/odoo",
    steps: () => [
        {
            content: "Phone systray button is mounted",
            trigger: ".connect-tray .toggle-phone",
        },
        {
            content: "It draws the handset glyph that carries the state colour",
            trigger: ".connect-tray .toggle-phone .connect-tray-glyph",
        },
        {
            content: "It carries a corner badge (the state indicator)",
            trigger: ".connect-tray .toggle-phone .connect-tray-badge",
        },
        {
            content: "Its state is one of the known lifecycle classes",
            trigger:
                ".connect-tray .toggle-phone.connecting," +
                ".connect-tray .toggle-phone.available," +
                ".connect-tray .toggle-phone.offline," +
                ".connect-tray .toggle-phone.error," +
                ".connect-tray .toggle-phone.unavailable",
        },
        {
            content: "Screen readers get a live status region instead of a toast",
            trigger: ".connect-tray [role='status'][aria-live='polite']",
        },
        {
            content: "No connection toast was raised",
            trigger: "body:not(:has(.o_notification:contains('Reconnecting')))",
        },
        {
            content: "The old always-on Reconnect button is gone",
            trigger: "body:not(:has(.connect-reconnect-btn))",
        },
    ],
});

registry.category("web_tour.tours").add("connect_active_calls_empty_tour", {
    url: "/odoo",
    steps: () => [
        {
            content: "Press the active-calls button",
            trigger: ".o_menu_systray button[title='Toggle Calls']",
            run: "click",
        },
        {
            content: "The panel says that nobody is on a call",
            trigger: ".o_active_calls .no-active-calls",
        },
    ],
});

registry.category("web_tour.tours").add("connect_active_calls_tour", {
    url: "/odoo",
    steps: () => [
        {
            content: "Press the active-calls button",
            trigger: ".o_menu_systray button[title='Toggle Calls']",
            run: "click",
        },
        {
            content: "The panel lists the call",
            trigger: ".o_active_calls td:contains('+15551230001')",
        },
        {
            content: "Press the button again",
            trigger: ".o_menu_systray button[title='Toggle Calls']",
            run: "click",
        },
        {
            content: "The panel is closed",
            trigger: "body:not(:has(.o_active_calls))",
        },
        {
            content: "Open the panel once more",
            trigger: ".o_menu_systray button[title='Toggle Calls']",
            run: "click",
        },
        {
            content: "Open the call",
            trigger: ".o_active_calls td:contains('+15551230001')",
            run: "click",
        },
        {
            content: "The call is on screen",
            trigger: ".o_form_view .o_breadcrumb, .o_form_view .o_form_sheet",
        },
    ],
});
