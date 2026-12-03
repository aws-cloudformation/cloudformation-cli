"""Tests for ``rpdk.core.rqts.preconditions``.

Covers:
- Property 3: precondition failures are aggregated exactly (over the four
  checks: Docker runtime, handler reachability, artifact package,
  credentials+region).
- Each precondition failing in isolation produces its own message and prevents
  any container run.

A Java handler loads in-process and is never probed; a non-Java handler must be
answering at the user's SAM Local endpoint. Inputs are read from the packaged
artifact zip, so there is no inputs check.

Every check is controlled independently by patching within
``rpdk.core.rqts.preconditions`` (``shutil.which`` + ``subprocess.run`` for
Docker, ``urllib.request.urlopen`` for the SAM Local probe, ``create_sdk_session``
for credentials) and by toggling the artifact package file under a ``tmp_path``
working directory.
"""

import contextlib
import subprocess
from unittest import mock
from urllib.error import HTTPError, URLError

import pytest
from botocore.exceptions import ClientError
from hypothesis import HealthCheck, given, settings, strategies as st

from rpdk.core.exceptions import CLIMisconfiguredError
from rpdk.core.rqts.preconditions import check_preconditions

PRECONDITIONS_MODULE = "rpdk.core.rqts.preconditions"

# The checks, in the order check_preconditions runs them, keyed to the
# distinctive substring of the failure message each one emits.
CHECK_NAMES = ("docker", "handler", "artifact", "credentials")
MESSAGE_SUBSTRINGS = {
    "docker": "Docker is required",
    "handler": "no SAM Local Lambda is answering",
    "artifact": "artifact package",
    "credentials": "valid AWS credentials and a region",
}


class FakeProject:
    """Minimal stand-in for ``rpdk.core.project.Project``.

    Only the attributes the precondition checks read are provided: ``root``,
    ``language`` and ``hypenated_name``.
    """

    def __init__(self, root, language="java"):
        self.root = root
        self.language = language
        self.hypenated_name = "aws-foo-bar"


def _make_args():
    args = mock.Mock()
    args.region = "us-east-1"
    args.profile = None
    args.endpoint = "http://127.0.0.1:3001"
    return args


@contextlib.contextmanager
def configured_env(work_dir, states):
    """Force each precondition to pass/fail per ``states``.

    ``states`` maps check name -> bool, where ``True`` means the check should
    PASS and ``False`` means it should FAIL. Yields ``(args, project)`` wired so
    that ``check_preconditions`` observes exactly those outcomes.
    """
    # Handler: a Java project passes without a probe; a non-Java project fails
    # because the SAM Local probe below never reaches anything.
    project = FakeProject(work_dir, language="java" if states["handler"] else "python")

    # Artifact package presence (real filesystem toggle).
    artifact_path = work_dir / f"{project.hypenated_name}.zip"
    if states["artifact"]:
        artifact_path.write_bytes(b"zip")
    elif artifact_path.exists():
        artifact_path.unlink()

    # Docker: which() present + `docker info` returncode 0 => pass.
    which_return = "/usr/bin/docker" if states["docker"] else None
    docker_info_result = mock.Mock(returncode=0 if states["docker"] else 1)

    # Credentials: create_sdk_session succeeds => pass, raises => fail. The
    # session needs a real region_name because the check resolves the regional
    # STS endpoint from it before calling GetCallerIdentity.
    session = mock.Mock()
    session.region_name = "us-east-1"
    session_side_effect = (
        None if states["credentials"] else CLIMisconfiguredError("no creds")
    )

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            mock.patch(
                f"{PRECONDITIONS_MODULE}.urllib.request.urlopen",
                side_effect=URLError("connection refused"),
            )
        )
        stack.enter_context(
            mock.patch(
                f"{PRECONDITIONS_MODULE}.shutil.which", return_value=which_return
            )
        )
        stack.enter_context(
            mock.patch(
                f"{PRECONDITIONS_MODULE}.subprocess.run",
                return_value=docker_info_result,
            )
        )
        stack.enter_context(
            mock.patch(
                f"{PRECONDITIONS_MODULE}.create_sdk_session",
                return_value=session,
                side_effect=session_side_effect,
            )
        )
        yield _make_args(), project


