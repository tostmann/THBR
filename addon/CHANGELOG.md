# Changelog

Versions follow the Home Assistant style, `year.month.release`. The firmware
that ships with each release carries its own number, shown on the add-on's page
next to the one installed on the stick.

## 2026.12.48

Firmware 0.1.62. The stick's REST server is now Espressif's own, as published
in esp-thread-br, instead of THBR's fork of it, and it speaks version 2.0.0 of
that API, which names things the way ot-br-posix does. **This needs Home
Assistant 2026.5 or newer**: the Supervisor will not install or update the
add-on on an older one. Under plain Docker nothing checks the version, and
with `THBR_FLASH=upgrade` the container puts 0.1.62 on the stick whatever
Home Assistant runs: with one older than 2026.5, stay on
`tostmann/thbr:2026.12.47` until Home Assistant is updated.
`flash: auto` now updates a running stick in one case: an ESP32-C6 on THBR
older than 0.1.62, once, under the Supervisor. Any other running stick is
left as before: use the button on the add-on's page, or set
`flash: upgrade`.

- **Firmware: the REST server from upstream esp-thread-br (commit 14fee1d)
  instead of THBR's fork.** The two fixes the fork carried have been merged
  there: `/diagnostics` sends the mesh one router at a time instead of
  building the whole answer in memory, and no longer leaks memory when a
  client gives up part way through; `/get_properties` no longer reads past
  the end of the mesh-local prefix.
- **REST API 2.0.0: `/node` and datasets in JSON use ot-br-posix's names.**
  They are in lower camel case now (`networkName`, `extPanId`, `routerCount`,
  and `state` as a word such as `leader`), and a dataset sent as JSON has to
  use these names too. Datasets as hex (`text/plain`) carry the same content
  but now come in upper case; `/diagnostics` is unchanged. Home Assistant's
  OTBR integration reads and writes the new names from 2026.5 on. Home
  Assistant 2026.3, tried here, still loaded the integration but could no
  longer fetch the border router's details. Scripts of your own that read
  `/node` need the new names.
- **New endpoints come with it:** `/api/actions`, `/api/devices`,
  `/api/diagnostics` and `/api/node`, the commissioner's state and joiners
  under `/node/commissioner/`, `/node/coprocessor/version` and
  `/.well-known/thread/br-rest`. Like the rest of the API they take no
  authentication, and some of them change things: they start the
  commissioner, admit joiners or start scans.
- **The add-on reads both spellings**, so its network check and its page work
  with the new firmware and with an older one that has not been flashed yet.
