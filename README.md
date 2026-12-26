# Runsten for Home Assistant

Every car [Runsten](https://runsten.app) reads (Volvo, Polestar, Tesla…) in Home Assistant, with
the same entities whatever the brand: battery, range, charge, odometer, doors, windows, lock,
temperatures and position.

The integration reads your account on [my.runsten.app](https://my.runsten.app), Runsten's hosted
offer, once a minute: nothing to expose from your network, no MQTT broker. It reads Runsten's
database, never your car's API, so it does not count against your car's quotas.

## Install

Requires Home Assistant 2025.8 or later (tested with 2026.10).

- **Marketplace (Home Assistant 2026.11 and later) or HACS**: search for **Runsten**, install
  it, then restart Home Assistant.
- **If Runsten is not found there**: add this repository as a custom repository of type
  *Integration*, then install **Runsten** and restart Home Assistant.
- **By hand**: copy `custom_components/runsten` into your configuration's `custom_components`
  folder, then restart Home Assistant.

## Connect

In Home Assistant: **Settings → Devices & services → Add integration → Runsten**, then
**Sign in with Runsten**. Runsten opens in your browser: sign in, check what Home Assistant will
read, and allow it. You come back to Home Assistant through
[My Home Assistant](https://my.home-assistant.io), which asks once for your instance's address.

Home Assistant then appears in Runsten under **Settings → Connected apps**, where you can
disconnect it: Home Assistant then asks you to sign in again. It stays connected as long as it
reads your account at least once every 30 days.

### With an access token

Choose **Use an access token** instead:

1. In Runsten: **Settings → API access → New access token**. Copy the token (it starts with
   `rst_`). It is read-only by default; you can revoke it there at any time.
2. In Home Assistant, paste the token.

Each vehicle becomes a device, named as in Runsten (never by its VIN).

### Free and Plus

The integration works with every offer. On Free, Runsten reads your vehicles once an hour, so
their values change here only once an hour: a repair says so, which you can ignore. Plus reads
them in real time (every minute while driving or charging).

### A self-hosted Runsten

Choose **Use an access token**, open **Advanced settings** in the form and replace `https://my.runsten.app` with your instance's
address, then paste a token of that instance. The integration reads the instance's API,
`/api/v1`, with the same entities; there is no offer and no repair.

If your server uses a private certificate authority (for example, Caddy with
`tls internal`), use the HTTPS address listed in the server certificate. In
**Advanced settings**, paste the issuing authority’s public root certificate
(Caddy’s `root.crt`) into **CA certificate (PEM)**, including the BEGIN and END
lines. Get it directly from your server. Never paste a private key. Home Assistant
stores this certificate with the entry and trusts only that CA for this connection.
It still checks the server name or IP address and certificate validity. Leave the
field empty to use Home Assistant’s usual trust settings. No file mount is needed.

If the root changes, choose **Reconfigure** on the existing integration entry.
Replace the certificate or clear the field to return to the default trust settings.
Home Assistant tests the connection before saving. Keeping the same entry preserves
your charger pairing and pending reports when only the CA changes. Wait until the
current session has been finalized before saving. Reloading the entry discards an
unfinished session, even if you have already unplugged the car.

If the saved token is also rejected, enter the new token and certificate together
when prompted. Replacing the token resets charging consent and clears queued reports
because the new token may belong to another account. Pair the charger again to resume sharing.

## Optional charging measurements

Connect to a server that supports charging measurements over HTTPS. HTTP connections can still read vehicle data. In the integration’s options, enable
**Share completed charging sessions**. Select a cumulative energy sensor (Wh, kWh or MWh)
and a cable-connected binary sensor from the **same dedicated charger**. Use a signal
that stays on during pauses. A shared household meter or the sum of two chargers cannot
identify a session. In Runsten settings, open **Charger installations**, select the saved
place and create a code for Home Assistant. Paste it into **Pairing code** within 15 minutes.
Leave the field blank for an unchanged setup. Each installation needs a separate credential.
If you replace it, generate a new code on the same installation to keep its history.

If approval times out, Home Assistant retries separately while vehicle entities stay
available. If the server accepted the code but the reply was lost, replaying it returns
404 with the error code `charger_rejected`. Other 404 responses keep the pending code
or queued reports for retry. If retries persist, check that the server supports
charger pairing and returns `charger_rejected` for refusals.
When Home Assistant asks for another code, generate one for the same installation.
A new code cancels the previous pairing. Home Assistant never assumes approval.

**Upgrading from a place ID.** Before upgrading either side, leave the old integration
connected until the last completed sessions appear in Runsten. Allow at least a minute
per queued session after connectivity returns. Back up Home Assistant before upgrading.
If reports remain, the integration keeps them locally under the original installation
ID. Only pairing that same ID resumes delivery. A newly assigned ID cannot claim
those reports, even at the same place. For a legacy installation without a matching
ID, check the missing totals against the charger and enter them manually in Runsten.
Turning sharing off or removing the entry clears all retained reports.

**Rolling back.** Older versions can start tracking without pairing and overwrite
retained queues. Before downgrading, disable every Runsten configuration entry in
**Settings → Devices & services** while the current version is installed. Leave
the sharing option unchanged so the queues survive. Keep the entries disabled
throughout the rollback, including the first startup. If you cannot disable them,
do not start the older integration with this configuration.

Stop Home Assistant. Make a fresh, private copy of the entire
configuration directory, including hidden files. Verify that every
`.storage/runsten.charging.<entry_id>` file in the copy matches the stopped
instance byte for byte. Keep this snapshot separate from the pre-upgrade backup.
Do not start the older version against the only copy. To recover, stop Home Assistant,
restore the matching integration and configuration snapshot together, then restart.
Restoring a snapshot also restores its sharing preferences and replaces later changes.
Check consent and pairing before re-enabling entries on the restored version. Never restore reports discarded by opting out.

Sign in again when prompted and approve measurement writes. For token connections,
give the token `measurements:write` before enabling sharing. Replacing a personal
token requires opting in again. Disable sharing to stop new reports and clear the local
queue. Revoke the grant under Connected apps or the token under API access in Runsten.

Home Assistant sends the plug-in and unplug times, charger energy in kWh, resolution,
coverage, place and stable identifiers. Runsten matches the vehicle. No live readings,
household history or charger commands are sent. Completed reports retry after outages.

**Share charging periods** is optional and off by default, including after an
upgrade. Enable it alongside completed sessions to let Runsten distinguish
pauses and multiple charges during one plug-in. Turning it off removes period
details from queued reports. Solar estimates are controlled separately.

By default, the energy meter supplies the start, end
and metered kWh of each delivery period. Consecutive increases form one period.
An unchanged reading separates periods, so a scheduled pause can be distinguished
from a continuous charge. The times reflect meter reports and can differ from the
actual start or stop by a polling interval. No power sensor is required.

If your meter reports every minute but its value changes only every few minutes,
select **Power sensor for charging periods (optional)**. Home Assistant uses the
charger's power (W or kW) locally to time periods. You can leave live sharing off
and the vehicle unassigned. Only the meter supplies kWh.

Power above 100 W starts a period. A reading at or below 100 W or unplugging
ends it at the last active reading (at the stop time for a single reading).
A continuous 200 W tail therefore stays in the same period. A meter increase
can arrive up to three minutes after the period ends without extending it.
Active power reports must be at most 90 seconds apart.

If a meter increase could belong to either side of a pause, Home Assistant
groups the two periods and keeps their combined metered energy. This can happen
when the meter advances within three minutes of the previous period ending
or up to 90 seconds before power resumes. Runsten leaves a grouped period
unassigned if it overlaps more than one possible charge.

Some chargers confirm the final meter increase much later. After the usual
three minutes, Home Assistant checks the increase against all active power
since the last meter increase. If charging restarted while the meter stayed
flat, the check covers both bursts and groups them together. The increase must
arrive within 20 minutes of the first unresolved stop and agree with the
estimate within 10%. Power must read zero during the pause, with reports at
most 90 seconds apart. Some chargers report a low value just before restarting.
After zero, the charger may repeat the same value above 0 W and at most 100 W.
Power must exceed 100 W within 20 seconds of the first low reading. Repeats
add no energy and do not extend the deadline. A different low value or a
return to zero invalidates the estimate. If the checks fail, Home Assistant
sends only the plug-in total.

If an increase spans more than 90 seconds between reports, the baseline is stale,
or the session would exceed 512 periods, Home Assistant sends the plug-in total
without a breakdown. Partial sessions also omit periods. If an older Runsten
server explicitly rejects the new field as unknown, the next upload retries the
same session without periods, preserving its total and any solar estimate.

If Runsten rejects an individual report as invalid, Home Assistant keeps it locally
and lists the affected installation IDs in **Settings → Repairs**. The installation
ID is the middle part of the pairing code. Never share the full code. Each ID
disappears once its last rejected report succeeds. Other reports continue at the usual
pace. Check the meter, its unit and the server version. Reload the integration with
the original installation to retry saved reports once, after new reports. The
original values stay unchanged. Disabling sharing deletes all saved reports,
including rejected ones.
After unplugging, the first minute allows final meter readings to arrive. During
the next minute, a changed or invalid reading marks the frozen total partial.
Reconnecting ends this check early. Later readings cannot revise a finished session.
If the charger clears its session counter within five seconds before or after
unplugging, Home Assistant keeps the last measured total and delivery periods.
A temporary dip to a nonzero value followed by a return to the previous reading
within 90 seconds adds no energy.

While the cable stays connected, the meter or power sensor can briefly report
`unavailable`. It must recover within five seconds of the first such report,
with at most 90 seconds between valid readings. No missing reading is treated
as zero. The charger meter supplies all energy totals.

If the charger meter becomes unavailable, the solar estimate skips that
interval. If the meter misses the deadline or is still unavailable at unplug,
the total is partial. Other missing meter readings, unresolved drops and
resets away from unplugging also mark the total partial.

If only the power sensor becomes unavailable, the charger and grid counters
can still provide the session's solar estimate. If the sensor misses the
deadline or is still unavailable at unplug, the metered total remains
available without the power-based breakdown.

Enable **Meter resets at every plug-in** only if the selected energy counter
starts from zero on every connection. Leave it off for a lifetime meter.
With this option on, a cable sensor reporting `unavailable` has up to five
seconds to return to connected. Within that same window the meter must
report a fresh value at least as high as its previous positive reading.
The two reports can arrive in either order. The 90-second meter limit still
applies. A reset hidden entirely between polls cannot be detected.

A restart or an unconfirmed cable interruption discards the uncertain
session. Sharing starts at the next observed connection. Check totals against
the charger’s independent session counter, including overnight and paused
sessions.

### Live charger power

Enable **Share live charger power** separately from completed sessions. Select the cable sensor, a dedicated power sensor in W or kW and the vehicle that uses this charger. Pair as above. Live-only sharing needs no energy meter. Use this only when the vehicle assignment is reliable. If several cars share the charger, turn live sharing off before changing cars and select the correct vehicle.

While plugged in, Home Assistant uploads power at most once a minute. If the
latest positive reading is already 30 seconds old when an upload is due,
Home Assistant waits for the next report. This keeps a charger reporting
once a minute in sync with uploads. A zero reading goes out at the first
opportunity. With live solar enabled, Home Assistant can wait up to ten
seconds for the grid sensors without delaying an upload past the previous
reading’s expiry.

A steady 7.2 kW counts when Home Assistant receives another report of the same
value. A cached value with no report for 90 seconds expires. Unavailable
readings and failed uploads are skipped. The sensor timestamp, watts and selected
vehicle ID travel to Runsten. No power history is queued. Runsten needs an open
charge at the paired place. Vehicle polling keeps its existing schedule.

For one dedicated charger with solar panels, no battery storage and no other generation, enable **Estimate live solar power**. Select separate non-negative import and export power sensors for the whole property, including the charger, in W or kW. Each sensor must confirm even an unchanged value. A single signed power sensor is insufficient.

The three timestamps must fall within ten seconds of each other and be less than 90 seconds old. Home Assistant reserves solar production for the house first. For example, with 7.4 kW charging and 3.2 kW imported, the charger gets an estimated 4.2 kW of solar power. The allocation and its timestamp accompany the charger reading. When the solar estimate is positive, subtracting it from the charger power reveals the whole property’s grid import at that time. Missing data, negative power or simultaneous import and export leave the split unknown. This setting is independent of the cumulative meters for completed sessions.

Disable live sharing to stop these updates without interrupting completed sessions. A previously received sample can remain visible with its timestamp.

### Estimate solar charging locally

After pairing, enable **Estimate solar charging locally** only for one dedicated
charger with solar panels, no home battery and no other generator. Select separate
cumulative **grid import** and **grid export** counters for the whole property,
including the charger. Do not select production, household consumption, a signed
net meter or a daily balance. All three energy sensors must report totals in Wh,
kWh or MWh with the state class `total` or `total_increasing`. Use fine-grained
meters that report even when unchanged. Coarse rounding or delayed updates can
distort the estimate. Disable this option if the installation changes.

The house gets priority for solar energy. If the charger adds 200 Wh while the
site imports 60 Wh and exports nothing, the estimate assigns 60 Wh to the grid
and 140 Wh to solar. Import above 200 Wh cannot increase the charger's share.
Exported electricity has already left the property and is never counted as charging.

All three counters must report within 10 seconds of one another, at most
90 seconds between matched sets. Missing readings, counter resets and intervals
with both import and export leave energy unattributed. Late charger updates
after unplugging only affect the total. A partial charger session has no split.
When sharing periods, a late meter increase can confirm delivered energy
without confirming its solar share. Grid readings taken after the period ended
cannot establish how much solar power was available during charging.
Runsten receives only estimated grid and solar kWh for the charger, grouped
into up to 288 intervals per session, along with the ordinary completed report.
The household counters stay in Home Assistant. Runsten applies tariffs and
calculates savings when the split and prices are complete.

Turn the option off to remove estimates from queued reports and keep sharing
session totals. Acknowledged reports stay unchanged. If Runsten saved a report
but its acknowledgment was lost, retrying after opt-out replaces that same
report with the total alone and removes the earlier estimate.

## Entities

| Entity | Type | Notes |
|---|---|---|
| Battery, Range, Charge limit, Odometer | sensor | %, km |
| Charging status | sensor | idle, charging, done, scheduled, discharging, error |
| Charge type | sensor | AC, DC, none |
| Charging power | sensor | kW |
| Charging current, Charging voltage | sensor | A, V; for a vehicle that tells them (Tesla, Polestar) |
| Charge time left | sensor | as the vehicle estimates it |
| Last read | sensor | diagnostic: Runsten's latest reading of the vehicle |
| Plug, Charging, Engine | binary sensor | |
| Credential | binary sensor | a problem when the vehicle's credential (Polestar, Tesla) is refused or removed |
| Outside temperature, Cabin temperature | sensor | for a vehicle that tells them (Tesla) |
| Climate setpoint | sensor | for a vehicle that tells it (Tesla) |
| Software | update | the version installed and the one waiting (Tesla, Polestar ID); Runsten installs nothing |
| Software update | sensor | none, available, scheduled, downloading, waiting for Wi-Fi, installing, other |
| Tyre pressures | sensor | kPa, read once an hour; for a vehicle that tells them |
| Tyres | binary sensor | a problem when a tyre has a warning |
| Climate, Preconditioning, Battery heater | binary sensor | for a vehicle that tells them (Tesla) |
| Lock, doors, hood, tailgate, tank lid, windows, sunroof, Sentry Mode | binary sensor | each one the vehicle tells |
| Doors last read | sensor | diagnostic |
| Location | device tracker | can be turned off in the integration's options |

A value Runsten does not know is `unknown`, never zero. While Runsten does not answer, the
entities are unavailable.

### With Runsten's MQTT too

Runsten can also publish to an MQTT broker with Home Assistant's discovery. Both give the same
vehicles as two separate devices: keep only one of them.

## Privacy

Your vehicles' data, their position included, go from Runsten to your Home Assistant only. Turn
the position off in the integration's options (**Configure**) to remove the trackers.

## Development

```sh
uv venv -p 3.14 .venv
uv pip install -p .venv -r requirements_test.txt
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

Run `.venv/bin/pytest -q tests/test_charger_replay.py` to replay charger events
without hardware or a Runsten account. The simulator in `tests/charger.py` drives
Home Assistant state changes and repeated reports against a frozen clock. Use
`await charger.at(60, power=7200, meter=120)` for watts and cumulative Wh at
60 seconds from plug-in. The simulator fires live upload timers between reports.
An empty tick such as `await charger.at(90)` advances the clock without a new
reading. The simulated client records upload times and payloads in
`charger.live` and `charger.sessions`.

### Visual charger replay

Run `.venv/bin/pytest -q tests/test_charger_replay.py --charger-replay` and open
`charger-replay.html` at the repository root in a browser. This local file is
generated from the test run and works offline. It needs no server or extra
Home Assistant installation. Run the command again after changing the integration.

Choose a sensor interruption, a polling offset or a repeated low reading.
Click the chart or step between events to compare charger power with the
last live upload and its age. The dots mark uploads to the mock client.
The final periods come from the completed session payload. The Zaptec replay
reconstructs the published windows with simulated intermediate readings.
Compare the [reported outage](https://github.com/runsten-app/runsten/issues/719#issuecomment-8088367125)
with recovery enabled or disabled, the cable held on or the cable restored last. Step through the third pause to see
the millisecond order of the reports. The initial counter is synthetic so
the meter reads 9.69 kWh at recovery. A discarded session has no final upload,
even when live power was sent.

## Licence

Apache-2.0, see [LICENSE](LICENSE).
