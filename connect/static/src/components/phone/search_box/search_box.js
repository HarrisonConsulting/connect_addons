/** @odoo-module **/
"use strict"

import {Component, onWillUnmount, useEffect, useRef} from "@odoo/owl"
import {setFocus} from "@connect/js/utils"

const SETTLE_MS = 300

/** The text box at the top of a list in the phone. Phone holds the text, so it follows the person from tab to tab. */
export class SearchBox extends Component {
    static template = 'connect.search_box'
    static props = {
        text: String,
        label: {type: Boolean, optional: true},
        onText: Function,
    }

    setup() {
        this.input = useRef('search-input')
        useEffect(() => setFocus(this.input.el), () => [])
    }

    clear() {
        this.props.onText('')
        setFocus(this.input.el)
    }
}

/** Runs `load` once the text a list was given has settled. */
export function useSettledSearch(getText, load) {
    let timer
    let first = true
    useEffect(() => {
        if (first) {
            first = false
            return
        }
        clearTimeout(timer)
        timer = setTimeout(load, SETTLE_MS)
    }, () => [getText()])
    onWillUnmount(() => clearTimeout(timer))
}

/** A domain that finds `text` in any of the name fields, or its digits in any of the number fields. */
export function textDomain(text, {names, numbers}) {
    const words = (text || '').trim()
    if (!words) return []
    const digits = /^[+0-9().\s*#-]+$/.test(words) ? words.replace(/\D/g, '') : ''
    const terms = [
        ...names.map((field) => [field, 'ilike', words]),
        ...numbers.map((field) => [field, 'ilike', digits || words]),
    ]
    return [...Array(terms.length - 1).fill('|'), ...terms]
}
