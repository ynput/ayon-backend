from ayon_server.helpers.replicas import ReplicaInfo, ServerReplicas


def replica(ready=True, addons=None, broken=None) -> ReplicaInfo:
    return ReplicaInfo(
        id="x",
        hostname="h",
        version="1",
        boot_time=0,
        ready=ready,
        addons=addons or {},
        broken=broken or {},
    )


def test_loaded_everywhere():
    a = replica(addons={"core": ["1.0", "1.1"]})
    b = replica(addons={"core": ["1.0"]})
    starting = replica(ready=False)
    assert ServerReplicas.loaded_everywhere([a, starting], "core", "1.1")
    assert not ServerReplicas.loaded_everywhere([a, b], "core", "1.1")
    assert not ServerReplicas.loaded_everywhere(
        [starting], "core", "1.1"
    )  # nobody confirmed
    assert not ServerReplicas.loaded_everywhere([], "core", "1.1")


def test_broken_on():
    a = replica(broken={"core": {"1.1": "boom", "1.2": ""}})
    assert ServerReplicas.broken_on([replica(), a], "core", "1.1") == "boom"
    assert (
        ServerReplicas.broken_on([a], "core", "1.2") == ""
    )  # no message, still broken
    assert ServerReplicas.broken_on([a], "core", "1.0") is None
