"""
Exercises the acknowledgement-await patch in aioremootio against the real patched
source. Run with the scratchpad venv:

    ./remootio-venv/bin/python acktest.py

Nothing here talks to a gate. The websocket send is replaced with a stub, and the
device's answer is injected the way the message-receiving task would deliver it.
"""

import asyncio
import logging
import sys

sys.path.insert(0, "aioremootio/src")

from aioremootio import remootioclient
from aioremootio.remootioclient import RemootioClient
from aioremootio.enums import ActionType, State, ErrorCode
from aioremootio.frames import ActionResponseFrame
from aioremootio.errors import RemootioClientActionTimeoutError, RemootioClientActionFailedError

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ok   " if ok else "  FAIL ") + name + (("  -- " + detail) if detail and not ok else ""))


def ack(action_id, action_type=ActionType.OPEN, success=True, relay=True,
        state="closed", error=None):
    """An ActionResponseFrame as the device sends it."""
    response = {
        "id": action_id,
        "type": action_type.value,
        "state": state,
        "t100ms": 1234,
        "success": str(success).lower(),
        "relayTriggered": str(relay).lower(),
    }
    if error:
        response["errorCode"] = error
    return ActionResponseFrame({"response": response})


class FakeClient(RemootioClient):
    """
    Real class, real patched methods, fake transport.

    Overrides are spelled with the explicit _RemootioClient__ prefix because inside
    this subclass body a __name would mangle to _FakeClient__name and the parent's
    calls would never find it.
    """

    def __init__(self):
        # Deliberately not calling super().__init__(): it builds locks, tasks and a
        # session and wants a reachable device. Only what __trigger touches is set up.
        self._RemootioClient__logger = logging.getLogger("faketest")
        self._RemootioClient__pending_actions = {}
        self._RemootioClient__terminated = False
        self._RemootioClient__state = State.CLOSED
        self._RemootioClient__uptime = 0
        # Only so that str(error) works: every RemootioError renders its device.
        self._RemootioClient__host = "192.168.1.61"
        self._RemootioClient__serial_number = "TEST"
        self._RemootioClient__api_version = 2
        self._RemootioClient__last_action_id = 100
        self._RemootioClient__updating_last_action_id_lock = asyncio.Lock()
        self.sent = []
        self.answer_with = None      # frame to deliver, or None to stay silent
        self.answer_after = 0.01

    @property
    def connected(self):
        return True

    async def _RemootioClient__wait_for_terminating(self):
        return False

    async def _RemootioClient__wait_for_initializing(self):
        return False

    async def _RemootioClient__encrypt_and_send_frame(self, frame, ws=None):
        self.sent.append(frame)
        if self.answer_with is not None:
            # Scheduled, not awaited: this is the message-receiving task, which is a
            # separate task in the real client and must not run inline here either.
            asyncio.get_running_loop().call_later(
                self.answer_after,
                lambda: self._RemootioClient__acknowledge_action(self.answer_with(frame.action_id)),
            )

    # Used by the state-change path inside __handle_action_response_frame.
    async def _RemootioClient__change_state(self, new_state):
        self._RemootioClient__state = new_state

    async def _RemootioClient__invoke_event_listeners(self, event):
        return None


