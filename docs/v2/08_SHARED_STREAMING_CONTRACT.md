# V2 shared streaming integration contract — implementation baseline

Status: agreed API v1 request/response contract. Keep this document identical in both repositories. Runtime implementation and end-to-end verification remain pending; this specification does not claim the live API is deployed.

## Sources and scope
- Recorder: JoethonDev/lecture-automation, feature/lecture-automation-v2; production code baseline main @ 5f696f57e028bbf3166a531995148eba092ca860. All planning decisions in 00 and 06_LIVE_STREAMING.md.
- LMS: JoethonDev/bibleinstitute, feature/lecture-automation-v2 based on integrated development codex/lms-expansion-aligned @ 3cebbc95 (3cebbc95d0b86e7cb09478379ba57273eb105a2d). Default root is older. Existing automation URL root is /api/automation/ (learning_platform/urls.py). Existing upload/publish routes stay intact. The existing calendar maps a date to an offering but does not map rooms/cameras; a local-admin schedule assignment must bind each meeting to a room and camera channel before recorder open is accepted. A single local-admin global enable switch defaults off.
- Single static H.264 native 720p, 12 FPS, 1024 kbps video + 128 kbps mono AAC per room; no DVR audio. 30s local archive files, 6s target MPEG-TS HLS fragments. Audio archive is immutable. one global enable switch controlled by local admin, no additional per-room enable flag. Student active live access ends at actual terminal local stop; no grace. Final transport and archive repair can continue after stop.

## Logical endpoints — suggested concrete v1 names

| Method and path | Meaning |
|---|---|
| POST /api/automation/live/sessions/ | Idempotent open/resume of a scheduled room lecture: 201 new, 200 exact retry. |
| PUT /api/automation/live/sessions/{session_id}/segments/{sequence}/ | One closed live media fragment: 201 new durable write, 200 exact retry. |
| GET /api/automation/live/sessions/{session_id}/status/ | Recorder-initiated pull of committed/missing sequence ranges, remote processing state, requested sources and terminal publication receipt; returns the status fixture below. |
| POST /api/automation/live/sessions/{session_id}/deadline/ | Persist the next effective deadline version, extending by at most 15 minutes. |
| POST /api/automation/live/sessions/{session_id}/stop/ | Persist terminal capture stop independently of pending media; closes student live access when observed. |
| POST /api/automation/live/sessions/{session_id}/complete/ | Persist the final expected manifest and actual coverage, including source gaps, transport gaps and repair provenance. |
| PUT /api/automation/live/sessions/{session_id}/repairs/{request_id}/ | Durable, idempotent upload of one separately identified muxed repair requested by status. Never overwrites an original fragment sequence. |
| POST /api/automation/live/sessions/{session_id}/source-requests/{request_id}/unavailable/ | Durable recorder report that one exact requested source cannot be retrieved. |

Every session route returns the same JSON status object shown below on success. `session_id` is the server-assigned UUID returned by open. A new durable fragment, repair or unavailable declaration returns 201; an exact retry returns 200; an identity, sequence, revision, checksum or unavailable-declaration conflict returns 409. Existing automation errors remain `{"error_code":"..."}`. Invalid input returns 400, unauthenticated requests 401, and retryable disk pressure 503 with `Retry-After: 5`. Reuse the configured X-Key credential only for recorder ingest; no student token is accepted for ingest. Authentication is separate from student playback authorization. Limit requests to the admin-configured meeting, room and camera mapping and safe media/path constraints. Never log the secret or signed media URLs.

## Shared identity and timeline

Use existing stable local lecture ID and actual recording/capture run ID. Server assigns/persists an opaque live session ID, unique on recorder identity + logical scheduled lecture + room; not calendar date, channel number or process PID alone. A reboot or IP change keeps this session ID. Sequence is monotonically allocated per session, never reused by new generations. Preserve original scheduled Cairo date and explicit UTC boundaries. Every interval uses integer milliseconds relative to the agreed capture timeline, half-open [start,end). Save actual duration and media timestamp map; no synthetic timestamp compression or device clock assumption.

