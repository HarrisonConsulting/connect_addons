/** @odoo-module **/
"use strict"

import {registry} from "@web/core/registry"
import {mountPhoneLines} from "@connect/js/main"
import {READY_NOTIFICATION} from "@connect_apidaze/apidaze_phone_patch"

// The tab's own nonce, kept by the phone service the first time it starts here.
const NONCE_KEY = "connect_browser_session_nonce"

/**
 * A person with no line at all has no phone mounted, so nothing is listening when they are added. This
 * mounts the phone from their lines once the message arrives. A mounted phone adds the line itself.
 */
export const apidazeReadyService = {
    dependencies: ["orm", "bus_service"],
    start(env, {orm, bus_service}) {
        bus_service.subscribe(READY_NOTIFICATION, async () => {
            const nonce = window.sessionStorage.getItem(NONCE_KEY)
            if (!window.connectBus && nonce) {
                await mountPhoneLines(orm, nonce)
            }
        })
    },
}

registry.category("services").add("connect_apidaze_ready", apidazeReadyService)