- **Firmware 0.1.61 and Home Assistant 2026.5 or newer: a channel change
  leaves a pending dataset behind that never takes effect.** The firmware
  does not read the names Home Assistant now writes. It answers the first
  such change with 201, keeps the channel, and stores a randomly generated
  network as the pending dataset: another network key, PAN ID and extended
  PAN ID, and neither a pending timestamp nor a delay timer. The dataset
  stays, also through the update to 0.1.62. While it is there, Home
  Assistant 2026.10 and newer refuses every further channel change ("a
  pending dataset is already in place"), and 2026.5 to 2026.9 gets an
  error from 0.1.61. Older firmware was not tried.
- **The add-on replaces such a dataset.** Every five minutes it reads the
  stick's pending dataset. One without a delay timer can never take effect,
  and the add-on puts the network in use in its place: the active dataset
  with its timestamp one higher and a delay of 30 seconds. The firmware lays
  this over the dataset it holds, so every field of the network in use is
  kept, and a field that only the stuck dataset carries is taken over: a
  wake-up channel, say, if the network in use has none. The add-on's next
  look compares the result with the network before and names any field that
  changed. The channel does not change by this: change it again once the
  stick runs 0.1.62.
- **`flash: auto` updates an ESP32-C6 stick on THBR older than 0.1.62 by
  itself, once.** Only under the Supervisor, which installs this release on
  Home Assistant 2026.5 or newer and on nothing older; under plain Docker
  the log says how to update instead. An attempt that failed is not
  repeated by itself. A C5 stick is not updated by itself, because the C5
  build of 0.1.62 has not run on hardware. `flash: never` still writes
  nothing.
- **Documentation: `host_addr` and `stick_addr` do not move the stick.** The
  stick's side of both addresses is fixed when its firmware is built. The
  documentation said the options could be changed; changing them only cuts
  the add-on off from the stick.

Run on the test bench on a C6 stick with two Matter lights in its mesh: the
add-on flashed the firmware, and the stick resumed its network unchanged.
Home Assistant 2026.3 loaded its OTBR integration but could not fetch the
border router's details, as expected. Through python-otbr-api 2.10 and 3.1,
the versions in Home Assistant 2026.5 to 2026.9 and from 2026.11, every read
answered. A channel change to the channel in use, through the library's
`set_channel()` with its default five-minute delay, took effect with both
lights still in the mesh: once through 3.1 with the stick leading the mesh,
once through 2.10 with a light leading it. A light switched before the first
change and after each. With the same mesh about 190 KB of memory stays free,
about 6 KB less than with firmware 0.1.61. The C5 build has not been run on
hardware: the C5 board's USB port stopped answering before it could be
flashed, as described in the C5 note of the documentation.

The stuck pending dataset and the add-on's answer to it were tried on a
second C6 stick, alone in a network of its own. On firmware 0.1.61, a channel
change through python-otbr-api 3.1 left the dataset described above. The
add-on, with `flash: never`, replaced it 72 seconds after starting; about 30
seconds later the active dataset was the one before in everything but its
timestamp, and the add-on's next look said so. With a second such dataset
and `flash: auto`, the add-on left the stick alone under plain Docker and
logged why. With a stand-in Supervisor token in its environment, not under a
real Supervisor, it updated the stick to 0.1.62 at start, then replaced the
dataset the update had carried over, with the same result. A pending dataset
with a delay timer was left alone. Not tried: a stick that is not leading its
network or shares it with other devices, a network in use without a wake-up
channel, and the C5.

This release then ran for 37 hours on the test bench, as the aarch64 image
under plain Docker with `flash: never`, on the C6 stick with the two lights.
The amd64 image is built from the same files and has not run on hardware.
The stick did not restart, and about 190 KB of its memory stayed free
throughout, with no trend; only in samples taken while the add-on walked the
mesh was it 6 to 7 KB less. That walk, every 15 minutes, found both lights
each time, and the add-on's look at the pending dataset, every five minutes,
found nothing to replace.

## 2026.12.47

Firmware 0.1.61, built with ESP-IDF 6.0.3. What THBR does is unchanged; the
firmware takes in upstream bug fixes. Besides that, a `web_allow` list no
longer locks Home Assistant out of the add-on's page, two log lines under
plain Docker no longer speak of Home Assistant, and esptool is pinned.

- **Firmware: built with ESP-IDF 6.0.3 instead of 6.0.1, and with mDNS 1.15.1
  instead of 1.12.0.** THBR's own firmware code is unchanged. Among the
  upstream fixes that reach the stick: its HTTP server now rejects a
  `Content-Length` that does not fit in 32 bits instead of truncating it
  (upstream's fix against request smuggling), and mDNS no longer frees a
  queued packet while cleaning up its action and avoids a stack overflow in
  its SRV and TXT collision checks.
  Run on the test bench on a C6 stick for 22 days: no restart, free memory
  flat, the border router up throughout, and the Bluetooth proxy's link to
  the Matter server never dropped. For nearly all of that time no Thread
  device was in the mesh, so the run says little about device traffic.
  Afterwards a Matter light was commissioned through the stick's Bluetooth
  proxy in 23 seconds and switched over Thread. That was the third attempt:
  the first stopped at its last step (CommissioningComplete went unanswered),
  and why is not established; the second, made without resetting the light
  again, did not connect over Bluetooth. The stick then ran 18½ hours
  overnight with that light and a second one in its mesh: no restart, free
  memory flat, neither light lost its connection to its Matter server, and
  both still switched in the morning. In all of these runs the C6 stick ran
  under an older add-on image; this release's add-on was run for start-up,
  the access rules and flashing only. On a blank C5 board the add-on flashed
  the C5 build, and the border router came up with the Bluetooth proxy
  connected and about 64 KB of memory free (a C6 keeps about 200 KB), watched
  for five minutes. Right after the flash the C5 stayed silent on its USB port
  until it was reset through its EN line — the RST button of a development
  board; a reset over USB did not wake it.
- **Under Home Assistant, a `web_allow` list no longer locks out the add-on's
  own page.** The documentation says the option widens access beyond Home
  Assistant's ingress, but a list of networks replaced the Supervisor's
  networks, so a request through ingress — the add-on's own panel — would
  have been refused with a 403. A list now comes on top of them.
- **Under plain Docker the log no longer speaks of Home Assistant.** With
  `THBR_WEB_ALLOW` set to a list of networks, the line announcing the web
  interface said "(Home Assistant ingress; other sources refused)", and a
  refused request was told the page is "reachable through Home Assistant
  only", although outside Home Assistant there is no ingress. Both now name
  the networks the page answers.
- **esptool is pinned to 5.7.0.** The add-on reads its output when it flashes
  the stick, and an open version range let each architecture's image take
  whatever its build host resolved. Both now carry the version a C6 was
  flashed with in testing.

## 2026.10.46

Firmware 0.1.60. Corrections, most of them prompted by #2: log lines that
reported faults where there were none, a wrong value in the border router's
properties, and two passages of documentation.

- **The setup no longer says Matter devices are commissioned "as usual".**
  Commission them from the Matter server's own web page, not from a phone:
  the Thread network is reachable only from the machine the stick is plugged
  into, and a phone on the LAN has no route into it. On Home Assistant OS the
  Android Companion app stopped at "Checking Thread network connectivity",
  while the Matter server commissioned the same devices (#2, reported by
  @giotanzi).
- **The log no longer says the host cannot learn the route into the mesh.**
  Where `accept_ra` and `accept_ra_rt_info_max_plen` cannot be set on `tap0`,
  the kernel does not take the route from the border router's advertisement,
  and the container installs it by hand; the messages said the host would not
  learn the route at all. As a Home Assistant add-on, which cannot change those
  settings, the line is now a plain note instead of a warning asking for a
  `compose.yaml` volume (#2, reported by @giotanzi).
- **Firmware: only the OMR address is labelled reachable from the host.** The
  check still compared against the mesh-local prefix of the old built-in
  network, so since every stick creates its own network (firmware 0.1.44) the
  RLOC, ALOC and ML-EID addresses carried `<-- OMR, reachable from the host`
  as well.
- **Firmware: the heartbeat shows both interface indices.** Its `infra_idx`
  was the backbone interface's index, not the one the border-router library
  uses, and read as "no mismatch" next to the `MISMATCH` line at start. It is
  now `netif_idx=… library_idx=…`.
- **Firmware: `/get_properties` reports the mesh-local prefix correctly.** It
  copied 17 bytes out of the 8-byte prefix and showed something like
  `fd8f:4fc3:46f6:0:fe80:0:0:0:8ce0/140`. The component THBR builds against now
  carries the fix by @romanstanek (espressif/esp-thread-br#221). Neither THBR
  nor Home Assistant reads that field.
- **The FHEM walkthrough no longer announces example modules.** They left the
  repository in August; its introduction still said two were part of it. The
  walkthrough ends where FHEM begins and names the FHEM module it was tested
  with.

## 2026.10.45

Firmware 0.1.57, unchanged. On Home Assistant OS the add-on now does the one
setup step that the settings page cannot.

- **On Home Assistant OS the add-on puts `tap0` among Home Assistant's
  network adapters itself.** Home Assistant answers mDNS only on the adapters
  its settings name, and the setup asked for `tap0` to be added on the
  *Network* settings page. On Home Assistant OS that page never offers it: it
  lists only the interfaces NetworkManager manages, and a tap is not one of
  them. The step could not be done, and the Thread panel stayed empty (#2,
  reported by @giotanzi). The add-on now sets the list through Home
  Assistant's API — next to the adapters already in use, removing none — and
  posts a notification asking for the one restart that makes it count. It
  asks the same when Home Assistant came up before `tap0` existed. For this
  the add-on has access to Home Assistant's API (`homeassistant_api`).
  Verified on Home Assistant OS 18.2 with Core 2026.9.0: starting from the
  automatic choice, the add-on set the list five seconds after the stick
  answered, and after one restart Home Assistant discovered the border router
  on `tap0`.

## 2026.9.44

Firmware 0.1.57. A Bluetooth fix contributed from outside, and a change to how
the firmware is built, so that the build can be reproduced.

- **Devices that pad their advertisement with zeroes are found.** Some
  peripherals fill the unused rest of the 31-byte advertising buffer with zero
  bytes. NimBLE's parser rejects a field whose length is zero as bad data and
  throws the whole advertisement away with it, so the Bluetooth proxy never
  reported the device and commissioning could not find it. The proxy now
  treats the first zero-length field as the end of the data before parsing.
  Contributed by @Flachzange (#1), who commissioned an ELTAKO ESR64NP-IPM
  through the proxy with it. Reproduced on the bench with a stand-in that
  advertises the same shape — 15 bytes of flags and Matter service data, the
  rest of the buffer zeroes: in 90 seconds the firmware before the fix
  reported it 76 times and never with its service data, because only the scan
  response survived parsing; with the fix the service data arrives, 77 times
  in the same window.
- **The border router component is pinned to a fork.** The `/diagnostics`
  handler that 2026.9.43 fixed lives in `esp_ot_br_server`, a dependency
  resolved at build time — and the fix existed only as a local edit to the
  resolved copy, which is generated and ignored by git. A fresh checkout, or
  any re-resolve of the dependency, would have rebuilt the leak without
  saying a word. `main/idf_component.yml` now pins the dependency to a fork
  carrying the fix, by commit, so a checkout resolves the component this
  release was built from. Verified: with the pin, the component
  resolves byte-identical to the tree 0.1.56 was built from, and the
  diagnostics functions disassemble to the same instructions as the shipped
  firmware.
- The fix has been submitted upstream (espressif/esp-thread-br#219). Once it
  lands there, the fork can go.
- `scripts/release_check.sh` now also asks whether the build is still
  reproducible: whether every git dependency names a version, whether the
  manifest and the lock agree, whether the fix is still present in the
  resolved tree, and whether anybody has edited a resolved component by hand.
- The leak fix was re-verified by aborting `/diagnostics` from the client
  side 1200 times against the patched build, at four points: before the first
  byte, after the first chunk, after several chunks, and in the middle of a
  chunk. The idle heap's allocated block count is unchanged at every one of
  them, and the HTTP server task retains nothing.

## 2026.9.43

Firmware 0.1.56. The follow-up to 2026.9.42: the diagnostics walk no longer
needs the whole mesh in memory at once.

- **The topology is serialised one router at a time.** The REST server used to
  build the JSON for every router before sending the first byte — on a
  16-router mesh about 90 KB of tree on top of the 40 KB of collected
  answers, measured on a live installation taking the stick's free memory to
  its last few bytes for a moment. Now each router is converted, its collected
  answers freed, printed, sent and released before the next one is touched;
  what the heap holds at any moment is the collected answers plus one
  router's JSON, around 6 KB. Both endpoints, `/diagnostics` and `/topology`,
  return exactly what they returned before. Verified against a reader that
  drops the connection mid-reply: nothing is left behind.
- The build instructions in both READMEs now name `THBR_VARIANT=ble`, the
  build that ships. Without it the firmware builds a third smaller, without
  the Bluetooth stack, and nothing but the file size says so. `DOCS.md`
  explains when the add-on walks the mesh for the topology graph.

## 2026.9.42

Firmware 0.1.54. The border router's free heap fell steadily on a large mesh —
about 20 KB a day on a 13-router installation, down to a few kilobytes left
after a week — while a small bench mesh stayed flat. Found, fixed, and the
load that provoked it taken away.

- **A diagnostics reply cut short no longer leaks a router's JSON.** The REST
  server streams `/diagnostics` one router at a time. When the reader had
  already gone by the time the separator between two routers went out, the
  handler returned without freeing the chunk it had just printed: 1.2 to
  1.5 KB per occurrence on a mesh whose routers each carry a dozen routes.
  Every step in the router's idle heap matched one such line in its log, six
  of six. The chunk is freed on every path now, in both handlers, and an
  empty topology entry no longer leaves a JSON object behind either.
- **The add-on's page no longer walks the mesh while nobody is looking.** The
  topology refresh ran every 20 seconds around the clock, page open or not —
  a network-diagnostic request to every router over the air, and on the stick
  one allocation per TLV per router held until the answer is serialised:
  24 KB in 184 blocks every 20 seconds on 13 routers, which is what
  fragmented the heap. It now runs every 20 seconds while the page is open
  (the page polls every five) and every 15 minutes otherwise.
- **The supervisor's mesh check keeps its target.** Finding the address to
  ping cost a full diagnostics walk every five minutes, with a 15-second
  timeout against the firmware's own 30-second collection limit — so on a
  large mesh the reader gave up mid-collection every time, which is exactly
  the case above. The address is remembered and the walk repeated only when it
  stops answering; both readers now wait 45 seconds.
- An investigation build option, `CONFIG_THBR_HEAP_PROBE`, adds a heap census
  endpoint to the firmware (per region, per task, and a caller trace). Off in
  the shipping image; it is how the leak was found.
- `tools/ha_matter_commission.py` takes the dataset TLVs explicitly instead of
  picking the first dataset Home Assistant holds, and the README shows the
  mesh graph.

## 2026.8.41

Firmware 0.1.50. A border router that changes networks could stop answering on
its own address. The cause is fixed in the firmware; two host-side layers keep
the path open should it ever be reached again.

- **The stick's backbone address follows the on-link prefix.** The address that
  makes that prefix on-link for the stick was set once, at start-up — but the
  prefix is derived from the network's ExtPanId, so after a network change the
  address stayed in the old one. The border router then never resolved this
  host's address in the new prefix, and its replies had nowhere to go: packets
  reached it, every check on the link said fine, and its own address into the
  mesh stayed silent. It is kept in step now, and a prefix change moves it.
  Five network changes on the bench, reachable every time, against two of five
  staying silent before.
- **The border router's neighbour entry for this host is kept alive.** A
  neighbour solicitation every ten seconds, sent from the address the kernel
  would choose for the mesh. It has to be that packet: only neighbour discovery
  carries the source link-layer address a neighbour may be learned from, which
  is why pinging the mesh never healed this and rebuilding the link did.
- **A wedged backbone link is rebuilt before the stick is restarted.**
  Restarting the chip takes the mesh down for twenty seconds for every device
  on it; rebuilding the link clears the same state in eight, with the chip
  never restarting. That is now what the second failed check spends, and it is
  verified up to three times before a restart is considered at all.
- **`tools/adopt_dataset.sh` never leaves a stick with Thread switched off.**
  The dataset write ran past its timeout, `set -e` took the script down before
  Thread was switched back on, and the stick sat there disabled — the worst
  outcome a migration tool has. The enable now runs from an EXIT trap on every
  path out, and the write gets ninety seconds, because it crosses a serial
  backbone and was measured taking longer than fifteen.

## 2026.8.40

Firmware unchanged at 0.1.46. Nothing changes on a running installation; this
release is about the build side keeping its own promises.

- **A version that is already published cannot be published again.**
  `scripts/publish_images.sh` asks the registry first and refuses a version it
  already carries. Re-pushing under the same name is the tempting repair when a
  fix lands after a release, and it gives one name two contents with no way for
  anyone to tell which they have. A fix after a release is a new release.
  `THBR_REPUBLISH=1` covers re-pushing an identical build on purpose.
- **`scripts/release_check.sh` names what is sitting here unreleased.** No check
  in the publishing path can see this: at the moment of publishing nothing is
  wrong yet, and the damage is done by the commit that comes afterwards and
  stays — which is exactly how 2026.8.38 shipped without the fix that 2026.8.39
  had to carry. It compares the files that reach users against the last release
  and says what has not been in one, committed or not.

## 2026.8.39

Firmware unchanged at 0.1.46.

- **The setting from 2026.8.38 now actually reaches the stick on an upgrade.**
  The add-on asks the stick where it should offer its Bluetooth, and on a stick
  that has not been flashed yet there is nothing to ask — the endpoint arrives
  with the firmware, which the add-on installs itself moments later. It used to
  take the first answer as final, so a stick upgraded from an older firmware
  kept dialling although both ends were ready. It asks again now, and a flash
  makes it ask again immediately.
- **`matter_addr` is an add-on option.** Under Home Assistant the setting that
  decides both ends of the Bluetooth proxy could not be reached at all, and a
  workaround applied directly to the stick was quietly reverted at every
  restart. Setting it to empty is how a machine with its own Bluetooth adapter
  says it wants neither the forwarding nor the offer.
- A target that is not `host:port` now switches off both ends and says so,
  instead of stopping the forwarding and leaving the stick to dial.
- Restoring saved network data re-arms both checks, so the network change is
  reported while the restore is still the obvious reason for it.
- When the add-on changes the stick's setting it says what was there before,
  and how to make the change take effect.

## 2026.8.38

**Firmware 0.1.46** — the stick can be told to keep its Bluetooth to itself.

- **Where the stick offers its radio is a setting now, not a compiled
  constant.** A host with its own Bluetooth adapter has no use for the offer,
  and until now it could only be half switched off: the add-on stopped
  forwarding, but the stick went on dialling a port nobody served, once a
  minute for the life of the device. `THBR_MATTER_ADDR` decides both ends —
  empty means no forwarding *and* the stick is told to stop asking. With
  nothing configured the firmware leaves the whole Bluetooth stack down, which
  is worth about 44 KB of heap.
- **The setting lives on the stick and survives updates**, under
  `GET`/`POST /ble_proxy` on the info API. It reports where the value came
  from — the stick's own storage or the firmware default — and whether this
  boot started the radio offer at all. It takes effect at the next restart of
  the stick, not immediately: a border router should not restart itself
  because a setting changed. The README explains both ends.
- **Fixes an endpoint outage that never shipped.** Adding the new endpoint
  pushed the info server past its handler limit, and registration fails
  silently there: `/backbone` and `/reboot` answered 404 while everything else
  looked healthy — which would have cost the host its route into the mesh on
  any system that cannot learn it from a router advertisement. The limit is
  raised and every registration is now checked, so the next endpoint cannot
  repeat it.

## 2026.8.37

Firmware unchanged at 0.1.44.

- **The add-on notices when the stick's network changes.** A stick that makes
  itself a random network is right once and a disaster repeated, and the
  firmware cannot tell the two apart: OpenThread reports success on storing
  the network even when the write did not survive, so a stick with failing
  storage runs perfectly and comes up on a *new* network at the next reboot,
  with every commissioned device left behind. The add-on remembers what it saw
  and says so when it changes, naming both explanations — you adopted or
  erased it on purpose, or its storage is not keeping the network. It catches
  an accidental `esptool erase-flash` the same way.
- **If your network is called `OpenThread-ESP`, read the new section in the
  documentation.** Firmware before 0.1.44 had no network of its own: a stick
  with empty storage came up on the one compiled in, together with the
  published default key that every THBR shared. Updating does not repair that
  and cannot, because the update deliberately leaves an existing network
  alone; a private network means forming a new one and commissioning the
  devices again. Networks you created or adopted yourself carry their own key
  and are not affected.
- Two things the previous release changed without saying so: an erased stick
  no longer returns to a known network, which makes the saved network data the
  only way back, and a fresh stick names its network `THBR-` plus three bytes
  of its MAC address — the name to look for in the Thread panel.

## 2026.8.36

**Firmware 0.1.44** — every stick brings up its own Thread network.

- **A new stick no longer joins the one next door.** With no dataset in
  storage the firmware came up on the network compiled into it, and so did
  every other stick built from the same sources: same name, same PAN ID, same
  extended PAN ID, same network key. Two of them within radio range merged into
  a single Thread network, and on separate LAN segments the path between them
  worked in one direction only, because the on-link prefix is derived from the
  extended PAN ID and was identical as well.
- **What it does instead.** On its first start a stick now generates its own
  network — channel, PAN ID, extended PAN ID, mesh-local prefix, commissioner
  key and network key are random, and the name carries the last three bytes of
  the chip's MAC address, so two of them on a desk are told apart at a glance.
  The on-link prefix follows the extended PAN ID and is therefore unique too.
- **Nothing changes for a border router already in service.** The new path is
  only taken when there is no network in storage; an installed stick keeps its
  network, its key and its devices across the update, as it did before.
- Measured with two sticks side by side, the second flashed with its storage
  erased while the first was on the air: it formed its own network rather than
  joining, kept it across a restart, and left the other one untouched.

## 2026.8.35

**Firmware 0.1.43** — the network key stops travelling in the log.

- **The stick no longer prints its credentials.** At every boot the firmware
  dumped the active dataset as TLV hex, because without a serial CLI that hex
  is how a second node joins a network. It is also the network key, it rode the
  UDP log sink into the container's log, and both this page and the README ask
  a user with a problem to attach that log to an issue — while the web
  interface has always refused to show the key. The firmware now names the
  network (name, channel, PAN ID, extended PAN ID, all of it in every beacon
  anyway) and says where the credentials actually live: the web interface, or
  `GET /node/dataset/active`.
- **And the add-on blanks the old line out.** Sticks already in the field keep
  sending it until they are reflashed, so the add-on redacts it on the way into
  the log — including the case where the line arrives split across two
  datagrams and the tail turns up without its label. From this release on, the
  add-on log is safe to attach to an issue.
- **A release cannot ship one firmware and promise another.** `dist.sh`
  replaces only the bundle of the chip it was just run for, and nothing
  compared the results: 2026.8.34 shipped 0.1.42 for the C6 and 0.1.40 for the
  C5 while this file said "firmware 0.1.42" and the docs promised an mDNS fix
  half the users did not get. `publish_images.sh` now checks every bundle
  against the others and against the version this file claims, and stops if
  they disagree. `THBR_ALLOW_FW_DRIFT=1` publishes a deliberate exception,
  which then belongs here in writing.
- The build-time intent check grows the backbone addresses (stick, host,
  netmask): the same class as the proxy endpoint that went stale in 2026.8.33 —
  a string that points somewhere.
- **One release, one firmware number, across chips.** The build counter
  advanced on every build, so a release covering two chips produced two
  different firmware versions — which is how 0.1.42 and 0.1.40 came to sit in
  one image. `THBR_NO_BUMP=1` holds the number for the second and further
  chips of the same release; the counter stays monotonic per release instead
  of per invocation.

## 2026.8.34

**Firmware 0.1.42** — the Bluetooth proxy dials the documented address again.

- **Fixes a regression shipped in 2026.8.33.** The firmware's BLE proxy
  endpoint had reverted to a bench address (`…:5590`) while the add-on's
  forwarder offers `…:5580`, so a stick asked to lend its radio dialled a port
  nobody serves — and said so only in a warning line every sixty seconds. The
  value had been corrected in the source two days earlier; a *generated*
  sdkconfig that had gone stale reintroduced it, because ESP-IDF does not
  re-read its defaults once a generated config exists.
- **The build now notices that.** `scripts/build.sh` checked only the plain
  generated config against its defaults; it checks every variant now, so a
  stale `sdkconfig.ble` or `sdkconfig.c5` regenerates instead of being reused.
- **And a release cannot claim a fix the binary does not have.**
  `scripts/dist.sh` refuses to bundle firmware whose configuration disagrees
  with what the repository says it should be — the reference is the tree
  (overlay, else the Kconfig default), not the build's own copy of it, because
  a stale build is perfectly self-consistent and would pass any check made
  against itself.
- The forwarder now reports a Matter server that takes no proxy radio on the
  ordinary path too, not only when the port is contested. Bridging to such a
  server works at the socket level and fails at the first commissioning, which
  is a long way from the cause.
- Documentation, all of it measured on a live installation rather than
  reasoned: **saving the stick's settings restarts it** (esptool resets the
  chip; the mesh is without a border router for about a minute — the previous
  "pauses for a second or two" was wrong); **commissioning range**, which
  succeeded from -43 to -80 dBm and failed at -95 dBm; and a new section on
  **how many devices a border router can carry** — 48 mDNS slots, about 1.75
  per device, a ceiling near 26, why a full table makes commissioning fail
  with an error that points at DNS instead, and that a factory reset frees no
  slot until the SRP lease expires.

## 2026.8.33

**Firmware 0.1.41** — the border router can carry more than nine Matter devices.

- **`CONFIG_MDNS_MAX_SERVICES` raised from the IDF default of 10 to 48.** Every
  Matter device in the mesh registers a service through SRP, and the
  advertising proxy republishes each one through the firmware's mDNS
  responder; the border router's own MeshCoP service sits in the same table.
  Ten was therefore not an allowance but a ceiling on how many devices a border
  router could carry — and nothing said so until commissioning failed. Measured
  on a live installation: with the table full, a freshly reset lamp joined
  Thread, its SRP registration was refused ("Cannot add more services, please
  increase CONFIG_MDNS_MAX_SERVICES (10)"), the SRP server answered SERVFAIL,
  and commissioning died at operational discovery — a failure that reads like a
  radio or range problem and is neither.
- The limit is a comparison threshold in the responder, not a static
  allocation: the image is byte-for-byte the same size as 0.1.40, and memory is
  only spent per service that actually exists (a few hundred bytes each).
- Also worth knowing for anyone re-commissioning a fabric: a device that is
  factory reset does not deregister its SRP entry. It lingers until the lease
  runs out, and a device that still has power keeps renewing it — so stale
  registrations from a dead fabric occupy slots for as long as the hardware is
  switched on.

## 2026.8.32

Firmware unchanged at 0.1.40.

- `stick_log: quiet` now also drops the border router's `web_api` chatter — one
  "diagnostic collection complete" line every sixteen seconds, and three more
  around it. Measured after 2026.8.31 went out: that release took the stick's
  share of the log from about fifty lines a minute down to thirteen, and
  `web_api` was most of what was left. What stays are the OPENTHREAD lines,
  which say which devices registered, and anything at warning level or above.

## 2026.8.31

Firmware unchanged at 0.1.40.

- **The add-on no longer takes port 5580 away from a Matter server.** The stick
  dials a fixed address on the backbone to offer its Bluetooth radio, and the
  add-on listens there to carry that through. A Matter server run as an
  ordinary container listens on *every* interface, which is the same port, and
  two listeners cannot share it. Until now the add-on kept retrying that bind
  every 30 seconds — so it took the port the moment such a server restarted,
  and from then on that server failed to start with `errno 98`, for good. It
  now waits for the Matter server to answer before taking the port at all, and
  where the server already holds it, stands aside permanently and says so.
  Found on a live installation, where it stopped the Matter server from coming
  back up after a restart.
- A `THBR_MATTER_ADDR` pointing at the forwarder's own address is refused
  instead of forwarding to itself.
- **New option `stick_log`: `quiet` (new default), `all`, `off`.** The border
  router's own web and diagnostics logging is about fifty lines a minute,
  steady, and all of it routine — enough to push the add-on's own lines out of
  a rotated container log within minutes. `quiet` drops that running
  commentary and keeps everything else, warnings and errors included. `all` is
  the previous behaviour.
- Documented what start order means under plain Docker: Home Assistant
  enumerates its network adapters once, at startup, so it must not come up
  before the tap exists. The compose file already says so with
  `depends_on: condition: service_healthy`; started by hand, it is on you. As
  an add-on this cannot happen, `startup: services` covers it.

## 2026.8.30

Firmware unchanged at 0.1.40.

- **The two FHEM example modules are gone, and the walkthrough now ends where
  FHEM begins.** They came out of testing and were never the point: a FHEM
  module for Matter already exists and is further along —
  [fhem-matter](https://gitlab.com/zeppelin1979/fhem-matter), which talks to
  the same Matter server, is installed through FHEM's own update mechanism, and
  was tested here against this setup. Two modules in one niche help nobody, and
  a border router is what this project is for.
- What the walkthrough keeps is the part that belongs to it and holds whichever
  FHEM module someone picks: the stick, the Matter server, the Thread
  credentials it has to be given, and the pairing. Pairing has its own chapter
  now, because it is the one step that cannot happen without the stick's second
  radio: a device fresh out of its box is on no network, so the first
  conversation is over Bluetooth, and only at the end of it does it learn the
  Thread network. Handing the server the Thread credentials no longer needs a
  FHEM module either — the recipe is a dozen lines against the two APIs.

## 2026.8.29

Firmware 0.1.40.

- **The stick could stop connecting over Bluetooth until it was restarted.**
  Two attempts that ended without a link and both connection slots were gone —
  the next request was refused with "no free connection slot" while the device
  sat there being discovered. A connect event that arrived when nothing was
  waiting for it was dropped, keeping the slot and, on success, a link nobody
  would ever close; and losing the link to the Matter server left every
  connection standing although the server had forgotten them. Both are
  released now. It took a third device to hit this.
- **A restarted Matter server left the stick silent.** The client library is
  supposed to notice and dial again; measured twice, it did not — no event, no
  retry, and only a reboot of the stick brought it back. Since a Matter server
  restarts on every one of its own updates, this cannot need a human. The link
  is never quiet by itself, so a minute without a single frame is now taken as
  a dead link and dialled again from the side that owns the socket. Measured:
  noticed after 63 seconds, reconnected and shook hands on its own.

## 2026.8.28

Firmware unchanged at 0.1.38.

- The FHEM walkthrough began in the middle: it assumed a border router was
  already running and sent the reader elsewhere for it. Setting up the stick is
  now its first step, with the container that does it, the two device rules
  without which the port is visible but cannot be opened, and what a working
  one answers.

## 2026.8.27

Firmware unchanged at 0.1.38.

- `fhem/README.md` is now a walkthrough rather than a module description: from
  an IKEA lamp in its box to a switch in FHEM, including installing and running
  the Matter server, and the step that is easy to miss — handing the server the
  Thread network, without which a commissioning runs through certificates and
  fabric and then fails at the last moment. A section on what to do when
  pairing fails names the four messages that actually turned up while getting
  there. The modules are stated to be examples and a base for others to build
  on, with their gaps listed.

## 2026.8.26

Firmware unchanged at 0.1.38.

- **A paired lamp is now a lamp in FHEM.** The module used to write everything
  a node reported as readings on the one server device — complete, and useless
  as an interface. There are now two levels, the way FHEM expects: `MatterWS`
  holds the connection to the Matter server, and the new `74_MatterDevice.pm`
  turns each node into its own device with `on`/`off`/`toggle`/`pct`, its own
  readings and a `state`. Devices appear through `autocreate` on a node's first
  message, and take the product the device reports as their alias.
- **A button can drive a lamp.** Presses arrive as Matter events, not as
  attribute changes — `CurrentPosition` is back to zero before anything could
  act on it — and one press produces three of them. Only the finished gesture
  is passed on, as `ep<n>_press` with `single`, `multi2`, `long`, so a `notify`
  fires once. Measured on an IKEA button and an IKEA lamp.
- `fhem/README.md` walks through all of it with those two devices as they
  actually appear, and says what still does not work: colour is read but not
  written, and a node that stops answering looks like one that answers.

## 2026.8.25

Firmware unchanged at 0.1.38.

- **The FHEM module's pairing field now appears.** FHEMWEB asks a device which
  commands it has by calling `set` with a single `?`; the module counted its
  arguments first and answered with a usage line, so the web interface drew no
  input at all — including the field for the pairing code the module exists to
  offer. Pairing a device from FHEM has since been done end to end: the command
  goes out of FHEMWEB, the stick carries the Bluetooth, and the node turns up
  as readings.

## 2026.8.24

Firmware unchanged at 0.1.38.

- **The forwarder now says what it found.** It binds the host end of the
  backbone so the stick can reach a Matter server on loopback — but a server
  run as an ordinary container usually listens on every interface and already
  covers that address. Then binding fails, and the previous version retried
  in silence for as long as it ran: the stick reported no Matter server every
  minute and nothing on this side said why. It now asks whatever holds the
  port who it is, and says one of three things — the server is already
  reachable and no forwarding is needed, a Matter server answers but reports
  no BLE proxy so commissioning over the stick cannot work with it, or
  something else entirely is on the address the stick dials.
- Matter without Home Assistant is documented: which server accepts a proxy
  radio (`ghcr.io/matter-js/matterjs-server` with `--ble-proxy`) and which does
  not, where it has to listen, and that pairing happens in that server's own
  web page. `compose.yaml` carries it as a service.
- A FHEM module ships in `fhem/`. It turns the Matter server's devices into
  readings and `set` commands and can pair a device from FHEMWEB. Tested
  against one server and one lamp — a starting point, not a finished driver.
- Log lines are written whole. Two threads logging at once ran into each other
  now that the forwarder has one of its own.

## 2026.8.23

Firmware 0.1.38.

- **The stick lends its Bluetooth radio to the Matter server.** A Matter device
  is talked to over Bluetooth LE before it has ever seen the Thread network,
  and plenty of machines running Home Assistant have no Bluetooth: servers,
  most NUCs, virtual machines. The stick has one. Switch `ble_proxy` on in the
  Matter Server add-on's own options and the stick dials its proxy endpoint,
  announces itself, and carries the scan, the connection and the commissioning
  exchange. Nothing to configure here.
- The Matter server publishes its port on the loopback interface only, which
  the stick — a hop away on the backbone — cannot reach. The add-on listens on
  the host end of the backbone and forwards. `THBR_MATTER_ADDR` points it
  somewhere else, or switches it off when empty.
- **Firmware for the C6 and the C5 both ship**, one bundle per chip, and the
  chip found on the port decides which one is written. Refusing a chip the
  image has no firmware for now says which chips it does carry.
- The commissioning exchange asks for a bigger ATT_MTU before reporting the
  link. Reporting the 23 bytes a fresh Bluetooth link starts with made the
  transport cut every certificate into 20-byte pieces — hundreds of round trips
  on a radio that also has Thread to serve, and the exchange stalled. Measured
  on hardware: a commissioning that used to stall now completes in 22 seconds.
- A stick that finds no Matter server used to put six lines in the log every
  five seconds and push everything else out of it within a minute. It now says
  it once a minute and names the address it is dialling. A link that drops
  after being established says it was lost, rather than that no server was
  there.

## 2026.8.14

Firmware unchanged at 0.1.35.

- The page called itself after one chip. It runs border routers on more than
  one, and the chip it is talking to has always been on the page anyway, so the
  heading no longer names a model.
- What the ESP32-C5 does and does not do, from having run one: a network moved
  onto it keeps working, memory is about half, and talking to the chip over its
  own USB port sometimes stops until it is reset.

## 2026.8.13

Firmware unchanged at 0.1.35.

- Replacing the stick left the host routing into the mesh through the stick
  that had been removed. The route was only ever renewed when the network's
  prefix changed; after a replacement the prefix is deliberately the same and
  only the next hop moves, so the old route survived as a black hole that
  looked perfectly healthy. The next hop is now compared too, and a route
  pointing at a border router that is no longer there is repointed.
  Found while moving a network to replacement hardware, which is exactly the
  case the saved settings exist for.

## 2026.8.12

Documentation only. Firmware unchanged at 0.1.35.

- Saved network settings carry the router's whole identity, not only the
  network's credentials: a stick restored from another comes up under the
  original's extended address. That is what lets devices rejoin without
  noticing, and it means two sticks holding the same saved settings must never
  be on the air together. Measured, and now said.
- What is known about the ESP32-C5: the firmware builds and runs on it, but on
  the one tested, writing flash over the chip's own USB port was unreliable
  while the board's UART bridge was not.

## 2026.8.11

Firmware unchanged at 0.1.35.

- Saving and restoring the network settings named a chip, which meant a
  settings file could only be written back to a stick of the same family — and
  esptool refuses outright when they differ. Since the point of the feature is
  moving a network to replacement hardware, that restriction defeated it. The
  chip is now detected rather than asserted, as it should be for reading and
  writing a raw flash region.
- A failed restore now says why, instead of only that it failed.

## 2026.8.10

Firmware unchanged at 0.1.35.

- Example log lines and two source comments carried a hardware address from
  the machine they were written on, and three comments pointed at a file that
  is not part of this repository. Replaced with placeholders and with the
  explanation the reference stood for.
- The script that assembles the published tree is no longer part of it: it is
  maintainer tooling, and the patterns it searches for name what they exclude.

## 2026.8.9

Documentation only. Firmware unchanged at 0.1.35.

- The menu paths were out of date. Home Assistant's own strings now read
  *Apps* and *App store*, not *Add-ons* and *Add-on store*, and the local
  repository is listed as *Local apps* — checked against the frontend's
  translations rather than remembered.
- The add-on's own README still told the reader to click a border router
  offered as a discovery. That claim was corrected in the other two documents
  one release ago and missed here.

## 2026.8.8

Documentation only. Firmware unchanged at 0.1.35.

- The last installation step was wrong. It said Home Assistant offers the
  border router as a discovery; it does not. The router announces itself over
  mDNS and that is what the *Thread* integration listens for, but the *Open
  Thread Border Router* integration — the one that reads and writes the
  network — has no discovery except for Home Assistant's own add-on, so its
  address has to be typed in. Checked against a running installation.
- Installing from the repository needs the repository to be readable without
  credentials; installing from a local copy is described for when it is not.
- A picture of the add-on's page.

## 2026.8.7

Firmware unchanged at 0.1.35.

- The page now says which THBR release it is. It showed the stick's firmware
  version and nothing about itself, which left no way to tell from the page
  whether an update had actually taken effect. The release is baked into the
  image at build time, so it is also right under plain Docker.

## 2026.8.6

Firmware unchanged at 0.1.35.

- **The add-on's web interface answered anyone on the network.** It has to run
  in the host's network namespace for the tap device, which put its port on
  every interface next to Home Assistant rather than behind it — so flashing
  the stick, restarting it and downloading the Thread credentials were all
  reachable without logging in to anything. It now answers only where ingress
  reaches it from, and refuses everything else with a line in the log naming
  the source. The new `web_allow` option widens that on purpose.
- Under plain Docker there is no ingress, so the port stays open as before and
  the container now says so at startup, with the setting to narrow it.

## 2026.8.5

Documentation only. Firmware unchanged at 0.1.35.

- The installation instructions now say to plug the stick in last, on purpose,
  right before choosing it — and to unplug and replug it after a reboot, where
  every port carries the same boot timestamp and the ordering says nothing.

## 2026.8.4

Firmware unchanged at 0.1.35.

- The add-on now also reads which application is on a stick before writing, and
  refuses to overwrite one it did not build. The previous release checked the
  chip, which does not distinguish this stick from any other ESP32-C6 board on
  the same machine — they carry the same chip on the same kind of port.
  Converting such a board is still possible, but has to be asked for.
- With no device configured, the candidate ports are listed newest first with
  how long ago each was plugged in, so plugging the stick in last is enough to
  identify it.

## 2026.8.3

Firmware unchanged at 0.1.35.

- The add-on asks a port what chip is on it before writing anything, and
  refuses unless it is the chip the bundled firmware is for and the one the
  port is named after. Picking the wrong serial device out of the list was
  previously caught only by esptool, late and in words about image headers.
- A device that turns out to be something else is reset back out of the
  bootloader instead of being left in it.
- The log now names the chip the add-on adopted, and a port given as a bare
  `/dev/ttyACM3` is found again by its MAC when that number moves.

## 2026.8.2

Firmware unchanged at 0.1.35.

- Published on Docker Hub, one image per architecture plus a multi-arch tag
  `tostmann/thbr` for running it under plain Docker. Installing the add-on now
  pulls that image instead of building the directory on your machine.
- Step-by-step installation instructions for both ways of running it.

## 2026.8.1

First release. Firmware 0.1.35.

- Runs the border router on the stick and carries the backbone over its USB
  port; installs the route into the mesh itself where the host cannot learn it
  from the router's advertisements.
- Flashes the stick on first start and recovers on its own when the stick is
  unplugged, reset, or stops answering.
- A page in the sidebar: state of the stick and the network, a graph of the
  mesh that can be pulled around, and buttons to write the firmware, restart the
  stick, and save its network settings.
- Saved network settings travel in Home Assistant backups and can be written
  back onto a replacement stick, which moves the Thread network to new hardware
  without re-commissioning devices.
