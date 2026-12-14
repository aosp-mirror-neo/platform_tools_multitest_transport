# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Control plane for MTT Node.

A node runs two groups of services: the tunnel sidecars and the MTT core
container. The control plane observes both groups, decides the whole plan, and
only then acts, through Data Plane abstractions (`node_config`,
`ReleaseDirectoryManager`, `DockerImageExecutor`, `DockerComposeExecutor`,
`MttExecutor`, `MttStopExecutor`). `tunnel upgrade` on a worker is the
exception: whether the core has to be restarted is known only after the tunnel
is up, so it observes again then.

The module is organized in three kinds of code:

  * Observations (`ObserveTunnel`, `ObserveCore`, `ObserveDialerStartedAt`,
    `ObserveSessionReestablished`, `EvaluateCoreRecoverable`) change nothing and
    are never journaled.
  * Blocks (`@Block`) are the basic steps. A setup block touches disk or the
    registry; a service block moves exactly one group in one direction.
  * Pipelines (`@Pipeline`) are the commands. They compose blocks, and abort on
    the first failure without undoing anything already done.

No condition is stored: `journal.json` records what the most recent pipeline
did, never what the node is.
"""

import dataclasses
import datetime
import enum
import functools
import json
import logging
import os
import sys
import time
from typing import Any, Callable, NoReturn, Optional
from multitest_transport.cli import compose_directory
from multitest_transport.cli import docker_image
from multitest_transport.cli import host_env as host_env_lib
from multitest_transport.cli import node_config
from multitest_transport.cli import node_lock
from multitest_transport.cli import node_permissions
from multitest_transport.cli import process_executor
from multitest_transport.cli import release_directory
import yaml

logger = logging.getLogger(__name__)

# Names the node runs its two service groups under. Public because
# `node_provision` inspects them on hosts whatever role they were started as.
CORE_CONTAINER_NAME = "mtt"
TUNNEL_PROJECT_NAME = "tunnel"
_CORE_CONTAINER_NAME = CORE_CONTAINER_NAME  # Short alias used throughout.
# `container_name` of the dialer service in compose/infra/dcon.yml.
_DIALER_CONTAINER_NAME = "dialer"

# The Docker network the tunnel sidecars and the core container share. The node
# CLI creates it, and compose declares it external (compose/infra/network.yml),
# so compose never recreates or removes it under a running core.
TUNNEL_NETWORK_NAME = process_executor.MTT_NETWORK_NAME
# IPv6 subnet of the network on GCE hosts, applied only when it is created.
_GCE_TUNNEL_NETWORK_IPV6_SUBNET = "fd00:2::/64"

# The DualConduit service each role runs, and the compose variable that
# overrides its image (see compose/infra/dcon.yml).
_DCON_SERVICE_BY_ROLE: dict[node_config.NodeRole, str] = {
    node_config.NodeRole.CONTROLLER: "acceptor",
    node_config.NodeRole.WORKER: "dialer",
}
_DCON_IMAGE_ENV_BY_SERVICE: dict[str, str] = {
    "acceptor": "DCON_ACCEPTOR_IMAGE",
    "dialer": "DCON_DIALER_IMAGE",
}

# What the lab server logs each time it has got its reverse DualConduit session
# back by itself, after the channel to its dialer was connected again. The text
# is `ReverseProxiedServer.SESSION_REESTABLISHED_LOG_FORMAT` in deviceinfra,
# with the server name of the lab server. A lab server that cannot ask for its
# session again never logs it.
_SESSION_REESTABLISHED_LOG = (
    "DualConduit session re-established: server=lab_server,"
)
# How long `tunnel upgrade` waits for that line before it restarts the core,
# and how often it looks for it.
_SESSION_REESTABLISHED_TIMEOUT_SEC = 60
_SESSION_REESTABLISHED_POLL_INTERVAL_SEC = 2


class TerminalAbortError(Exception):
  """Raised internally to immediately abort pipeline execution on failure."""


# Defined in node_config so materialization can take a role without importing
# this module; re-exported here for existing callers.
NodeRole = node_config.NodeRole


class TunnelCondition(enum.Enum):
  """What the tunnel sidecars are doing.

  There is no version condition. `start` and `restart` leave a HEALTHY tunnel
  alone; only `tunnel upgrade` recreates it (`docker compose up -d --wait --pull
  always`).
  """

  DOWN = "down"
  HEALTHY = "healthy"


class CoreCondition(enum.Enum):
  """What the core container is doing, relative to a candidate image.

  The core is classified, unlike the tunnel, because stopping it ends running
  tests: the question has to be settled before acting. With no candidate to
  compare against, a running core reports UP_CURRENT; there is nothing it could
  be stale against.
  """

  DOWN = "down"
  UP_STALE = "up_stale"
  UP_CURRENT = "up_current"

  @property
  def is_up(self) -> bool:
    return self is not CoreCondition.DOWN


class _Release(enum.Enum):
  """Which of the two release pointers a core block operates on."""

  STAGING = "staging"
  ACTIVE = "active"


@dataclasses.dataclass
class BlockResult:
  """Result returned by every block."""

  success: bool
  error_message: Optional[str] = None
  failed_services: dict[str, str] = dataclasses.field(default_factory=dict)
  timed_out: bool = False

  def __bool__(self) -> bool:
    return self.success


@dataclasses.dataclass(frozen=True)
class LastUpgrade:
  """Outcome of the most recent completed UpgradeCore run."""

  image_ref: str
  started_at: str
  finished_at: str
  success: bool
  reason: str

  def ToDict(self) -> dict[str, Any]:
    return {
        "image_ref": self.image_ref,
        "started_at": self.started_at,
        "finished_at": self.finished_at,
        "success": self.success,
        "reason": self.reason,
    }


@dataclasses.dataclass(frozen=True)
class NodeStatus:
  """What `status` observed.

  `state` says what the core container is doing (RUNNING or DOWN); `busy` says
  whether a pipeline currently holds `.lock`, with `busy_command` naming it.
  The two are independent: a core being swapped by `core upgrade` is DOWN and
  busy at once, and a reader that only wants to know whether to act now reads
  `busy` alone.
  """

  tunnel: TunnelCondition
  core: CoreCondition
  role: NodeRole = NodeRole.WORKER
  state: str = "DOWN"
  busy: bool = False
  active_revision: dict[str, str] = dataclasses.field(default_factory=dict)
  busy_command: Optional[str] = None
  last_upgrade: Optional[LastUpgrade] = None

  def ToDict(self) -> dict[str, Any]:
    """Returns the JSON-serializable form printed by `status`."""
    res: dict[str, Any] = {
        "role": self.role.value,
        "tunnel": self.tunnel.value,
        "state": self.state,
        "busy": self.busy,
        "active_revision": dict(self.active_revision),
    }
    if self.busy_command:
      res["busy_command"] = self.busy_command
    if self.last_upgrade is not None:
      res["last_upgrade"] = self.last_upgrade.ToDict()
    return res


def _Now() -> str:
  """Returns the current UTC time as an ISO-8601 string."""
  return datetime.datetime.now(datetime.timezone.utc).isoformat(
      timespec="seconds"
  )


def Block(func: Callable[..., BlockResult]) -> Callable[..., BlockResult]:
  """Marks a basic step and appends its outcome to the journal.

  Takes no arguments: a block reports what happened, it does not declare where
  the node ended up. An uncaught exception is converted into a failed
  BlockResult so that the pipeline, not the stack, decides what happens next.

  Args:
    func: The block method, which must return a BlockResult.

  Returns:
    The wrapped block method.
  """

  @functools.wraps(func)
  def Wrapper(self: Any, *args: Any, **kwargs: Any) -> BlockResult:
    
    name = getattr(func, "__name__", str(func)).lstrip("_")
    started_at = _Now()
    try:
      res = func(self, *args, **kwargs)
    except Exception as e:  
      logger.exception("Uncaught exception in block %s: %s", name, e)
      res = BlockResult(
          False, error_message=f"Unexpected {type(e).__name__} in {name}: {e}"
      )
    self._RecordBlock(name, started_at, res)
    return res

  return Wrapper


def Pipeline(func: Callable[..., bool]) -> Callable[..., bool]:
  """Marks a command, acquires the host lock, and opens/closes its journal.

  Acquires a non-blocking exclusive lock on `<baseDir>/.lock` before opening
  the journal. Another command that holds the lock is reported at once: the
  pipeline prints the holding command and returns False without touching
  `journal.json`. A concurrent `status`, which holds the lock shared while it
  reads, is waited for, so that it cannot make a command fail as busy.

  Args:
    func: The pipeline method, which must return a bool.

  Returns:
    The wrapped pipeline method.
  """

  @functools.wraps(func)
  def Wrapper(self: Any, *args: Any, **kwargs: Any) -> bool:
    
    name = getattr(func, "__name__", str(func))
    lock_fd = node_lock.Acquire(self._base_dir)
    if lock_fd is None:
      holder = node_lock.HolderCommand(self._base_dir)
      msg = (
          f"Another node command ({holder}) is already running in"
          f" {self._base_dir}."
      )
      logger.error("%s", msg)
      print(f"ERROR: {msg}", file=sys.stderr)
      return False
    try:
      self._OpenJournal(name)
      success = False
      try:
        success = func(self, *args, **kwargs)
      except TerminalAbortError:
        success = False
      finally:
        self._CloseJournal(success)
      return success
    finally:
      node_lock.Release(lock_fd)

  return Wrapper


class NodeStateManager:
  """Lifecycle of a node that `init` or `join` has already provisioned.

  Observes the tunnel and the core, runs the lifecycle pipelines (`start`,
  `stop`, `restart`, `core upgrade`, `tunnel upgrade`), reports `status`, and
  journals each run. It reads what provisioning set up and never creates or
  removes the setup itself; that belongs to `node_provision`.
  """

  def __init__(
      self,
      base_dir: str = ".",
      static_dir: str = "/etc/mtt",
      release_mgr: Optional[release_directory.ReleaseDirectoryManager] = None,
      compose_mgr: Optional[compose_directory.ComposeDirectoryManager] = None,
      image_executor: Optional[docker_image.DockerImageExecutor] = None,
      role: NodeRole = NodeRole.WORKER,
      host_env: Optional[host_env_lib.HostEnvironment] = None,
      mtt_cli_path: Optional[str] = None,
  ):
    self._base_dir = os.path.abspath(base_dir)
    self._static_dir = os.path.abspath(static_dir)
    self._journal_file = os.path.join(
        self._base_dir, node_lock.JOURNAL_FILENAME
    )
    self._lock_file = os.path.join(self._base_dir, node_lock.LOCK_FILENAME)
    self._release_mgr = release_mgr or (
        release_directory.ReleaseDirectoryManager(self._base_dir)
    )
    self._compose_mgr = compose_mgr or (
        compose_directory.ComposeDirectoryManager(self._base_dir)
    )
    self._image_executor = image_executor or docker_image.DockerImageExecutor()
    self._role = role
    self._host_env = host_env
    self._mtt_cli_path = mtt_cli_path or "mtt"
    self._candidate_image_ref: Optional[str] = None
    self._journal: Optional[dict[str, Any]] = None

  @property
  def base_dir(self) -> str:
    return self._base_dir

  @property
  def static_dir(self) -> str:
    return self._static_dir

  @property
  def journal_file(self) -> str:
    return self._journal_file

  @property
  def lock_file(self) -> str:
    return self._lock_file

  @property
  def release_manager(self) -> release_directory.ReleaseDirectoryManager:
    return self._release_mgr

  @property
  def compose_manager(self) -> compose_directory.ComposeDirectoryManager:
    return self._compose_mgr

  @property
  def role(self) -> NodeRole:
    return self._role

  @property
  def host_env(self) -> Optional[host_env_lib.HostEnvironment]:
    return self._host_env

  @property
  def mtt_cli_path(self) -> str:
    return self._mtt_cli_path

  # ==========================================================================
  # Journal
  # ==========================================================================

  def _ReadJournalDict(self) -> Optional[dict[str, Any]]:
    """Reads journal.json from disk, returning None if absent or invalid."""
    if not os.path.exists(self._journal_file):
      return None
    try:
      with open(self._journal_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    except (OSError, ValueError):
      return None
    return data if isinstance(data, dict) else None

  def _InitUpgradeJournal(self, image_ref: str) -> None:
    """Initializes UpgradeCore metadata on the open journal."""
    if self._journal is None:
      return
    self._journal["image_ref"] = image_ref
    self._journal["reason"] = "error"

  def _SetUpgradeReason(self, reason: str) -> None:
    """Sets the UpgradeCore outcome reason on the open journal."""
    if self._journal is None:
      return
    self._journal["reason"] = reason

  def _OpenJournal(self, command: str) -> None:
    """Starts a journal for a pipeline, discarding the previous run's."""
    self._journal = {
        "command": command,
        "started_at": _Now(),
        "steps": [],
    }
    self._WriteJournal()

  def _RecordBlock(
      self, name: str, started_at: str, res: BlockResult
  ) -> None:
    """Appends one block's outcome to the open journal."""
    if not res.success:
      summary = (res.error_message or "step failed").splitlines()[0]
      logger.error("Step %s failed: %s", name, summary)
    if self._journal is None:
      return
    step: dict[str, Any] = {
        "step": name,
        "started_at": started_at,
        "finished_at": _Now(),
        "success": res.success,
    }
    if res.error_message:
      step["error_message"] = res.error_message
    if res.failed_services:
      step["failed_services"] = res.failed_services
    self._journal["steps"].append(step)
    self._WriteJournal()

  def _CloseJournal(self, success: bool) -> None:
    """Writes the pipeline's outcome and closes the journal."""
    if self._journal is None:
      return
    command = self._journal.get("command", "Command")
    failed_steps = [
        s["step"]
        for s in self._journal.get("steps", [])
        if not s.get("success", True)
    ]
    self._journal["finished_at"] = _Now()
    self._journal["success"] = success
    # Only on failure. A recursive walk of both trees is pure cost when the
    # command did what it was asked to do.
    drift = (
        node_permissions.DetectDrift(self._static_dir, self._base_dir)
        if not success
        else []
    )
    if drift:
      self._journal["permission_drift"] = drift
    written = self._WriteJournal()
    self._journal = None
    if success:
      logger.info("%s completed successfully.", command)
    else:
      step_info = f" at step {', '.join(failed_steps)}" if failed_steps else ""
      if written:
        logger.error(
            "%s failed%s. See journal for full details: %s",
            command,
            step_info,
            self._journal_file,
        )
      else:
        logger.error("%s failed%s.", command, step_info)
    if drift:
      self._ReportDrift(drift, journal_written=written)

  def _ReportDrift(
      self, drift: list[dict[str, Any]], journal_written: bool
  ) -> None:
    """Points the operator at the drift, or dumps it when it cannot be filed."""
    repair = f"Repair with: sudo mtt node {self._role.value} init"
    if journal_written:
      print(
          f"WARNING: {len(drift)} filesystem permission differences were"
          f" recorded in {self._journal_file}.\n{repair}",
          file=sys.stderr,
      )
      return
    # A pointer to a file that was never written is worse than no pointer, so
    # the table goes straight to the terminal instead.
    print(
        f"ERROR: cannot write {self._journal_file}.\n"
        + node_permissions.FormatDrift(drift, self._role.value),
        file=sys.stderr,
    )

  def _WriteJournal(self) -> bool:
    """Rewrites journal.json atomically, so a reader never sees a partial file.

    Returns:
      True if the journal now reflects the in-memory state.
    """
    if self._journal is None:
      return False
    try:
      node_permissions.WriteFileWithMode(
          self._journal_file,
          json.dumps(self._journal, indent=2),
          node_permissions.BASE_FILE_MODE,
      )
      return True
    except OSError:
      # The journal is a report, not a dependency: losing it must not fail a
      # pipeline that is otherwise able to run.
      logger.exception("Failed to write journal: %s", self._journal_file)
      return False

  # ==========================================================================
  # Observations (never journaled)
  # ==========================================================================

  def ObserveTunnel(self) -> TunnelCondition:
    """Reports whether the tunnel sidecars are up and healthy.

    Returns:
      DOWN when the tunnel was never started on this node, or when compose
      reports no service or an unhealthy one.
    """
    env_path = self._release_mgr.tunnel_compose_env_path
    if not os.path.exists(env_path):
      # No applied environment was ever recorded, so no compose project of
      # ours exists to inspect.
      return TunnelCondition.DOWN
    res = self._GetTunnelComposeExecutor(env_path).CheckHealthy()
    return TunnelCondition.HEALTHY if res.success else TunnelCondition.DOWN

  def ObserveCore(self, candidate: Optional[str] = None) -> CoreCondition:
    """Reports what the core container is running, against a candidate image.

    Args:
      candidate: Image reference the core is expected to run, or None when the
        caller has nothing to compare against.

    Returns:
      DOWN, UP_STALE or UP_CURRENT. Without a candidate, a running healthy core
      is UP_CURRENT; a stopped or unhealthy core is DOWN.
    """
    status = self._image_executor.GetContainerStatus(_CORE_CONTAINER_NAME)
    if status != docker_image.ContainerStatus.HEALTHY:
      return CoreCondition.DOWN
    if not candidate:
      return CoreCondition.UP_CURRENT
    if self._image_executor.DoesContainerMatchImage(
        _CORE_CONTAINER_NAME, candidate
    ):
      return CoreCondition.UP_CURRENT
    return CoreCondition.UP_STALE

  def ObserveDialerStartedAt(self) -> Optional[str]:
    """Reports when the dialer container was last started.

    Returns:
      A time that is equal at two looks only if the dialer was neither replaced
      nor restarted in between. None if the dialer container cannot be
      inspected, for example because there is none, as on a controller.
    """
    return self._image_executor.GetContainerStartedAt(_DIALER_CONTAINER_NAME)

  def ObserveSessionReestablished(self, since: str) -> bool:
    """Reports whether the lab server has got its reverse session back.

    Args:
      since: Value for `docker logs --since`. Only a line that the core logged
        since then counts.

    Returns:
      True if the core has logged `_SESSION_REESTABLISHED_LOG` since then.
    """
    return self._image_executor.HasContainerLoggedSince(
        _CORE_CONTAINER_NAME, _SESSION_REESTABLISHED_LOG, since
    )

  def EvaluateCoreRecoverable(self, failed_services: dict[str, str]) -> bool:
    """Judges whether rolling back could plausibly fix a core failure.

    Currently a placeholder that always reports the failure as recoverable, so
    a caller with rollback enabled always attempts it.

    TODO: Inspect failed_services to distinguish candidate
    specific application faults (recoverable via rollback) from host
    environment failures such as a missing Docker daemon or exhausted disk,
    which rollback cannot fix.

    Args:
      failed_services: Diagnostics from the failed core start.

    Returns:
      True while the classification is unimplemented.
    """
    del failed_services
    return True

  def GetStatus(self) -> NodeStatus:
    """Observes both groups, lock state, active release, and last upgrade.

    Everything is read with `.lock` held shared, so that no command runs
    between two reads: `busy` is false only if no command held the lock, and
    then the rest is one state of the node. Read one after another without
    the lock, a core that an upgrade was still starting and a lock that the
    upgrade had released a moment later would report a node that is down and
    idle, which it never was. When a command does hold the lock, `busy` is
    true and the rest may be changing as it is read.

    Writes nothing to disk. It does read: ObserveTunnel stats
    <base_dir>/tunnel/docker-compose.env, node_lock.Shared opens
    <base_dir>/.lock
    only if it already exists, and _ReadJournalDict reads journal.json if
    present. os.path.exists reports EACCES as False, so a caller who cannot
    traverse base_dir would be told the tunnel is DOWN rather than that they
    lack access; the CLI therefore gates `status` on group membership like
    every other command.

    Returns:
      Structured NodeStatus observation.
    """
    with node_lock.Shared(self._base_dir) as free:
      busy = not free
      tunnel = self.ObserveTunnel()
      core = self.ObserveCore()
      journal = self._ReadJournalDict()
      active_revision: dict[str, str] = {}
      active_ref = self._release_mgr.GetActiveImageRef()
      if (
          core.is_up
          and active_ref
          and self._image_executor.DoesContainerMatchImage(
              _CORE_CONTAINER_NAME, active_ref
          )
      ):
        active_revision = self._release_mgr.GetActiveRevision()

    state = "RUNNING" if core.is_up else "DOWN"
    busy_command: Optional[str] = None
    if busy:
      busy_command = str((journal or {}).get("command") or "unknown")

    last_upgrade: Optional[LastUpgrade] = None
    if (
        journal is not None
        and journal.get("command") == "UpgradeCore"
        and "finished_at" in journal
    ):
      last_upgrade = LastUpgrade(
          image_ref=str(journal.get("image_ref") or ""),
          started_at=str(journal.get("started_at") or ""),
          finished_at=str(journal.get("finished_at") or ""),
          success=bool(journal.get("success", False)),
          reason=str(journal.get("reason") or ""),
      )

    return NodeStatus(
        tunnel=tunnel,
        core=core,
        role=self._role,
        state=state,
        busy=busy,
        active_revision=active_revision,
        busy_command=busy_command,
        last_upgrade=last_upgrade,
    )

  # ==========================================================================
  # Setup blocks (touch disk or the registry, move no service)
  # ==========================================================================

  def _ValidateWorkerEnv(
      self, env: dict[str, str], env_path: str
  ) -> BlockResult:
    """Validates the materialized compose env for a worker.

    Args:
      env: Parsed contents of the materialized config docker-compose.env.
      env_path: Path the env was read from, for error messages.

    Returns:
      A failed BlockResult when ACCEPTOR_TARGET is missing or empty.
    """
    # A worker runs the `dialer`, whose --acceptor_target is bound directly to
    # ACCEPTOR_TARGET with no fallback. Compose would substitute an empty
    # string and start the container with a useless target, so reject it here
    # instead, before anything is pulled, staged, or stopped.
    if not env.get("ACCEPTOR_TARGET"):
      return BlockResult(
          False,
          error_message=(
              f"Missing ACCEPTOR_TARGET in {env_path}. A worker requires the"
              " DualConduit acceptor URL; set it with `mtt node worker init"
              " --dcon_acceptor_target=...` or re-run `mtt node worker join`."
          ),
      )
    return BlockResult(True)

  def _ValidateControllerEnv(
      self, env: dict[str, str], env_path: str
  ) -> BlockResult:
    """Validates the materialized compose env for a controller.

    Args:
      env: Parsed contents of the materialized config docker-compose.env.
      env_path: Path the env was read from, for error messages.

    Returns:
      A failed BlockResult when DCON_ACCEPTOR_ADDR does not agree with the host
      environment.
    """
    # The controller's acceptor is reached through the Cloud Endpoints proxy,
    # which only exists on GCP. `node_init` enforces the same pairing, but the
    # config is editable afterwards, so re-check what was actually
    # materialized.
    is_gcp = bool(self._host_env and self._host_env.IsGcp())
    acceptor_addr = env.get("DCON_ACCEPTOR_ADDR")
    if is_gcp and not acceptor_addr:
      return BlockResult(
          False,
          error_message=(
              f"Missing DCON_ACCEPTOR_ADDR in {env_path}. A controller on GCP"
              " serves the DualConduit acceptor through the Cloud Endpoints"
              " proxy, which needs the service name; re-run `mtt node"
              " controller init --dcon_acceptor_addr=...`."
          ),
      )
    if acceptor_addr and not is_gcp:
      return BlockResult(
          False,
          error_message=(
              f"DCON_ACCEPTOR_ADDR is set in {env_path} but this host is not"
              " on GCP. The Cloud Endpoints proxy is a GCP-only service and"
              " will not be started, so the address would be silently"
              " ignored."
          ),
      )
    return BlockResult(True)

  @Block
  def _MaterializeAndValidateConfig(self) -> BlockResult:
    """Materializes and validates configuration from static_dir to config_dir."""
    try:
      node_config.MaterializeNodeConfig(
          static_dir=self._static_dir,
          var_config_dir=self._release_mgr.config_dir,
          role=self._role,
      )
    except Exception as e:  
      logger.exception("Failed to materialize node configuration: %s", e)
      return BlockResult(False, error_message=str(e))

    flags_path = self._release_mgr.config_flags_path
    if not os.path.exists(flags_path):
      return BlockResult(
          False,
          error_message=f"Missing config mtt_flags.yaml at {flags_path}",
      )

    env_path = self._release_mgr.config_compose_env_path
    if not os.path.exists(env_path):
      return BlockResult(
          False,
          error_message=f"Missing config docker-compose.env at {env_path}",
      )
    env = self._ReadComposeEnv(env_path)

    if self._role == NodeRole.WORKER:
      return self._ValidateWorkerEnv(env, env_path)
    if self._role == NodeRole.CONTROLLER:
      return self._ValidateControllerEnv(env, env_path)
    return BlockResult(
        False, error_message=f"Unsupported node role: {self._role}"
    )

  def _ResolveServiceAccountKeyPath(
      self, config_flags: Optional[dict[str, Any]] = None
  ) -> Optional[str]:
    """Returns the service account JSON key path if configured or provisioned."""
    if config_flags is None and os.path.exists(
        self._release_mgr.config_flags_path
    ):
      try:
        with open(
            self._release_mgr.config_flags_path, "r", encoding="utf-8"
        ) as f:
          loaded = yaml.safe_load(f)
          config_flags = loaded if isinstance(loaded, dict) else {}
      except (OSError, yaml.YAMLError):
        config_flags = {}

    if not isinstance(config_flags, dict):
      config_flags = {}

    configured = config_flags.get("service_account_json_key_path")
    if configured:
      return str(configured)

    flags_list = config_flags.get("flags")
    if isinstance(flags_list, list):
      for idx, flag in enumerate(flags_list):
        flag_str = str(flag).strip()
        if flag_str.startswith("--service_account_json_key_path="):
          val = flag_str.split("=", 1)[1].strip()
          if val:
            return val
        elif (
            flag_str == "--service_account_json_key_path"
            and idx + 1 < len(flags_list)
        ):
          val = str(flags_list[idx + 1]).strip()
          if val:
            return val

    default_key = os.path.join(self._static_dir, "secrets", "sa-key.json")
    if os.path.isfile(default_key):
      return default_key
    return None

  def _ResolveTunnelRepo(self) -> str:
    """Returns the DCON_REPO configured in docker-compose.env, or its default."""
    env = self._ReadComposeEnv(self._release_mgr.config_compose_env_path)
    return env.get("DCON_REPO") or "us-docker.pkg.dev/android-mtt"

  @Block
  def _ResolveCandidate(
      self, image_ref_override: Optional[str] = None
  ) -> BlockResult:
    """Pulls the configured or overridden image and resolves an immutable ref."""
    image_name = ""
    tag = ""
    config_flags: dict[str, Any] = {}
    try:
      if os.path.exists(self._release_mgr.config_flags_path):
        with open(
            self._release_mgr.config_flags_path, "r", encoding="utf-8"
        ) as f:
          loaded = yaml.safe_load(f)
          config_flags = loaded if isinstance(loaded, dict) else {}
        image_name = str(config_flags.get("image_name") or "").strip()
        tag = str(config_flags.get("tag") or "").strip()

      override = (image_ref_override or "").strip()
      if override:
        image_ref = override
      else:
        last_segment = image_name.rsplit("/", 1)[-1]
        has_tag_or_digest = "@" in image_name or ":" in last_segment
        if image_name and not has_tag_or_digest and tag:
          image_ref = f"{image_name}:{tag}"
        else:
          image_ref = image_name or "mtt:latest"

      if self._journal is not None and "image_ref" in self._journal:
        self._journal["image_ref"] = image_ref

      sa_key_path = self._ResolveServiceAccountKeyPath(config_flags)
      self._candidate_image_ref = self._image_executor.PullAndResolveImageRef(
          image_ref,
          service_account_json_key_path=sa_key_path,
      )
      if self._journal is not None and "image_ref" in self._journal:
        self._journal["image_ref"] = self._candidate_image_ref
    except (docker_image.Error, ValueError, OSError, yaml.YAMLError) as e:
      logger.error("Failed to pull and resolve image: %s", e)
      return BlockResult(False, error_message=str(e))
    return BlockResult(True)

  @Block
  def _StageRelease(self) -> BlockResult:
    """Stages a release folder for the resolved candidate image reference."""
    if not self._candidate_image_ref:
      return BlockResult(
          False, error_message="No candidate image reference to stage"
      )
    self._release_mgr.StageRelease(self._candidate_image_ref)
    return BlockResult(True)

  @Block
  def _StageComposeFiles(self) -> BlockResult:
    """Extracts bundled compose definitions to the compose/ directory."""
    self._compose_mgr.ExtractComposeFiles()
    return BlockResult(True)

  @Block
  def _EnsureNetwork(self) -> BlockResult:
    """Creates the shared Docker network if it does not exist yet.

    The node CLI owns the network, not the tunnel compose project: the core
    container joins it as well, and a compose-owned network would be removed
    by `down` and recreated by `up` whenever its definition changed, which
    fails while the core is attached. An existing network is reused as it is,
    including one an older CLI let compose create, so running hosts need no
    migration.

    Returns:
      A failed BlockResult if the network could not be created.
    """
    ipv6_subnet = (
        _GCE_TUNNEL_NETWORK_IPV6_SUBNET
        if self._host_env == host_env_lib.HostEnvironment.GCE
        else None
    )
    try:
      self._image_executor.EnsureNetwork(
          TUNNEL_NETWORK_NAME, ipv6_subnet=ipv6_subnet
      )
    except docker_image.Error as e:
      return BlockResult(False, error_message=str(e))
    return BlockResult(True)

  @Block
  def _RecordAppliedTunnelEnv(self) -> BlockResult:
    """Copies the env the tunnel was just started with from config/ to tunnel/.

    Runs after a successful start, never before: `up` reads the desired
    environment from config/, and only a successful start makes it the applied
    one. Recording it first would leave the record ahead of reality, and
    nothing is undone after a failure.

    Returns:
      A failed BlockResult if the copy could not be written.
    """
    try:
      self._release_mgr.StageTunnelEnv()
    except OSError as e:
      return BlockResult(False, error_message=str(e))
    return BlockResult(True)

  @Block
  def _PromoteStaging(self) -> BlockResult:
    """Promotes the candidate staging symlink to active."""
    self._release_mgr.PromoteStagingToActive()
    return BlockResult(True)

  @Block
  def _RefreshActiveRevision(self) -> BlockResult:
    """Rewrites core/active/revision.json from the materialized config.

    Used by a no-op `core upgrade`: the running release already matches the
    candidate image and config hash, but the Parameter Manager version IDs it
    was materialized from may have moved (or the release predates
    revision.json). `status` reports this file as `active_revision`, so a
    failed write means the host does not report the revision it runs.

    Returns:
      A failed BlockResult if revision.json could not be written.
    """
    if not self._candidate_image_ref:
      return BlockResult(
          False, error_message="No candidate image reference to record"
      )
    try:
      self._release_mgr.WriteActiveRevisionFromConfig(self._candidate_image_ref)
    except OSError as e:
      return BlockResult(
          False,
          error_message=(
              f"Failed to write {self._release_mgr.active_revision_path}: {e}"
          ),
      )
    return BlockResult(True)

  @Block
  def _DiscardStaging(self) -> BlockResult:
    """Discards the candidate staging symlink."""
    self._release_mgr.DiscardStaging()
    return BlockResult(True)

  # ==========================================================================
  # Service blocks (move exactly one group, in one direction)
  # ==========================================================================

  @Block
  def _StartCore(self, release: _Release) -> BlockResult:
    """Starts the core container from a release and awaits healthiness.

    Args:
      release: Which release pointer to start from.

    Returns:
      A failed BlockResult carrying failed_services diagnostics when the
      container did not become healthy.
    """
    if release == _Release.STAGING:
      exists = self._release_mgr.has_staging_release
      lab_config_path = self._release_mgr.staging_config_path
      flags_path = self._release_mgr.staging_flags_path
    else:
      exists = self._release_mgr.has_active_release
      lab_config_path = self._release_mgr.active_config_path
      flags_path = self._release_mgr.active_flags_path

    if not exists:
      return BlockResult(
          False, error_message=f"No {release.value} release found"
      )

    core = process_executor.MttExecutor.FromConfigFiles(
        lab_config_path=(
            lab_config_path if os.path.exists(lab_config_path) else None
        ),
        pinned_mtt_flags_path=flags_path,
        mtt_bin=self._mtt_cli_path,
    )
    res = core.StartAndAwaitHealthy()
    if not res.success:
      return BlockResult(
          False,
          error_message=(
              res.error_message
              or f"Core container from {release.value} failed health check"
          ),
          failed_services=res.failed_services,
      )
    return BlockResult(True)

  @Block
  def _StopCore(
      self, drain: bool = False, timeout_sec: Optional[int] = None
  ) -> BlockResult:
    """Stops the running core container, if any.

    The guard is on the container rather than on the active release: `mtt stop`
    needs no config, so a container started outside the node framework is still
    stopped. Probing first avoids invoking the legacy stop path, and the
    control-server event it emits, on a node that has nothing running.

    Args:
      drain: Waits for in-flight test runs to finish before stopping.
      timeout_sec: Kills `mtt stop` after this many seconds. None, the
        default, lets `mtt stop` manage its own budget.

    Returns:
      A successful BlockResult if no container was running.
    """
    status = self._image_executor.GetContainerStatus(_CORE_CONTAINER_NAME)
    if not status.is_running:
      return BlockResult(True)
    stop_executor = process_executor.MttStopExecutor(mtt_bin=self._mtt_cli_path)
    res = stop_executor.Stop(drain=drain, timeout_sec=timeout_sec)
    if not res.success:
      timed_out = bool(
          drain
          and (
              res.command_result.return_code is None
              or "timed out" in res.stderr.lower()
          )
      )
      return BlockResult(
          False,
          error_message=res.error_message or "Failed to stop MTT container",
          timed_out=timed_out,
      )
    return BlockResult(True)

  @Block
  def _StartTunnel(
      self, pull: Optional[str] = None, dcon_image: Optional[str] = None
  ) -> BlockResult:
    """Starts the tunnel sidecars from the desired env and awaits healthiness.

    Args:
      pull: Value for `docker compose up --pull`, or None to leave image
        selection to whatever is already on the host. Only `tunnel upgrade`
        passes a value: `start` must not need the registry, and must not change
        the version of the sidecars, for example at a reboot.
      dcon_image: One-time image reference for this role's DualConduit service
        (acceptor or dialer), or None to use the compose default. It is passed
        through the process environment only and is not recorded, so a later
        start that recreates the sidecars uses the default again.

    Returns:
      A failed BlockResult when the sidecars did not become healthy.
    """
    env: dict[str, str] = {}
    if dcon_image:
      service = _DCON_SERVICE_BY_ROLE.get(self._role)
      if service is None:
        return BlockResult(
            False,
            error_message=f"No DualConduit service for role {self._role!r}",
        )
      env[_DCON_IMAGE_ENV_BY_SERVICE[service]] = dcon_image

    sa_key_path = self._ResolveServiceAccountKeyPath()
    if sa_key_path:
      try:
        self._image_executor.LoginWithServiceAccount(
            sa_key_path, dcon_image or self._ResolveTunnelRepo()
        )
      except docker_image.Error as e:
        logger.error("Failed to authenticate Docker for tunnel images: %s", e)
        return BlockResult(False, error_message=str(e))

    compose_executor = self._GetTunnelComposeExecutor(
        self._release_mgr.config_compose_env_path
    )
    res = compose_executor.StartAndAwaitHealthy(pull=pull, env=env or None)
    if not res.success:
      return BlockResult(
          False,
          error_message=(
              res.error_message or "Tunnel sidecars failed to start"
          ),
      )
    return BlockResult(True)

  @Block
  def _StopTunnel(self) -> BlockResult:
    """Stops the tunnel sidecars, using the env they were started with.

    Orphans are removed: a partially applied environment can leave containers
    the applied env no longer names, and nothing else would ever collect them.

    Returns:
      A successful BlockResult if the tunnel was never started on this node.
    """
    env_path = self._release_mgr.tunnel_compose_env_path
    if not os.path.exists(env_path):
      return BlockResult(True)
    compose_executor = self._GetTunnelComposeExecutor(env_path)
    res = compose_executor.Stop(remove_orphans=True)
    if not res.success:
      return BlockResult(
          False,
          error_message=(
              res.error_message or "Failed to stop tunnel compose sidecars"
          ),
      )
    return BlockResult(True)

  # ==========================================================================
  # Data plane helpers
  # ==========================================================================

  def _ReadComposeEnv(self, env_path: str) -> dict[str, str]:
    """Parses a docker-compose.env file into a dict of stripped values.

    Args:
      env_path: Path to the env file. A missing or unreadable file yields an
        empty dict, so callers treat it the same as a file defining nothing.

    Returns:
      Mapping of variable name to value, with surrounding quotes removed.
      docker-compose.env values are quoted on write, so an explicitly empty
      value reads back as '""' and must be unquoted before any emptiness
      check.
    """
    env: dict[str, str] = {}
    if not os.path.exists(env_path):
      return env
    try:
      with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
          line = line.strip()
          if not line or line.startswith("#") or "=" not in line:
            continue
          key, value = line.split("=", 1)
          env[key.strip()] = value.strip().strip("\"'")
    except OSError:
      logger.warning("Could not read compose env file %s", env_path)
    return env

  def _HasOtelEndpoint(self, env: dict[str, str]) -> bool:
    """Checks if OTEL_EXPORTER_OTLP_ENDPOINT is defined in a compose env."""
    return bool(env.get("OTEL_EXPORTER_OTLP_ENDPOINT"))

  def _NeedsEspProxy(self, env: dict[str, str]) -> bool:
    """Checks whether the Cloud Endpoints proxy should run on this node.

    All three conditions are required. ESP fronts the controller's acceptor,
    so it is meaningless on a worker; it is a GCP-only product, so it cannot
    serve a lab host; and with no DCON_ACCEPTOR_ADDR it would start with an
    empty `--service` and proxy nothing.

    Args:
      env: Parsed compose env the tunnel command will run with.

    Returns:
      True if the esp compose profile should be selected.
    """
    if self._role != NodeRole.CONTROLLER:
      return False
    if not self._host_env or not self._host_env.IsGcp():
      return False
    return bool(env.get("DCON_ACCEPTOR_ADDR"))

  def _GetTunnelComposeExecutor(
      self, env_path: str
  ) -> process_executor.DockerComposeExecutor:
    """Builds a compose executor bound to one env file.

    The env file is a parameter because the two directions read different
    files: `up` applies the desired env from config/, while `down` and health
    checks must use the applied env recorded in tunnel/, which is what the
    running containers were created from.

    Args:
      env_path: Compose env file to run with; also selects the profiles.

    Returns:
      A DockerComposeExecutor for the `tunnel` compose project.
    """
    # Only the bundled base file. Hosts may still hold the retired
    # docker-compose.gce.yml, since extraction never deletes files, and it
    # must not be applied: compose rejects settings on an external network.
    compose_files = [
        self._compose_mgr.GetComposeFilePath("docker-compose.distrib.yml")
    ]

    env = self._ReadComposeEnv(env_path)
    profiles = [self._role.value] if self._role else []
    if self._NeedsEspProxy(env):
      profiles.append("esp")
    if self._HasOtelEndpoint(env):
      profiles.append("otel")

    return process_executor.DockerComposeExecutor.FromConfigFiles(
        env_file=env_path,
        project_dir=self._compose_mgr.compose_dir,
        project_name=TUNNEL_PROJECT_NAME,
        compose_files=compose_files,
        profiles=profiles,
    )

  # ==========================================================================
  # Pipeline helpers
  # ==========================================================================

  def _Abort(self, msg: str, *args: Any) -> NoReturn:
    """Logs why the pipeline cannot continue and stops it.

    Args:
      msg: Operator-facing message, in `logger` %-format.
      *args: Arguments for `msg`.

    Raises:
      TerminalAbortError: Always.
    """
    logger.error(msg, *args)
    raise TerminalAbortError

  def _Require(self, res: BlockResult) -> None:
    """Aborts the pipeline when a block failed.

    Args:
      res: Result of the block that just ran.

    Raises:
      TerminalAbortError: If the block failed. Nothing already done is undone;
        the journal records where the pipeline stopped.
    """
    if not res.success:
      raise TerminalAbortError

  def _StartTunnelGroup(
      self, pull: Optional[str] = None, dcon_image: Optional[str] = None
  ) -> None:
    """Brings the tunnel up and records the environment it now runs with.

    Args:
      pull: Value for `docker compose up --pull`, or None.
      dcon_image: One-time DualConduit image override, or None.

    Raises:
      TerminalAbortError: If any block failed.
    """
    self._Require(self._StageComposeFiles())
    self._Require(self._EnsureNetwork())
    self._Require(self._StartTunnel(pull=pull, dcon_image=dcon_image))
    self._Require(self._RecordAppliedTunnelEnv())

  def _AwaitSessionReestablished(self, since: str) -> bool:
    """Waits for the lab server to get its reverse session back by itself.

    Args:
      since: When the new dialer was started, as a value for `docker logs
        --since`. A line from before is about the session with an earlier
        dialer.

    Returns:
      True if the lab server logged in time that it has its session back.
    """
    # The command is silent while it waits. Stopped now, it would leave a lab
    # server that cannot ask again running without its session.
    logger.info(
        "Waiting up to %d seconds for the lab server to get its DualConduit"
        " session back. Do not interrupt this command: if the session does not"
        " come back, the command restarts container 'mtt'.",
        _SESSION_REESTABLISHED_TIMEOUT_SEC,
    )
    deadline = time.monotonic() + _SESSION_REESTABLISHED_TIMEOUT_SEC
    while True:
      if self.ObserveSessionReestablished(since):
        logger.info(
            "The lab server has its DualConduit session back; container 'mtt'"
            " keeps running."
        )
        return True
      if time.monotonic() >= deadline:
        logger.warning(
            "The lab server did not get its DualConduit session back within %d"
            " seconds; restarting container 'mtt'.",
            _SESSION_REESTABLISHED_TIMEOUT_SEC,
        )
        return False
      time.sleep(_SESSION_REESTABLISHED_POLL_INTERVAL_SEC)

  # ==========================================================================
  # Pipelines (the commands)
  # ==========================================================================

  @Pipeline
  def Start(self) -> bool:
    """Brings the node up on the active release, or deploys the first one.

    With an active release, `start` never resolves a tag, pulls an image, or
    reads Parameter Manager: it brings the tunnel up if needed and runs the
    active release, so a reboot never changes the version and does not need
    the registry. Only `core upgrade` changes the version. Without one, the
    first start materializes config, resolves the candidate, and deploys it
    through staging.

    Never rolls back. `start` is a manual operation run when nothing is
    serving, so there is no previous release worth restoring; `core upgrade`
    is the command with a failure policy.

    Returns:
      True if the core is running the active release and the tunnel is
      healthy.
    """
    if self._release_mgr.has_active_release:
      return self._StartActive()
    return self._FirstStart()

  def _StartActive(self) -> bool:
    """Deploys the active release, touching only what is not already up.

    Returns:
      True if the core runs the active release and the tunnel is healthy.

    Raises:
      TerminalAbortError: If any block failed.
    """
    active_ref = self._release_mgr.GetActiveImageRef()
    core = self.ObserveCore(active_ref)
    tunnel = self.ObserveTunnel()

    if core == CoreCondition.UP_CURRENT and tunnel == TunnelCondition.HEALTHY:
      logger.info(
          "Container 'mtt' is already running the active release %s and the"
          " tunnel is healthy; nothing to do.",
          active_ref,
      )
      return True

    if core == CoreCondition.UP_STALE:
      running_image = (
          self._image_executor.GetContainerImage(_CORE_CONTAINER_NAME)
          or "unknown"
      )
      logger.warning(
          "Container 'mtt' is running image %r, not the active release %r;"
          " bringing it back to the active release.",
          running_image,
          active_ref,
      )

    # A running core is stopped when it is not on the active release, or when
    # the tunnel has to be started underneath it: a tunnel that is down under a
    # running core means that something went wrong, and the core is restarted
    # with it. A core that is already DOWN has nothing to stop.
    if core.is_up:
      self._Require(self._StopCore())
    if tunnel == TunnelCondition.DOWN:
      self._StartTunnelGroup()
    self._Require(self._StartCore(_Release.ACTIVE))
    return True

  def _FirstStart(self) -> bool:
    """Materializes config, resolves the candidate, and deploys it.

    This is the only `start` that contacts Parameter Manager and the registry.
    Any running core is stopped first: with no active release there is nothing
    it could legitimately be running, and the deploy must own the container.

    Returns:
      True if the node is running the candidate image and the tunnel is
      healthy.

    Raises:
      TerminalAbortError: If any block failed.
    """
    self._Require(self._MaterializeAndValidateConfig())
    self._Require(self._ResolveCandidate())

    tunnel = self.ObserveTunnel()

    self._Require(self._StopCore())
    if tunnel == TunnelCondition.DOWN:
      self._StartTunnelGroup()

    self._Require(self._StageRelease())
    self._Require(self._StartCore(_Release.STAGING))
    self._Require(self._PromoteStaging())
    return True

  @Pipeline
  def Stop(
      self, drain: bool = False, timeout_sec: Optional[int] = None
  ) -> bool:
    """Stops the core container and then the tunnel sidecars.

    Args:
      drain: Wait for in-flight tests to finish before stopping. Defaults to
        False, matching native `mtt stop` and the `--drain` CLI flag.
      timeout_sec: Drain timeout in seconds, or None to let `mtt stop` manage
        its own budget.

    Returns:
      True if both groups are down. Either step is skipped when that group was
      already down, so this succeeds on a node that was never started.
    """
    self._Require(self._StopCore(drain=drain, timeout_sec=timeout_sec))
    self._Require(self._StopTunnel())
    return True

  @Pipeline
  def Restart(self) -> bool:
    """Stops and starts the core on the active release.

    Leaves a healthy tunnel alone: the core is restarted either way, so there
    is nothing to gain from bouncing sidecars that are serving.

    Returns:
      True if the core is running the active release and the tunnel is
      healthy.
    """
    role_str = self._role.value if self._role else "<role>"
    if not self._release_mgr.has_active_release:
      self._Abort(
          "No active release found. Run 'mtt node %s start' first.", role_str
      )

    tunnel = self.ObserveTunnel()
    self._Require(self._StopCore())
    if tunnel == TunnelCondition.DOWN:
      self._StartTunnelGroup()
    self._Require(self._StartCore(_Release.ACTIVE))
    return True

  @Pipeline
  def UpgradeCore(
      self,
      enable_rollback: bool = False,
      drain: bool = False,
      timeout_sec: Optional[int] = None,
      image_ref: Optional[str] = None,
  ) -> bool:
    """Moves the core to the candidate image and configuration.

    Args:
      enable_rollback: Restart the active release if the candidate fails.
        Defaults to False, so recovery is opt-in: without it a failed
        candidate leaves the node stopped.
      drain: Wait for in-flight tests to finish before stopping the active
        core. Defaults to False so an interactive upgrade is not blocked by a
        long-running test; unattended callers should enable it.
      timeout_sec: Drain timeout in seconds, or None to let `mtt stop` manage
        its own budget.
      image_ref: Explicit image reference overriding the configured image_name
        and tag, or None to use the configuration.

    Returns:
      True if the core now runs the candidate image and config, or already did.
      False if the candidate was rejected, including when rollback restored the
      previous release: the node is serving in that case, but the upgrade did
      not happen.
    """
    role_str = self._role.value if self._role else "<role>"
    self._InitUpgradeJournal((image_ref or "").strip())

    self._Require(self._MaterializeAndValidateConfig())

    if not self._release_mgr.has_active_release:
      if self.ObserveCore() == CoreCondition.DOWN:
        self._SetUpgradeReason("core_not_running")
      else:
        self._SetUpgradeReason("error")
      self._Abort(
          "No active release found. Run 'mtt node %s start' first.", role_str
      )

    resolve_res = self._ResolveCandidate(image_ref_override=image_ref)
    if not resolve_res:
      self._SetUpgradeReason("pull_failed")
      self._Require(resolve_res)

    core = self.ObserveCore(self._candidate_image_ref)
    if core == CoreCondition.DOWN:
      self._SetUpgradeReason("core_not_running")
      self._Abort(
          "Container 'mtt' is not running or is unhealthy. Run 'mtt node %s"
          " start' first.",
          role_str,
      )

    if (
        core == CoreCondition.UP_CURRENT
        and self._release_mgr.GetActiveImageRef() == self._candidate_image_ref
        and self._release_mgr.DoesActiveMatchConfig()
    ):
      # Nothing to restart, but the recorded revision must still match what
      # `latest` resolved to now; a failure here is a failed upgrade, since
      # `status` would keep reporting a stale revision.
      self._Require(self._RefreshActiveRevision())
      self._SetUpgradeReason("converged")
      logger.info(
          "Running container 'mtt' already matches candidate image %s and"
          " configuration; nothing to upgrade.",
          self._candidate_image_ref,
      )
      return True

    if self.ObserveTunnel() != TunnelCondition.HEALTHY:
      self._SetUpgradeReason("error")
      self._Abort(
          "Tunnel sidecars are not healthy. Run 'mtt node %s tunnel upgrade'"
          " or 'mtt node %s start' first.",
          role_str,
          role_str,
      )

    running_image = (
        self._image_executor.GetContainerImage(_CORE_CONTAINER_NAME)
        or "unknown"
    )

    self._Require(self._StageRelease())
    stop_res = self._StopCore(drain=drain, timeout_sec=timeout_sec)
    if not stop_res:
      self._SetUpgradeReason(
          "drain_timeout" if stop_res.timed_out else "error"
      )
      self._Require(stop_res)

    candidate_res = self._StartCore(_Release.STAGING)
    if candidate_res:
      # A healthy candidate that cannot be promoted aborts here: rolling back
      # would restart the active release on top of a running candidate, so the
      # staging release is left in place for inspection.
      self._Require(self._PromoteStaging())
      self._SetUpgradeReason("converged")
      return True

    self._SetUpgradeReason("left_stopped")
    if not enable_rollback:
      self._Abort(
          "Candidate %s failed its health check and rollback is disabled, so"
          " the node is left stopped. Run 'mtt node %s start' to recover.",
          self._candidate_image_ref,
          role_str,
      )

    if not self.EvaluateCoreRecoverable(candidate_res.failed_services):
      self._Abort(
          "Candidate %s failed for a host-level reason, which a rollback would"
          " only repeat. The node is left stopped.",
          self._candidate_image_ref,
      )

    self._Require(self._DiscardStaging())
    self._Require(self._StopCore())
    self._Require(self._StartCore(_Release.ACTIVE))
    self._SetUpgradeReason("rolled_back")
    logger.error(
        "Core upgrade to %s failed. The candidate was rejected and the"
        " previous active release %s was restored; the node is serving but"
        " was not upgraded.",
        self._candidate_image_ref,
        running_image,
    )
    return False

  @Pipeline
  def UpgradeTunnel(self, image_ref: Optional[str] = None) -> bool:
    """Applies a new tunnel environment or new sidecar images.

    A running core is left alone, and a core that is not running, or is
    unhealthy, is started from the active release.

    On a worker, a dialer that the upgrade neither replaced nor restarted still
    has the reverse DualConduit session of the lab server, and nothing more is
    done. A new dialer does not have it. A lab server that asks for its session
    again when its channel to the dialer is connected again gets it back by
    itself and logs that. The command waits for that log line, and restarts
    the core if it does not come in time: an older lab server asks only once,
    at startup, and is unreachable through a new dialer until it restarts.

    On a controller, replacing the acceptor only interrupts connections: the
    workers' dialers keep their sessions and reconnect them, the acceptor
    re-registers them under the same xDS names, and the core's xDS client
    resubscribes. The shared network is external, so `compose up` never
    recreates it under the attached core.

    Args:
      image_ref: One-time image reference for this role's DualConduit service,
        overriding the compose default for this run only. Its repository path
        must end in `/acceptor` on a controller and `/dialer` on a worker.

    Returns:
      True if the tunnel is healthy and a core is running: the one that was
      running, whatever release it is on, or the active release if the core was
      started or restarted.
    """
    role_str = self._role.value if self._role else "<role>"

    dcon_image = (image_ref or "").strip() or None
    if dcon_image:
      expected = _DCON_SERVICE_BY_ROLE.get(self._role)
      repository = dcon_image.split("@", 1)[0]
      # The `/` is required, not just the base name: `tunnel upgrade` pulls
      # with `--pull always`, which would resolve a slash-less `dialer:v2`
      # against Docker Hub.
      if (
          expected is None
          or "/" not in repository
          or docker_image.GetRepositoryBaseName(dcon_image) != expected
      ):
        self._Abort(
            "--image_ref %r is not a DualConduit %s image: a %s node needs a"
            " repository path ending in '/%s'.",
            dcon_image,
            expected,
            role_str,
            expected,
        )

    self._Require(self._MaterializeAndValidateConfig())

    if not self._release_mgr.has_active_release:
      self._Abort(
          "No active release found. Run 'mtt node %s start' first.", role_str
      )

    core_up = self.ObserveCore().is_up
    # Only a worker has a dialer, and only a core that keeps running needs to
    # know whether the dialer was replaced under it.
    dialer_started_at = None
    if core_up and self._role == NodeRole.WORKER:
      dialer_started_at = self.ObserveDialerStartedAt()
    self._StartTunnelGroup(pull="always", dcon_image=dcon_image)
    if core_up:
      if self._role == NodeRole.CONTROLLER:
        return True
      new_dialer_started_at = self.ObserveDialerStartedAt()
      if new_dialer_started_at is None:
        logger.warning(
            "Cannot tell when the dialer was started; restarting container"
            " 'mtt'."
        )
      elif new_dialer_started_at == dialer_started_at:
        logger.info(
            "The dialer was not replaced; container 'mtt' keeps running."
        )
        return True
      elif self._AwaitSessionReestablished(new_dialer_started_at):
        return True
    # A stopped core is started; an unhealthy one is replaced; a lab server
    # that did not get its session back, or whose dialer cannot be inspected,
    # is restarted. `_StopCore` does nothing when no container is running.
    self._Require(self._StopCore())
    self._Require(self._StartCore(_Release.ACTIVE))
    return True
