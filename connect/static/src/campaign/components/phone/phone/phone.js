/** @odoo-module **/
import {Phone} from "@connect/components/phone/phone/phone"
import {Callouts} from "@connect/campaign/components/phone/callouts/callouts"

import {patch} from "@web/core/utils/patch"

Phone.components.Callouts = Callouts

patch(Phone.prototype, {
    setup() {
        super.setup(...arguments)
        this.tabs.callouts = 'callouts'
    },

    _onClickTicket(ev, ticket) {
        if (ticket === false) {
            return
        }
        ev.stopPropagation()
        this.action.doAction({
            res_id: ticket[0],
            res_model: 'helpdesk.ticket',
            target: 'current',
            type: 'ir.actions.act_window',
            views: [[false, 'form']],
        })
    },

    _onClickCallouts(ev) {
        this._carrySearchText()
        this.state.activeTab = this.tabs.callouts
        this.setLastActiveTab()
        this.state.isAudioSettings = false
        this.state.isKeypad = false
        this.state.isContacts = false
        this.state.isContactList = false
        this.state.isFavorites = false
        this.state.isCalls = false
        this.state.isDialingPanel = false
        this.bus.trigger('busCalloutsGet')
    },
})
