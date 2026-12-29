/** @odoo-module **/
"use strict"

import {describe, expect, test} from "@odoo/hoot"
import {click, queryAll, queryOne} from "@odoo/hoot-dom"
import {animationFrame} from "@odoo/hoot-mock"
import {defineMailModels} from "@mail/../tests/mail_test_helpers"
import {mountWithCleanup, onRpc} from "@web/../tests/web_test_helpers"
import {ConnectChatThread} from "@connect/components/chat/chat_thread"

describe.current.tags("desktop")
defineMailModels()

const MEDIA = '<a href="/connect/message/media/9"><img src="/connect/message/media/9"/></a>'
const message = (id, extra) => ({
    id,
    direction: "outgoing",
    status: "sent",
    has_error: false,
    body: "m" + id,
    create_date: "2026-01-01 10:00:00",
    ...extra,
})

async function mountThread(messages) {
    onRpc("connect.conversation", "get_messages", () => messages)
    await mountWithCleanup(ConnectChatThread, {
        props: {name: "messages", readonly: true, record: {resId: 5, data: {channel_type: "sms"}}},
    })
    await animationFrame()
}

test("chat thread draws message media from our own route", async () => {
    await mountThread([message(1, {media_widget: MEDIA})])
    expect(".connect_chat_media img[src^='/connect/message/media/']").toHaveCount(1)
})

test("retry shows only on a failed outgoing message and sends once", async () => {
    const retries = []
    onRpc("connect.message", "action_retry", ({args}) => {
        retries.push(args)
        return true
    })
    await mountThread([
        message(1, {status: "failed", has_error: true, error_message: "no"}),
        message(2, {status: "undeliverable", has_error: true}),
        message(4, {status: "failed", has_error: true, contact_refused: true, error_message: "opted out"}),
        message(3, {direction: "incoming", status: "received", has_error: true}),
    ])
    expect(queryAll(".connect_chat_failure button")).toHaveLength(1)
    await click(queryOne(".connect_chat_failure button"))
    await animationFrame()
    expect(retries).toHaveLength(1)
})
