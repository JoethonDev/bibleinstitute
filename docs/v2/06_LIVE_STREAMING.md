# Live streaming — shared recorder and Bible Institute LMS integration

Status: approved product behavior consolidated from planning rounds and earlier live-streaming-implementation.md; implementation is partial and runtime verification is pending. The LMS branch currently has durable ingest and a protected student playback path, but downstream processing, publication, backup gates and attendance threshold remain unfinished. This document is the cross-repository handoff for implementation. Latest V2 decisions supersede older numerical and operational proposals. Keep the existing deterministic algorithms and infrastructure, KISS.

## 1. Source and target repositories

- Local Windows: JoethonDev/lecture-automation, feature/lecture-automation-v2. See 00 (Round 1, 8, 9, 10 and Phase 5–6), 01 source inventory, 02 operator dashboard and 04 acceptance A17, A26–A35 and A41.
- Remote: JoethonDev/bibleinstitute, feature/lecture-automation-v2 based on integrated development codex/lms-expansion-aligned @ 3cebbc95d0b86e7cb09478379ba57273eb105a2d. Default root is older. Current baseline includes management_system/automation_api.py, automation_urls.py, models.py, progress_activity.py, utils/attendance.py, templates/lesson_stream.html and nginx/default.conf. Older root-only scheduled_lessons.py is not present on this baseline. See LMS docs/v2/00_LMS_IMPLEMENTATION_PLAN.md for source evidence. Do not assume student live delivery is implemented.
- Existing local app/api/live.py and app/api/streaming.py are for monitoring/preview. Do not confuse them with student broadcasting.
- Earlier saved live-streaming-implementation.md (2026-12-16) remains background; its 3 Mbps, 75% attendance, 30-minute post-lecture grace, transfer-confirmation and alert defaults are superseded. Six-second HLS is now approved. See below.

## 2. Approved functionality

```mermaid
flowchart LR
  C[DVR cameras] --> PC[Windows capture]
  A[M-Track: single two-channel input] --> PC
  PC --> F[Immutable 30s stereo FLAC]
  PC --> M[30s per-room A/V local archive]
  PC --> S[Short live fragments / durable delivery spool]
  S --> I[VPS durable ingest]
  I --> H[Protected HLS / Nginx]
  H --> U[Eligible LMS students]
  U --> W[Attendance coverage / Django]
  M --> I
  F -. read-only repair media .-> I
  I --> P[Existing deterministic processing on VPS]
  P --> R[Existing LMS publishing and verified R2]
```

- One scheduled broadcast per enabled room, independent failure and recovery. Two simultaneous rooms normally, one on a single-room day. No additional student-facing encoding per viewer. One quality per room; no ABR. Shared Django VPS with existing reverse proxy and worker infrastructure, no extra media server or broker.
- Audio-critical local capture: one M-Track acquisition, immutable original two-channel FLAC, room-specific mono AAC 128 kbps in A/V; ignore camera audio. Use compatible camera video copy. If transport/player compatibility needs conversion, benchmark it. Never block audio/archive on student delivery.
- Local archive files target 30 seconds. Live must begin without waiting for them to close; create independently finalized 6-second keyframe-aligned HLS MPEG-TS delivery fragments. Normal live latency target 15–30 seconds; verify actual GOP and player compatibility. Do not open camera or audio device again just for live packaging.
- Video fault: black screen with the correct room audio; recover camera automatically. Actual audio loss: continue video capture/live and mark missing audio; derivative silence only to support playback if necessary, never count it as real audio. Distinguish signal silence from lost capture.
- Automatic capture/transport recovery. Internet/VPS interruption leaves local recording running. Backfill locally captured missing live fragments DURING the lecture, do not wait for post-processing. No false promise of seamless live during a network outage. DVR historical repair is a different operation: only after that room closes, only for intervals with valid matching audio.
- Reconnecting student resumes last watched position when available. New authorized session automatically replaces prior session, one active session per student across platform. Only eligible/enrolled students. Keep watched coverage across refresh/device transfer; no duplicate credit.
- Attendance uses unique eligible lecture content actually watched; exclude confirmed platform outages and approved breaks/cuts, never personalize denominator for one student's bad internet. Use existing LMS configured threshold, otherwise hold attendance pending and request threshold. Preserve existing attendance/report semantics.
- VPS performs deterministic analysis on concatenated captured A/V and publishes one/two parts via existing contract. No routine combine stage, no Gemini. If final output has black replacement footage, review before publication. Missing both audio copies: recommend exact cut and await confirmation. First downstream attempt automatic, subsequent processing/upload failure alerts and waits for operator retry. All intended parts stay hidden until verified and review complete. Correction to published lesson uses confirmed existing fresh-upload request.
- 10 GB guard both hosts. PC may skip video to protect audio; resume only at >=15 GB for 60 continuous seconds and safe remaining audio reserve. No VPS storage telemetry today; implement actual readings before displaying. Local unused video eligible 24h after successful publication, verified R2 and backup, no refs. Raw video used in final kept until explicit deletion. Original FLAC never auto-deleted. Keep current and previous verified output versions. Never delete live spool until validated server acknowledgment and applicable retention/repair safeguards are satisfied.

