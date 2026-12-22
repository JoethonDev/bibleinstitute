# V2 — RAM fallback, recorder-driven reconciliation and VPS processing

**Approved 2026-12-22.** This document supersedes older requirements to stop PC camera acquisition solely due to low local disk and to run routine analysis, cutting or publication locally for V2-managed sessions. It does not establish that these features have been implemented or deployed. Both repositories must maintain the same 08 and 09 documents and integration fixtures.

## 1. Capture and transport ownership

- One physical M-Track acquisition; protected lossless stereo FLAC archive; independently consume channel 1 and 2 for each respective camera's muxed A/V. Capture, local video persistence and live delivery are independent. Camera or transport failure must not stop healthy audio or the other room.
- Normal capture targets independent 30-second local A/V files and six-second keyframe-aligned MPEG-TS live fragments. Use one video acquisition per camera where feasible; no redundant encode per viewer. The local durable live queue is preferred when space permits. Transmit only required original-quality content, not duplicate full files.
- **PC below 10 GiB free:** stop creating new local raw video files and stop growing the on-disk live spool. Keep the camera feed, audio archive and enabled live stream running. Use a bounded in-process RAM queue; no requirement for a third-party Windows RAM disk. Preserve existing local originals, in-flight durable spool and audio. Audio reserve protection remains independent; physical disk exhaustion must be reported. Never erase used raw video or original audio automatically.
- **RAM queue:** cap each room at 120 seconds of unsent media and a hard byte limit, whichever is reached first. Make the cap explicit in configuration and tests (proposed starting benchmark 64 MiB per room, not an approved measured value). Account for in-flight media, copies and actual mux overhead; no unbounded producer backpressure. At nominal 1.152 Mbps the payload for 120 seconds is 17.28 MB per room, before overhead and bitrate bursts. Use a bounded producer/consumer implementation, not separate physical audio connections.
- On internet/VPS outage, retry delivery immediately then every five seconds; one upload in flight per room, fair sharing, oldest missing first. At RAM capacity, discard oldest queued unacknowledged video to make room, persist its exact sequence/time and transport-gap reason via existing durable metadata mechanisms, and keep original audio intact. Do not discard a durable file under this policy. An in-flight request counts toward the limit; cancel/resolve safely before reclaiming its buffer. Reconcile lost ACKs and actual VPS coverage before classifying a permanent loss. RAM is volatile across reboot; record recoverable coverage and explicit uncertainty, never assume bytes survived. Do not block capture/archive on network or full buffer.
- Release a RAM fragment normally only after exact durable verified VPS ACK; approved overflow eviction is the exception. Student playback is irrelevant to recorder buffer release. ACK is not a permission to delete original audio or used raw video. Recovery of RAM-overflow gaps via DVR occurs after that room's terminal stop, only for intervals with matching verified audio.
- Resume local raw-video persistence only at >=15 GiB for 60 continuous seconds with remaining audio reserve protected; reset timer on dip/unknown value/insufficient reserve. Do not reopen a healthy camera or M-Track merely to change the storage destination. Flush/close previous recording file correctly and maintain the same room/session timeline.
- **VPS below 10 GiB free:** reject new fragment/repair writes with retryable 503 + Retry-After: 5. Preserve acknowledged data and continue serving already accepted media while authorized. Defer heavy jobs under pressure; do not delete unverified data or bypass the reserve. Matching verified duplicate ACK that needs no write may still succeed. Local recorder retries; if RAM fills, apply the overflow rule. No guarantee of uninterrupted video when both network/persistent storage are unavailable.
- Local persistence pausing is not terminal stop and must not close live access or attendance. Actual scheduled/manual stop closes that room's student live access; a sibling continues independently.

## 2. All machine communication is recorder-initiated

The VPS has no route to the local PC/DVR and never initiates an HTTP callback, remote command, SMB connection or media pull. It exposes authenticated APIs/status only, using the existing X-Key convention and stable session/revision IDs. VPS-to-student playback and normal LMS/R2 actions remain server-side.

