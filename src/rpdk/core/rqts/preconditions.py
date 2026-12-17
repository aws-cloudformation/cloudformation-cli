"""Precondition checks for the RQTS (CTv2 local) contract test runner.

``cfn test --v2`` requires several runtime and project prerequisites before the
RQTS container can run: a working Docker runtime, a reachable handler, a built
artifact package, and valid AWS credentials and region.

A Java handler is loaded directly into the executor JVM (DirectJar), so there is
nothing to probe. Any other runtime runs in a SAM Local Lambda the user started
(``sam local start-lambda``), as with ``cfn test``, and the endpoint must answer
before the container is run so the failure is named here rather than inside the
container. Inputs are packaged inside the artifact zip and read from there by
the executor, so there is no separate input resolution.

Each check in this module is independent and side-effect-free with respect to
the others. A check appends a single human-readable message on failure and
NEVER raises, so the caller (``RqtsRunner``) can aggregate every unmet
precondition into one error rather than failing on the first problem
(Requirement 3.7). ``check_preconditions`` returns the aggregated list of
failure messages; an empty list means all preconditions are met.
"""

import logging
import shutil
import subprocess  # nosec B404
import urllib.error
import urllib.request

from ..boto_helpers import create_sdk_session, get_service_endpoint
from .constants import JAVA_LANGUAGE, SAM_FUNCTIONS_PATH

LOG = logging.getLogger(__name__)

# Bounded timeout (seconds) for the Docker daemon ping so a hung daemon cannot
# stall the precondition phase.
_DOCKER_INFO_TIMEOUT_SECONDS = 10

# Bounded timeout (seconds) for the SAM Local readiness probe.
_ENDPOINT_PROBE_TIMEOUT_SECONDS = 5


def _check_docker():
    """Return a failure message if Docker is unavailable, else ``None``.

    Docker is available only when the ``docker`` CLI is present on PATH AND the
    Docker daemon is reachable (probed with ``docker info``) (Requirement 3.2).
    """
    if shutil.which("docker") is None:
        return (
            "Docker is required and must be running: the 'docker' CLI was not "
            "found on PATH."
        )

    try:
        result = subprocess.run(  # nosec B603, B607
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_DOCKER_INFO_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        LOG.debug("Docker daemon ping failed", exc_info=e)
        return (
            "Docker is required and must be running: the Docker daemon could "
            "not be reached."
        )

    if result.returncode != 0:
        return (
            "Docker is required and must be running: the Docker daemon could "
            "not be reached."
        )

    return None


def _check_handler(args, project):
    """Return a failure message unless the handler can be invoked.

    A Java project needs nothing: DirectJar loads the handler JAR into the
    executor JVM. Any other runtime needs the SAM Local Lambda the user started
    to be answering at ``args.endpoint`` (``cfn test``'s ``--endpoint``, default
    ``http://127.0.0.1:3001``). ``project.language`` is the language plugin's
    ``rpdk.v1.languages`` entry point name, as recorded in ``.rpdk-config``.
    """
    if project.language == JAVA_LANGUAGE or _endpoint_answers(args.endpoint):
        return None
    return (
        f"no SAM Local Lambda is answering at {args.endpoint}; for a "
        f"'{project.language}' project run 'sam local start-lambda' in another "
        "terminal first, as for 'cfn test', or pass --endpoint."
    )


def _endpoint_answers(endpoint):
    """True when something speaks HTTP at ``endpoint``.

    SAM Local answers the functions listing once it is ready; any HTTP status
    counts, a connection failure does not.
    """
    url = f"{endpoint.rstrip('/')}{SAM_FUNCTIONS_PATH}"
    try:
        # B310: the scheme comes from the user's own --endpoint, probed read-only.
        with urllib.request.urlopen(  # nosec B310
            url, timeout=_ENDPOINT_PROBE_TIMEOUT_SECONDS
        ):
            return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError, ValueError) as e:
        LOG.debug("Handler endpoint probe failed", exc_info=e)
        return False


def _check_artifact(project):
    """Return a failure message if the built artifact package is missing.

    Mirrors ``Project._get_zip_file_path()``: the package lives at
    ``project.root / f"{project.hypenated_name}.zip"`` (Requirement 3.3).
    """
    artifact_name = f"{project.hypenated_name}.zip"
    artifact_path = project.root / artifact_name
    if not artifact_path.is_file():
        return (
            f"artifact package '{artifact_name}' not found; build the project " "first."
        )
    return None


def _check_credentials(args):
    """Return a failure message if AWS credentials or region are unavailable.

    ``create_sdk_session`` raises when the region or credentials are missing, but
    it makes no network call, so it cannot tell whether the credentials still
    work. ``sts:GetCallerIdentity`` verifies them, which matters because
    ``get_temporary_credentials`` passes an already-temporary session token
    through unchanged: without this, expired credentials would reach the
    container and fail there instead of here (Requirement 3.5).
    """
    try:
        session = create_sdk_session(args.region, args.profile)
        session.client(
            "sts",
            endpoint_url=get_service_endpoint("sts", session.region_name),
            region_name=session.region_name,
        ).get_caller_identity()
    except Exception as e:  # pylint: disable=broad-except
        LOG.debug("AWS credentials could not be verified", exc_info=e)
        return (
            "valid AWS credentials and a region are required; they could not be "
            "verified and may be expired."
        )
    return None


def check_preconditions(args, project):
    """Verify all ``cfn test --v2`` preconditions and aggregate any failures.

    Runs each independent precondition check and collects the human-readable
    failure message from every unmet one. No check raises; the caller turns a
    non-empty list into a single ``SysExitRecommendedError`` (Requirements 3.1,
    3.7).

    :param args: parsed CLI arguments (uses ``args.region``, ``args.profile``
        and ``args.endpoint``)
    :param project: loaded ``rpdk.core.project.Project``
    :returns: list of failure messages; empty means all preconditions are met
    """
    failures = []
    for message in (
        _check_docker(),
        _check_handler(args, project),
        _check_artifact(project),
        _check_credentials(args),
    ):
        if message is not None:
            failures.append(message)
    return failures
