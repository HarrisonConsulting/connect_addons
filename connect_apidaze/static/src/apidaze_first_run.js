/** @odoo-module **/
"use strict"

import {Component, useState} from "@odoo/owl"
import {useService} from "@web/core/utils/hooks"
import {WORDS} from "@connect_apidaze/transports/apidaze_words"
import {checkReadiness} from "@connect_apidaze/transports/apidaze_transport"
import {firstRun, markReady} from "@connect_apidaze/transports/apidaze_first_run_state"

/** A line this browser answers on and cannot dial from. */
export function answersOnly(line) {
    return line?.provider === "apidaze" && !!line.tokenData?.answers_only
}

const REASON_WORDS = {mic_denied: WORDS.MIC_DENIED, mic_missing: WORDS.MIC_MISSING, socket: WORDS.SOCKET_BLOCKED}

/**
 * Gets a person's browser ready to answer before the first ring, inside the line's card and never in a
 * modal: it asks for the microphone, listens for a moment, and tries the phone service's socket. What it
 * finds goes to the server, which only records it. A person can run it again from Test my audio.
 * That button is on the Devices page and tests the browser line, whichever line is chosen. A person whose
 * only number is a browser line has no From row, so this also says that the line receives calls only.
 */
export class ApidazeFirstRun extends Component {
    static template = "connect_apidaze.FirstRun"
    static props = {line: Object, lines: Array, alone: Boolean}

    setup() {
        // Precedent: /mnt/19/odoo/addons/web/static/src/core/orm_service.js
        this.orm = useService("orm")
        this.words = WORDS
        this.shared = useState(firstRun)
        this.state = useState({phase: "intro", level: 0})
    }

    get line() {
        const {line, lines} = this.props
        return !answersOnly(line) && this.shared.testing ? lines.find(answersOnly) : line
    }

    get isBrowserLine() {
        return answersOnly(this.line)
    }

    get visible() {
        return this.isBrowserLine
            && (!!this.line.tokenData.first_run || this.shared.testing || this.state.phase !== "intro")
    }

    get reason() {
        return REASON_WORDS[this.state.phase] || ""
    }

    get number() {
        return this.line.tokenData.caller_ids?.[0] || ""
    }

    get readyWords() {
        return WORDS.READY_CALL_YOURSELF.replace("%(number)s", this.number)
    }

    async check() {
        this.state.phase = "checking"
        this.state.level = 0
        const found = await checkReadiness(this.line.tokenData.wss, {
            onLevel: (level) => {
                this.state.level = level
            },
        })
        // A request that fails leaves the card on the reason with Try again, never on checking or ready.
        try {
            await this.orm.call("connect.settings", "apidaze_ready", [found.mic, found.socket])
        } catch (error) {
            console.warn("Connect: APIdaze: readiness could not be recorded:", error?.message)
            this.state.phase = found.reason || "socket"
            return
        }
        if (found.mic && found.socket) {
            const line = this.line
            line.tokenData = {...line.tokenData, first_run: false}
            markReady(line.key)
            this.state.phase = "ready"
        } else {
            this.state.phase = found.reason
        }
    }

    copyNumber() {
        navigator.clipboard?.writeText(this.number)
    }

    finish() {
        this.shared.testing = false
        this.state.phase = "intro"
    }

    dismissDone() {
        this.shared.done = false
    }
}
