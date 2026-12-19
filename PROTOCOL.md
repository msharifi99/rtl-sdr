# AETHER — backend ↔ UI protocol (the contract)

Server: Python, `python -m server` (from repo root) → http://127.0.0.1:8073
- `GET /` and static files: served from `web/`.
- `GET /ws`: one WebSocket per browser tab. Several tabs may connect; all get the same broadcasts.
- `--demo` flag (or automatic fallback when no dongle can be opened): synthetic radio IQ + simulated aircraft, same protocol, `status.demo = true`.

One RTL-SDR dongle → only one mode is active at a time: `radio`, `sky` or `sat`.

## Server → client, binary frames
Every binary frame starts with a 4-byte header: `[tag, 0, 0, 0]`, payload follows (so payload is 4-byte aligned).

| tag | payload | rate |
|---|---|---|
| `0x01` spectrum | 2048 × `uint8`, bin i covers `center_hz - sample_rate/2 + i*sample_rate/2048` (DC in the middle, low freq left). value = clamp(round((dBFS + 120) * 2), 0, 255) → 0.5 dB/step, 0 = −120 dBFS, 255 = +7.5 dBFS | ~25 fps in radio mode |
| `0x02` audio | `int16` little-endian mono PCM, 48000 Hz, chunks of ~20–50 ms | continuous in radio mode while audio enabled |

## Server → client, JSON text frames
```jsonc
{"type":"status",
 "mode":"radio"|"sky"|"sat",
 "demo":false,               // true when synthetic data
 "device":"RTL-SDR Blog V4", // human name, or "Simulator"
 "center_hz":100000000,      // hardware center (radio mode)
 "sample_rate":2400000,
 "tuned_hz":100300000,       // the demodulated channel
 "demod":"wfm"|"nfm"|"am",
 "gain":"auto"|38.6,         // dB; the CURRENT mode's setting (each mode keeps its own gain)
 "gain_actual":28.0|null,    // dB actually applied: radio "auto" = software AGC's current choice; sky: the manual value or null; sat: "auto" = 38.6
 "gains":[0.0, 0.9, ...],    // valid tuner gains
 "audio":true,
 "squelch_db":-100,          // signal level gate for nfm/am (dBFS); -100 = auto (opens on a carrier)
 "scan":false,               // true while the ATC scan is running (see below)
 "transcribe":"off"|"loading"|"ready"|"unavailable: ...",   // speech-to-text, runs only during a scan on real hardware
 "error":null|"message"}     // e.g. driver missing → UI shows guidance
```
Sent on connect and after every change.

```jsonc
{"type":"signal","level_db":-42.5,"snr_db":18.2}   // tuned-channel strength, ~10 Hz, radio mode
```

```jsonc
{"type":"rds","pi":"8201","ps":"NPO 3FM","rt":"Now playing ..." }  // optional; only for wfm when RDS decoded
// pi/ps/rt are null until known (PI after 2 identical reads, PS after 2 identical full 8-char cycles, RT when complete).
// Sent whenever one of them changes. On every tune/center/demod change the server sends {"type":"rds","pi":null,"ps":null,"rt":null}.
```

```jsonc
{"type":"aircraft",                       // 1 Hz in sky mode
 "receiver":{"lat":52.37,"lon":4.89}|null, // set via location cmd
 "stats":{"msgs_total":12345,"msgs_per_sec":42.0,"aircraft":17,"max_range_km":187.3},
 "aircraft":[{
   "icao":"4840D6",
   "callsign":"KLM1023"|null,
   "lat":52.1|null, "lon":4.7|null,
   "alt_ft":36000|null,
   "gs_kt":451|null, "track_deg":271.5|null, "vrate_fpm":-640|null,
   "squawk":"1000"|null,
   "category":"A3"|null,
   "seen_s":0.4,          // seconds since last message
   "seen_pos_s":1.2|null, // seconds since last position
   "msgs":311,
   "rssi_db":null|-12.3,
   "trail":[[lat,lon,alt_ft], ...]   // oldest first, ≤ 120 points, ≥ 5 s apart
 }]}
```
Aircraft not heard for 60 s are dropped.

## Client → server, JSON text
```jsonc
{"cmd":"mode","mode":"radio"|"sky"|"sat"}
{"cmd":"tune","hz":100300000}      // demod channel; if outside current span, server recenters hardware
{"cmd":"center","hz":100000000}    // hardware center
{"cmd":"demod","demod":"wfm"|"nfm"|"am"}
{"cmd":"gain","gain":"auto"|38.6}
{"cmd":"audio","enabled":true}
{"cmd":"squelch","db":-60}
{"cmd":"location","lat":52.37,"lon":4.89}  // receiver location (browser geolocation), used for local CPR decode + range
{"cmd":"scan", ...}                        // ATC scan, see below
{"cmd":"sat", ...}                         // satellite settings, see below
{"cmd":"sat_stop"}                         // stop the current recording and skip the rest of that pass
```
Unknown commands are ignored. Bad values → a `status` with `error` set.

