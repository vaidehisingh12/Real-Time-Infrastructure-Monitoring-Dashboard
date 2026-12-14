"""The poller and parsers are frozen as of commit a219788 (start of Phase 1).

The whole point of the simulator is to find out whether the code I already
had copes with realistic output. If I edit the poller every time the
simulator trips it up, that question never gets answered. So if this test
fails, the change has to go in the README as a finding, with the reason, and
the hashes below get updated in the same commit.
"""

import hashlib
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "netmon" / "collectors"

FROZEN = {
    "ssh_poller.py": "e033d3d80713d3dff2f0e75c577aa82eb911f6aa64304cd3c4af74a15e025f26",
    "parsers.py": "9d54fdd1e793e73ef9e5e1329214012a5023a6078fe260137199e9394571634e",
}


@pytest.mark.parametrize("name", sorted(FROZEN))
def test_frozen_file_unchanged(name):
    # CRLF vs LF depends on the checkout, not on the code, so normalise first.
    data = (SRC / name).read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(data).hexdigest() == FROZEN[name], (
        f"{name} changed after the Phase 1 freeze. Write it up as a finding in "
        "the README before updating the hash."
    )
