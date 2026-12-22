/** @odoo-module **/
"use strict"

import {reactive} from "@odoo/owl"

const FLAG = "connect_apidaze_first_call:"

/**
 * What the phone panel's first-run card and the transport tell each other. `testing` opens the card for a
 * person who asked to test their audio. `done` shows the sentence that says their first call was answered.
 */
export const firstRun = reactive({testing: false, done: false})

/** This tab got the line ready, so the first call it answers here is the one to say something about. */
export function markReady(lineKey) {
    if (!sessionStorage.getItem(FLAG + lineKey)) {
        sessionStorage.setItem(FLAG + lineKey, "ready")
    }
}

/** A call was answered on this line in this tab. Says so once, and only after the line was got ready here. */
export function noteAnswered(lineKey) {
    if (sessionStorage.getItem(FLAG + lineKey) === "ready") {
        sessionStorage.setItem(FLAG + lineKey, "done")
        firstRun.done = true
    }
}
