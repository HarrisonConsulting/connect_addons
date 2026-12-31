/** @odoo-module **/
"use strict"

import {onWillDestroy} from "@odoo/owl"
import {patch} from "@web/core/utils/patch"
import {Phone} from "@connect/components/phone/phone/phone"
import {PhoneLine} from "@connect/components/phone/phone/phone_line"
import {_t} from "@web/core/l10n/translation"
import {LineSelector} from "@connect/components/phone/line_selector/line_selector"
import {ApidazeFirstRun, answersOnly} from "@connect_apidaze/apidaze_first_run"
import {firstRun} from "@connect_apidaze/transports/apidaze_first_run_state"
import {noDialWords} from "@connect_apidaze/transports/apidaze_transport"

export const READY_NOTIFICATION = "connect_apidaze_ready"

patch(Phone, {components: {...Phone.components, ApidazeFirstRun}})

patch(LineSelector.prototype, {
    get howItConnects() {
        return answersOnly(this.props.line) ? noDialWords() : super.howItConnects
    },
})

patch(Phone.prototype, {
    setup() {
        super.setup(...arguments)
        // A line the administrator just gave this person is not among the lines this panel mounted with.
        // A line already here is refreshed by its own transport.
        this._onApidazeReady = (message) => this._addLineThatAppeared(message.line_key)
        this.busService.subscribe(READY_NOTIFICATION, this._onApidazeReady)
        onWillDestroy(() => this.busService.unsubscribe(READY_NOTIFICATION, this._onApidazeReady))
    },

    /** The same lines the panel mounts from, fetched once more, and the one that appeared put beside the others. */
    async _addLineThatAppeared(lineKey) {
        if (this.lines.some((line) => line.key === lineKey)) {
            return
        }
        // Precedent: connect/static/src/js/main.js mountPhoneLines
        const {lines} = await this.orm.call("connect.user", "get_phone_lines", [], {nonce: this.browserSessionNonce})
        const found = (lines || []).find((line) => line.key === lineKey)
        if (!found || this.lines.some((line) => line.key === lineKey)) {
            return
        }
        const line = new PhoneLine(this, {
            key: found.key,
            provider: found.provider,
            media: found.media,
            toolId: found.tool_id,
            mintToolId: found.mint_tool_id,
            unavailable: found.unavailable,
            capabilities: found.capabilities,
            label: found.label || _t("Line %s", this.lines.length + 1),
            callerIds: found.caller_ids,
            tokenData: found.token_data,
        })
        this.lines.push(line)
        await line.loadDependencies()
        line.initTransport()
        this.render(true)
    },

    /** Why the Call button is off on the line the panel shows, or an empty string when it is on. */
    get answersOnlyWords() {
        return answersOnly(this.activeLine) ? noDialWords(!this.hasNumberChoices) : ""
    },

    get testsAudio() {
        return super.testsAudio || this.lines.some(answersOnly)
    },

    _onClickTestAudio() {
        firstRun.testing = true
    },

    async makeCall(props) {
        if (answersOnly(this._lineToDial(props.lineKey))) {
            this._refuseDial(noDialWords(!this.hasNumberChoices))
            return
        }
        return super.makeCall(...arguments)
    },
})
