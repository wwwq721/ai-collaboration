"""Poll reachable native backends while keeping each receipt on its relay."""

import time
from concurrent.futures import ThreadPoolExecutor

from device_receiver import Receiver
from send import BridgeError
from tailnet_client import discover


def active_relays(master):
    return {entry["base_url"]: entry for entry in discover(master.local)
            if entry["caller"] == master.local["device_id"]}


def receive(master, *, once=False, stop=None):
    def new_receiver(entry):
        return Receiver(master.root, local=master.local, peers=master.peers, deliver=master.deliver_callback,
                        clock=master.clock, instance=master.instance, relay=entry)

    def healthy(receiver):
        if receiver.last_successful_poll is not None:
            master.last_successful_poll = max(master.last_successful_poll or 0, receiver.last_successful_poll)
            master.write_health()

    if once:
        relays = active_relays(master)
        if not relays:
            raise BridgeError("尚未发现在线的 Tailscale 协作后台")
        completed = False
        for entry in relays.values():
            receiver = new_receiver(entry)
            try:
                result = receiver.run_once(wait=0)
            except BridgeError:
                continue
            healthy(receiver)
            completed = True
            if result.get("state") != "empty":
                return result
        if not completed:
            raise BridgeError("在线协作后台尚未确认轮询")
        return {"state": "empty"}

    relays, receivers, outstanding = {}, {}, {}
    refresh_at = 0.0
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="tailnet-receiver") as workers:
        while stop is None or not stop():
            if time.monotonic() >= refresh_at:
                try:
                    relays = active_relays(master)
                except BridgeError:
                    relays = {}
                refresh_at = time.monotonic() + 5
            for base in tuple(outstanding):
                future = outstanding[base]
                if future.done():
                    del outstanding[base]
                    try:
                        future.result()
                    except BridgeError:
                        refresh_at = 0.0
                    healthy(receivers[base][1])
            for base in tuple(receivers):
                if base not in relays and base not in outstanding:
                    del receivers[base]
            for base, entry in relays.items():
                if base in outstanding or len(outstanding) >= 8:
                    continue
                cached = receivers.get(base)
                if not cached or cached[0] != entry["ip"]:
                    receivers[base] = (entry["ip"], new_receiver(entry))
                outstanding[base] = workers.submit(receivers[base][1].run_once, 2)
            time.sleep(.2)
