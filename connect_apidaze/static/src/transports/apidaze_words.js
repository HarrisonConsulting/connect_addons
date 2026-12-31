/** @odoo-module **/
"use strict"

/**
 * What a person reads in the phone panel, as tools/words.py says it. A test compares each
 * entry with its twin there, so a sentence is changed in both places or the check fails.
 */
export const WORDS = {
    FIRST_RUN_INTRO: "Let Connect use your microphone so you can talk on calls. Nothing is recorded.",
    MIC_DENIED: "Your browser blocked the microphone. Open this site's settings in your browser, allow the microphone, then press Try again.",
    MIC_MISSING: "Connect could not find a microphone. Plug one in, then press Try again.",
    SOCKET_BLOCKED: "Connect could not reach the phone service from this browser. A company firewall may block it. Tell your administrator.",
    READY_CALL_YOURSELF: "Ready. Call your line from your mobile to hear it ring here: %(number)s",
    FIRST_CALL_DONE: "That was your first call here. You are set up.",
    ANSWERS_ONLY_DIAL: "Receives calls only. Choose another number to call out.",
    ANSWERS_ONLY_ALONE: "Receives calls only. Ask your administrator for a number to call out from.",
}