### Confirmed main-stream target (final operator target)

| Setting | All configured cameras (DVR channels 1, 2, 5) |
|---|---|
| Video encoder | H.264 Main |
| Resolution | 1280x720 for all channels; primary only, no fallback resolution |
| FPS | 12 |
| Video bitrate limit | 1024 kbps |
| Room AAC audio | 128 kbps mono from the assigned M-Track channel |
| Quality / encoding interval | Retain current 5 / 1 unless a tested change is necessary |
| GOV length | 24 where supported; verify actual keyframes (nominal 2s) |

Final approved target: H.264 1280x720, 12 FPS, 1024 kbps and GOV 24 where supported for all configured cameras (DVR channels 1, 2, 5), primary only with no fallback resolution, plus mono AAC 128 kbps per room. This is the final camera-resolution reconciliation; it is a documentation target only and does not authorize physical camera writes. Shared docs 08/09 and the live delivery/repair transport profile already use the same 1280x720 profile; reconcile any camera setting change jointly before writing to physical cameras. Bitrate is a configured limit, not a guarantee of sustained measured bitrate. Test readability of projected slides and small board text; keep 1024 kbps even when quality is limited and report the limitation. No DVR changes performed here.

Operator-provided ONVIF snapshot (observed current configuration, not the approved target; channel 2 currently reports 3072 kbps):

| Channel | Main token | Main configuration | Sub token | Sub configuration |
|---|---|---|---|---|
| 1 | 00100 | H.264 Main, 1280×720, 12 FPS, 1024 kbps, GOV 24 | 00101 | H.264 Main, 720×576, 12 FPS, 512 kbps, GOV 24 |
| 2 | 00200 | H.264 Main, 1280×720, 12 FPS, 3072 kbps, GOV 24 | 00201 | H.264 Main, 720×576, 12 FPS, 512 kbps, GOV 24 |
| 5 | 00500 | H.264 Main, 1280×720, 12 FPS, 1024 kbps, GOV 24 | 00501 | H.264 Main, 352×288, 6 FPS, 128 kbps, GOV 16 |

All report quality 5, encoding interval 1 and G711 μ-law at 8kHz mono; ignore DVR audio. CBR/VBR mode unavailable from supplied calls. Stored Nov 18 probes report HEVC, so run fresh ffprobe on actual token/RTSP paths and compare; do not infer encoder from ONVIF or stale DB alone. Camera 5 is a configured source, not authorization to enable a third simultaneous lecture. Keep existing room assignments. Approved preview target: H.264, 720×576, 6 FPS, 256 kbps, GOV 12 where supported; retain verified fallback for unsupported channels.

## Final streaming questionnaire — 16 approved answers

1. Camera main-stream configuration: H.264, 1280x720, 12 FPS, 1024 kbps and GOV 24 where supported for all configured cameras (DVR channels 1, 2, 5), primary only with no fallback resolution, plus mono AAC 128 kbps per room. Shared live transport docs 08/09 remain unchanged.
2. Keep video bitrate at 1024 kbps regardless of reported readability limitations, and report quality limitations.
3. Approved common preview profile as above with verified fallback.
4. Six-second keyframe-aligned MPEG-TS HLS fragments.
5. Normal live latency target 15–30 seconds.
6. HTTPS upload of closed fragments, checksum, durable ACK, status and completion.
7. Oldest missing first per room, one concurrent transfer per room, fair sharing, immediate attempt then every five seconds on failure.
8. One global live-streaming switch for scheduled lectures; no per-lecture configuration required. Keep off until integration acceptance and explicit production go-ahead. Proposed simple behavior: enabling/disabling applies to future scheduled broadcasts; recording remains independent. If a live disable control is needed, implement as an explicit live-stop command without stopping capture.
9. Student live playback and attendance end when the local room terminally stops recording (normal scheduled/manual stop, including accepted extension; temporary component failure/reboot inside the active window is not terminal). Display “Live lecture ended. Please wait for the recording.” No post-stop grace period. Stop manifest and segment authorization and reject attendance beyond actual stop. Send a small idempotent close event separately from media backlog, reconcile on reconnect, and use the persisted accepted stop deadline as the VPS fallback if no close arrives. Synchronize extensions and warn on disagreement. A network outage can delay an unexpected early stop notification; reconcile using the authoritative terminal timestamp and never promise instantaneous remote knowledge. Already buffered media cannot be recalled; player must stop when end status arrives. Complete missing media for final processing only.
10. Exclude confirmed platform outage time; calculate attendance over remaining eligible time; manual review if eligibility is unknowable, zero eligible time or configured threshold absent.
11. Student heartbeat every 15s, inactivity expiry after 60s; automatic authorized second-device replacement remains binding.
12. Django enrollment/authentication and Nginx protected static HLS delivery; protect playlist and fragments.
13. Use verified original-quality live fragments for processing, without a duplicate full video upload; send only required missing source/repair media.
14. Disposable VPS temporary files eligible for removal 24h after verified publication, R2, backup, terminal live closure and no active references; recheck at deletion. Do not confuse this with local protected raw media.
15. Prioritize ingest/live and normal LMS workload; initially one VPS processing job, defer when resources pressured.
16. Reuse existing X-Key convention if verified, stable capture/session IDs, versioned manifest and shared fixtures; add only missing endpoints.

