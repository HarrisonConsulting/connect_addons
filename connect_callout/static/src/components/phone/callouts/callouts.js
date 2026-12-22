/** @odoo-module **/

import {useService} from "@web/core/utils/hooks"
import {Component, useState, useRef, onWillStart} from "@odoo/owl"
import {Dropdown} from "@web/core/dropdown/dropdown"
import {DropdownItem} from "@web/core/dropdown/dropdown_item"

export class Callouts extends Component {
    static template = 'connect.callouts'
    static props = {
        bus: Object,
    }
    static components = {Dropdown, DropdownItem}

    constructor() {
        super(...arguments)
        this.bus = this.props.bus
    }

    setup(props) {
        super.setup()
        this.orm = useService('orm')
        this.action = useService('action')
        this.notification = useService('notification')
        this.contactInput = useRef('contact-input')
        this.state = useState({
            selectedCallout: null,
            callouts: [],
            isCalloutList: true,
            calloutContacts: [],
            filter: 'queued',
            loading: false,
        })

        onWillStart(async () => {
            this.bus.addEventListener('busCalloutsGet', () => this.getCallouts())
        })
    }

    // Callouts
    async getCallouts() {
        this.state.loading = true
        try {
            this.state.callouts = await this.orm.searchRead('connect.callout', [], ['name', 'status'])
        } catch (error) {
            this.notification.add('Failed to load callouts', {type: 'danger'})
            console.error('getCallouts error:', error)
        } finally {
            this.state.loading = false
        }
    }

    _onClickCallOut(callout) {
        this.state.selectedCallout = {...callout}
        this.state.isCalloutList = false
        this.getCalloutContacts().then()
    }

    // Callout Contacts
    async getCalloutContacts() {
        this.state.loading = true
        try {
            const fields = [
                'id',
                'partner',
                'phone_number',
                'status'
            ]
            const domain = [["callout", "=", this.state.selectedCallout.id]]
            if (this.state.filter !== 'all') {
                domain.push(['status', '=', this.state.filter])
            }
            this.state.calloutContacts = await this.orm.searchRead('connect.callout_contact', domain, fields)
        } catch (error) {
            this.notification.add('Failed to load callout contacts', {type: 'danger'})
            console.error('getCalloutContacts error:', error)
        } finally {
            this.state.loading = false
        }
    }

    _setFilter(filter) {
        this.state.filter = filter
        this.getCalloutContacts().then()
    }

    _clickCloseCalloutContact() {
        this.state.filter = 'queued'
        this.state.isCalloutList = true
        this.state.selectedCallout = null
        this.state.calloutContacts = []
        this.getCallouts().then()
    }

    async _clickCalloutContactsAction() {
        const args = [this.state.selectedCallout.id]
        const action = this.state.selectedCallout.status === 'running' ? 'pause' : 'run'
        this.state.loading = true
        try {
            await this.orm.call("connect.callout", action, args, {})
            await this.getCallouts()
            // Refresh selectedCallout from updated callouts list
            const updated = this.state.callouts.find(c => c.id === this.state.selectedCallout.id)
            if (updated) {
                this.state.selectedCallout = {...updated}
            }
        } catch (error) {
            this.notification.add(`Failed to ${action} callout`, {type: 'danger'})
            console.error('_clickCalloutContactsAction error:', error)
        } finally {
            this.state.loading = false
        }
    }

}