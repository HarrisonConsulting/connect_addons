/** @odoo-module **/

import {useBus, useService} from "@web/core/utils/hooks"
import {setFocus} from "@connect/js/utils"
import {Component, useState, useRef, onWillStart, onMounted, onWillUnmount} from "@odoo/owl"

const searching = {
    all: 'all',
    extensions: 'extensions',
    partners: 'partners',
}

export class Contacts extends Component {
    static template = 'connect.contacts'
    static props = {
        bus: Object,
        isTransfer: {type: Boolean, optional: true},
        isContact: {type: Boolean, optional: true},
        isAddParticipant: {type: Boolean, optional: true},
        contactSearch: {type: String, optional: true},
        label: {type: Boolean, optional: true},
    }

    constructor() {
        super(...arguments)
        const {bus, isTransfer = false, isContact = false, isAddParticipant = false, contactSearch = 'all'} = this.props
        this.bus = bus
        this.isTransfer = isTransfer
        this.isContact = isContact
        this.isAddParticipant = isAddParticipant
        this.contactSearch = contactSearch
        this.searchQuery = ''
        this.users = []
    }

    setup(props) {
        super.setup()
        this.orm = useService('orm')
        this.action = useService('action')
        this.busService = useService('bus_service')
        this.contactInput = useRef('contact-input')
        this._searchDebounce = null
        this.state = useState({
            isContactMode: false,
            partners: [],
            users: this.users,
        })

        useBus(this.bus, 'busContactSetState', ({detail}) => this._busContactSetState(detail))
        useBus(this.bus, 'busContactSearchQuery', ({detail}) => this._busContactSearchQuery(detail))

        onMounted(() => {
            this._presenceHandler = (payload) => this._onPresenceUpdate(payload)
            this.busService.subscribe('presence_update', this._presenceHandler)
        })

        onWillUnmount(() => {
            clearTimeout(this._searchDebounce)
            this.busService.unsubscribe('presence_update', this._presenceHandler)
        })
    }

    _onPresenceUpdate(payload) {
        // Update presence status for matching user in current results
        const userId = payload.user_id
        const status = payload.status
        this.state.users = this.state.users.map(u => {
            if (u.id === userId) {
                return {...u, presence_status: status}
            }
            return u
        })
    }

    _busContactSetState({isTransfer = false, isContact = false, isAddParticipant = false, isContactMode = false, searchQuery = ''}) {
        this.state.isContactMode = isContactMode
        this.isTransfer = isTransfer
        this.isContact = isContact
        this.isAddParticipant = isAddParticipant
        this.state.partners = []
        this.state.users = []
        if (this.contactInput.el) {
            this.contactInput.el.value = searchQuery
            setFocus(this.contactInput.el)
        }
        this._contactSearchQuery({searchQuery})
    }

    _busContactSearchQuery({searchQuery = ''}) {
        this.searchQuery = searchQuery
        this.searchUser()
        this.searchPartner()
    }

    /** The Contacts tab's text is the phone's; the person picked for a transfer is not. */
    _shareText(text) {
        if (this.isContact) this.bus.trigger('busPhoneSearchText', {text})
    }

    _onSearchContact(ev) {
        if (ev.key === "Enter") {
            return
        }
        clearTimeout(this._searchDebounce)
        this._searchDebounce = setTimeout(() => {
            this._contactSearchQuery({searchQuery: ev.target.value})
        }, 300)
    }

    _onSearchKeydown(ev) {
        if (ev.key === "Enter") {
            ev.preventDefault()
            const value = (ev.target.value || '').trim()
            if (value && /^[\d\+\-\(\)\s]+$/.test(value)) {
                if (this.isTransfer) {
                    this._onClickMakeTransfer(value)
                } else if (this.isAddParticipant) {
                    this._onClickAddParticipant(value)
                } else {
                    this._onClickMakeCall(value)
                }
            } else {
                this._contactCall()
            }
        }
    }

    _onClickClearSearchContact(ev) {
        this._contactSearchQuery({searchQuery: ''})
        this._shareText('')
        this.contactInput.el.value = ''
        setFocus(this.contactInput.el)
    }

    _contactSearchQuery({searchQuery = ''}) {
        this.searchQuery = searchQuery
        this.searchUser()
        this.searchPartner()
    }

    _contactCall() {
        let phoneNumber
        let partnerId
        if (this.state.partners.length + this.state.users.length === 1) {
            if (this.state.partners.length) {
                const contact = this.state.partners[0]
                phoneNumber = contact.phone ? contact.phone : contact.mobile
                partnerId = contact.id
            } else {
                phoneNumber = this.state.users[0].exten_number
            }
        } else {
            phoneNumber = this.searchQuery
        }

        if (this.isTransfer) {
            this._onClickMakeTransfer(phoneNumber)
        } else if (this.isContact) {
            this._onClickMakeCall(phoneNumber, partnerId)
        } else if (this.isAddParticipant) {
            this._onClickAddParticipant(phoneNumber)
        }
    }

    searchPartner() {
        if (this.contactSearch !== searching.all && this.contactSearch !== searching.partners) return
        const self = this
        if (self.searchQuery) {
            // Search across multiple fields: name, company, email, phone, mobile
            self.orm.searchRead(
                "res.partner",
                [
                    '|', '|', '|', '|',
                    ['name', '=ilike', `%${self.searchQuery}%`],
                    ['commercial_company_name', '=ilike', `%${self.searchQuery}%`],
                    ['email', '=ilike', `%${self.searchQuery}%`],
                    ['phone', '=ilike', `%${self.searchQuery}%`],
                    ['mobile', '=ilike', `%${self.searchQuery}%`],
                ],
                ['id', 'name', 'email', 'phone', 'mobile', 'commercial_company_name'],
                {order: 'name asc', limit: 10}
            ).then((records) => {
                self.state.partners = records
            })
        } else {
            self.state.partners = []
        }
    }

    searchUser() {
        if (this.contactSearch !== searching.all && this.contactSearch !== searching.extensions) return
        const self = this
        if (self.searchQuery) {
            // A Connect user's record rule hides every other connect.user, so
            // colleagues come from the directory, reshaped for the template.
            self.orm.call("connect.user", "search_directory", [self.searchQuery]).then((records) => {
                self.state.users = records.map((record) => ({
                    ...record,
                    user: [record.user_id, record.name],
                }))
            })
        } else {
            self.state.users = []
        }
    }

    _onClickMakeCall(phoneNumber, partnerId = false) {
        this.bus.trigger('busPhoneMakeCall', {phone: phoneNumber, partnerId})
    }

    _onClickMakeTransfer(phoneNumber) {
        this.bus.trigger('busPhoneMakeTransfer', {phoneNumber})
    }

    _onClickAddParticipant(phoneNumber) {
        this.bus.trigger('busPhoneAddParticipant', {phoneNumber})
    }

    _openPartner(id) {
        this.action.doAction({
            res_id: id,
            res_model: "res.partner",
            target: 'new',
            type: 'ir.actions.act_window',
            views: [[false, 'form']],
        })
    }
}