Implementation choices such as exact route names, field schemas, payload limits, actual supported device settings, authorization cache implementation, measured VPS capacity and existing LMS threshold still need source/hardware validation. No additional product planning question is required unless verification exposes an actual conflict.

## 3. Cross-repository contract — proposed for validation, implement both sides together

Use existing LMS machine-auth convention (local client X-Key) after checking server contract; reuse actual route patterns, not speculative endpoints. Confirm whether existing upload/archive services can implement this with minimal changes. Approved HTTPS finalized-fragment upload with checksum and durable acknowledgment, status and completion APIs. Logical contract:

| Operation | Local responsibility | VPS responsibility |
|---|---|---|
| Open/resume session | Stable existing lecture/capture IDs, room/channel, schedule snapshot, timezone/UTC anchor, codec metadata | Validate offering, scheduled room and credential; same ID returns same session; reject conflicting mapping |
| Put closed fragment | Durable spool; sequence scoped by session and track, generation, interval, duration, bytes, checksum; retry same payload after lost ACK | Validate size, metadata, identity, path and checksum; durable staged write then atomic promotion and metadata reconciliation; matching retry returns success, different checksum conflicts |
| Read status | Reconcile confirmed/missing ranges and available queue, send missing fragments first with fair room sharing | Report persisted ranges, gaps, conflict and disk-pressure state; only claim acknowledged when media is durable and validated |
| Close capture | Final manifest, source coverage, gaps, repair provenance and closure time; allow eligible gap repair updates by explicit revision | Verify inventory; distinguish source gaps vs transport backlog; mark ready only when coverage is reconciled |
| Final processing/publish | Observe progress; submit manual review/retry commands by lecture/revision | Execute existing algorithms, persist results, coordinate LMS verification/visibility/R2; return revision and safe-cleanup evidence |

Separate namespaces for student playback media and full-quality source/repair artifacts if live packaging changes or loses source quality. Reuse bytes or remux losslessly where compatible. In the ordinary live path send a single upstream per active room, NOT parallel live and 30-second copies of the same bytes. Transfer additional source/repair artifacts only when necessary for final processing, after the room closes or with explicitly safe capacity. Choose format after validation; never promote a lower-quality preview into the academic archive silently. Use stable capture-time interval mapping, not file order or DVR wall time alone. Keep independent immutable local archive; do not share live SQLite across network.

Provisional HTTP shape from earlier plan: POST session, PUT segment by sequence, GET status, POST complete. Confirm exact URL, auth, schema, statuses and maximum size before implementation. One upload at a time per room, oldest missing first, fair bandwidth sharing. On transient live failure retry immediately then every five seconds while delivery is pending; same key and checksum, no duplicate accepted sequence. Return retryable disk-full rather than dropping original. Retain durable spool across reboot where normal disk permits; RAM-only fallback is volatile and its dropped intervals must be reconciled. Reconcile orphan/pending writes after VPS restart. No direct R2 credential to students.

## 4. LMS / media delivery

- Reuse existing reverse proxy and persistent media volume across deployment slots. Generate server-owned playlist only for committed, decodable segments. Use actual durations, explicit discontinuities, and final closure only once manifest is reconciled. Never overwrite a file already served under an immutable URL.
- For uninterrupted playback, choose how to handle out-of-order segments and known source gaps: serve contiguous committed intervals and wait for backlog while live remains active. Validate black/audio-only representation and player timestamp mapping. Keep last watched cursor even if a fragment temporarily unavailable. Repaired DVR material belongs to final revision, not an already-served mutable live segment.
- Authorize manifest AND segment requests. Suggested existing Nginx protected static delivery with Django gate; verify direct path cannot bypass authorization. Atomically replace old session on new authorized playback; stale progress rejected, prior buffered bytes cannot be recalled. Reuse existing student access and tracking models where semantics fit, additive migration only where missing.
- Validate playback instance and intervals from heartbeats with seek, pause, buffering, speed and replay handling. Persist union of verified watched intervals (client telemetry is not proof of attention). Approved heartbeat every 15s and expiration after 60s of inactivity. Authorization cache <=5s was a prior technical suggestion, validate expiry/revocation. Attendance eligibility and live viewing end at actual terminal local room stop, with no post-stop grace; recovered playback watched before stop may count, later viewing is recorded-lecture playback. Do not break offline attendance.
- Auto-publication needs proof for both parts hidden until verified. Review existing scheduled_lessons, LMS automation API, R2 verification, visibility and academic backup behavior. No new upload endpoint when existing confirmed fresh-request workflow supports corrections.

