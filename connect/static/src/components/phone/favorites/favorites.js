/** @odoo-module **/

import {useService} from "@web/core/utils/hooks"
import {Component, useState, onWillStart} from "@odoo/owl"
import {user} from "@web/core/user"
import {textDomain, useSettledSearch} from "@connect/components/phone/search_box/search_box"

const uid = user.userId

export class Favorites extends Component {
    static template = 'connect.favorites'
    static props = {
        bus: Object,
        query: {type: String, optional: true},
    }

    constructor() {
        super(...arguments)
        this.bus = this.props.bus
    }

    setup() {
        super.setup()
        this.orm = useService('orm')
        this.action = useService('action')
        this.user = uid
        this.state = useState({
            favorites: [],
        })

        useSettledSearch(() => this.props.query, () => this.getFavorites())

        onWillStart(async () => {
            this.getFavorites()
        })
    }

    getFavorites() {
        const fields = [
            "id",
            "name",
            "partner",
            "user",
            "phone_number",
            "line_key",
        ]

        const query = this.props.query || ''
        const domain = textDomain(query, {names: ["name", "partner.name", "user.name"], numbers: ["phone_number"]})
        this.orm.searchRead("connect.favorite", domain, fields, {limit: 30}).then((records) => {
            if (query === (this.props.query || '')) this.state.favorites = records
        })
    }

    _onClickContactCall(phone_number, lineKey) {
        this.bus.trigger('busPhoneMakeCall', {phone: phone_number, lineKey})
    }

    _onClickRemoveFavorite(ev, id) {
        ev.stopPropagation()
        this.orm.unlink("connect.favorite", [id], {}).then(() => {
            this.getFavorites()
            this.bus.trigger('busCallsGetFavorites')
        })

    }
}
