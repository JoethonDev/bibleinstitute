"""Source pins for the VPS copy of recorder timing-v2.

Recorder implementation branch at commit 7301e3406377618e2d1664c26c0da3807bf8f1a6.
Only import paths and upstream Pydantic value objects are adapted locally; timing
algorithm bodies are carried from the upstream files named below.
"""
RECORDER_SOURCE_COMMIT = "7301e3406377618e2d1664c26c0da3807bf8f1a6"
UPSTREAM_SOURCE_BLOBS = {
    "deterministic_timing.py": "8e251f598eaa4f3609eff18627e94fd471191b90",
    "voice_activity.py": "f79ba618645e7eba795c2ff34017c13b66e3f467",
    "activity_clusters.py": "269ef9e0b3d8f90c5fa93d0d089315c3cf6a83d4",
    "timing_energy_refinement.py": "e337d6f5635dd12bd9fc442ecb2881acb08bab4b",
}
