/** @odoo-module **/
"use strict"

import {advanceTime, animationFrame, describe, expect, test} from "@odoo/hoot"
import {click, edit} from "@odoo/hoot-dom"
import {Component, EventBus, useState, xml} from "@odoo/owl"
import {mountWithCleanup, onRpc} from "@web/../tests/web_test_helpers"
import {defineMailModels} from "@mail/../tests/mail_test_helpers"
import {Contacts} from "@connect/components/phone/contacts/contacts"
import {Favorites} from "@connect/components/phone/favorites/favorites"
import {Phone} from "@connect/components/phone/phone/phone"
import {SearchBox, textDomain} from "@connect/components/phone/search_box/search_box"

describe.current.tags("desktop")
defineMailModels()

test("text looks in names, and a number is found however it was typed", () => {
    const fields = {names: ["name"], numbers: ["phone"]}
    expect(textDomain("  ", fields)).toEqual([])
    expect(textDomain("Ann", fields)).toEqual(["|", ["name", "ilike", "Ann"], ["phone", "ilike", "Ann"]])
    expect(textDomain("(202) 555-01", fields)).toEqual(
        ["|", ["name", "ilike", "(202) 555-01"], ["phone", "ilike", "20255501"]])
})

test("the box searches the list under it once the typing settles", async () => {
    const domains = []
    onRpc("connect.favorite", "search_read", ({kwargs}) => {
        domains.push(kwargs.domain)
        return []
    })
    class Tab extends Component {
        static template = xml`<SearchBox text="state.text" onText="(text) => state.text = text"/><Favorites bus="bus" query="state.text"/>`
        static components = {SearchBox, Favorites}
        static props = {}
        setup() {
            this.bus = new EventBus()
            this.state = useState({text: "an"})
        }
    }
    await mountWithCleanup(Tab)
    await animationFrame()
    expect(".o_phone_search input").toHaveValue("an")
    expect(domains.length).toBe(1)
    await click(".o_phone_search input")
    await edit("ann")
    await animationFrame()
    await advanceTime(300)
    await animationFrame()
    expect(domains.length).toBe(2)
    expect(domains[1]).toEqual(textDomain("ann", {names: ["name", "partner.name", "user.name"], numbers: ["phone_number"]}))
    expect(".connect-empty-state").toHaveText("No favorites match")
    await click(".o_phone_search .o_phone_number_back")
    await animationFrame()
    expect(".o_phone_search input").toHaveValue("")
})

test("the Contacts tab opens on the text it is given and shares what is typed, a transfer does not", async () => {
    const queries = []
    onRpc("connect.user", "search_directory", ({args}) => {
        queries.push(args[0])
        return []
    })
    onRpc("res.partner", "search_read", () => [])
    const bus = new EventBus()
    const shared = []
    bus.addEventListener("busPhoneSearchText", ({detail}) => shared.push(detail.text))
    await mountWithCleanup(Contacts, {props: {bus}})
    bus.trigger("busContactSetState", {isContact: true, isContactMode: true, searchQuery: "ann"})
    await animationFrame()
    expect(".o_contacts_panel input").toHaveValue("ann")
    expect(queries).toEqual(["ann"])
    await click(".o_contacts_panel input")
    await edit("bo")
    expect(shared.at(-1)).toBe("bo")
    const before = shared.length
    bus.trigger("busContactSetState", {isTransfer: true, isContactMode: true})
    await animationFrame()
    expect(".o_contacts_panel input").toHaveValue("")
    await click(".o_contacts_panel input")
    await edit("cy")
    expect(shared.length).toBe(before)
})

function phone(state) {
    const result = Object.create(Phone.prototype)
    return Object.assign(result, {
        state: {phoneNumber: "", searchText: "", dialSuggestions: [], inCall: false, inIncoming: false, ...state},
        _dialQueryVersion: 0,
        phoneInput: {el: {value: ""}},
    })
}

test("text follows the person between the keypad and the searching tabs", () => {
    const p = phone({phoneNumber: "Ann"})
    expect(p._carrySearchText()).toBe("Ann")
    p._onSearchText("Bob")
    expect(p.state.searchText).toBe("Bob")
    expect(p.state.phoneNumber).toBe("Bob")
    expect(p.phoneInput.el.value).toBe("Bob")
})

test("a search during a call leaves the call's keypad alone", () => {
    const p = phone({inCall: true, phoneNumber: "42", searchText: "Ann"})
    expect(p._carrySearchText()).toBe("Ann")
    p._onSearchText("Bob")
    expect(p.state.searchText).toBe("Bob")
    expect(p.state.phoneNumber).toBe("42")
})
