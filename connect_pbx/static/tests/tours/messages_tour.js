/** @odoo-module **/
/**
 * Connect > Messages opens the conversations interface, and a conversation
 * opens on its chat thread.
 */

import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("connect_pbx_messages_tour", {
    steps: () => [
        {
            content: "Messages is a top-level Connect entry",
            trigger: ".o_main_navbar .o_menu_sections [data-menu-xmlid='connect_pbx.connect_conversation_menu']",
            run: "click",
        },
        {
            content: "It opens the conversations",
            trigger: ".o_kanban_view .o_kanban_record:contains('Tour Contact')",
            run: "click",
        },
        {
            content: "The conversation opens on its header and chat thread",
            trigger: ".o_form_view h2:contains('Tour Contact')",
        },
        {
            content: "The chat thread shows the messages",
            trigger: ".o_form_view .o_field_connect_chat_thread:contains('Hello from the tour')",
        },
    ],
});