## 5. Missing decisions / evidence

| Item | Status / next action |
|---|---|
| Camera bitrate, codec, resolution, GOP, FPS | Final target: H.264 1280x720, 12 FPS, 1024 kbps and GOV 24 where supported for all configured cameras (DVR channels 1, 2, 5), primary only with no fallback resolution; mono AAC 128 kbps per room; shared live/repair transport profile unchanged. Verify actual stream codec, resolution, GOV, readability, H.264/AAC compatibility, CPU and uplink. |
| Live fragments | Approved 6s keyframe-aligned MPEG-TS and 15–30s normal latency target; verify actual GOP and player. Local 30s archive unchanged. |
| Delivery protocol/contract | Approved HTTPS finalized fragment push with manifest/status/ACK using existing X-Key convention if verified. Agree exact API, data constraints, retry/backoff/limits and identity with both codebases. |
| VPS | Measure actual CPU/RAM/disk, sustained NIC/traffic quota, normal Django workload; verify Nginx volumes and deployment topology. No VPS storage data yet. |
| Backlog | Measure effective local upload and validate bounded queue/disk reservation, per-room oldest-first recovery and fair sharing, and source/live mapping. The approved oldest-unacknowledged RAM eviction is permitted only within the bounded two-minute/byte-capped fallback; never delete original audio or used/raw durable video to solve overload. |
| Attendance | Read existing threshold and models; absent threshold needs operator decision. No post-stop attendance grace. Exclude confirmed platform outage time; manual review if eligibility is unknowable. Integrate approved editorial intervals. |
| LMS integration | Verify active base branch/routes, global enable flag, authorization, upload visibility, academic/R2 backup, existing recurrence, session semantics and safe deletion receipts. |
| Storage | Verify remote staging/live retention for 24h after publication, R2, backup, terminal live closure and no references; retain raw audio and used raw video locally as approved; protect VPS while processing. |
| Security | Confirm existing credential scope, rate/size limits, TLS, playback revoke and concurrent requests. Avoid adding separate auth systems when current one meets needs. |

## 6. Parallel work sequence

1. Both projects inventory baseline and agree the minimal shared identity, timeline, fragment manifest, ingestion/ACK and completion contract. Commit matching request/response fixtures. Use an isolated integration target.
2. Local model can implement capture reliability, room audio fan-out, segment writer and persistent delivery spool. LMS model can implement ingest/session records, protected playlist delivery and student preview/player against fixtures. Do not require one to wait for all work in the other.
3. Integrate short live fragments with actual capture and test two rooms, independent camera/audio disconnects, partial records, PC/VPS restart, duplicate/conflicting fragments, one/five/thirty minute outages and lost acknowledgments. Validate no capture impact.
4. Run load tests at 50/100/200, stress 250 representative viewers on actual VPS alongside Django. At approved nominal total 1.152 Mbps per room, two rooms = 2.304 Mbps inbound, 200 viewers = 230.4 Mbps egress before overhead, 250 = 288 Mbps. 5 min outage for two rooms ~86.4 MB; at 10 Mbps effective upload, theoretical catch-up ~1.5 min with both recording. If upload <= ongoing generation, cannot catch up during capture. Measure rather than guarantee.
5. Implement attendance/access, VPS deterministic processing and LMS publication; test all intended parts hidden on failures, review holds, manual retry, archive verification and retention. Record A17/A26–A35/A41 evidence.
6. One full-length two-room rehearsal with fault tests, per earlier approval. No production deployment until verified and explicitly approved. Preserve local recording and original media through rollback.


## Latest approved lifecycle update (2026-12-22)

[09_RAM_FALLBACK_AND_REMOTE_PROCESSING.md](09_RAM_FALLBACK_AND_REMOTE_PROCESSING.md) is normative for independent local-video saving, bounded 120-second/byte-capped RAM fallback, durable ACK, VPS disk-pressure rejection, recorder-initiated status/repair requests, VPS-only deterministic processing for V2 sessions and terminal Uploaded receipts. Its requirements supersede older disk-shedding and local-processing wording. Runtime implementation and validation remain pending.
