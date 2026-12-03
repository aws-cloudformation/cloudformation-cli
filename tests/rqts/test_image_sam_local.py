"""Tests for the SAM Local handler mode of ``rpdk.core.rqts.image``.

For a non-Java project ``cfn test --v2`` points the executor at the SAM Local
Lambda the user started, as ``cfn test`` does. The container reaches the host
through ``host.docker.internal``: a loopback host in ``--endpoint`` is rewritten
to that alias, and on Linux the alias is mapped with ``--add-host``.

The DirectJar (Java) contract is covered by ``test_image.py`` and is unchanged
here: with no handler the arguments are byte-for-byte what they were.
"""

from types import SimpleNamespace
from unittest import mock

import pytest
from hypothesis import given, settings, strategies as st

from rpdk.core.rqts.constants import DOCKER_HOST_GATEWAY_MAPPING, ENV_CRED_KEYS
from rpdk.core.rqts.image import RqtsImage, SamHandler, container_endpoint

IMAGE_MODULE = "rpdk.core.rqts.image"
CREDS = {key: "x" for key in ENV_CRED_KEYS}
HANDLER = SamHandler("http://127.0.0.1:3001", "TypeFunction")


def _project():
    return SimpleNamespace(hypenated_name="aws-foo-bar", root="/project/root")


def _run_args(sam_handler, system="Linux"):
    with mock.patch(f"{IMAGE_MODULE}.platform.system", return_value=system):
        args, _env = RqtsImage("img:ref").build_run_args(
            _project(), "us-east-1", CREDS, sam_handler=sam_handler
        )
    return args


def _after(args, flag):
    return args[args.index(flag) + 1]


# ---------------------------------------------------------------------------
# container_endpoint
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "endpoint, expected",
    [
        ("http://127.0.0.1:3001", "http://host.docker.internal:3001"),
        ("http://localhost:3001", "http://host.docker.internal:3001"),
        ("http://localhost", "http://host.docker.internal"),
        ("http://127.0.0.1:3001/", "http://host.docker.internal:3001/"),
    ],
)
def test_loopback_hosts_are_rewritten_to_the_docker_host_alias(endpoint, expected):
    assert container_endpoint(endpoint) == expected


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://host.docker.internal:3001",
        "http://sam-host.example.com:3001",
        "http://10.0.0.5:3001",
    ],
)
def test_non_loopback_hosts_are_left_alone(endpoint):
    assert container_endpoint(endpoint) == endpoint


# ---------------------------------------------------------------------------
# build_run_args with a SAM handler
# ---------------------------------------------------------------------------


@settings(max_examples=100)
@given(
    port=st.integers(min_value=1024, max_value=65535),
    function_name=st.from_regex(r"[A-Za-z][A-Za-z0-9]{0,30}", fullmatch=True),
)
def test_sam_handler_selects_sam_local_with_endpoint_and_function(port, function_name):
    handler = SamHandler(f"http://127.0.0.1:{port}", function_name)
    args = _run_args(handler)

    assert args.count("--sam-local") == 1
    assert "--direct-jar" not in args
    assert _after(args, "--handler-endpoint") == f"http://host.docker.internal:{port}"
    assert _after(args, "--function-name") == function_name


def test_sam_handler_keeps_the_executor_command_shape():
    """Mode flags sit between the artifact and -r, where --direct-jar was."""
    args = _run_args(HANDLER)
    artifact = next(a for a in args if a.endswith("aws-foo-bar.zip"))
    start, end = args.index(artifact) + 1, args.index("-r")
    mode = args[start:end]

    assert mode == [
        "--sam-local",
        "--handler-endpoint",
        "http://host.docker.internal:3001",
        "--function-name",
        "TypeFunction",
    ]


def test_sam_handler_on_linux_maps_the_docker_host_alias():
    args = _run_args(HANDLER, system="Linux")
    image_index = args.index("img:ref")

    assert args.count("--add-host") == 1
    assert _after(args, "--add-host") == DOCKER_HOST_GATEWAY_MAPPING
    # A docker option, so it must precede the image reference.
    assert args.index("--add-host") < image_index


@pytest.mark.parametrize("system", ["Darwin", "Windows"])
def test_sam_handler_off_linux_relies_on_native_alias_resolution(system):
    args = _run_args(HANDLER, system=system)

    assert "--add-host" not in args
    assert _after(args, "--handler-endpoint") == "http://host.docker.internal:3001"


def test_no_handler_is_direct_jar_without_host_networking():
    """The Java path is unchanged by the SAM additions."""
    args = _run_args(None)

    assert args.count("--direct-jar") == 1
    assert "--sam-local" not in args
    assert "--add-host" not in args
    assert "host.docker.internal" not in " ".join(args)


def test_run_forwards_the_sam_handler_to_build_run_args(tmp_path):
    image = RqtsImage("img:ref")
    with mock.patch.object(image, "ensure"), mock.patch.object(
        image, "build_run_args", return_value=(["run"], {})
    ) as build, mock.patch.object(
        image, "_run_docker", return_value=SimpleNamespace(returncode=0)
    ):
        image.run(
            SimpleNamespace(hypenated_name="aws-foo-bar", root=str(tmp_path)),
            "us-east-1",
            CREDS,
            sam_handler=HANDLER,
        )

    assert build.call_args[1]["sam_handler"] is HANDLER
