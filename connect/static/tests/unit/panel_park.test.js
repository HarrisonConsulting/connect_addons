/** @odoo-module **/
"use strict"
/**
 * Park and retrieve from the panel. The call ends only once the carrier has
 * moved the other party into a slot.
 */

import {after, animationFrame, describe, expect, test} from "@odoo/hoot"
import {click, queryAllTexts} from "@odoo/hoot-dom"
import {advanceTime} from "@odoo/hoot-mock"
import {onRpc} from "@web/../tests/web_test_helpers"
import {registry} from "@web/core/registry"
import {defineMailModels} from "@mail/../tests/mail_test_helpers"
import {LoopbackTransport} from "@connect/../tests/helpers/loopback_transport"
import {mountLines} from "@connect/../tests/unit/helpers/single_line_phone"

describe.current.tags("desktop")
defineMailModels()

const FAKE = "park_provider"
const CALL_SID = "CA" + "0".repeat(32)

const slot = (number, values = {}) => ({
    slot: number, occupied: false, caller: "", parked_by: "", parked_at: "",
    park_duration: 0, ringing: "", timed_out: false, ...values,
})

async function mountPark({park = true, rows = [slot(1), slot(2)], answer = () => ({success: true})} = {}) {
    const transports = registry.category("connect.telephony_transports")
    transports.add(FAKE, LoopbackTransport, {force: true})
    after(() => transports.remove(FAKE))
    onRpc("res.partner", "api_get_partner", () => false)
    onRpc("connect.user", "get_user_by_exten_number", () => false)
    const calls = []
    let reads = 0
    onRpc("connect.park_slot", "get_park_slots", () => {
        reads++
        return rows
    })
    onRpc("connect.park_slot", "park_call", ({args}) => {
        calls.push(["park_call", args])
        return answer()
    })
    onRpc("connect.park_slot", "unpark_call", ({args}) => {
        calls.push(["unpark_call", args])
        return {success: true}
    })
    const phone = await mountLines([{
        key: FAKE,
        provider: FAKE,
        media: "browser",
        capabilities: {park},
        token_data: {token: "t"},
    }])
    phone.audioNotification = {play: () => {}}
    return {phone, calls, reads: () => reads}
}

async function inCall(phone) {
    await phone.makeCall({phone: "+15550100"})
    phone.session.accept()
    await animationFrame()
}

test("Park is offered only on a line that parks", async () => {
    const {phone} = await mountPark({park: false})
    await inCall(phone)
    expect("button[title='Park']").toHaveCount(0)
    phone.session.disconnect()
})

test("choosing a slot parks the call and ends it", async () => {
    const {phone, calls} = await mountPark()
    await inCall(phone)
    const call = phone.session
    await click("button[title='Park']")
    await animationFrame()
    await click(".o_park_picker button:contains('Slot 2')")
    await animationFrame()
    await advanceTime(200)
    await animationFrame()
    expect(calls).toEqual([["park_call", [{provider: FAKE, channel_sid: CALL_SID, slot: 2}]]])
    expect(phone.state.inCall).toBe(false)
    // The browser's own leg hangs up; nothing waits on the carrier to drop it.
    expect(phone.state.phone_status).toBe(phone.status.ended)
})

test("a refused park keeps the call up and says why", async () => {
    const {phone} = await mountPark({answer: () => ({success: false, error: "Slot 2 is occupied"})})
    await inCall(phone)
    const call = phone.session
    await click("button[title='Park']")
    await animationFrame()
    await click(".o_park_picker button:contains('Slot 2')")
    await animationFrame()
    expect(phone.session).toBe(call)
    expect(phone.state.inCall).toBe(true)
    expect(".connect-operation-error").toHaveText("Slot 2 is occupied")
    call.disconnect()
})

test("the parked list shows occupied slots and Retrieve rings for one", async () => {
    const {calls} = await mountPark({
        rows: [slot(1), slot(2, {occupied: true, caller: "Ada", parked_by: "Grace"})],
    })
    await animationFrame()
    expect(queryAllTexts(".o_parked_who span:first-child")).toEqual(["Ada"])
    await click(".o_parked_call button:contains('Retrieve')")
    await animationFrame()
    expect(calls).toEqual([["unpark_call", [2]]])
})

test("a parked call past its timeout is marked for every agent", async () => {
    await mountPark({
        rows: [
            slot(1, {occupied: true, caller: "Ada", timed_out: true}),
            slot(2, {occupied: true, caller: "Bob"}),
        ],
    })
    await animationFrame()
    expect(".o_parked_timed_out").toHaveCount(1)
    expect(".o_parked_call:first .o_parked_timed_out").toHaveText("· Timed out")
})

test("a park slot reload re-reads the slots", async () => {
    const {phone, reads} = await mountPark()
    await animationFrame()
    const before = reads()
    // The handler the phone subscribes to the reload_view bus event.
    phone._reloadViewHandler({model: "connect.park_slot"})
    await animationFrame()
    expect(reads()).toBeGreaterThan(before)
})
