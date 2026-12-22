/** @odoo-module **/

import { describe, test, expect } from "@odoo/hoot";
import { CtiBus } from "@connect_portal/components/cti/cti_bus";

/**
 * Deterministic harness: a fake transport sharing one in-memory storage and a
 * single in-realm channel hub, with a manual clock. Lets two CtiBus instances
 * coordinate for real without timing flakiness. Mirrors the browser semantics
 * we rely on: a channel never delivers a sender its own message; localStorage
 * is shared across contexts.
 */
function makeHarness() {
    const map = {};
    const storage = {
        getItem: (k) => (k in map ? map[k] : null),
        setItem: (k, v) => { map[k] = v; },
        removeItem: (k) => { delete map[k]; },
    };
    const channels = [];
    const makeChannel = (name) => {
        const ch = {
            name,
            onmessage: null,
            closed: false,
            postMessage(msg) {
                const clone = JSON.parse(JSON.stringify(msg));
                for (const other of channels) {
                    if (other !== ch && !other.closed && other.onmessage) {
                        other.onmessage({ data: clone });
                    }
                }
            },
            close() { this.closed = true; },
        };
        channels.push(ch);
        return ch;
    };
    let now = 1000;
    const timers = [];
    const due = (tm) => (tm.type === "to" ? tm.at : tm.next);
    const transport = {
        now: () => now,
        storage,
        makeChannel,
        setTimeout: (f, ms) => {
            const tm = { f, at: now + ms, type: "to" };
            timers.push(tm);
            return tm;
        },
        setInterval: (f, ms) => {
            const tm = { f, every: ms, next: now + ms, type: "iv" };
            timers.push(tm);
            return tm;
        },
        clearInterval: (tm) => {
            const i = timers.indexOf(tm);
            if (i >= 0) {
                timers.splice(i, 1);
            }
        },
    };
    const advance = (ms) => {
        const end = now + ms;
        for (;;) {
            let next = null;
            for (const tm of timers) {
                if (due(tm) <= end && (!next || due(tm) < due(next))) {
                    next = tm;
                }
            }
            if (!next) {
                break;
            }
            now = due(next);
            if (next.type === "to") {
                timers.splice(timers.indexOf(next), 1);
                next.f();
            } else {
                next.next += next.every;
                next.f();
            }
        }
        now = end;
    };
    return { transport, advance };
}

describe("connect_portal CtiBus", () => {
    test("exactly one of two hosts becomes leader", () => {
        const { transport, advance } = makeHarness();
        const a = new CtiBus({ canHost: true, transport });
        const b = new CtiBus({ canHost: true, transport });
        a.start();
        b.start();
        advance(200); // past claimConfirmMs (60ms)
        expect([a.isLeader, b.isLeader].filter(Boolean).length).toBe(1);
    });

    test("follower mirrors leader state and relays a command", () => {
        const { transport, advance } = makeHarness();
        let mirrored = null;
        let commanded = null;
        const host = new CtiBus({
            canHost: true,
            transport,
            onCommand: (cmd, payload) => { commanded = { cmd, payload }; },
        });
        const mirror = new CtiBus({
            canHost: false,
            transport,
            onState: (state) => { mirrored = state; },
        });
        host.start();
        advance(200);
        expect(host.isLeader).toBe(true);
        mirror.start();
        host.broadcastState({ status: "ready", caller: "" });
        expect(mirrored).toEqual({ status: "ready", caller: "" });
        mirror.sendCommand("answer", { id: 7 });
        expect(commanded).toEqual({ cmd: "answer", payload: { id: 7 } });
    });

    test("late follower is synced via whois on join", () => {
        const { transport, advance } = makeHarness();
        let mirrored = null;
        const host = new CtiBus({ canHost: true, transport });
        host.start();
        advance(200);
        host.broadcastState({ status: "incall", caller: "Acme" });
        const mirror = new CtiBus({
            canHost: false, transport,
            onState: (state) => { mirrored = state; },
        });
        mirror.start(); // start() posts a whois; leader answers with state
        expect(mirrored).toEqual({ status: "incall", caller: "Acme" });
    });

    test("leader loss re-elects a standby host", () => {
        const { transport, advance } = makeHarness();
        const a = new CtiBus({ canHost: true, transport });
        const b = new CtiBus({ canHost: true, transport });
        a.start();
        advance(200);
        expect(a.isLeader).toBe(true);
        b.start();
        advance(200);
        expect(b.isLeader).toBe(false); // a live leader exists → b stands by
        a.stop(); // leader leaves, releases the token
        advance(7000); // past staleMs; b's watcher re-elects
        expect(b.isLeader).toBe(true);
    });

    test("a mirror tracks leader presence, incl. a crash (stale, no bye)", () => {
        const { transport, advance } = makeHarness();
        const events = [];
        const mirror = new CtiBus({
            canHost: false, transport, onLeader: (p) => events.push(p),
        });
        mirror.start();
        expect(events.at(-1)).toBe(false); // baseline: no leader
        // An external leader appears and is fresh.
        transport.storage.setItem(
            "connect_portal_cti_leader",
            JSON.stringify({ peerId: "ext", ts: transport.now() }));
        advance(2000);
        expect(events.at(-1)).toBe(true);
        // Token never refreshed → goes stale → leader is gone (a crash, which
        // 'bye' would never report).
        advance(7000);
        expect(events.at(-1)).toBe(false);
    });

    test("a stalled leader demotes when another peer takes over (no split-brain)", () => {
        const { transport, advance } = makeHarness();
        const aRoles = [];
        const a = new CtiBus({
            canHost: true, transport, onRole: (r) => aRoles.push(r),
        });
        const b = new CtiBus({ canHost: true, transport });
        a.start();
        advance(200);
        expect(a.isLeader).toBe(true);
        // Simulate A stalling: stop its timers so it no longer beats the token.
        transport.clearInterval(a._watchHandle);
        transport.clearInterval(a._beatHandle);
        b.start();
        advance(7000); // B sees a stale token and elects itself
        expect(b.isLeader).toBe(true);
        // A thaws and ticks again → it must notice B's fresh token and step down.
        a._watchHandle = transport.setInterval(() => a._tick(), a.opts.heartbeatMs);
        advance(4000);
        expect(a.isLeader).toBe(false);
        expect(aRoles.includes("standby")).toBe(true);
    });

    test("only the leader acts on commands; followers ignore them", () => {
        const { transport, advance } = makeHarness();
        let hostGot = 0;
        let followerGot = 0;
        const host = new CtiBus({
            canHost: true, transport, onCommand: () => { hostGot++; },
        });
        host.start();
        advance(200);
        const f1 = new CtiBus({
            canHost: false, transport, onCommand: () => { followerGot++; },
        });
        const f2 = new CtiBus({
            canHost: false, transport, onCommand: () => { followerGot++; },
        });
        f1.start();
        f2.start();
        f1.sendCommand("hangup", {});
        expect(hostGot).toBe(1);
        expect(followerGot).toBe(0);
    });
});