Example open request (illustrative IDs and times):
```json
{
  "version": 1,
  "recording_session_id": "stable-local-room-lecture-id",
  "capture_run_id": "stable-capture-run-id",
  "room": 1,
  "channel": 1,
  "offering_id": 42,
  "scheduled_start_utc": "2026-12-22T16:00:00Z",
  "effective_stop_utc": "2026-12-22T19:45:00Z",
  "capture_anchor_utc": "2026-12-22T15:45:00Z",
  "video": {"codec": "h264", "width": 1280, "height": 720, "fps": 12, "bitrate_limit_kbps": 1024},
  "audio": {"codec": "aac", "channels": 1, "bitrate_kbps": 128}
}
```
The backward-compatible calendar event adds `meeting_id` (stable LMS meeting ID), `offering_id`, `live_streaming_enabled` (LMS deployment readiness), and `live_lecture`. `live_lecture` is null when no room/channel assignment exists; otherwise it is `{room,channel,intended_parts}`. `intended_parts` is the LMS admin’s exact 0–2 stable part IDs; an empty list means no lesson mapping. Recorder must never infer a part from offering ID; if parts are empty, retain capture/stop evidence and defer completion processing until an explicit mapping is available. Match the exact meeting ID, room, channel, offering ID and Cairo-local meeting date. The global setting must be enabled before a new capture is opened; disabling it applies to future opens and does not silently stop an active capture. Return stable session identity, committed ranges and accepted deadline version. Same identity and immutable metadata => same result. Conflict => explicit validation error. Do not use DVR ch 5 as authorization for a third lecture.

Session control bodies are strict JSON objects. Deadline: `{"version":2,"effective_stop_utc":"2026-12-22T19:45:00Z"}`; open returns accepted version 1, each new version increments by one, and an exact retry is idempotent. Terminal stop: `{"version":1,"reason":"scheduled","actual_stop_utc":"2026-12-22T19:30:00Z","actual_elapsed_ms":13500000}`. `reason` is `scheduled` or `manual`; a conflicting second stop is rejected. Completion: `{"version":1,"revision":1,"expected_sequence_ranges":[[0,149]],"actual_duration_ms":900000,"source_gap_ranges_ms":[],"transport_gap_ranges_ms":[],"repair_provenance":[],"intended_parts":["part-1"]}`. Sequence ranges are sorted, inclusive and non-overlapping; media-time gap ranges are sorted half-open `[start_ms,end_ms)` intervals. `repair_provenance` is a bounded array of source records and `intended_parts` contains one or two stable part IDs. A later completion may add a revision after repair; a retry of the current revision must have identical normalized JSON.

## Fragment transfer fixture

Every binary PUT has one compact UTF-8 JSON object in `X-Fragment-Metadata`; the encoded header is at most 2048 bytes. Do not send an array or a second body envelope: the request body is only the closed MPEG-TS bytes and `Content-Type` is exactly `video/mp2t`. SHA-256 is over those exact bytes. The server stores the exact normalized metadata object with the durable fragment receipt. Metadata fixture:
```json
{
  "version": 1,
  "session_id": "server-live-id",
  "sequence": 17,
  "generation": 2,
  "start_ms": 102000,
  "end_ms": 108000,
  "duration_ms": 6000,
  "size_bytes": 864000,
  "sha256": "<64 hexadecimal characters>",
  "video_origin": "camera",
  "audio_origin": "m-track",
  "discontinuity": false
}
```
Use source labels to distinguish generated black/silence from actual media: `video_origin` is `camera` or `black`; `audio_origin` is `m-track`, `silence` or `missing`. Duration is a positive integer 1–15,000 ms (6 seconds is the target); preserve `end_ms - start_ms` exactly, including subsecond final HLS tails, with no rounding. Timestamps and sequence start at zero, and sequence is below 6,000 per session. The payload size must match the actual body and SHA-256. Enforce the byte bound from actual body size and duration: at most `min(8,388,608, ceil(3 * 1,152,000 * duration_ms / 8,000 + 262,144))`; the factor covers bounded keyframe/mux bursts over the approved 1,152 kbps combined stream target. Do not use the example size as the limit. Validate MPEG-TS decodability, duration, keyframe/codec and channel identity before live publication. Conflicting duplicate sequence/metadata/hash must not overwrite acknowledged media. Write to a temporary file on the persistent target filesystem, verify, fsync, atomically rename and durably commit metadata; reconcile orphan files/pending rows and lost ACK on restart. ACK means the exact content is durable and verified.