def _matched_checks(failures):
    """Return the set of check names whose message substring appears in ``failures``."""
    matched = set()
    for name, substring in MESSAGE_SUBSTRINGS.items():
        if any(substring in message for message in failures):
            matched.add(name)
    return matched


# Feature: cfn-test-v2-flag, Property 3: For any subset of the precondition
# checks (Docker runtime, Java language, artifact package, credentials+region)
# forced to fail, check_preconditions returns a failure list whose messages
# correspond to exactly that subset - every unmet precondition is named and
# every met precondition is absent.
@settings(max_examples=200, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(pass_flags=st.fixed_dictionaries({name: st.booleans() for name in CHECK_NAMES}))
def test_precondition_failures_aggregated_exactly(tmp_path, pass_flags):
    """Validates: Requirements 3.7"""
    expected_failures = {name for name, passed in pass_flags.items() if not passed}

    with configured_env(tmp_path, pass_flags) as (args, project):
        failures = check_preconditions(args, project)

    # Every unmet precondition is named exactly once, and no met precondition is.
    assert _matched_checks(failures) == expected_failures
    assert len(failures) == len(expected_failures)


# ---------------------------------------------------------------------------
# Each precondition failing in isolation.
# ---------------------------------------------------------------------------

ALL_PASS = dict.fromkeys(CHECK_NAMES, True)


def _states_with_only_failing(check):
    states = dict(ALL_PASS)
    states[check] = False
    return states


def test_all_preconditions_met_returns_empty(tmp_path):
    """Sanity baseline: when every check passes, no failures are returned."""
    with configured_env(tmp_path, dict(ALL_PASS)) as (args, project):
        assert not check_preconditions(args, project)


def test_docker_unavailable_in_isolation(tmp_path):
    """Requirement 3.2: Docker unavailable yields its message and blocks the run."""
    with configured_env(tmp_path, _states_with_only_failing("docker")) as (
        args,
        project,
    ):
        failures = check_preconditions(args, project)

    assert len(failures) == 1
    assert MESSAGE_SUBSTRINGS["docker"] in failures[0]
    # A non-empty failure list prevents the caller from ever running a container.
    assert failures


@pytest.mark.parametrize("language", ["python", "go", "typescript", ""])
def test_non_java_without_sam_local_in_isolation(tmp_path, language):
    """A non-Java project whose SAM Local endpoint does not answer yields its
    message, naming the endpoint and the language, and blocks the run."""
    states = _states_with_only_failing("handler")
    with configured_env(tmp_path, states) as (args, project):
        project.language = language
        failures = check_preconditions(args, project)

    assert len(failures) == 1
    assert MESSAGE_SUBSTRINGS["handler"] in failures[0]
    assert args.endpoint in failures[0]
    assert f"'{language}'" in failures[0]
    assert "sam local start-lambda" in failures[0]


@pytest.mark.parametrize("language", ["python", "go", "typescript"])
def test_non_java_with_sam_local_answering_passes(tmp_path, language):
    """A non-Java project passes once the SAM Local endpoint answers."""
    states = _states_with_only_failing("handler")
    with configured_env(tmp_path, states) as (args, project):
        project.language = language
        with mock.patch(f"{PRECONDITIONS_MODULE}.urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value = mock.Mock()
            failures = check_preconditions(args, project)

    assert not failures
    assert urlopen.call_args[0][0] == f"{args.endpoint}/2015-03-31/functions"


def test_sam_local_http_error_counts_as_answering(tmp_path):
    """Any HTTP status from the endpoint means SAM Local is up."""
    states = _states_with_only_failing("handler")
    with configured_env(tmp_path, states) as (args, project):
        with mock.patch(
            f"{PRECONDITIONS_MODULE}.urllib.request.urlopen",
            side_effect=HTTPError(args.endpoint, 404, "nf", {}, None),
        ):
            failures = check_preconditions(args, project)

    assert not failures


def test_java_project_never_probes_sam_local(tmp_path):
    """Java handlers load in-process; the endpoint is not consulted."""
    states = {name: True for name in CHECK_NAMES}
    with configured_env(tmp_path, states) as (args, project):
        with mock.patch(f"{PRECONDITIONS_MODULE}.urllib.request.urlopen") as urlopen:
            failures = check_preconditions(args, project)

    assert not failures
    urlopen.assert_not_called()


def test_artifact_missing_in_isolation(tmp_path):
    """Requirement 3.3: missing artifact package yields its message and blocks the run."""
    with configured_env(tmp_path, _states_with_only_failing("artifact")) as (
        args,
        project,
    ):
        failures = check_preconditions(args, project)

    assert len(failures) == 1
    assert MESSAGE_SUBSTRINGS["artifact"] in failures[0]
    assert failures


def test_credentials_unavailable_in_isolation(tmp_path):
    """Requirement 3.5: missing credentials/region yields the message and blocks the run."""
    with configured_env(tmp_path, _states_with_only_failing("credentials")) as (
        args,
        project,
    ):
        failures = check_preconditions(args, project)

    assert len(failures) == 1
    assert MESSAGE_SUBSTRINGS["credentials"] in failures[0]
    assert failures


def test_expired_credentials_caught_before_the_container_runs(tmp_path):
    """Credentials that exist but no longer work fail here, not in the container.

    ``create_sdk_session`` makes no network call, and
    ``get_temporary_credentials`` passes an already-temporary session token
    through unchanged, so nothing else on the host would notice expiry: the
    executor would fail on its first AWS call instead.
    """
    session = mock.Mock()
    session.region_name = "us-east-1"
    session.client.return_value.get_caller_identity.side_effect = ClientError(
        {"Error": {"Code": "ExpiredToken", "Message": "token is expired"}},
        "GetCallerIdentity",
    )

    with configured_env(tmp_path, dict(ALL_PASS)) as (args, project):
        with mock.patch(
            f"{PRECONDITIONS_MODULE}.create_sdk_session", return_value=session
        ):
            failures = check_preconditions(args, project)

    assert len(failures) == 1
    assert MESSAGE_SUBSTRINGS["credentials"] in failures[0]
    assert "may be expired" in failures[0]
    session.client.return_value.get_caller_identity.assert_called_once_with()


# ---------------------------------------------------------------------------
# Docker daemon ping failure modes (docker CLI present, daemon unreachable).
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def docker_ping_env(work_dir, **run_kwargs):
    """Yield ``(args, project)`` with docker on PATH and ``docker info`` stubbed.

    The artifact and credential checks are forced to pass, so any failure the
    caller observes comes from the Docker daemon ping alone. ``run_kwargs`` is
    forwarded to ``mock.patch`` for ``subprocess.run`` (``return_value`` for an
    exit status, ``side_effect`` to raise).
    """
    project = FakeProject(work_dir)
    (work_dir / f"{project.hypenated_name}.zip").write_bytes(b"zip")

    # A real region_name so the credential check can resolve the STS endpoint.
    session = mock.Mock()
    session.region_name = "us-east-1"

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            mock.patch(
                f"{PRECONDITIONS_MODULE}.shutil.which", return_value="/usr/bin/docker"
            )
        )
        stack.enter_context(
            mock.patch(f"{PRECONDITIONS_MODULE}.subprocess.run", **run_kwargs)
        )
        stack.enter_context(
            mock.patch(
                f"{PRECONDITIONS_MODULE}.create_sdk_session", return_value=session
            )
        )
        yield _make_args(), project


def test_docker_daemon_ping_nonzero_exit_reports_unreachable(tmp_path):
    """docker CLI present but ``docker info`` exits non-zero -> unreachable daemon.

    Distinct from the missing-CLI case: the binary exists, so the ping itself is
    what fails.

    Validates: Requirements 3.2
    """
    with docker_ping_env(tmp_path, return_value=mock.Mock(returncode=1)) as (
        args,
        project,
    ):
        failures = check_preconditions(args, project)

    assert len(failures) == 1
    assert MESSAGE_SUBSTRINGS["docker"] in failures[0]


@pytest.mark.parametrize(
    "ping_error",
    [OSError("cannot exec"), subprocess.TimeoutExpired(cmd="docker info", timeout=10)],
)
def test_docker_daemon_ping_error_reports_unreachable(tmp_path, ping_error):
    """A ping that raises (spawn failure or timeout) -> unreachable daemon.

    The check converts the exception into a message rather than propagating it,
    so a hung or broken daemon still aggregates with other failures.

    Validates: Requirements 3.2
    """
    with docker_ping_env(tmp_path, side_effect=ping_error) as (args, project):
        failures = check_preconditions(args, project)

    assert len(failures) == 1
    assert MESSAGE_SUBSTRINGS["docker"] in failures[0]