## Demod bandwidths
wfm 200 kHz channel (with 50 µs de-emphasis, Europe), nfm 12.5 kHz, am 10 kHz.

## Backend notes (clarifications, no wire-format changes)
- `receiver` in `aircraft`: the `location` cmd value; in demo mode with no location set it is the simulator's default (52.3086, 4.7639) so range stats work. Real hardware with no location → `null` (local CPR decode then only works after a global fix).
- Changing `location` in demo mode restarts the simulated traffic around the new point.
- `tune`/`center`: the channel must stay within ±1.05 MHz of the centre; otherwise the hardware recentres so that the channel sits at +600 kHz (span/4) from the centre. `center` outside the tuned channel's range moves `tuned_hz` to centre + 600 kHz. Tuning grid is 25 Hz. Valid range 0.5 MHz – 1.75 GHz.
- `squelch_db` compares against `signal.level_db`; only applied for nfm/am. At -100 it is automatic: opens when the channel is 8 dB above the noise, closes below 5 dB.
- nfm, am and ATC scan audio goes through a voice noise reducer (up to 20 dB less hiss, +10 ms delay). It treats steady tones as noise. wfm is untouched.
- Gain is stored per mode. `gain` cmd sets the current mode's; numeric values snap to the nearest valid tuner gain and `status.gain` reports the snapped value.
- Radio `"auto"` is a software AGC, not the tuner's AGC (which saturates the ADC on strong FM bands): it starts at 20.7 dB, steps down at once when >0.05 % of raw samples sit at the ADC rails or the peak is within ~10 % of them, steps up one step at a time after ~4 s of clear headroom (predicted peak < 78 % of full scale), and won't return to a gain that clipped for 30 s. `gain_actual` follows it (a new `status` is sent on each change). Retune resets the AGC's settling timers.
- Sky `"auto"` runs `rtl_adsb` at its default (tuner AGC); a numeric gain restarts `rtl_adsb` with `-g`. (Measured on real traffic: auto and 49.6 dB give the same message counts.)
- Fallback: `status.demo=true` + `status.error` (driver missing / no device / in use / disconnected); the server re-probes every 5 s and switches to the dongle by itself (a new `status` is broadcast). `--demo` never retries.
- `device` is built from the USB product string, e.g. "RTL-SDR Blog V4 Lite".
- The spectrum hides the RTL's DC spike: each FFT segment has its mean removed and the 3 centre bins are interpolated from their neighbours (a real signal exactly at the centre is hidden too).

## ATC scan (multi-channel airband monitor) — part of radio mode
One 2.4 MHz capture covers many airband channels at once, so the server watches all of them simultaneously (no hopping) and plays the active one.