```mermaid
sequenceDiagram
    participant PC as Lecture Automation (PC)
    participant VPS as Django ingest
    participant W as VPS media worker
    participant R as R2 / LMS
    PC->>VPS: Open session / upload closed fragments
    VPS-->>PC: Durable ACK
    PC->>VPS: GET status (pull)
    VPS-->>PC: Verified and missing sequence ranges
    PC->>VPS: Stop + complete inventory / manifest
    loop Until terminal verified publication or explicit review/failure
        PC->>VPS: GET status (pull)
        VPS-->>PC: Missing source requests / processing progress / receipt
        alt Exact source requested and locally available
            PC->>VPS: Upload only requested original or eligible DVR repair
            VPS-->>PC: Verified ACK
        else Cannot retrieve source
            PC->>VPS: Report exact unavailable interval and reason
        else No source requested
            Note over PC: Wait; no duplicate upload and no local cutting
        end
        opt Input reconciled & review gates passed
            VPS->>W: One idempotent processing job
            W->>R: Publish all verified parts and verify R2/backup
        end
    end
    PC->>VPS: GET status
    VPS-->>PC: Verified publication receipt
    Note over PC: Persist receipt and mark lecture Uploaded
```

- PC sends terminal stop separately from pending backlog and sends an idempotent complete manifest including actual coverage, expected sequences, durable local inventory, unavailable/evicted gaps and repair evidence. Keep all control records/retries restart-safe.
- During/after recording PC polls the existing status route; use the five-second transport recovery cadence while missing delivery is pending. For routine processing-only polling choose a modest bounded interval (suggest 15 seconds as implementation starting point, not a new business requirement), back off on service failure. No continuous polling that hammers Django. Never use callbacks to the PC.
- VPS is authoritative for verified remote coverage and exact required inputs. Missing original fragment sequence uses existing PUT idempotency only if exact bytes/metadata can be delivered. A different recovered source must retain its own identity/provenance and must not overwrite an acknowledged sequence. An additive request/repair contract is needed for source media, possibly a verified upload link or existing ingest route after audit. Stable request ID, session/revision, room/source kind, exact half-open capture time range, reason, checksum/size and durable result; explicit unavailable acknowledgment. Required request/receipt schema is a proposal until both implementations and fixtures agree; do not invent working endpoints or presume server can reach DVR. Only upload missing/requested media. Do not upload full duplicate room video or original archive unless explicitly necessary; use read-only derivatives or exact requested intervals with verified channel/provenance. No repair audio if nonexistent.
- When no input is missing, PC waits for VPS. No routine local ANALYZE, COMBINE, PROCESS or publication/upload job for the same V2-managed session after cutover. Keep prior paths for legacy runs and rollback. If student-live switch is off, it does not mean a routine local montage: after capture close, submit available raw A/V inventory and upload only needed input to VPS as part of remote finalization (design/test this mode before cutover). Local audio archive remains immutable in every mode.
- Persist remote job/session/manifest revision and real stage/progress, review reasons, errors and final publication identity in local existing records. Local status can show Waiting for VPS, Uploading missing media, Processing remotely, Review required, Failed or Uploaded; map onto existing status model, do not duplicate durable state. Use existing manual review/retry path for failed processing/publishing, no automated terminal retry loops. On reboot reconcile remote source and processing status first; no duplicate jobs.
- **Uploaded means terminal verified publication** of every intended part, R2 verification and academic backup evidence for that same room/revision. A fragment ACK, no missing input, HTTP success, job queued or output encoded is not completion. Persist lesson/media/revision IDs and verified receipt before local Uploaded transition. No automated original-audio or used-video deletion; unused raw video only after approved hold + reference checks. A receipt does not bypass 24-hour retention.

## 3. Deterministic algorithm ownership and existing code

**Today:** source algorithm is in recorder repo, not connected to the VPS. Recorder: app/services/deterministic_timing.py (analyze_audio, validate_deterministic_timing, DETERMINISTIC_TIMING_VERSION=deterministic-timing-v2); app/services/voice_activity.py (FFmpeg silencedetect/VAD); app/services/activity_clusters.py (dominant significant activity); app/services/timing_energy_refinement.py (sustained onset refinement); app/services/timing.py and app/schemas.py (boundary/keep-range contracts and validation); app/services/jobs_runner.py (_handle_analyze_deterministic) orchestrates source preparation/revisions; app/services/processing.py (process_lecture, _keep_ranges_for_revision, wall-to-concat mapping and final cutting) contains existing montage behavior. Audit exact transitive dependencies, fixtures and source commit before extracting.

