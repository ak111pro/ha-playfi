# ha-playfi — DTS Play-Fi for Home Assistant

[![Validate](https://github.com/ak111pro/ha-playfi/actions/workflows/validate.yml/badge.svg)](https://github.com/ak111pro/ha-playfi/actions/workflows/validate.yml)
[![Tests](https://github.com/ak111pro/ha-playfi/actions/workflows/tests.yml/badge.svg)](https://github.com/ak111pro/ha-playfi/actions/workflows/tests.yml)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz)

> [!NOTE]
> **AI-generated.** This integration is developed with AI assistants (Claude and OpenAI Codex) for
> its owner [@ak111pro](https://github.com/ak111pro), including the reverse engineering of the
> protocol. It runs in a real Home Assistant installation. Play-Fi has no public API, so a
> firmware or app update can break it at any time. Please report problems as issues.

Experimental [HACS](https://hacs.xyz) integration for **DTS Play-Fi speakers and TVs** on
your local network. Control volume, stereo pairs, Spotify groups and TV audio sharing,
or play music from Home Assistant's local media and DLNA libraries.

The protocol was reverse engineered from the DTS Play-Fi apps and verified against
real speakers; see the [protocol notes](#protocol) below. This project is not
affiliated with DTS.

## Status

- ✅ Discovery: announce broadcast + the devices' own status broadcasts; **auto-discovery** (SSDP)
  offers the setup as soon as a speaker is seen
- ✅ Media player per speaker, source (TV) and stereo pair: track info, cover, play / pause,
  next / previous, shuffle / repeat, volume, mute
- ✅ Aux zone (share the TV's sound) as media player join / unjoin, with **zone volume** and
  per-device **Zone share** (ratio kept by HA, also when the TV remote changes the volume)
- ✅ Stereo pairs: own device, volume, swap left/right, create / disband
- ✅ Volume per speaker / pair, sync delay per device, groups, events, diagnostics
- ✅ Spotify groups: create, rename, delete, add / remove speakers; a "Spotify group" sensor
  per speaker
- ✅ Rename a stereo pair; rename and delete Play-Fi groups (rooms)
- 🧪 **Home Assistant playback** on supported speakers, stereo pairs, TV receivers and
  multiroom music zones. Browse local files and DLNA tracks or use `media_player.play_media`.
  Supported inputs include FLAC, MP3, raw AAC, AAC and ALAC in M4A, and PCM WAV.
- 🧪 **Playback controls** for HA-started music include Pause, Resume, Stop, Seek and
  estimated progress. Temporary queues support Next/Previous, Shuffle, Repeat One/All
  and local M3U/M3U8 playlists. Opt-in gapless playback works with compatible
  standard-quality tracks, including mixed formats and DLNA queues.
- 🧪 **Multiroom music** supports adding or removing listening units while playing and
  switching an active Philips TV audio group to HA music on the same receivers.
- ✅ **Diagnostics** include source and outgoing stream format and bitrate, local
  resync events and per-speaker hi-res permission.
- **Known limits:** estimated position and Seek apply to HA-started playback.
  Play-Fi app room changes take effect at the next app playback start.
  The integration queues individual DLNA tracks and imports playlist files from
  local media directories.

Discovery, volume and zone controls work without playback credentials. Some receivers
require a compatible client certificate and private key for HA-started audio. See
[Playback credentials](#playback-credentials) for setup and help.

Existing control features were live-tested on Philips speakers and a Philips TV.
A supervised standalone local-media test confirmed full-track playback and natural
end-of-track cleanup with the format below. A subsequent stereo-pair test confirmed
audio from both speakers and a clean natural ending after adding the captured
member-link command. Standalone 96 kHz/24-bit and 192 kHz/24-bit full-track playback also passed.
Same-session replacement on both standalone speakers and stereo pairs was verified
with clean audio, persistent app/HA track information and clean endings. Stop and
integration reload also stopped both stereo-pair speakers cleanly.

| Local source format (stereo FLAC, 512-sample blocks) | Single speaker | Wireless stereo pair |
|---|---|---|
| 44.1/48 kHz, 16-bit | Passed | Passed, including replacement and cleanup |
| 96 kHz, 24-bit | Passed | One complete track passed; experimental |
| 192 kHz, 24-bit | Passed | Track finished, with repeated dropouts |

These are results from one hardware setup, not compatibility guarantees. DTS explicitly
excludes wireless stereo pairs from [Critical Listening mode](https://play-fi.com/faq/entry/critical-listening-mode).
The successful 96 kHz pair test does not establish supported hi-res pair operation.
Use 44.1/48 kHz, 16-bit files for the validated wireless-pair path.

A separately tested Play-Fi TV receiver passed full-track 44.1 kHz/16-bit playback,
48 → 44.1 kHz replacement with persistent app/HA metadata, and stop/reload cleanup.
Its 96 kHz/24-bit test was silent despite an accepted stream and HA reporting playback;
192 kHz was not attempted. Keep hi-res permission off on that receiver. The standalone
speaker's hi-res results above do not establish TV receiver compatibility.

## Features

### Media player "Play-Fi"

One per single speaker, per source device (e.g. the TV) and per stereo pair. A paired speaker
has no player of its own (removed when it joins a pair, back when it leaves).

- **Shows** title, artist, album, cover and source of what plays (Play-Fi app, Spotify, DLNA,
  AirPlay); state playing / paused, or playing while in an aux zone. DLNA covers come from the
  media server on the LAN; "<unknown>" tags and Music Assistant's AirPlay sender name are hidden.
- **Volume** (a pair sets both speakers) and **mute** (query 56 with 255; unmute returns to the
  volume before). Announced values outside 0–100 are ignored (a speaker briefly reports 255 or a
  garbage number while the app adds it to a Spotify group).
- **Play / pause, next / previous** (query 31); next / previous follow the source's announced
  buttons. A `denied` answer (speaker busy) is retried once after 1 s.
- **Shuffle / repeat** for Spotify (absolute codes 0–3; repeat on = "all", no repeat-one code)
  and for local files from the app and DLNA (they ignore 0–3: HA sends the shuffle toggle 8 and
  the repeat cycle 9, off → all → one). The speakers never announce shuffle/repeat: the player
  shows what HA set and assumes "off" when the source changes.
- **Join / Unjoin for TV audio**: join speakers on the TV's player to share its sound (an
  open zone is re-opened with the new member list, ~8 s audio gap); unjoin a member re-opens the
  zone without it, the last member or the TV closes it. A stereo pair can only be a member.
  A TV that is switched off refuses ("does not share its sound right now").
- **Join / Unjoin for HA music**: use a standalone speaker's player to select a music
  zone or add followers during playback. Unjoin a follower to remove it while the
  leader continues.

### Zone volume (the TV's aux zone)

- While the zone is open, the **TV's player has one volume slider for the whole zone**: the TV
  via query 17, all members via one query 56 sent to the TV.
- Every unit — the TV, each stereo pair (both speakers always equal), each single speaker —
  plays at **zone level × its "Zone share"** (number entity, 0–100 %, default 100, restored after
  a restart, settable from automations / scenes). A share changed while the zone is open applies
  at once. The ratio survives 0. The player shows the shares as `zone_shares`.
- **TV remote:** the TV changes its own volume and pushes its own member volumes, ignoring any
  ratio. With switch **"Keep zone ratio"** on (default), HA takes the new level from the TV
  (TV volume / TV share) and sets the members back to their shares ~1 s after the last press.
  Off = the TV's own logic. Only HA keeps the ratio: while HA is not running, the TV's own logic
  applies.

### Stereo pairs

- Every stereo pair (multichannel zone) is its **own device** (e.g. "Living Room Pair") with a
  "Speakers" sensor (speakers and channels), a **Volume** number (one query 17 per member, left
  first, restored if one refuses) and a **Zone share** number.
- Button **"Swap left and right"** (query 40 to both speakers; only while both are in the pair).
- Services `playfi.create_stereo_pair` (left, right, name), `playfi.disband_stereo_pair` and
  `playfi.rename_stereo_pair` (pair, name; one query 15 to the left speaker, as the app does).
  A speaker that left on its own leaves a half pair ("Missing 1 Speaker" in the app); the
  "Speakers" sensor then has a `missing` attribute. Devices no longer announced can be deleted.

### Spotify groups

Spotify Connect groups (the app's *Spotify Groups*) appear in Spotify as one speaker. Each
speaker has a **Spotify group** sensor (group name, attributes `leader` and `members`, read
from the announces, so groups made in the app show up too).

- `playfi.create_spotify_group` (leader, members, name, optional volume)
- `playfi.rename_spotify_group` (group, name), `playfi.delete_spotify_group` (group)
- `playfi.add_to_spotify_group` / `playfi.remove_from_spotify_group` (group, members,
  optional volume when adding)

`group` is any speaker of the group. A stereo pair always joins with both speakers. Speakers
play a newly joined member at full volume for ~20 s; the integration holds new members at the
given volume (or their volume before the join) while they join.

### Per device

- **Volume** number (0–100, query 17 to that device; the state is what the device announces).
- **Sync delay** number (configuration, 0–1000 ms): the extra audio delay of the app's
  *Sync Helper* (query 36; shown: the announced `additionaldspdelay`).
- **Group** select: the Play-Fi group (room) the speaker belongs to; selecting another group or
  `None` joins / leaves it. Groups only change what the app lists: a speaker added during
  playback joins at the next start from the app.
- **Stereo pair** sensor: the pair the speaker belongs to, channel and members.
- **Aux zone** binary sensor: on while the device shares its input (role `source`, with `input`
  and `members`) or plays another device's input (role `member`, with `source`).
- **Aux zone change** event (every device, since any speaker or the TV can be a source): `opened` / `closed`, attributes
  `initiator` (`home_assistant` / `external`), `input`, `members` (on `closed`: every speaker the
  zone had). Example: re-sync automatically when the app closes the zone.
- **Keep zone ratio** switch (every device, configuration), see *Zone volume*.
- **Telemetry:** "Playback" (idle / sharing / playing; raw `pstate` as attribute), and as
  diagnostics "Wi-Fi signal", "Connection" and "Firmware update running"; firmware / MCU /
  hardware versions on the device page.
- **Diagnostics** redact known address fields, track metadata and artwork URLs.
  Review device IDs and group names before sharing a download.
- English and German translations.

### Services

Pick devices by name; a stereo pair, or one of its speakers, as aux-zone member always brings
the whole pair.

- `playfi.join_group` (device, group, channel `s`/`1`/`2`), `playfi.leave_group` (device),
  `playfi.rename_group` (group name, new name; one query 11), `playfi.delete_group` (group name;
  query 12 to the group's leader)
- `playfi.add_zone` (device, zone, channel `l`/`r`/`rl`/`rr`), `playfi.remove_zone` (device)
- `playfi.open_aux_zone` (source, members, optional input — empty = the input shared right
  now, else the known one: `AndroidTV` on a Philips TV); a half-open zone is closed on failure
- `playfi.close_aux_zone` (source)
- `playfi.resync_aux_zone` (source, members, input, delay `2` s): close, wait, open again —
  for speakers that drift out of sync with the source
- `playfi.create_stereo_pair`, `playfi.disband_stereo_pair`, `playfi.rename_stereo_pair`
  (see *Stereo pairs*)

### State updates

Every device broadcasts its status on UDP 10102 about every 2.5 s; the integration listens
(only to each device's own address) and updates entities within seconds, also for changes made
in the Play-Fi app. An announce poll every 60 s finds devices that went away, and a refresh
follows each operation. Speakers found later are added automatically; speakers that stop
answering become unavailable. If none answers at startup, Home Assistant retries the setup.

## Install (HACS)

1. Add this repository as a custom HACS repository (category: Integration).
2. Install "DTS Play-Fi", restart Home Assistant.
3. Home Assistant offers **DTS Play-Fi** under *Discovered* as soon as it sees a Play-Fi
   speaker (SSDP); otherwise Settings → Devices & services → Add Integration → **DTS Play-Fi**.
   The config flow sends one announce burst to verify devices are reachable
   (all Play-Fi devices must be on the same LAN/broadcast domain as Home Assistant;
   extra broadcast targets such as a VLAN subnet broadcast address can be configured).
   Only one Play-Fi entry is needed: discovery covers the whole LAN.

**Network:** discovery needs a **broadcast** (speakers ignore pulses sent to their own
address), and the speakers connect back to Home Assistant on the listen port (TCP 10108 by
default). Home Assistant must therefore be on the speakers' LAN directly: Home Assistant OS,
or Docker with `network_mode: host`. A Docker bridge network does not work (Linux does not
forward a container's broadcast onto the LAN). For speakers in another subnet/VLAN, add that
subnet's broadcast address (e.g. `192.0.2.255`) if your router forwards directed broadcasts.

## Protocol

Control frames go to **tcp/10113** on each speaker: Blowfish (ECB, PKCS#7) using the
static key embedded in the DTS Play-Fi SDK, one XML frame per connection, reply
`<api><…>granted</…></api>`:

| query | operation | verified |
|------:|-----------|----------|
| 3  | cancel; with `<source>remoteclose</source>` it closes an aux zone | live |
| 8  | group_add_device    | live |
| 9  | group_remove_device | live |
| 11 | group_rename        | live (sent by `rename_group`) |
| 12 | group_delete        | live (sent by `delete_group`) |
| 13 | add_multichannel    | live |
| 14 | remove_multichannel | live |
| 15 | rename_multichannel | live (sent by `rename_stereo_pair`) |
| 17 | set volume of one device (absolute 0–100, sent to that device's port) | live |
| 36 | extra audio delay in ms ("Sync Helper") | capture-verified |
| 34 | headfi negotiate (aux zone member)      | live |
| 39 | headfi input switch (aux zone open)     | live |
| 40 | multichannel swap (stereo pair L/R)     | live |
| 18 | Spotify group create (one frame per member, leader first) | live |
| 19 | Spotify group delete (to every member); a member change = 19 to the old members, then 18 to the new | live |
| 21 | Spotify group rename                    | live |
| 31 | transport: 0/1 shuffle on/off, 2/3 repeat on/off, 4 previous, 5 next, 6 play, 7 pause, 8 shuffle toggle, 9 repeat cycle (10/11 repeat on/off again) | live |
| 56 | remote volumes (zone volume via the source); volume 255 = mute | live |

Discovery: UDP pulse to port 10102; devices dial back on the configured listen port
and send their announce record (ASCII-hex Blowfish ciphertext).

### Aux zone (share a device's audio input)

Live-verified flow for routing a device's external input (e.g. a TV's aux-in audio)
to other Play-Fi devices — no group or multichannel operations involved, existing
speaker groups stay untouched:

1. query **39** (headfi input switch, `input=<name>`) to the source device,
2. query **34** (headfi negotiate, empty input) for every zone member **including
   the source** — all frames go to the source device's control port, the
   `<deviceid>` element selects the member,
3. teardown: query **3** with `<source>remoteclose</source>` to the source device.

### Playing local audio from Home Assistant

Experimental services `playfi.play_local_media` and `playfi.stop_local_media` control
HA-owned streams. A stereo pair receives one stream through its left speaker. A
joined music zone also shares one sender and queue. Separate playback sessions
have independent timing.

The media players also support **Play media** from HA's Media browser. Browsing
shows folders and supported audio from HA's configured local media directories when
the **Media Source** integration is loaded. Select a standalone speaker, TV or
stereo-pair player, then choose an audio file. This browser/player path uses the
same file validation, per-member hi-res checks, stereo routing and replacement
cleanup as the services. The file's title defaults to its filename without the
extension, and the current volume is preserved.

For an action or automation, use a local Media Source ID, for example:

```yaml
action: media_player.play_media
target:
  entity_id: media_player.living_room_play_fi
data:
  media_content_id: media-source://media_source/local/example.flac
  media_content_type: audio/flac
```

An absolute allowed audio file path is also accepted. Optional `extra` fields are
`title`, `artist` and `album`. Playback uses files from local media directories.

For **DLNA libraries**, add a server to Home Assistant's **DLNA Digital Media Server** integration, then
select a Play-Fi player in the Media browser and open **DLNA Servers**. Select an
audio track in one of the supported formats. Home Assistant resolves the selected
track and downloads it before playback so the same queue, seek and quality sensors
work for DLNA tracks. Queueing checks the advertised resource. Playback resolves it
again and downloads it when selected, including on Repeat. The download closes
with the track. DLNA server playlists cannot be imported as queues.

This supports finite audio files advertised on the configured server's HTTP(S)
origin (same scheme, host and port). Download limits are 45 seconds and 512 MiB.
Redirected resources and separate media origins are outside this playback path.

**Pause, Resume and Stop** are available while this integration owns a local stream;
its source is shown as **Home Assistant**. Pause/Resume use the sender's track-control
commands and require a successful speaker reply. Pauses keep the control session
alive and extend the track's remaining playback time, including after the file has
already been uploaded. Stop uses the same cleanup as `playfi.stop_local_media`.
Pause/Resume remain experimental. Supervised standard-quality tests on a single
speaker, stereo pair and TV covered full-track endings after pause/resume, Stop
and replacement while paused, and integration reload while paused. Playback
started by another app keeps its existing controls.

**Local queues are experimental. Standalone standard-quality tests covered**
full-track A→B playback, Next/Previous while playing or
paused, restart from zero, Stop and integration reload with a pending selection,
and inserting a Next item without interrupting playback. The native app may keep
the paused track loaded until Play starts the selected item. Use the `enqueue`
option of `media_player.play_media` to control an HA-owned queue:

| `enqueue` | Behavior |
|---|---|
| Omitted or `replace` | Play now and replace the complete queue. |
| `play` | Play now while preserving history and upcoming items. |
| `add` | Append without interrupting or resuming the current track. |
| `next` | Insert immediately after the current track without interrupting it. |

Adding to an idle target selects the first item paused; press Play to start it.
Adding to a target playing an external source is refused. Each standalone speaker
or stereo pair has its own queue, limited to 100 entries including history.
Members of a joined music zone share the leader's queue.
Queued files are validated when added and checked again before playback. An
explicit request that fails validation before handoff leaves current playback
unchanged. A failure after the old track is detached can clear the queue; a queued
file that becomes invalid stops and clears it rather than silently skipping it.

Native Next/Previous select another queue entry. Previous at the first entry
restarts it. Next after the last entry ends the queue unless Repeat All is on.
While paused, navigation changes HA's selection at position zero but sends no new
audio. The existing paused track and native app zone stay loaded until Play
replaces that track;
the app may still display the old title until then. Navigating back to the same
entry while paused still restarts it at zero on Play. Selected-but-not-started
items have no active quality reading or seek control.

HA exposes `local_queue_length`, `local_queue_position` (1-based), and
`local_queue_remaining` while it owns a queue. Stop, integration reload, HA restart,
queue exhaustion or playback failure clears it. Queues are temporary and never
restart automatically. The direct `playfi.play_local_media` service replaces any
existing queue on its targets. Volume is preserved across track changes.

HA's Shuffle and Repeat controls apply to its own queue, including a paused
selection. They start off for each new or replaced queue. Shuffle changes the
upcoming order and keeps the current track and history. Add appends, Next inserts
immediately after the selection, and Play Now starts the requested entry. Turning
Shuffle off restores the upcoming entries to their normal queue order.

Repeat One restarts the track after it finishes. Next and seeking to the end
still advance. Repeat All wraps at the end and reshuffles each new pass when
Shuffle is on. Changing these controls leaves playback and pause state intact.

Automatic advancement waits for the pause/seek-adjusted playback-duration estimate
and existing receiver-latency tail. Gapless transitions are a separate opt-in mode
for compatible tracks, described below. Queues support the enqueue and navigation
actions above and are cleared on restart.

Queue ownership checks use the control connection, announced source and target
membership. An external local-media client producing indistinguishable status
announcements cannot always be detected.

Eight supervised standard-quality live cases passed on a standalone speaker:
full A → B playback, paused selection/navigation, Stop/reload cleanup, insertion,
Next/Previous, Play Now queue preservation, Replace, and idle ADD/NEXT selection.
Full A → B playback also passed on a stereo pair and TV, with clean endings and
correct app/progress reporting. Hi-res queue playback and native-app takeover
remain untested live.

HA-started local tracks also expose duration, estimated playback position and its
timestamp, with `media_position_estimated: true`. Duration is rounded up to whole
seconds; position stays within that duration, freezes during sender-controlled
Pause, resets for a replacement and clears when the stream ends or is stopped.
Existing status updates and playback lifecycle events refresh the estimate;
frontends can advance it between reports without additional polling.

This is a sender-clock estimate, not a position measured by the speaker. Changes
made through another controller may make it inaccurate. These timing fields apply
to streams owned by this integration.

**Seeking** is available for ready HA-owned local tracks, using the progress bar or
`media_player.media_seek` with a position in seconds. The sender aligns the target
to a complete FLAC frame and updates the estimated position and remaining lifetime.
Ordinary seeking keeps both connections. A gapless seek keeps the paired control
session and restarts the audio connection. Seeking to the displayed ending
advances to the next queued item, or ends an exhausted queue; while paused it
selects the next item without playing it. Other apps' streams cannot be sought from HA.

Seeking while paused keeps HA paused at the new estimated position. The speaker
seek is deferred until Play because the official app's seek command resumes audio.
Stop, replacement or unload discards a deferred seek without playing it. The first
seek indexes and validates encoded frames in an executor, which can take a few
seconds. Indexing has time and size limits. Failed indexing or source-integrity
checks leave the current playback unchanged.
Seeking rewrites frame headers and checksums to preserve stream numbering and
copies the compressed audio. Seeking remains experimental.

Supervised standard-quality (44.1 kHz/16-bit) HA tests passed on a standalone
speaker, stereo pair and TV: forward/backward seeks, silence and frozen progress after
a paused seek, Resume from the selected position, and a clean natural ending with
progress and connection cleanup. On the standalone speaker, Stop, replacement and
integration reload discarded a pending paused seek cleanly; replacement played the
full new track with correct progress and app metadata. Seeking to the displayed
ending also stopped cleanly. These pending-seek cleanup cases were not separately
repeated on the pair or TV. Hi-res seeking has not been live-validated; the hi-res
limitations below still apply.

Use an absolute audio file path inside an HA media directory (for example
`/media/example.flac`), or a directory explicitly allowed by HA. FLAC requires
valid STREAMINFO with a known sample count.
The service accepts optional artist, album, track and volume (0–100) fields.

Select a local **M3U** playlist from a Play-Fi player's HA Media browser, or pass
an allowed absolute **M3U/M3U8** path to `media_player.play_media` with
`media_content_type: playlist`. The current HA local media browser displays
`.m3u` files. Playlists are UTF-8 text files with one local audio path per line.
Relative paths are resolved from the playlist's directory. The playlist and all
tracks must be in allowed media directories. The importer keeps track order and
duplicates, uses filenames for titles, and supports playlist files up to
256 KiB. It checks all entries before changing the queue. The 100-track queue
limit and the usual Replace, Play Now, Play Next and Add to Queue actions apply
to the entire list.

Use Home Assistant's **Join** action on a standalone speaker to group other
speakers or complete stereo pairs for local playback. You can select the group
while idle, or add followers while a track is playing. Use **Unjoin** on a
follower to remove it. The zone shares one queue and responds to Pause, Resume,
Seek and Stop from its members. Resume a paused track before changing its
members, and stop playback before dissolving the group from its leader. The
selection survives Stop and clears on integration reload or Home Assistant
restart.

To play HA music on the speakers already sharing a Philips TV input,
start the file or playlist from the **TV's** Play-Fi player. HA prepares
the media, ends TV sharing, and starts a local music zone with the same
receivers. A stereo pair stays together. The speakers stop playing TV
audio during the switch. Starting from a follower, or adding a track to
the queue, leaves the TV's speaker group alone.

The local music zone stays selected after Stop. To share the TV input
again, use the normal TV aux controls. If music cannot start after HA
has confirmed the TV group closed, HA attempts to restore that group
when the speakers are still available.

Play-Fi receives FLAC with **512-sample blocks**. Files already using that block size
stream directly. For 16-bit or 24-bit FLAC with other block sizes, the integration
uses FFmpeg in the Linux HA environment to prepare a temporary, seekable copy. It
preserves the sample rate, bit depth, channels and sample count. The original file
stays in your media library. Preparation can delay playback and queue transitions.
It has a 45-second timeout and a 512 MiB limit per input and prepared file. A failed
replacement conversion leaves the current track running.

MP3, raw AAC, AAC or ALAC in `.m4a`, and integer PCM WAV up to 24 bits use FFprobe
and FFmpeg to prepare temporary FLAC with the same sample rate and channel count.
These inputs support mono and stereo. MP3 and AAC decode to 16-bit audio. WAV and
ALAC use 16 or 24 bits as needed to preserve the decoded samples. The selected
track's duration comes from the prepared stream, which also supports the existing
queue, pause and seek controls.

Verified speaker formats include **44.1/48 kHz, 16-bit stereo and 96/192 kHz, 24-bit
stereo** on a standalone speaker. See the earlier validation notes for wireless pairs
and TV output. Changing the FLAC block size preserves the audio format, so the
target still needs to support that format.

Enable **Local media hi-res** only for speakers that support the file's format;
for an experimental pair test, enable it on both members. It defaults off and persists
across reloads. Enabling both switches permits the stream but does not establish
vendor support or reliable hi-res operation on a wireless pair.
Files above 48 kHz or 16 bit require this opt-in. The switch permits the original
sample rate and bit depth.

The **Local media format** sensor describes the FLAC sent to Play-Fi, for example
`FLAC · 192 kHz · 24 bits · 2 channels`, with codec, sample rate (Hz), bit depth,
channels and hi-res attributes. **Local media bitrate** is a separate numeric
sensor in kbit/s showing the average compressed bitrate, including FLAC metadata.
For FLAC sources it uses the original file. For other inputs it uses the prepared FLAC.
It is not instantaneous network throughput. These are sender-side file details;
actual speaker decoding/output is not measured. Both sensors become unknown when
the local track ends or is stopped and do not describe externally started Spotify,
AirPlay or TV audio. Speakers and stereo-pair devices each get the sensors.

**Local media resync events** counts the reports received by HA during the
current sender session. It starts at zero, includes the last report time when
available, and clears when the session ends. Members of a fixed zone show the
same count. The reports indicate resync activity and do not measure timing
offset between speakers or cover externally started playback.

**Audio source format** and **Audio source bitrate** describe the original file
on the same speaker and stereo-pair devices. The format includes codec, sample
rate, channel count and source bit depth where defined. The container is an
attribute, so AAC in M4A and raw AAC can be distinguished. For MP3 and AAC, the
source has no fixed PCM bit depth. Source bitrate is the average whole-file
rate, including metadata, based on the track duration. These sensors follow
active HA-started playback and clear with the current media sensors.

#### Playback credentials

Playback pairs over TLS on TCP 10109, then sends cleartext FLAC on TCP 10110.
Some speakers require a client certificate. Supply your own certificate and key
files under **Configure → Upload certificate and key**. The files must be compatible
PEM credentials you already possess; password-protected keys are not supported.
The certificate/key pair and size limits (256 KiB/64 KiB) are checked before saving.
Invalid uploads preserve the previous settings. Existing absolute file paths remain
available under **Use existing file paths**, without copying those files.

If you need help finding out how to obtain compatible credentials for your own
speakers or importing files you already have, feel free to
[open an issue](https://github.com/ak111pro/ha-playfi/issues/new).
Include your speaker model and the setup step where you got stuck. Keep certificate
and private-key files, app packages and other secrets out of the issue.

Uploads are stored as private files inside the HA configuration directory
(`.storage/playfi_credentials/`), with directory permissions 0700 and file permissions
0600. Config entries contain paths only. Uploads are part of that configuration's
backup policy; the integration never adds their contents to diagnostics or logs.
Replacing or forgetting credentials leaves existing playback undisturbed. Uploaded
files, including previous generations, stay privately stored until the integration
is removed. Removal waits for upload/check work and stops remaining local senders
before deleting managed files; if safe cleanup fails, the private files are retained.
Externally supplied files are never deleted by this cleanup.

**Test connection (no audio)** explicitly checks a selected idle speaker using the
saved credentials. It sends no playback or pairing commands and changes no volume.
The bounded TLS check waits for early rejection after the client handshake; a passed
check is not a full playback test. Play a track separately to verify audio.

Control-only installations need no credentials. With both paths empty, playback
attempts certificate-free pairing; a refusing speaker returns a service error.
Credentials are loaded directly at playback time. This integration does not obtain
credentials from apps, extract vendor material or redistribute credentials. Legacy TLS
compatibility is limited to this speaker session; the speaker's server certificate
is not verified.

Starting another file on the same compatible target keeps the paired control
session, closes the old track's audio socket/source, then starts a fresh track
handshake and audio connection. It preserves the current volume unless a new
volume is explicitly supplied. A changed target, address, membership or credential
configuration requires a fresh session. Failed validation leaves the old track
playing. Stop, reload and unload close the sender session. At file EOF the control session stays alive for the
remaining track duration and the speaker's reported AV latency so buffered audio can
finish; paused time does not count towards this ending. Pause/Resume are exposed
through the native HA media-player actions, including seeking for ready owned
tracks as described above.

#### Gapless playback

To try gapless transitions, start a local playlist with
`media_player.play_media` and set `extra.gapless: true` in the action data.

```yaml
action: media_player.play_media
target:
  entity_id: media_player.play_fi
data:
  media_content_id: /media/example.m3u
  media_content_type: playlist
  enqueue: replace
  extra:
    gapless: true
```

Consecutive standard-quality tracks with matching sample rates and channel
counts can share one continuous 16-bit FLAC stream. Play-Fi accepts the same
source formats as ordinary playback, including MP3, AAC, M4A and WAV, and
decodes each track before joining the run. The track marker can precede the
exact audio boundary by up to one frame.

For DLNA gapless playback, use `media_player.play_media` with each track's
DLNA Media Source ID on an idle player. Set `enqueue: add` for each track and
`extra.gapless: true` on the first. Then call `media_player.media_play` to
start the queue. Eligible successors are fetched from the configured DLNA
server before playback starts. Keep the queue filled before pressing Play
to include its first transition in the prepared run.

The sender prepares the compatible run before audio starts, so longer
albums can take longer to start. Gapless preparation has a 512 MiB input
limit and a two-minute time budget. Incompatible tracks or tracks outside
the prepared run use the normal queue path.
Once the receiver has buffered a successor, Play Next, Shuffle and Repeat
changes apply after that track.

Seeking during gapless playback pauses audio while the sender prepares
the remaining tracks. It restarts audio on the same Play-Fi control
session and retains the current track's original duration and queue
position. If a successor was already buffered, its prepared audio is buffered
again so the track can follow without a gap. Seeking while paused updates the
displayed position and prepares playback when you press Play.

AirPlay and Chromecast remain alternatives for playback through Music Assistant.

## Development

Issues and pull requests are welcome, also reports from other Play-Fi brands and models.

```bash
pip install -r requirements_test.txt        # protocol tests only
pip install -r requirements_test_ha.txt     # + Home Assistant tests (Python 3.14)
pytest -q
ruff check . && ruff format --check .
```

## Disclaimer

Unofficial implementation of an undocumented protocol; it may break with firmware
updates. Use at your own risk — group/zone changes affect real speakers.
