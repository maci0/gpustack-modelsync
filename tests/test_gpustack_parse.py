"""Parsers over untrusted GPUStack JSON (trust boundary): must never crash on
missing/None/wrong-typed fields, and must extract the right values."""

from modelsync.gpustack import (
    GPUStackClient,
    _gpu_summary,
    _maintenance_on,
    _max_free,
    _mounts,
)


def test_gpu_summary_robust():
    assert _gpu_summary(None) == {"gpu_name": None, "vram_total": 0, "vram_used": 0, "gpu_util": None}
    assert _gpu_summary({}) == {"gpu_name": None, "vram_total": 0, "vram_used": 0, "gpu_util": None}
    assert _gpu_summary({"gpu_devices": None})["vram_total"] == 0
    assert _gpu_summary({"gpu_devices": ["notadict"]})["vram_total"] == 0
    # missing memory/core sub-objects must not crash
    assert _gpu_summary({"gpu_devices": [{"name": "G"}]}) == {
        "gpu_name": "G", "vram_total": 0, "vram_used": 0, "gpu_util": None}
    # two devices sum VRAM, average util
    s = _gpu_summary({"gpu_devices": [
        {"name": "A", "memory": {"total": 100, "used": 40}, "core": {"utilization_rate": 20}},
        {"name": "B", "memory": {"total": 100, "used": 60}, "core": {"utilization_rate": 40}},
    ]})
    assert s["vram_total"] == 200 and s["vram_used"] == 100 and s["gpu_util"] == 30.0


def test_mounts_and_max_free_robust():
    assert _mounts(None) == [] and _max_free(None) is None
    assert _mounts({"filesystem": "notalist"}) == []
    fs = {"filesystem": [
        {"mount_point": "/", "free": 10},
        {"mount_point": "/data", "available": 900},   # free missing -> use available
        {"mount_point": "/x"},                          # no free/available -> dropped
        "notadict",
    ]}
    assert _mounts(fs) == [{"mount_point": "/", "free": 10}, {"mount_point": "/data", "free": 900}]
    assert _max_free(fs) == 900


def test_mounts_ignore_nonfinite_free_space():
    for free in (float("inf"), float("-inf"), float("nan")):
        status = {"filesystem": [{"mount_point": "/", "free": free}]}
        assert _mounts(status) == []
        assert _max_free(status) is None


def test_maintenance_on():
    assert _maintenance_on({"enabled": True}) is True
    assert _maintenance_on({"enabled": False}) is False
    assert _maintenance_on(None) is False
    assert _maintenance_on(True) is True


def test_mf_ready_states():
    from modelsync.gpustack import _mf_ready
    assert _mf_ready({})                          # no state (older API) -> ready
    assert _mf_ready({"state": "READY"})
    assert not _mf_ready({"state": "downloading"})
    assert not _mf_ready({"state": "error"})
    assert _mf_ready({"state": 5})                # non-str garbage -> treated ready


async def test_model_folders_excludes_downloading_nodes():
    gp = GPUStackClient("http://x", "t", None)

    async def fl(p, **k):
        return [
            {"worker_id": 1, "local_dir": "/var/lib/gpustack/m", "size": 10, "state": "ready"},
            {"worker_id": 2, "local_dir": "/var/lib/gpustack/m", "size": 10, "state": "downloading"},
        ]

    gp._list = fl
    f = (await gp.model_folders())[0]
    assert f.current_nodes == [1]        # only the READY holder counts
    assert f.pending_nodes == [2]        # downloader surfaced, never a source


async def test_workers_parse_and_ip_filter():
    gp = GPUStackClient("http://x", "t", None, allowed_cidrs=["10.0.0.0/8"])

    async def fake_list(path, **k):
        return [
            {"id": 1, "ip": "10.0.0.5", "name": "a", "state": "ready",
             "maintenance": {"enabled": False}, "unreachable": False,
             "worker_version": "v2.2.0",
             "status": {"gpu_devices": [{"name": "GB10", "memory": {"total": 137, "used": 4},
                                         "core": {"utilization_rate": 0}}],
                        "filesystem": [{"mount_point": "/var/lib/gpustack", "free": 3000}]}},
            {"id": 2, "ip": "8.8.8.8", "name": "public"},   # public IP -> SSRF filter drops
            {"id": 3, "name": "noip"},                       # no ip -> skipped
            {"ip": "10.0.0.9", "name": "noid"},              # no id -> skipped
        ]

    gp._list = fake_list
    ws = await gp.workers()
    assert [w.id for w in ws] == [1]                         # only the valid private-IP worker
    w = ws[0]
    assert w.gpu_name == "GB10" and w.vram_total == 137 and w.vram_used == 4
    assert w.free_bytes == 3000 and w.mounts == [{"mount_point": "/var/lib/gpustack", "free": 3000}]
    assert w.worker_version == "v2.2.0" and w.syncable


async def test_workers_skip_malformed_not_whole_fetch():
    gp = GPUStackClient("http://x", "t", None)

    async def fl(path, **k):
        return [
            {"id": 1, "ip": "10.0.0.5", "name": "ok", "state": "ready"},
            {"id": 2, "ip": "10.0.0.6", "labels": "junk"},        # non-dict labels
            {"id": 3, "ip": "10.0.0.7", "cluster_id": "abc"},     # non-int cluster
        ]

    gp._list = fl
    assert [w.id for w in await gp.workers()] == [1]  # bad rows dropped, fetch survives


async def test_model_folders_tolerate_malformed_wid_and_spec():
    gp = GPUStackClient("http://x", "t", None)

    async def fl(path, **k):
        return [
            {"worker_id": 1, "local_dir": "/c/m", "size": 10, "source": "hf",
             "huggingface_repo_id": 123},                          # non-str spec value
            {"worker_id": "abc", "local_dir": "/c/m", "size": 10}, # non-int worker id
        ]

    gp._list = fl
    f = (await gp.model_folders())[0]
    assert f.current_nodes == [1]                    # junk wid never becomes a holder
    assert f.spec == {"source": "hf"}                # non-str spec value filtered


async def test_model_instances_drop_malformed_rows():
    gp = GPUStackClient("http://x", "t", None)

    async def fl(path, **k):
        return [
            {"model_id": 1, "worker_id": 1, "resolved_path": "/c/m/w.gguf"},
            {"model_id": "junk!", "worker_id": {}},               # unparseable row
        ]

    gp._list = fl
    mis = await gp.model_instances()
    assert len(mis) == 1 and mis[0].local_dir == "/c/m"


async def test_model_folders_spec_from_later_record_when_first_is_bare():
    # A record with no source fields seen FIRST must not lock in an empty spec
    # (setdefault) — registration for the path would be silently blocked forever.
    gp = GPUStackClient("http://x", "t", None)

    async def fl(path, **k):
        return [
            {"worker_id": 1, "local_dir": "/c/m", "size": 10},                    # bare
            {"worker_id": 2, "local_dir": "/c/m", "size": 10, "source": "hf",
             "huggingface_repo_id": "org/repo"},                                  # real spec
        ]

    gp._list = fl
    f = (await gp.model_folders())[0]
    assert f.spec == {"source": "hf", "huggingface_repo_id": "org/repo"}