Client → server:
```jsonc
{"cmd":"scan","enabled":true,
 "channels":[118275000,119225000, ...],   // Hz, 8.33/25 kHz airband channels; all must fit within ±1.05 MHz of one centre
 "lock_hz":null|119225000,                 // listen only to this channel (still report activity of all)
 "muted":[121500000],                      // never play these (still report)
 "threshold_db":8,                         // SNR above each channel's own noise floor that counts as active
 "hang_s":1.5}                             // keep playing a channel this long after it goes quiet
{"cmd":"scan","enabled":false}             // back to normal single-channel radio
```
On enable the server forces demod `am`, recentres the hardware on the midpoint of the channels (status.error if they don't fit), and ignores `tune`, `center`, `demod` and `squelch` while scanning (no error; only `scan enabled:false` ends the scan and restores the previous centre/tuned/demod). Leaving radio mode also ends the scan. Sends a `status` with `"scan":true|false`.

Server → client (~10 Hz while scanning):
```jsonc
{"type":"channels",
 "playing_hz":119225000|null,          // channel whose audio is in the 0x02 stream right now
 "channels":[{"hz":119225000,"level_db":-62.1,"snr_db":21.4,"active":true}],
 "discovered":[{"hz":125745000,"snr_db":24.0,"seen":3}]}  // bursty carriers in the span that are NOT in channels (snapped to the 8.33 kHz grid), most recent first, ≤ 12
```
Audio is the normal `0x02` stream (silence/no frames when nothing is playing). AM per channel uses a ~7 kHz bandwidth (8.33 kHz spacing) with noise-reduced AGC so every voice plays at a similar loudness. Priority when several are active: the one already playing (until hang expires), else highest SNR.

### ATC scan — backend details
- `status.scan` is `true` while scanning. Errors (bad list, channels not fitting ±1.05 MHz) come back as `status.error` with `scan:false`.
- Centre = midpoint of the channels (rounded to 1 kHz), shifted +50 kHz if a channel would sit within 15 kHz of it (DC spike). All frequencies are monitored as given.
- Each channel is measured over carrier ±3.5 kHz (146 Hz FFT bins). The noise floor per channel is tracked per chunk: it falls immediately and rises at 0.3 dB/s, but is never below the median level of the surrounding ±250 kHz (so static that rises everywhere does not open channels), so a carrier longer than ~25 s at 8 dB stops counting as active (data/VOLMET-style steady carriers fade out). Activity has 3 dB hysteresis (off at threshold − 3 dB, min 3 dB) and nothing is active in the first 2 s.
- Playing: the incumbent keeps the audio until it has been quiet for `hang_s`, otherwise the active, unmuted channel with the highest SNR starts. Muted/not-locked channels are still reported. `lock_hz` plays only that channel.
- Audio: while a channel is selected (including the hang time) the normal `0x02` stream continues (silence once the carrier is gone); when no channel is selected **no audio frames are sent**. Switching fades the old channel out over one 40 ms chunk and the new one in over the next. Each channel is AM, carrier-normalised, 300–3400 Hz, with a voice AGC targeting about 0.14 rms (`tanh` limited).
- While scanning a `signal` message is sent for the playing channel (level/SNR).
- `discovered`: grid slots (118.000 + n×8.333 kHz, 7 kHz wide) in the span whose SNR stays ≥ `threshold_db` + 3 for ≥ 0.5 s, that are the local maximum among neighbouring slots, > 5 kHz away from any listed channel and > 12 kHz from the centre. `hz` is the ICAO channel name of the slot (25 kHz channels keep their name; the other two carriers per 25 kHz block are named +10/+15 kHz, e.g. carrier 125.7417 → 125.740). `seen` counts separate bursts; carriers on > 20 s are treated as steady and dropped. Entries expire after 10 min; the 12 most recent are sent.
- Gain: the software AGC starts at ≥ 38.6 dB when the scan starts and steps up every ~1 s (instead of ~4 s) since airband has no strong in-span signals; the per-channel noise floors follow gain steps.

### ATC scan — transcripts
```jsonc
{"type":"transcript","id":"1797175405927-126675000","hz":126675000,"text":"KLM 34KQ contact 124.880","conf":0.93,"final":false}
```
- One `id` per over (carrier on → off; gaps < 0.32 s are bridged, overs < 0.6 s skipped, split at 28 s). While the over lasts the text is redone about once a second with `final:false`; one `final:true` follows its end. `text` is empty when the model was only guessing.
- Runs locally (`faster-whisper`, model `jacktol/whisper-medium.en-fine-tuned-for-ATC-faster-whisper`, 3 GB, downloaded on first use). GPU if there is one, else CPU. The model is loaded when a scan starts and released when it ends. Off with simulated data.

## Satellites (mode `sat`)
Client → server, every field optional; changes apply to the next recording:
```jsonc
{"cmd":"sat","auto":true,"min_el":15,"hz":137900000|137100000,"rate":"72k"|"80k"}
```
Server → client, 1 Hz in sat mode (times are unix seconds, angles degrees):
```jsonc
{"type":"sat","located":true,"orbits":true,"error":null|"message",
 "auto":true,"min_el":15,"hz":137900000,"rate":"72k",
 "passes":[{"norad":59051,"sat":"Meteor-M N2-4","aos":1797212208,"los":1797213023,"max_el":19,"az_aos":25,"az_los":151}],  // next 48 h
 "rec":null|{...pass, "id":"...", "started":..., "el":34, "snr":9.6|null, "best_snr":10.1|null, "lock":true, "locked_s":120},
 "captures":[{"id":"20261213-161154_Meteor-M-N2-4","sat":"...","started":...,"max_el":52,"hz":...,"rate":"72k","best_snr":10.1,"locked_s":540,
              "decoded":true,"decoding":false,"images":["<id>/MSU-MR/x.png"]}]}   // newest first; images are served under /captures/
```
- A pass is recorded by `satdump live` (which opens the dongle itself) from horizon to horizon if `auto` is on, its `max_el` ≥ `min_el` and the dongle is real. `lock` = SatDump is receiving valid frames; stats come from its `--http_server`.
- Leaving sat mode or `sat_stop` ends the recording; decoding is a separate SatDump run that needs no dongle.
- `captures/<id>/aether.json` is written when a recording starts and gets `"decoded":true` after decoding. Recordings with data but without that flag are decoded at the next start.
- Orbits come from CelesTrak at most every 12 h and are cached in `captures/tle.txt`.