Example status response:
```json
{
  "version": 1,
  "session_id": "server-live-id",
  "committed_ranges": [[0,17],[19,21]],
  "missing_ranges": [[18,18]],
  "capture_state": "recording",
  "live_state": "active",
  "processing_state": "not_ready",
  "accepted_deadline_version": 1,
  "safe_to_delete_local": false,
  "remote_processing": {
    "revision": 1,
    "job_id": null,
    "state": "waiting_for_sources",
    "stage": null,
    "error_code": null,
    "progress_percent": null,
    "requested_sources": [],
    "publication_receipt": null
  },
  "operation_receipt": null
}
```
Sequence ranges inclusive; media time ranges half-open. `remote_processing` is required on status responses. Its revision is an integer from 1 to 2,147,483,647; `job_id` and stage are null or nonempty strings of at most 128 and 64 characters, respectively, with no control characters; `error_code` is null or a stable nonempty server code of at most 64 characters with no controls; progress is null or an integer 0–100; `state` is `waiting_for_sources`, `queued`, `processing`, `review_required`, `failed` or `published`; `requested_sources` contains at most 16 entries. The LMS preserves `stage` and `error_code` for backup or publication blockers even when media children succeeded. A non-null `publication_receipt` is `{revision,lesson_id,part_ids,r2_verified,academic_backup_verified,published_at_utc}`. `lesson_id` is a nonempty string of at most 100 characters; `part_ids` contains one or two unique IDs of 1–100 characters matching `[A-Za-z0-9._:-]`. `published` requires a receipt matching the current revision, both verification flags true and a UTC publication time. `operation_receipt` is null except on the response to a source operation and is `{kind,request_id,revision,sha256,durable}`. Kind is `original_fragment`, `muxed_repair` or `unavailable`; request ID follows the source-request rules below; revision is positive; SHA-256 is null only for unavailable; and `durable:true` confirms the media or unavailable declaration was durably recorded. It is required to reconcile a lost ACK even after the bounded request list no longer contains the request.

The error envelope is the existing LMS `{"error_code":"..."}` convention. Matching sequence/metadata/hash is idempotent success; conflicting identity or checksum is explicit validation/conflict; insufficient disk is retryable and includes `Retry-After: 5`; unauthorized/invalid input must not enter endless network retry. Retry transient delivery immediately then every 5 seconds, oldest missing first per room, one upload in flight per room and fair sharing. Local capture and protected archive must never wait for transport. At local <10 GiB, live remains enabled using bounded 120-second/byte-capped RAM; normal release on durable ACK, oldest queued unacknowledged eviction only on overflow with exact gap evidence. See 09 for exact source-request, repair and unavailable fixtures.

## Recorder-driven source requests, repairs and unavailable receipts

The VPS status response is authoritative for missing media. The recorder polls status; the VPS never calls the recorder or PC. Each source request is `{request_id,revision,source_kind,sequence,start_ms,end_ms,reason,max_size_bytes,expected_sha256}`. `request_id` is a stable 1–100 character string matching `[A-Za-z0-9._:-]`, unique within a session/revision; revision is an integer from 1 to 2,147,483,647. `source_kind` is `original_fragment` or `muxed_repair`. Sequence is 0–5,999 for `original_fragment` and null for `muxed_repair`. For an `original_fragment`, both `start_ms` and `end_ms` are null because the server cannot infer per-sequence times from the completion manifest; the recorder uses its exact local fragment metadata. For a `muxed_repair`, both are nonnegative integer milliseconds within the session's declared actual duration and use half-open `[start_ms,end_ms)` with start < end, based on explicit manifest gap evidence. Never infer a missing fragment's time or duration from neighboring fragments or the nominal segment target. `reason` is `missing_transport`, `source_gap` or `ram_eviction`. `max_size_bytes` is an integer from 1 to 8,388,608. `expected_sha256` is null or 64 hexadecimal characters. Original-fragment requests also obey the fragment duration and byte bounds above.

For an exact requested original fragment, reuse the existing segments PUT, including full metadata/hash/size validation, and send its request ID in `X-Source-Request-ID`. This header is required when answering an original-fragment request and omitted for routine delivery. The requested sequence must match the path and metadata. Never overwrite a committed sequence. A different recovered source must use a repair request and identity.

For `muxed_repair`, PUT one closed MPEG-TS body to `/repairs/{request_id}/`, with X-Key and one compact UTF-8 `X-Fragment-Metadata` object at most 2,048 bytes: `{version,request_id,revision,start_ms,end_ms,size_bytes,sha256,video_origin,audio_origin,provenance}`. The repair must be at most 30,000 ms and 8,388,608 bytes, match the requested half-open interval and optional expected checksum, and pass media/channel/provenance validation before durable ACK. `provenance` is one bounded source record using the same scalar, key and string rules as completion provenance. The idempotency identity is `(session_id,request_id,revision)`; a new durable repair returns 201, exact checksum/metadata retry returns 200 with the same operation receipt, and a conflicting repair returns 409. A repair never has or consumes an original fragment sequence.

When a requested source cannot be recovered, POST `{version:1,revision,reason}` to `/source-requests/{request_id}/unavailable/`. `reason` is `source_missing`, `source_corrupt` or `recovery_not_permitted`. The server durably records the exact request ID/revision and reason; a new declaration returns 201, an exact retry returns 200 with the same operation receipt, and a conflicting identity or reason returns 409. Original-fragment and repair PUT success also return the same status object with `operation_receipt` identifying kind, request ID, revision, actual SHA-256 and `durable:true`; unavailable success returns the same envelope with `kind:"unavailable"`, `sha256:null` and `durable:true`. A status GET without a just-completed operation returns `operation_receipt:null`. No unavailable report fabricates coverage or marks a source committed.