async def main():
    remootioclient.ACTION_ACK_TIMEOUT = 1  # keep the timeout tests quick

    # --- 1. a normal open: the ack comes back and __trigger returns it -------------
    c = FakeClient()
    c.answer_with = lambda aid: ack(aid)
    frame = await c._RemootioClient__trigger(ActionType.OPEN, await_ack=True)
    check("ack returns the device's frame", frame is not None and frame.relay_triggered is True)
    check("the request was actually sent", len(c.sent) == 1 and c.sent[0].action_type is ActionType.OPEN)
    check("nothing is left pending afterwards", c._RemootioClient__pending_actions == {})

    # --- 2. the device never answers ----------------------------------------------
    c = FakeClient()
    c.answer_with = None
    started = asyncio.get_running_loop().time()
    try:
        await c._RemootioClient__trigger(ActionType.OPEN, await_ack=True)
        check("silence raises a timeout", False, "no exception")
    except RemootioClientActionTimeoutError:
        waited = asyncio.get_running_loop().time() - started
        check("silence raises a timeout", True)
        check("it waited the timeout, roughly", 0.9 < waited < 1.6, "waited %.2fs" % waited)
    check("the pending entry is cleaned up on timeout", c._RemootioClient__pending_actions == {})

    # --- 3. an id we never sent, with one open outstanding -------------------------
    # The spec contradicts itself on whether the response echoes the request id, so a
    # firmware that numbers differently must not leave the gate unopenable. With a
    # single candidate of the same type there is only one thing it can be.
    c = FakeClient()
    c.answer_with = lambda aid: ack(aid + 1)  # the spec's own example, off by one
    frame = await c._RemootioClient__trigger(ActionType.OPEN, await_ack=True)
    check("an off-by-one ack is adopted when only one open is outstanding", frame is not None)
    check("adoption clears the pending entry", c._RemootioClient__pending_actions == {})

    # --- 3b. ...but never when it is ambiguous -------------------------------------
    c = FakeClient()
    c.answer_with = None
    first = asyncio.get_running_loop().create_future()
    c._RemootioClient__pending_actions[999] = (ActionType.OPEN, first)   # a second open in flight
    try:
        await c._RemootioClient__trigger(ActionType.OPEN, await_ack=True)
        check("two opens in flight are never guessed between", False, "it confirmed")
    except RemootioClientActionTimeoutError:
        check("two opens in flight are never guessed between", True)

    # --- 3c. an ack of a different type is not adopted -----------------------------
    c = FakeClient()
    c.answer_with = lambda aid: ack(aid + 1, action_type=ActionType.CLOSE)
    try:
        await c._RemootioClient__trigger(ActionType.OPEN, await_ack=True)
        check("an ack for a different action type is ignored", False, "it confirmed")
    except RemootioClientActionTimeoutError:
        check("an ack for a different action type is ignored", True)

    # --- 4. fire-and-forget still works, for QUERY --------------------------------
    c = FakeClient()
    c.answer_with = None
    result = await c._RemootioClient__trigger(ActionType.QUERY)
    check("await_ack=False returns at once and does not wait", result is None and len(c.sent) == 1)

    # --- 5. a dropped connection fails the wait immediately -----------------------
    c = FakeClient()
    c.answer_with = None
    started = asyncio.get_running_loop().time()

    async def drop_soon():
        await asyncio.sleep(0.05)
        c._RemootioClient__fail_pending_actions("connection closed")

    asyncio.get_running_loop().create_task(drop_soon())
    try:
        await c._RemootioClient__trigger(ActionType.OPEN, await_ack=True)
        check("a dropped connection fails the wait", False, "no exception")
    except RemootioClientActionTimeoutError:
        waited = asyncio.get_running_loop().time() - started
        check("a dropped connection fails the wait", True)
        check("and does not sit out the full timeout", waited < 0.5, "waited %.2fs" % waited)

    # --- 6. the verifier, including the state trap --------------------------------
    c = FakeClient()
    verify = c._RemootioClient__verify_relay_triggered

    try:
        # The real shape of a successful open: state is the state BEFORE the action,
        # so a healthy open carries state=closed. Reading state as the outcome would
        # reject this, which is the trap this test exists to pin down.
        verify(ack(1, success=True, relay=True, state="closed"), ActionType.OPEN)
        check("a successful open with state=closed is accepted", True)
    except Exception as ex:
        check("a successful open with state=closed is accepted", False, repr(ex))

    try:
        verify(ack(2, success=True, relay=False, state="closed"), ActionType.OPEN)
        check("untriggered relay at a closed gate is rejected", False, "accepted")
    except RemootioClientActionFailedError:
        check("untriggered relay at a closed gate is rejected", True)

    # --- 6b. a car is exiting as somebody arrives ---------------------------------
    # The exit sensor already has the gate open, so an OPEN action has nothing to do.
    # Websocket API v2 spec: OPEN "will trigger Remootio's control output only if the
    # gate or garage door status is closed", and at an open gate "the response would
    # contain success:true and relayTriggered:false". That must read as the gate being
    # open, not as a failure.
    try:
        verify(ack(10, success=True, relay=False, state="open"), ActionType.OPEN)
        check("open at an already-open gate is accepted", True)
    except Exception as ex:
        check("open at an already-open gate is accepted", False, repr(ex))

    try:
        verify(ack(12, success=True, relay=False, state="closed"), ActionType.CLOSE)
        check("close at an already-closed gate is accepted", True)
    except Exception as ex:
        check("close at an already-closed gate is accepted", False, repr(ex))

    try:
        verify(ack(13, success=True, relay=False, state="open"), ActionType.CLOSE)
        check("close at an open gate is still rejected", False, "accepted")
    except RemootioClientActionFailedError:
        check("close at an open gate is still rejected", True)

    # The spec puts only open/closed/no sensor in an ActionResponse, so a transitional
    # state is not a value the device sends — but if one ever arrived it must not be
    # read as "already there".
    try:
        verify(ack(11, success=True, relay=False, state="opening"), ActionType.OPEN)
        check("open with a transitional state is rejected", False, "accepted")
    except RemootioClientActionFailedError:
        check("open with a transitional state is rejected", True)

    try:
        # TRIGGER is a toggle with no desired state, so there is no no-op to excuse.
        verify(ack(14, success=True, relay=False, state="open"), ActionType.TRIGGER)
        check("trigger with an untriggered relay is always rejected", False, "accepted")
    except RemootioClientActionFailedError:
        check("trigger with an untriggered relay is always rejected", True)

    try:
        verify(ack(3, success=False, relay=False, error="ERR_RELAY_BUSY"), ActionType.OPEN)
        check("an outright refusal is rejected", False, "accepted")
    except RemootioClientActionFailedError as ex:
        # The message carries the parsed enum, not the wire string.
        check("an outright refusal is rejected", "RELAY_BUSY" in str(ex), str(ex))

    # --- 7. end to end through the real receive handler ---------------------------
    # Not the stub: the actual __handle_action_response_frame, which is what resolves
    # the future in production and which also applies the state change.
    c = FakeClient()

    async def deliver_via_handler(frame):
        self_ack = ack(frame.action_id, success=True, relay=True, state="closed")
        await c._RemootioClient__handle_action_response_frame(self_ack)

    async def send_and_deliver(f, ws=None):
        c.sent.append(f)
        asyncio.get_running_loop().create_task(deliver_via_handler(f))

    c._RemootioClient__encrypt_and_send_frame = send_and_deliver
    frame = await c._RemootioClient__trigger(ActionType.OPEN, await_ack=True)
    check("the real receive handler resolves the wait", frame is not None)
    check("state is OPENING by the time the caller resumes",
          c._RemootioClient__state is State.OPENING, str(c._RemootioClient__state))

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


sys.exit(asyncio.run(main()))
