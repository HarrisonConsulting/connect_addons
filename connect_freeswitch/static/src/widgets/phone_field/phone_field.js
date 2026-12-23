/** @odoo-module **/
"use strict"

import {useService} from "@web/core/utils/hooks"
import {patch} from "@web/core/utils/patch"
import {PhoneField} from "@web/views/fields/phone/phone_field"

patch(PhoneField.prototype, {

    setup() {
        super.setup()
        this.action = useService("action")
    },

    async _onClickCallButton(e) {
        if (window.connectBus) {
            return super._onClickCallButton(e)
        }
        // FreeSWITCH has its own panel and rings from the server.
        e.preventDefault()
        const result = await this._originateCall()
        if (result?.type) return this.action.doAction(result)
    },
})
