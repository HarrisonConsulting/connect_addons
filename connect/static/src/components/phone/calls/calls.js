/** @odoo-module **/

import {useBus, useService} from "@web/core/utils/hooks"
import {deserializeDateTime, formatDateTime} from "@web/core/l10n/dates"
import {Component, useState, onWillStart} from "@odoo/owl"
import {user} from "@web/core/user"
import {textDomain, useSettledSearch} from "@connect/components/phone/search_box/search_box"

const uid = user.userId

class CallDetail extends Component {
    static template = 'connect.call_detail'
    static props = {
        call: Object
    }

    constructor() {
        super(...arguments)
        this.user = uid
        this.state = useState({
            call: this.props.call,
        })
    }

    setup() {
        super.setup()
        this.orm = useService('orm')
        this.action = useService('action')

        onWillStart(async () => {
            this.getCall(this.state.call.id)
        })
    }

    async getCall(id) {
        const fields = [
            "id",
            "duration_human",
            "called",
            "caller",
            "caller_user",
            "called_users",
            "partner",
            "direction",
            "started_at"
        ]
        const [call] = await this.orm.searchRead("connect.call", [["id", "=", id]], fields)
        this.state.call = call
    }

    async _createPartner() {
        const phone = this.state.call.called_users[0] === this.user ? this.state.call.caller : this.state.call.called
        let context = {
            connect_call_id: this.state.call.id,
            default_phone: phone,
            default_name: `Partner ${phone}`
        }
        this.action.doAction({
            context,
            res_model: 'res.partner',
            target: 'new',
            type: 'ir.actions.act_window',
            views: [[false, 'form']],
        })
    }

    async _openPartner() {
        await this.getCall(this.state.call.id)
        if (this.state.call.partner) {
            this.action.doAction({
                res_id: this.state.call.partner[0],
                res_model: "res.partner",
                target: 'new',
                type: 'ir.actions.act_window',
                views: [[false, 'form']],
            })
        }
    }

    _OpenInCallHistory() {
        this.action.doAction({
            res_id: this.state.call.id,
            res_model: 'connect.call',
            target: 'new',
            type: 'ir.actions.act_window',
            views: [[false, 'form']],
        })
    }
}

export class Calls extends Component {
    static template = 'connect.calls'
    static props = {
        bus: Object,
        lines: {type: Array, optional: true},
        query: {type: String, optional: true},
    }
    static components = {CallDetail}

    constructor() {
        super(...arguments)
        this.bus = this.props.bus
    }

    setup() {
        super.setup()
        this.orm = useService('orm')
        this.action = useService('action')
        this.notification = useService('notification')
        this.user = uid
        this.favorites = []
        this.state = useState({
            calls: [],
            call: null,
            callsLimit: 20,
            hasMore: false,
        })

        useBus(this.bus, 'busCallsGetCalls', (ev) => this._getCalls(ev))
        useSettledSearch(() => this.props.query, () => this._getCalls())
        useBus(this.bus, 'busCallsGetFavorites', (ev) => this._getFavorites(ev))

        onWillStart(async () => {
            this._getFavorites()
        })
    }

    async _getCalls() {
        const query = this.props.query || ''
        const domain = ["|", ["caller_user", "=", this.user], ["called_users", "=", this.user], ...textDomain(query, {
            names: ["partner.name", "caller_user.name", "called_users.name"], numbers: ["caller", "called"]})]
        const records = await this.orm.call("connect.call", "get_widget_calls", [domain, this.state.callsLimit])
        // The text moved on while this was read, so its own search has the answer.
        if (query !== (this.props.query || '')) return
        for (const item of records) {
            const call_number = item.called_users[0] === this.user ? item.caller : item.called
            item.favorite = this.favorites.includes(call_number)
            item.started_at = formatDateTime(deserializeDateTime(item.started_at), {showSeconds: true})
        }
        this.state.hasMore = records.length === this.state.callsLimit
        this.state.calls = records
    }

    loadMore() {
        this.state.callsLimit = this.state.callsLimit + 20
        this._getCalls()
    }

    async _getFavorites() {
        this.favorites = []
        const favorites = await this.orm.searchRead('connect.favorite', [], ['phone_number'])
        favorites.forEach((el) => this.favorites.push(el.phone_number))
        this.state.calls.forEach(item => {
            const call_number = item.called_users[0] === this.user ? item.caller : item.called
            item.favorite = this.favorites.includes(call_number)
        })
    }

    /** The line a call was on, by the name the From row uses. One line needs no label. */
    lineLabel(call) {
        const lines = this.props.lines || []
        if (lines.length < 2 || !call.line_key) {
            return false
        }
        return lines.find((line) => line.key === call.line_key)?.label || call.line_label
    }

    /** The end of our number on the call, as the From row shows it, or the line's name when it is not known. */
    lineBadge(call) {
        const numbers = (this.props.lines || []).find((line) => line.key === call.line_key)?.callerIds || []
        const ours = call.called_users[0] === this.user ? call.called : call.caller
        const number = numbers.includes(ours) ? ours : numbers.length === 1 ? numbers[0] : ''
        return number ? number.slice(-4) : this.lineLabel(call)
    }

    _onClickContactCall(phoneNumber, lineKey) {
        this.bus.trigger('busPhoneMakeCall', {phone: phoneNumber, lineKey})
    }

    async _onClickFavorite(call) {
        const kwargs = {}
        const isCalled = call.called_users[0] === this.user
        kwargs.phone_number = isCalled ? call.caller : call.called
        if (call.line_key) {
            kwargs.line_key = call.line_key
        }
        if (call.partner) {
            kwargs.partner = call.partner[0]
        } else {
            if (call.caller_user && isCalled) {
                kwargs.user = call.caller_user[0]
            } else if (call.called_users.length > 0 && !isCalled) {
                kwargs.user = call.called_users[0]
            } else {
                kwargs.name = kwargs.phone_number
            }
        }

        const domain = [["phone_number", "=", kwargs.phone_number]]
        const getFavorite = await this.orm.search('connect.favorite', domain)

        if (getFavorite.length === 0) {
            await this.orm.create('connect.favorite', [kwargs])
            await this._getFavorites()
            this.notification.add('Added to Favorite!', {title: 'Phone', type: 'info'})
        } else {
            await this.orm.unlink("connect.favorite", getFavorite, {})
            await this._getFavorites()
            this.notification.add('Removed from Favorite!', {title: 'Phone', type: 'info'})
        }
    }

    _open_detail(call) {
        this.state.call = call
    }

    _close_call_detail() {
        this.state.call = null
        this._getCalls()
    }
}
