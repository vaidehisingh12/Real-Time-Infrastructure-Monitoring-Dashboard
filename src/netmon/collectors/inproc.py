"""Talk to the simulated fleet without SSH, for runs that cover days of sim time.

Phase 1 proved the SSH path: the frozen poller, over real sockets, reads every
fault. But a fortnight at one poll per 30 s is 40,320 polls per router, and
with six routers polled one after another at just under a second each,
that's about 59 hours of waiting per run.

So for long runs, the poller gets a connection object that answers from the
same Fleet and the same ios_render code, and skips the socket. The text the
parsers see is byte-for-byte what the SSH server would have sent (minus CRLF,
which Netmiko strips anyway). What gets lost is wall-clock behaviour, and the
one piece of it that changes results is put back by hand:

* F1. Five lost pings take 10 s on IOS, Netmiko's read timeout is 10 s, so
  the poll dies and the node is marked poll_ok=0. Measured in Phase 1
  (scenario 11). Reproduced here so the long run has the same blind spot
  the real poller has, rather than a better one.
* A node that hangs or refuses SSH raises at connect, like Netmiko does.
"""

from netmiko.exceptions import NetmikoTimeoutException, ReadTimeout

from netmon.collectors import ios_render as r
from netmon.collectors.simulator import COMMANDS, apply_pipe

# Netmiko 4's default read_timeout for send_command.
READ_TIMEOUT_S = 10.0
LOST_PING_S = 2.0


class FleetConnection:
    def __init__(self, fleet, host, t):
        self.fleet, self.host, self.t = fleet, host, t
        self._snap = None

    def _snapshot(self):
        # One poll runs seven commands within a second or two on a real
        # router. Building the device state once per poll instead of once per
        # command is what makes a fortnight of polling take minutes.
        if self._snap is None:
            self._snap = self.fleet.snapshot(self.host, self.t)
        return self._snap

    def send_command(self, command):
        base, _, pipe = command.partition("|")
        base = base.strip()
        if base.startswith("ping "):
            return self._ping(base)
        text = COMMANDS[base](self._snapshot())
        if pipe:
            text = apply_pipe(text, pipe)
        return text

    def _ping(self, cmd):
        result = self.fleet.ping(self.host, self.t)
        result.target = cmd.split()[1]
        took = sum(LOST_PING_S if m == "." else result.rtt[1] / 1000 for m in result.pattern)
        if took >= READ_TIMEOUT_S:
            raise ReadTimeout(f"ping took {took:.0f}s, read timeout is {READ_TIMEOUT_S:.0f}s (F1)")
        return r.ping(result)

    def disconnect(self):
        pass


class FleetConnector:
    """Stands in for netmiko.ConnectHandler. Set `.t` before each poll."""

    def __init__(self, fleet):
        self.fleet = fleet
        self.t = fleet.epoch
        self._by_port = {d.port: h for h, d in fleet.devices.items()}

    def __call__(self, **kw):
        host = self._by_port[kw["port"]]
        state = self.fleet.reachability(host, self.t)
        if state == "hang":
            raise NetmikoTimeoutException(f"{host}: TCP connection open but no SSH banner")
        if state == "refuse":
            raise NetmikoTimeoutException(f"{host}: connection refused")
        return FleetConnection(self.fleet, host, self.t)