## Stop and completion are different

Persist deadline version and terminal local stop (reason, actual UTC and elapsed ms), send independently of bulk media; retry control event when offline. VPS denies live manifest/segment/progress after terminal stop; player displays “Live lecture ended. Please wait for the recording.” Use persisted deadline on lost stop message, reconcile accepted extensions and actual stop on reconnect. Temporary camera or M-Track failure is not terminal; Windows recovery resumes same planned lecture. No post-stop attendance credit; reject stale player progress and reconcile delayed end notification against actual close. Already buffered bytes cannot be recalled. Backfill remaining media for recording only.

Complete manifest declares expected fragments and exact missing intervals, source gap versus transport gap, actual duration, repair provenance, revision and intended parts. Never silently omit missing audio, or make a generated placeholder count as actual captured source. Use verified original-quality fragments for deterministic processing on the VPS; PC polls status, uploads only missing/requested original or repair media, or reports unavailable; when no source requested it waits for remote processing. VPS never calls the PC. Local Uploaded only from verified full publication receipt, not ingest ACK. Separate review hold for black replacement and both audio sources missing. No publication until all intended parts are verified and review holds cleared. Failed downstream jobs wait for operator retry. Corrections use existing confirmed new upload. Confirm R2, academic backup, publication and reference eligibility before cleanup; VPS temp +24h after all gates, local unused raw +24h, used raw manual, original audio manual only.

## Student-side contract

Use existing Django enrollment and access checks; Nginx protected static manifest and fragment delivery. One live instance/student, atomic second-device replacement; heartbeat 15s, expires 60s. No authorization bypass via static volume path. Cursor separate from unique watched interval union. Existing recorded progress path remains intact. Verified platform outages excluded from required time; individual disconnect not excluded; zero/unknown eligibility or missing configured threshold pending operator review. No recorded playback counted as live after stop. Use measured valid eligible intervals and final editorial mapping; no false attendance.

## First joint acceptance tests

1. Open same local lecture twice, then two rooms; session identity unchanged and distinct rooms.
2. Upload valid fragment, lose ACK, repeat same bytes, simulate conflict and corrupt file; verify one accepted item and stable ranges.
3. Simulate disconnect 5 min while archive and both captures advance. Reconnect FIFO/fair and backfill. No duplicate upload of original-quality media.
4. VPS restart between rename/commit and before ACK; reconcile without false success.
5. Change deadline, reboot, close one room while second continues; terminal stop ends that room's student playback independently of backlog and late delivery. Test lost stop message and late extension.
6. Unauthorized requests, second device, expired heartbeat and late progress. Platform outage versus individual disconnect. Missing threshold/zero denominator => pending.
7. Part 2 upload fails, all hidden; after manual retry and verification publish once; corrected publish fresh request. Test R2 and backup failures prevent deletion.
8. Test under both disk guards and real 100–200 viewer load (250 stress). One VPS processing job, defer under pressure. Test one full-length two-room rehearsal with faults and rollback.

Before implementing, both models should review existing source/routes/tests and agree any adjustments to the proposed fixtures. Record commands and actual observed outcomes. Do not deploy or mutate production until explicit approval.


## Latest approved lifecycle update (2026-12-22)

[09_RAM_FALLBACK_AND_REMOTE_PROCESSING.md](09_RAM_FALLBACK_AND_REMOTE_PROCESSING.md) is normative for independent local-video saving, bounded 120-second/byte-capped RAM fallback, durable ACK, VPS disk-pressure rejection, recorder-initiated status/repair requests, VPS-only deterministic processing for V2 sessions and terminal Uploaded receipts. Its requirements supersede older disk-shedding and local-processing wording. Runtime implementation and validation remain pending.


## Capture-synchronized source and local recovery (approved clarification)

Normal ingress media is already muxed and synchronized at the PC (correct room camera plus M-Track channel). The VPS validates, orders and concatenates/remuxes on the original capture timeline; extract embedded audio only for deterministic analysis, cut both tracks together and publish. Do not run routine A/V combine, synchronization or a second independent audio upload. Exceptional raw DVR/FLAC gap repair uses verified existing timing only where required, preferably on the recorder, and submits a separately identified validated muxed repair. The PC retains its local original muxed A/V archive and immutable FLAC while storage permits, independent of transport buffer ACK; source retention and low-disk exception are in 09 section 6. Recover VPS gaps from local exact fragments or muxed archive first, then eligible DVR/FLAC repair; do not overwrite acknowledged sequence bytes with a different source. No new endpoint or schema is established by this clarification.
