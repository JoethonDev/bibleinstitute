# V2 shared streaming integration contract — implementation baseline

Status: approved behavior, proposed API v1 field names and route layout. Both repositories must keep this document identical. Validate against actual existing code before adopting routes; agree any necessary changes and update both copies together. No live API exists merely because it is specified here.

## Sources and scope
- Recorder: JoethonDev/lecture-automation, feature/lecture-automation-v2; production code baseline main @ 5f696f57e028bbf3166a531995148eba092ca860. All planning decisions in 00 and 06_LIVE_STREAMING.md.
- LMS: JoethonDev/bibleinstitute, feature/lecture-automation-v2 based on integrated development codex/lms-expansion-aligned @ 3cebbc95 (3cebbc95d0b86e7cb09478379ba57273eb105a2d). Default root is older. Existing automation URL root is /api/automation/ (learning_platform/urls.py). Existing upload/publish routes stay intact.
- Single static H.264 native 720p, 12 FPS, 1024 kbps video + 128 kbps mono AAC per room; no DVR audio. 30s local archive files, 6s target MPEG-TS HLS fragments. Audio archive is immutable. one global enable switch controlled by local admin, no additional per-room enable flag. Student active live access ends at actual terminal local stop; no grace. Final transport and archive repair can continue after stop.

## Logical endpoints — suggested concrete v1 names

| Method and path | Meaning |
|---|---|
| POST /api/automation/live/sessions/ | Idempotent open or resume same room lecture |
| PUT /api/automation/live/sessions/{session_id}/segments/{sequence}/ | One closed live media fragment; checksum and durable write confirmation |
| GET /api/automation/live/sessions/{session_id}/status/ | Committed sequence ranges, missing/invalid ranges, close/processing/publication state |
| POST /api/automation/live/sessions/{session_id}/deadline/ | Persist changed effective recording deadline (15 min extension), idempotent version |
| POST /api/automation/live/sessions/{session_id}/stop/ | Terminal capture stop, independent of pending media; closes student live access |
| POST /api/automation/live/sessions/{session_id}/complete/ | Final expected manifest and actual coverage, including reconciled repair artifacts |

These routes are a design proposal, not discoveries. Reuse existing X-Key automation secret after verifying correct scope; no student token for ingest. Authentication is separate from student playback authorization. Limit requests to authorized lecture mappings and safe configured media/path constraints. Never log secret or signed media URLs.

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
Use the existing LMS scheduling/calendar mapping and IDs instead of inventing offering identity. Return stable session identity, committed ranges and accepted deadline version. Same identity and immutable metadata => same result. Conflict => explicit validation error. Do not use DVR ch 5 as authorization for a third lecture.

## Fragment transfer fixture

Proposed binary PUT with metadata in bounded request headers or agreed envelope; choose one representation in both implementations. Content-Type video/mp2t; SHA-256 of exact bytes. Metadata fixture:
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
Use source labels to distinguish generated black/silence from actual media. Payload size above is only example; max enforced using measured bitrate, real fragment duration + bounded margin. Never use example size as size limit. Validate media decodability, duration, keyframe/codec and channel identity. Conflicting duplicate ID/hash must not overwrite acknowledged media. Temporary file on target filesystem, verify then atomic rename and durable metadata commit; reconcile orphan file/pending rows and lost ACK on restart. ACK means persisted verified content.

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
  "safe_to_delete_local": false
}
```
Sequence ranges inclusive; media time ranges half-open. Agree error envelope with existing API conventions. Matching sequence/metadata/hash is idempotent success; conflicting identity or checksum is explicit validation/conflict; insufficient disk is retryable; unauthorized/invalid input must not enter endless network retry. Retry transient delivery immediately then every 5 seconds, oldest missing first per room, one upload in flight per room and fair sharing. Local capture and protected archive must never wait for transport.

## Stop and completion are different

Persist deadline version and terminal local stop (reason, actual UTC and elapsed ms), send independently of bulk media; retry control event when offline. VPS denies live manifest/segment/progress after terminal stop; player displays “Live lecture ended. Please wait for the recording.” Use persisted deadline on lost stop message, reconcile accepted extensions and actual stop on reconnect. Temporary camera or M-Track failure is not terminal; Windows recovery resumes same planned lecture. No post-stop attendance credit; reject stale player progress and reconcile delayed end notification against actual close. Already buffered bytes cannot be recalled. Backfill remaining media for recording only.

Complete manifest declares expected fragments and exact missing intervals, source gap versus transport gap, actual duration, repair provenance, revision and intended parts. Never silently omit missing audio, or make a generated placeholder count as actual captured source. Use verified original-quality fragments for deterministic processing; transfer only necessary missing original/repair media, not duplicate full video. Separate review hold for black replacement and both audio sources missing. No publication until all intended parts are verified and review holds cleared. Failed downstream jobs wait for operator retry. Corrections use existing confirmed new upload. Confirm R2, academic backup, publication and reference eligibility before cleanup; VPS temp +24h after all gates, local unused raw +24h, used raw manual, original audio manual only.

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
