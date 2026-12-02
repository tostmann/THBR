#!/usr/bin/env python3
"""Check the web page before shipping it: who may reach it, and its JavaScript.

Access: under the Supervisor a web_allow list has to come on top of ingress.
Until 2026.12 it replaced it, which refused the add-on's own panel, and the
refusal said "reachable through Home Assistant only" even under plain Docker.

JavaScript: a syntax error there is silent in the worst way: the HTML and the
logo still render, so the page looks alive while nothing ever loads.  That cost
an afternoon once — a `\n` inside the page template, which Python turned into a
real newline in the middle of a JavaScript string, because the template was not
a raw string.
"""
import contextlib
import io
import pathlib
import re
import subprocess
import sys
import types

root = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root / "addon"))
import webui  # noqa: E402


def reaches(spec, peer):
    webui.CTX["allow"] = webui.parse_allow(spec)
    return webui.Handler._allowed(types.SimpleNamespace(client_address=(peer, 0)))


def refusal(spec):
    """The log line a refused request gets under this setting."""
    webui.CTX["allow"] = webui.parse_allow(spec)
    webui.CTX.pop("refused", None)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        webui.Handler._refuse(types.SimpleNamespace(client_address=("10.9.9.9", 0),
                                                    _send=lambda *a: None))
    return out.getvalue()


eff = webui.effective_allow
quiet = io.StringIO()   # parse_allow() logs the entries it ignores
with contextlib.redirect_stdout(quiet):
    junk_plain = webui.parse_allow(eff("foo", False))
    junk_supervised = webui.describe_allow(webui.parse_allow(eff("foo", True)))
cases = [
    (eff("", True), "ingress"),
    (eff("", False), "any"),
    (eff("any", True), "any"),
    (eff("ingress", True), "ingress"),
    (eff("192.168.1.0/24", True), "ingress,192.168.1.0/24"),
    (eff("192.168.1.0/24", False), "192.168.1.0/24"),
    (eff("192.168.1.0/24, ingress", True), "192.168.1.0/24, ingress"),
    (webui.describe_allow(webui.parse_allow("")), "Home Assistant ingress"),
    (webui.describe_allow(webui.parse_allow("any")), None),
    (webui.describe_allow(webui.parse_allow("ingress,192.168.1.0/24")),
     "Home Assistant ingress and 192.168.1.0/24"),
    (webui.describe_allow(webui.parse_allow("192.168.1.0/24, 192.168.1.7")),
     "192.168.1.0/24, 192.168.1.7/32"),
    # The panel arrives from the Supervisor's network: a list must not lock it out.
    (reaches(eff("192.168.1.0/24", True), "172.30.32.2"), True),
    (reaches(eff("192.168.1.0/24", True), "192.168.1.7"), True),
    (reaches(eff("192.168.1.0/24", True), "10.1.2.3"), False),
    # Without a Supervisor the list is all there is.
    (reaches(eff("192.168.1.0/24", False), "172.30.32.2"), False),
    (reaches(eff("", False), "10.1.2.3"), True),
    (reaches(eff("", True), "10.1.2.3"), False),
    (reaches(eff("192.168.1.0/24", True), "::ffff:172.30.32.2"), True),
    (webui.describe_allow(webui.parse_allow(eff("ANY", True))), None),
    (junk_plain, [webui.ipaddress.ip_network("127.0.0.0/8")]),
    (junk_supervised, "Home Assistant ingress"),
    (webui.describe_allow(webui.parse_allow("ingress,ingress,192.168.1.0/24,192.168.1.0/24")),
     "Home Assistant ingress and 192.168.1.0/24"),
    # A refused request is told who may come in, and Home Assistant only where it is.
    ("only from 192.168.1.0/24." in refusal(eff("192.168.1.0/24", False)), True),
    ("Home Assistant" in refusal(eff("192.168.1.0/24", False)), False),
    ("through Home Assistant only." in refusal(eff("", True)), True),
    ("only from Home Assistant ingress and 192.168.1.0/24." in
     refusal(eff("192.168.1.0/24", True)), True),
]
bad = [(i, got, want) for i, (got, want) in enumerate(cases) if got != want]
if bad:
    sys.exit("web access checks failed: " + "; ".join(
        f"case {i}: got {got!r}, want {want!r}" for i, got, want in bad))
print(f"web access: {len(cases)} checks pass")

script = re.search(r"<script>(.*?)</script>", webui.PAGE, re.S)
if not script:
    sys.exit("no <script> block found in the page")
tmp = pathlib.Path("/tmp/thbr_webui_check.js")
tmp.write_text(script.group(1))
node = subprocess.run(["node", "--check", str(tmp)], capture_output=True, text=True)
if node.returncode != 0:
    sys.exit("the page's JavaScript does not parse:\n" + node.stderr)
if "\n" in re.sub(r"\\n", "", "".join(re.findall(r"'[^'\n]*'", script.group(1)))):
    sys.exit("a string literal spans a line break")
print(f"page javascript parses ({len(script.group(1))} characters)")
