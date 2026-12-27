/** @odoo-module **/
"use strict"
/** What the Twilio transport does with the chosen microphone and speaker. */

import {advanceTime, describe, expect, test} from "@odoo/hoot"
import {TwilioCall, TwilioTransport} from "@connect_twilio/transports/twilio_transport"

describe.current.tags("desktop")

function fakeDevice({outputs = true, busy = false, calls = [], inputDevice = null} = {}) {
    const log = []
    const device = {
        isBusy: busy,
        calls,
        audio: {
            isOutputSelectionSupported: outputs,
            availableInputDevices: new Map([["default", {}], ["mic-usb", {}]]),
            availableOutputDevices: new Map([["default", {}], ["spk-hdmi", {}]]),
            inputDevice,
            speakerDevices: {set: async (id) => void log.push(`speaker:${id}`)},
            ringtoneDevices: {set: async (id) => void log.push(`ringtone:${id}`)},
            setInputDevice: async (id) => {
                log.push(`input:${id}`)
                device.audio.inputDevice = {deviceId: id}
            },
            unsetInputDevice: async () => void log.push("release"),
        },
        connect: async () => {
            log.push("connect")
            return fakeCall(log)
        },
    }
    return {device, log}
}

function fakeCall(log) {
    const handlers = {}
    return {
        on(ev, cb) {
            (handlers[ev] ||= []).push(cb)
        },
        emit(ev) {
            (handlers[ev] || []).forEach((cb) => cb())
        },
        parameters: {},
        customParameters: new Map(),
        accept: () => void log.push("accept"),
    }
}

function twilio(options, choice) {
    const transport = new TwilioTransport()
    const fake = fakeDevice(options)
    transport._device = fake.device
    if (choice) transport.setAudioDevices(choice)
    fake.log.length = 0
    return {transport, ...fake}
}

const MIC = {input: "mic-usb", speaker: "", ringtone: ""}

test("idle choice sets outputs and leaves the microphone closed", async () => {
    const {transport, log} = twilio()
    transport.setAudioDevices({input: "mic-usb", speaker: "spk-hdmi", ringtone: ""})
    expect(log).toEqual(["speaker:spk-hdmi", "ringtone:default"])
})

test("no output entries where output selection is unsupported", async () => {
    const {transport, log} = twilio({outputs: false})
    transport.setAudioDevices({input: "mic-usb", speaker: "spk-hdmi", ringtone: ""})
    expect(log).toEqual([])
})

test("a gone speaker falls back to the default", async () => {
    const {transport, log} = twilio()
    transport.setAudioDevices({input: "", speaker: "gone", ringtone: ""})
    expect(log).toInclude("speaker:default")
})

test("dial opens the chosen microphone before connecting", async () => {
    const {transport, log} = twilio({}, MIC)
    await transport.dial({})
    expect(log).toEqual(["input:mic-usb", "connect"])
})

test("dial with no choice only connects", async () => {
    const {transport, log} = twilio()
    await transport.dial({})
    expect(log).toEqual(["connect"])
})

test("accepting opens the chosen microphone first", async () => {
    const {transport, log} = twilio({}, MIC)
    new TwilioCall(fakeCall(log), transport).accept()
    await Promise.resolve()
    await Promise.resolve()
    await Promise.resolve()
    expect(log).toEqual(["input:mic-usb", "accept", "release"])
})

test("accepting a call that was cancelled while the microphone opened releases it", async () => {
    const {transport, log} = twilio({}, MIC)
    new TwilioCall(fakeCall(log), transport).accept()
    for (let i = 0; i < 5; i++) await Promise.resolve()
    expect(log.slice(-2)).toEqual(["accept", "release"])
})

test("accepting a call that stays live keeps the microphone", async () => {
    const {transport, device, log} = twilio({}, MIC)
    device.isBusy = true
    new TwilioCall(fakeCall(log), transport).accept()
    for (let i = 0; i < 5; i++) await Promise.resolve()
    expect(log).toEqual(["input:mic-usb", "accept"])
})

test("a failed dial releases the microphone it opened", async () => {
    const {transport, device, log} = twilio({}, MIC)
    device.connect = async () => {
        log.push("connect")
        throw new Error("denied")
    }
    let failure
    await transport.dial({}).catch((error) => (failure = error))
    expect(failure?.message).toBe("denied")
    expect(log).toEqual(["input:mic-usb", "connect", "release"])
})

test("accepting with no choice is synchronous", async () => {
    const {transport, log} = twilio()
    new TwilioCall(fakeCall(log), transport).accept()
    expect(log).toEqual(["accept"])
})

test("the microphone is released when the last call ends", async () => {
    const {transport, device, log} = twilio({inputDevice: {deviceId: "mic-usb"}})
    const call = fakeCall(log)
    new TwilioCall(call, transport)
    call.emit("disconnect")
    await advanceTime(0)
    expect(log).toInclude("release")
    log.length = 0
    device.calls = [{}]
    call.emit("disconnect")
    await advanceTime(0)
    expect(log).not.toInclude("release")
})

test("a live call moves to the new microphone at once", async () => {
    const {transport, log} = twilio({busy: true})
    transport.setAudioDevices(MIC)
    expect(log).toInclude("input:mic-usb")
})
