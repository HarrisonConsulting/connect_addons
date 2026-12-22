/** @odoo-module **/
"use strict"

import {patch} from "@web/core/utils/patch"
import {rpc} from "@web/core/network/rpc"
import {Composer} from "@mail/core/common/composer"
import {useState, onWillStart} from "@odoo/owl"

let _aiCompletionEnabled = null

patch(Composer.prototype, {
    setup() {
        super.setup(...arguments)
        this.aiCompletion = useState({enabled: false})
        onWillStart(async () => {
            if (_aiCompletionEnabled === null) {
                const result = await rpc("/connect_enterprise/ai_completion/enabled")
                _aiCompletionEnabled = result.enabled
            }
            this.aiCompletion.enabled = _aiCompletionEnabled
        })
    },
    async _onClickAiCompletion() {
        const response = await rpc("/connect_enterprise/ai_completion", {
            model: this.thread.model,
            res_id: this.thread.id,
        })
        if (response.status === 'ok') {
            this.props.composer.text = response.message
        } else {
            this.env.services.notification.add(response.error_message, {type: "warning",})
        }
    }
})