**Target:** one versioned shared deterministic core vendored or packaged directly from recorder source into the existing LMS media-worker image, with source SHA/version and golden regression fixtures. Keep the pure algorithm and timing semantics identical; no code rewrite or Gemini fallback. Replace recorder-specific path, SQLite, device and job orchestration with a thin LMS adapter, not a second local installation or remote PC access. Extract embedded room AAC from the ordered captured A/V timeline only as required by analyzer. Preserve true missing intervals and map boundaries back to media; never classify synthetic silence as real activity. Validate result and boundary authority; one or two parts per room, maintain current editorial/manual review semantics. Black footage remaining in final edit requires review. If both recorded audio sources missing propose exact cut and wait for approval.

LMS existing management_system/media_tasks.py process_media_job / management_system/media_processing.py run_media_job and publication paths provide queue, encoding, R2 and LMS delivery infrastructure. Current management_system/live_streaming.py complete_live_session only persists manifest and marks readiness; status safe_to_delete_local is false and no live-to-worker bridge exists. Build the missing verified meeting/offering-to-lesson/parts association, idempotent worker enqueue, local-volume input adapter (avoid redundant upload/download via R2 for the same fragments), deterministic cut and publish review gate using existing job paths. Verify size/duration settings; current Compose media defaults include MEDIA_MAX_DURATION_SECONDS=10800 and max source 2 GiB, which may be insufficient for buffered lectures. Do not blindly increase global limits or alter unrelated recorded processing. One V2 processing job at a time, defer when live/ingest or ordinary LMS is pressured; verify job/worker capacity and existing queue interactions. Publish all intended parts together only after verified, using existing corrected-lecture upload path. No new media SaaS/broker/service needed.

## 4. VPS capacity and validation

Existing Nginx + Django + FFmpeg/Celery architecture is suitable in principle, not measured capacity. Nginx internal X-Accel-Redirect sends video files; Django handles each protected manifest and fragment authorization and progress, not video transcoding per student. Source defaults: nginx worker_processes auto, worker_connections 4096, worker_rlimit_nofile 65535; Gunicorn web slot 6 gthread workers x 2 threads by default; existing media-worker defaults 2 concurrent jobs (V2 must serialize its own processing, do not assume deployed defaults). Actual VPS sizing and traffic allowance unknown. At 1.152 Mbps nominal per stream, 2 room feeds input ~2.304 Mbps, 200 viewers ~230.4 Mbps and 250 ~288 Mbps outbound (before peaks, overhead/retries/current LMS usage). At 200 viewers with 6s fragments: ~33 segment requests/s, ~33 playlist refresh requests/s if every 6s, ~13 heartbeats/s plus optional status/join and normal LMS. Per-request DB work and shared lock contention are as important as byte throughput. Nginx protected path must remain internal; no public bypass or stale token authorization. Test actual 50/100/200/250 concurrent student workload with two ingest streams, one processing job and normal LMS; record p95/p99 latency, error rates, viewer stalls, query count/time, lock waits, network sustained egress, disk and RAM. Favor short indexed authorization, no per-viewer encode, no extra platform, optimize only measured bottlenecks.

## 5. Required joint scenarios (in addition to prior acceptance)

- 10 GiB local transition while both room cameras healthy: local video files stop growing, live A/V remains correct, FLAC uninterrupted, sibling independent, no camera reopen, no false terminal stop. 15 GiB/60s + reserve resumes local writes into new segment.
- RAM 120s / byte cap includes in-flight and cannot block capture; five-minute outage evicts oldest, exact persisted gaps, retains audio, retries and DVR repairs only eligible gaps after stop. Lost ACK and reboot do not duplicate or pretend retention.
- VPS disk 503 prevents new writes, existing media remains accessible to valid participants, PC retry + bounded RAM and gap behavior, recovery on capacity return without duplicate ingest.
- Recorder initiates all control and media requests; no inbound PC route exists. Test completion response with missing source, repeat exact ACK, unavailable source, no missing input, VPS processing failure/review and manual retry; polling/restart does not duplicate output or launch normal local processing.
- One/ two-part golden fixtures from original deterministic core compare boundary values/evidence, keep ranges and resulting durations against old behavior. Confirm review holds and mapping for missing audio, black footage, repair and one-room early close.
- Verify Uploaded only after terminal verified full publication receipt; cleanup remains gated. No production cutover/deployment until full-length two-room rehearsal and operator approval.

