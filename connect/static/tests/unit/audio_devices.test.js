/** @odoo-module **/
"use strict"
/**
 * Choosing the microphone and speaker in Audio Settings: what the panel lists,
 * and what it remembers.
 */

import {after, animationFrame, describe, expect, test} from "@odoo/hoot"
import {click, select} from "@odoo/hoot-dom"
import {onRpc, patchWithCleanup} from "@web/../tests/web_test_helpers"
import {browser} from "@web/core/browser/browser"
import {registry} from "@web/core/registry"
import {defineMailModels} from "@mail/../tests/mail_test_helpers"
import {AUDIO_DEVICES_KEY, audioDeviceSource} from "@connect/components/phone/phone/audio_devices"
import {LoopbackTransport} from "@connect/../tests/helpers/loopback_transport"
import {mountLines} from "@connect/../tests/unit/helpers/single_line_phone"

describe.current.tags("desktop")
defineMailModels()

const CATEGORY = "connect.telephony_transports"
const applied = []

class DeviceSpyTransport extends LoopbackTransport {
    static choosesAudioDevices = true
    setAudioDevices(choice) {
        applied.push(choice)
    }
}

const spyLine = (key = "device_spy") => ({
    key, provider: key, media: "browser", capabilities: {}, token_data: {token: "t"},
})

function fixture({selectable = true, labeled = true} = {}) {
    const state = {
        permissionAsked: 0,
        changeCallback: null,
        devices: [
            {kind: "audioinput", deviceId: "default", label: labeled ? "Default" : ""},
            {kind: "audioinput", deviceId: "mic-usb", label: labeled ? "USB Mic" : ""},
            {kind: "audiooutput", deviceId: "default", label: labeled ? "Default" : ""},
            {kind: "audiooutput", deviceId: "spk-hdmi", label: labeled ? "HDMI" : ""},
        ],
    }
    patchWithCleanup(audioDeviceSource, {
        enumerate: async () => state.devices,
        outputSelectable: () => selectable,
        requestPermission: async () => {
            state.permissionAsked++
            for (const d of state.devices) {
                d.label = d.label || d.deviceId
            }
        },
        onChange: (cb) => {
            state.changeCallback = cb
            return () => {}
        },
    })
    return state
}

async function mountSpy(keys = ["device_spy"]) {
    applied.length = 0
    onRpc("res.partner", "api_get_partner", () => false)
    onRpc("connect.user", "get_user_by_exten_number", () => false)
    for (const key of keys) {
        registry.category(CATEGORY).add(key, DeviceSpyTransport, {force: true})
        after(() => registry.category(CATEGORY).remove(key))
    }
    after(() => browser.localStorage.removeItem(AUDIO_DEVICES_KEY))
    const phone = await mountLines(keys.map(spyLine))
    await animationFrame()
    return phone
}

const openSettings = async () => {
    await click("button[aria-label='Audio Settings']")
    await animationFrame()
}
const optionTexts = (selector) => [...document.querySelectorAll(`${selector} option`)].map((o) => o.textContent.trim())
const stored = () => JSON.parse(browser.localStorage.getItem(AUDIO_DEVICES_KEY))

test("the panel lists real devices and hides the pseudo entries", async () => {
    browser.localStorage.removeItem(AUDIO_DEVICES_KEY)
    fixture()
    await mountSpy()
    await openSettings()
    expect(optionTexts(".o_audio_device_input")).toEqual(["System default", "USB Mic"])
    expect(".o_audio_device_speaker").toHaveCount(1)
})

test("choosing a microphone applies and remembers it", async () => {
    browser.localStorage.removeItem(AUDIO_DEVICES_KEY)
    fixture()
    await mountSpy()
    await openSettings()
    await select("mic-usb", {target: ".o_audio_device_input"})
    await animationFrame()
    expect(applied.at(-1)).toEqual({input: "mic-usb", speaker: "", ringtone: ""})
    expect(stored()).toEqual({input: "mic-usb", speaker: "", ringtone: ""})
})

test("a remembered choice is applied when the line registers", async () => {
    browser.localStorage.setItem(AUDIO_DEVICES_KEY, JSON.stringify({input: "mic-usb"}))
    fixture()
    await mountSpy()
    expect(applied.length).toBeGreaterThan(0)
    expect(applied[0].input).toBe("mic-usb")
})

test("a remembered device that is gone shows the default but stays stored", async () => {
    browser.localStorage.setItem(AUDIO_DEVICES_KEY, JSON.stringify({input: "gone"}))
    fixture()
    await mountSpy()
    await openSettings()
    expect(".o_audio_device_input").toHaveValue("")
    expect(stored().input).toBe("gone")
})

test("no speaker select where output cannot be chosen", async () => {
    browser.localStorage.removeItem(AUDIO_DEVICES_KEY)
    fixture({selectable: false})
    await mountSpy()
    await openSettings()
    expect(".o_audio_device_speaker").toHaveCount(0)
    expect(".o_audio_device_output_note").toHaveCount(1)
})

test("unlabeled devices ask for microphone access first", async () => {
    browser.localStorage.removeItem(AUDIO_DEVICES_KEY)
    const state = fixture({labeled: false})
    await mountSpy()
    await openSettings()
    expect(".o_audio_device_allow").toHaveCount(1)
    expect(".o_audio_device_input").toHaveCount(0)
    await click(".o_audio_device_allow")
    await animationFrame()
    expect(state.permissionAsked).toBe(1)
    expect(".o_audio_device_input").toHaveCount(1)
})

test("a device change refreshes the lists", async () => {
    browser.localStorage.removeItem(AUDIO_DEVICES_KEY)
    const state = fixture()
    await mountSpy()
    await openSettings()
    state.devices.push({kind: "audioinput", deviceId: "mic-2", label: "Headset"})
    state.changeCallback()
    await animationFrame()
    expect(optionTexts(".o_audio_device_input")).toEqual(["System default", "USB Mic", "Headset"])
})

test("Change in the From row opens the device section", async () => {
    browser.localStorage.removeItem(AUDIO_DEVICES_KEY)
    fixture()
    const phone = await mountSpy(["device_spy", "device_spy_2"])
    phone.state.isDisplay = true
    await animationFrame()
    await click(".o_phone_line_change")
    await animationFrame()
    await animationFrame()
    expect(phone.state.isAudioSettings).toBe(true)
    expect(document.activeElement).toBe(document.querySelector(".o_audio_device_input"))
})

test("an unreadable store leaves the choice empty", async () => {
    fixture()
    patchWithCleanup(browser.localStorage, {
        getItem(key) {
            if (key === AUDIO_DEVICES_KEY) {
                throw new Error("blocked")
            }
            return super.getItem(key)
        },
    })
    const phone = await mountSpy()
    expect(phone.state.audioDeviceChoice).toEqual({input: "", speaker: "", ringtone: ""})
})
