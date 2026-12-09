# Copyright 2019 Google LLC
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

"""Unit tests for cli."""
import argparse
import json
import os
import shutil
import tempfile
import time
from unittest import mock

from absl.testing import absltest
from absl.testing import parameterized
from tradefed_cluster.configs import lab_config


from com_google_deviceinfra.src.devtools.deviceinfra.host.daemon.proto import health_pb2
from multitest_transport.cli import command_util
from multitest_transport.cli import common
from multitest_transport.cli import cli
from multitest_transport.cli import cli_util
from multitest_transport.cli import google_auth_util
from multitest_transport.cli import unittest_util
from multitest_transport.util import worker_lab_health_client

_DOCKER_VERSION_STRING = 'Docker version 18.06.1-ce'
# What `mtt stop` runs to read the environment of the container.
_INSPECT_MTT_ENV_COMMAND = (
    'docker', 'inspect', 'mtt', '--format', '{{json .Config.Env}}')
# The environment of an ATS 2.0 container, as far as `mtt stop` looks at it.
_OMNILAB_CONTAINER_ENV = ('MTT_STORAGE_PATH=/data', 'IS_OMNILAB_BASED=true')
# What `mtt stop` runs in an ATS 2.0 container to shut its database down.
_OMNILAB_MYSQL_SHUTDOWN_COMMAND = (
    'docker', 'exec', 'mtt', '/bin/bash', '-c',
    ('PATH=/opt/mariadb/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:'
     '/sbin:/bin; '
     'sock="${MTT_STORAGE_PATH:-/data}/ats_db/mysqld.sock"; '
     '[ ! -S "${sock}" ] || mysqladmin -S "${sock}" shutdown'),
)
# The calls of `mtt stop --wait` for an ATS 2.0 container, up to the signal.
_OMNILAB_QUIT_CALLS = (
    mock.call(list(_INSPECT_MTT_ENV_COMMAND), raise_on_failure=False),
    mock.call(list(_OMNILAB_MYSQL_SHUTDOWN_COMMAND), raise_on_failure=False,
              timeout=60),
    mock.call(['docker', 'kill', '-s', 'TERM', 'mtt'],
              timeout=command_util._DOCKER_KILL_CMD_TIMEOUT_SEC),
)
_TSTP_CALL = mock.call(['docker', 'kill', '-s', 'TSTP', 'mtt'],
                       timeout=command_util._DOCKER_KILL_CMD_TIMEOUT_SEC)
_DEFAULT_CREATE_ARGS = (
    '-v', '/dev/bus/usb:/dev/bus/usb',
    '--device-cgroup-rule', 'c 189:* rwm',
    '--cap-add', 'syslog',
    '--log-opt', 'max-size=200m', '--log-opt', 'max-file=5',
)


class CliTest(parameterized.TestCase):
  """Unit tests for cli."""

  def setUp(self):
    super(CliTest, self).setUp()
    self.mock_context = mock.MagicMock()
    self.context_patcher = mock.patch(
        '__main__.cli.command_util.CommandContext',
        return_value=self.mock_context)
    self.mock_create_context = self.context_patcher.start()
    self.enable_ipv6 = False
    # The environment of the container `mtt`, or None for the one that
    # _MockRun gives every image and container, which is not an ATS 2.0 one.
    # And what the shutdown of the database of the container returns.
    self.mtt_container_env = None
    self.mysql_shutdown_return_code = 0
    self.unfiltered_runs = []

    def _FilteredRun(*args, **kwargs):
      if not args:
        return self._MockRun(*args, **kwargs)
      cmd, *unused_rest = args
      if isinstance(cmd, list):
        self.unfiltered_runs.append(list(cmd))
        new_cmd = []
        args_iter = iter(cmd)
        for arg in args_iter:
          if arg == '-e':
            try:
              next_arg = next(args_iter)
            except StopIteration:
              break  # Reached the end of the command list.
            if next_arg.startswith((
                'PARENT_HOSTNAME=',
                'LOCAL_HOSTNAME=',
                'MTT_ENABLE_LAB_CONSOLE_UI=',
                'LABCONSOLE_SERVER_GRPC_PORT=',
                'LABCONSOLE_SERVER_REST_PORT=',
                'LAB_CONSOLE_PORT='
            )):
              continue  # Skip both -e and these env vars.
            new_cmd.extend([arg, next_arg])
            continue
          new_cmd.append(arg)
        cmd[:] = new_cmd
      return self._MockRun(*args, **kwargs)

    self.mock_context.Run.side_effect = _FilteredRun
    self.mock_context.IsLocal.return_value = True
    self.geteuid_patcher = mock.patch.object(os, 'geteuid', return_value=1000)
    self.mock_geteuid = self.geteuid_patcher.start()
    self.addCleanup(self.geteuid_patcher.stop)

    self.mock_socket = mock.MagicMock()
    self.mock_socket.__enter__.return_value = self.mock_socket
    self.socket_patcher = mock.patch(
        '__main__.cli.socket.socket',
        return_value=self.mock_socket)
    self.socket_patcher.start()
    self.mock_auth_patcher = mock.patch(
        '__main__.cli.command_util.google_auth_util'
        '.CreateCredentialFromServiceAccount')
    self.mock_auth_patcher.start()
    self.expanduser_patcher = mock.patch('__main__.os.path.expanduser')
    self.mock_expanduser = self.expanduser_patcher.start()
    self.mock_expanduser.side_effect = lambda s: s.replace('~', '/local')
    self.file_exists_patcher = mock.patch(
        '__main__.os.path.exists',
        side_effect=lambda p: p in self.mock_exist_files)
    self.file_exists_patcher.start()
    self.mock_exist_files = ['/dev/kvm', '/dev/vhost-vsock', '/dev/net/tun',
                             '/dev/vhost-net', '/local/.android',
                             '/mock/id_rsa']
    self.old_user = os.environ.get('USER')
    os.environ['USER'] = 'user'
    self.mock_waiter_patcher = mock.patch('__main__.cli._WaitForServer')
    self.mock_waiter_patcher.start()
    self.tmp_root = tempfile.mkdtemp()
    self.get_version_patcher = mock.patch.object(
        cli_util,
        'GetVersion',
        autospec=True,
        return_value=('dev_version', 'prod'),
    )
    self.mock_get_version = self.get_version_patcher.start()

    self.arg_parser = cli.CreateParser()
    self.arg_parser.add_argument('--cli_path', default='cli_path')

    self.mock_control_server_client = mock.MagicMock()
    self.submit_host_update_event_patcher = mock.patch.object(
        cli.host_util.control_server_util, 'ControlServerClient',
        return_value=self.mock_control_server_client)
    self.submit_host_update_event_patcher.start()
    self.mock_tf_console_started_patcher = mock.patch.object(
        cli, '_IsConsoleSuccessfullyStarted', return_value=True
    )
    self.mock_tf_console_started_patcher.start()
    self.mock_tf_console_print_out_patcher = mock.patch.object(
        command_util.DockerContext, 'RequestTfConsolePrintOut',
        return_value=None)
    self.mock_tf_console_print_out_patcher.start()

    # Mock the worker lab health client's behavior.
    self.mock_health_client = mock.create_autospec(
        worker_lab_health_client.WorkerLabHealthClient, spec_set=True
    )
    self.mock_health_client.drain = mock.MagicMock()
    self.mock_health_client.check.return_value = health_pb2.CheckStatusResponse(
        status=health_pb2.ServingStatus.DRAINED
    )
    self.health_client_patcher = mock.patch.object(
        worker_lab_health_client.WorkerLabHealthClient,
        'create',
        return_value=self.mock_health_client,
    )
    self.health_client_patcher.start()

  def tearDown(self):
    self.get_version_patcher.stop()
    os.environ['USER'] = self.old_user
    self.expanduser_patcher.stop()
    self.file_exists_patcher.stop()
    self.mock_auth_patcher.stop()
    self.socket_patcher.stop()
    self.context_patcher.stop()
    self.submit_host_update_event_patcher.stop()
    self.health_client_patcher.stop()
    try:
      self.mock_tf_console_started_patcher.stop()
    except RuntimeError:
      # ignore if mock_tf_console_started_patcher already stoped in the test
      pass
    shutil.rmtree(self.tmp_root)
    super(CliTest, self).tearDown()

  def testGetDockerImageName(self):
    self.assertEqual(
        'image:xxx',
        cli._GetDockerImageName('image:xxx'))
    self.assertEqual(
        'image:yyy',
        cli._GetDockerImageName('image:xxx', tag='yyy'))

  def _MockRun(self, command, **_kwargs):
    """Mock CommandContext.Run."""
    res = mock.MagicMock(return_code=0)
    if command == ['docker', '-v']:
      res.stdout = _DOCKER_VERSION_STRING
    if tuple(command) == _OMNILAB_MYSQL_SHUTDOWN_COMMAND:
      res.return_code = self.mysql_shutdown_return_code
      res.stderr = '' if res.return_code == 0 else 'the database is stuck'
    if (command[:2] == ['docker', 'inspect'] and
        command[3:] == ['--format', '{{json .Config.Env}}']):
      image_name = command[2]
      tag = 'dev'
      if ':' in image_name:
        tag = image_name.split(':', 1)[1]
      if tag == 'prod':
        tag = 'prod_1.52.003'
      res.stdout = '["MTT_SUPPORT_BRIDGE_NETWORK=true", "MTT_VERSION=%s"]' % tag
    if (self.mtt_container_env is not None and
        tuple(command) == _INSPECT_MTT_ENV_COMMAND):
      res.stdout = json.dumps(self.mtt_container_env)
    if command[:4] == ['docker', 'network', 'inspect', 'bridge']:
      res.stdout = ('{"EnableIPv6":%s,"IPAM":{"Config":['
                    '{"Subnet":"2001:db8::/56"},'
                    '{"Subnet":"192.168.9.0/24","Gateway":"192.168.9.1"}'
                    ']}}' % ('true' if self.enable_ipv6 else 'false'))
    return res

  def _CreateHost(
      self,
      hostname='mock-host',
      cluster_name=None,
      login_name=None,
      tmpfs_configs=None,
      docker_image='gcr.io/android-mtt/mtt:prod',
      graceful_shutdown=False,
      shutdown_timeout_sec=0,
      enable_stackdriver=False,
      lab_name=None,
      enable_autoupdate=None,
      service_account_json_key_path=None,
      extra_docker_args=(),
      control_server_url='url',
      enable_ui_update=False,
      operation_mode=None,
      omni_mode_usage=None,
      max_local_virtual_devices=None,
      mount_local_paths=(),
      secret_project_id=None,
      service_account_key_secret_id=None,
      max_concurrent_update_percentage=None,
      use_host_network=False,
      skip_mount_host_android_dir=False,
      drain=False,
      run_mttd_as_user_service=False,
  ):

    host = cli.host_util.Host(
        lab_config.CreateHostConfig(
            hostname=hostname,
            lab_name=lab_name,
            cluster_name=cluster_name,
            host_login_name=login_name,
            tmpfs_configs=tmpfs_configs,
            docker_image=docker_image,
            control_server_url=control_server_url,
            graceful_shutdown=graceful_shutdown,
            shutdown_timeout_sec=shutdown_timeout_sec,
            enable_stackdriver=enable_stackdriver,
            enable_autoupdate=enable_autoupdate,
            enable_ui_update=enable_ui_update,
            service_account_json_key_path=service_account_json_key_path,
            extra_docker_args=list(extra_docker_args),
            operation_mode=operation_mode,
            omni_mode_usage=omni_mode_usage,
            max_local_virtual_devices=max_local_virtual_devices,
            mount_local_paths=mount_local_paths,
            secret_project_id=secret_project_id,
            service_account_key_secret_id=service_account_key_secret_id,
            max_concurrent_update_percentage=max_concurrent_update_percentage,
            use_host_network=use_host_network,
            skip_mount_host_android_dir=skip_mount_host_android_dir,
            drain=drain,
            run_mttd_as_user_service=run_mttd_as_user_service,
        )
    )
    host.context = self.mock_context
    return host

  @mock.patch.object(cli_util, 'GetVersion')
  def testCheckDockerImageVersion(self, mock_get_version):
    docker_helper = mock.MagicMock()
    container_name = 'container_name'
    mock_get_version.return_value = ('prod_R9.202009.001', 'prod')
    docker_helper.Exec.return_value = mock.MagicMock(
        stdout='prod_R9.202009.001')

    cli._CheckDockerImageVersion(docker_helper, container_name)

  @mock.patch.object(cli_util, 'GetVersion')
  def testCheckDockerImageVersion_withNewerImage(self, mock_get_version):
    docker_helper = mock.MagicMock()
    container_name = 'container_name'
    mock_get_version.return_value = ('prod_R9.202009.001', 'prod')
    docker_helper.Exec.return_value = mock.MagicMock(
        stdout='prod_R10.202010.001')

    with self.assertRaises(cli.ActionableError):
      cli._CheckDockerImageVersion(docker_helper, container_name)

  @mock.patch.object(cli_util, 'GetVersion')
  def testCheckDockerImageVersion_withOlderImage(self, mock_get_version):
    docker_helper = mock.MagicMock()
    container_name = 'container_name'
    mock_get_version.return_value = ('prod_R9.202009.001', 'prod')
    docker_helper.Exec.return_value = mock.MagicMock(
        stdout='prod_R8.202008.001')

    cli._CheckDockerImageVersion(docker_helper, container_name)

  @mock.patch.object(cli_util, 'GetVersion')
  def testCheckDockerImageVersion_multipleUnderScore(self, mock_get_version):
    docker_helper = mock.MagicMock()
    container_name = 'container_name'
    mock_get_version.return_value = ('prod_R9_202009_001', 'prod')
    docker_helper.Exec.return_value = mock.MagicMock(
        stdout='prod_R9_202009_001')

    cli._CheckDockerImageVersion(docker_helper, container_name)

  @mock.patch.object(cli_util, 'GetVersion')
  def testCheckDockerImageVersion_invalidVersion(self, mock_get_version):
    docker_helper = mock.MagicMock()
    container_name = 'container_name'
    mock_get_version.return_value = ('presubmit_227550af-6c61', 'presubmit')
    docker_helper.Exec.return_value = mock.MagicMock(
        stdout='prod_R8.202008.001')

    cli._CheckDockerImageVersion(docker_helper, container_name)

  @parameterized.named_parameters(
      (
          '_internal_latest_same_version_with_newline',
          'internal_latest_20261118.000',
          'internal_latest',
          'internal_latest_20261118.000\n',
      ),
      (
          '_internal_latest_older_image',
          'internal_latest_20261118.000',
          'internal_latest',
          'internal_latest_20261117.000',
      ),
      (
          '_partner_latest_older_image',
          'partner_latest_20261118.000',
          'partner_latest',
          'partner_latest_20261117.000',
      ),
      (
          '_empty_version_suffix_skips_check',
          'internal_latest_',
          'internal_latest',
          'internal_latest_20261118.000',
      ),
  )
  def testCheckDockerImageVersion_underscoreEnvironmentsAllowed(
      self, cli_version, cli_env, image_version
  ):
    docker_helper = mock.create_autospec(
        command_util.DockerHelper, instance=True
    )
    docker_helper.Exec.return_value = common.CommandResult(
        return_code=0, stdout=image_version, stderr=''
    )
    self.mock_get_version.return_value = (cli_version, cli_env)

    cli._CheckDockerImageVersion(docker_helper, 'container_name')

    docker_helper.Stop.assert_not_called()

  @parameterized.named_parameters(
      (
          '_internal_latest_vs_internal',
          'internal_latest_20261118.000',
          'internal_latest',
          'internal_20261110.000',
          'internal_latest != internal',
      ),
      (
          '_partner_latest_vs_partner',
          'partner_latest_20261118.000',
          'partner_latest',
          'partner_20261110.000',
          'partner_latest != partner',
      ),
  )
  def testCheckDockerImageVersion_underscoreEnvDifferentChannelLogsWarning(
      self, cli_version, cli_env, image_version, expected_warning
  ):
    docker_helper = mock.create_autospec(
        command_util.DockerHelper, instance=True
    )
    docker_helper.Exec.return_value = common.CommandResult(
        return_code=0, stdout=image_version, stderr=''
    )
    self.mock_get_version.return_value = (cli_version, cli_env)

    with self.assertLogs(cli.logger, level='WARNING') as log_ctx:
      cli._CheckDockerImageVersion(docker_helper, 'container_name')

    docker_helper.Stop.assert_not_called()
    self.assertIn(expected_warning, '\n'.join(log_ctx.output))

  @parameterized.named_parameters(
      (
          '_internal_latest_newer_image',
          'internal_latest_20261118.000',
          'internal_latest',
          'internal_latest_20261119.000',
          '(20261118.000 < 20261119.000)',
      ),
      (
          '_partner_latest_newer_image',
          'partner_latest_20261118.000',
          'partner_latest',
          'partner_latest_20261119.000',
          '(20261118.000 < 20261119.000)',
      ),
      (
          '_multiple_underscore_legacy_newer_image',
          'prod_R9_202009_001',
          'prod',
          'prod_R10_202010_001',
          '(R9_202009_001 < R10_202010_001)',
      ),
  )
  def testCheckDockerImageVersion_underscoreEnvironmentsNewerImage(
      self, cli_version, cli_env, image_version, expected_version_diff
  ):
    docker_helper = mock.create_autospec(
        command_util.DockerHelper, instance=True
    )
    docker_helper.Exec.return_value = common.CommandResult(
        return_code=0, stdout=image_version, stderr=''
    )
    self.mock_get_version.return_value = (cli_version, cli_env)

    with self.assertRaises(cli.ActionableError) as ctx:
      cli._CheckDockerImageVersion(docker_helper, 'container_name')

    self.assertIn(expected_version_diff, ctx.exception.message)
    docker_helper.Stop.assert_called_once_with(['container_name'])

  @mock.patch.object(command_util.DockerContext, 'Run')
  def testCheckConsoleSuccessfullyStarted_withSuccessIndicator(
      self, mock_command_result):
    self.mock_tf_console_started_patcher.stop()
    mock_command_result.return_value = common.CommandResult(
        return_code=0, stdout=cli._TF_CONSOLE_SUCCESS_INDICATOR, stderr='')
    self.assertTrue(
        cli._IsConsoleSuccessfullyStarted(self._CreateHost(), False)
    )

  @mock.patch.object(command_util.DockerContext, 'Run')
  def testCheckConsoleSuccessfullyStarted_withOmniBasedSuccessIndicator(
      self, mock_command_result
  ):
    self.mock_tf_console_started_patcher.stop()
    mock_command_result.return_value = common.CommandResult(
        return_code=0, stdout=cli._OMNI_LAB_SERVER_SUCCESS_INDICATOR, stderr=''
    )
    self.assertTrue(cli._IsConsoleSuccessfullyStarted(self._CreateHost(), True))

  @mock.patch.object(time, 'time')
  @mock.patch.object(command_util.DockerContext, 'Run')
  def testCheckConsoleSuccessfullyStarted_withException(
      self, mock_command_result, mock_time
  ):
    self.mock_tf_console_started_patcher.stop()
    stderr = 'com.android.tradefed.config.ConfigurationException'
    mock_command_result.return_value = common.CommandResult(
        return_code=0, stdout='', stderr=stderr
    )
    mock_time.side_effect = iter([
        0,  # Initial time to calculate end_time
        0,  # First check in while loop
        0,  # Time to calculate remaining_time
        cli._MTT_SERVER_WAIT_TIME_SECONDS + 1,  # Second check in while loop
        cli._MTT_SERVER_WAIT_TIME_SECONDS + 1,  # Not strictly necessary
    ])
    with self.assertRaisesRegex(
        RuntimeError, r'.*ATS failed to start with exception:*'
    ):
      cli._IsConsoleSuccessfullyStarted(self._CreateHost(), False)

  @mock.patch.object(time, 'time')
  @mock.patch.object(command_util.DockerContext, 'Run')
  def testCheckConsoleSuccessfullyStarted_withTimeout(
      self, mock_command_result, mock_time
  ):
    self.mock_tf_console_started_patcher.stop()
    mock_command_result.return_value = common.CommandResult(
        return_code=0, stdout='', stderr=''
    )
    mock_time.side_effect = iter([0, cli._MTT_SERVER_WAIT_TIME_SECONDS + 1])
    with self.assertRaisesRegex(
        RuntimeError, r'.*ATS replica failed to start in*'
    ):
      cli._IsConsoleSuccessfullyStarted(self._CreateHost(), False)

  def testStart(self):
    """Test start without service account."""
    args = self.arg_parser.parse_args(['start'])
    cli.Start(
        args,
        self._CreateHost(
            cluster_name='acluster',
            lab_name='alab'))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'LAB_NAME=alab',
            '-e', 'CLUSTER=acluster',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  def testStart_parentHostname(self):
    args = self.arg_parser.parse_args(['start'])
    cli.Start(
        args,
        self._CreateHost(
            hostname='my-custom-host', cluster_name='acluster', lab_name='alab'
        ),
    )

    create_cmd = next(
        (
            cmd
            for cmd in self.unfiltered_runs
            if cmd[:2] == ['docker', 'create']
        ),
        None,
    )
    self.assertIsNotNone(create_cmd, 'docker create command not found')
    self.assertIn('PARENT_HOSTNAME=my-custom-host', create_cmd)
    self.assertIn('LOCAL_HOSTNAME=mtt', create_cmd)

  def testStart_withMaxOrchestrationVirtualDevices(self):
    """Test start with max_orchestration_virtual_devices."""
    args = self.arg_parser.parse_args([
        'start',
        '--max_orchestration_virtual_devices',
        '5',
    ])
    cli.Start(args, self._CreateHost(cluster_name='acluster', lab_name='alab'))

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertIn(
        'MAX_ORCHESTRATION_VIRTUAL_DEVICES=5',
        docker_create_args,
    )
    self.assertIn(
        'CLOUD_ORCHESTRATOR_URL=http://localhost:8080',
        docker_create_args,
    )
    self.assertNotIn('/dev/kvm', docker_create_args)
    self.assertNotIn('net_admin', docker_create_args)

  def testStart_negativeMaxOrchestrationVirtualDevices_raisesActionableError(
      self,
  ):
    """Test start with negative max_orchestration_virtual_devices raises error."""
    args = self.arg_parser.parse_args([
        'start',
        '--max_orchestration_virtual_devices',
        '-1',
    ])
    with self.assertRaises(cli.ActionableError) as ctx:
      cli.Start(
          args, self._CreateHost(cluster_name='acluster', lab_name='alab')
      )
    self.assertIn(
        '--max_orchestration_virtual_devices must be greater than or equal to'
        ' 0.',
        ctx.exception.message,
    )

  def testStart_withMaxOrchestrationVirtualDevices_customUrl(self):
    """Test start with max_orchestration_virtual_devices and custom orchestration_service_url."""
    args = self.arg_parser.parse_args([
        'start',
        '--max_orchestration_virtual_devices',
        '3',
        '--orchestration_service_url',
        'http://my-orch:8080',
    ])
    cli.Start(args, self._CreateHost(cluster_name='acluster', lab_name='alab'))

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertIn(
        'MAX_ORCHESTRATION_VIRTUAL_DEVICES=3',
        docker_create_args,
    )
    self.assertIn(
        'CLOUD_ORCHESTRATOR_URL=http://my-orch:8080',
        docker_create_args,
    )

  def testStart_withMaxLocalVirtualDevices_doesNotSetCloudOrchestratorUrl(self):
    """Test start with max_local_virtual_devices does not set orchestrator url."""
    args = self.arg_parser.parse_args([
        'start',
        '--max_local_virtual_devices',
        '2',
    ])
    with mock.patch.object(os.path, 'exists', return_value=True):
      cli.Start(
          args, self._CreateHost(cluster_name='acluster', lab_name='alab')
      )

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertIn(
        'MAX_LOCAL_VIRTUAL_DEVICES=2',
        docker_create_args,
    )
    cloud_orch_envs = [
        arg
        for arg in docker_create_args
        if arg.startswith('CLOUD_ORCHESTRATOR_URL=')
    ]
    self.assertEmpty(cloud_orch_envs)

  def testStart_disableLabConsoleUI(self):
    """Test start with labconsole disabled."""
    args = self.arg_parser.parse_args(['start', '--no-enable_lab_console_ui'])
    cli.Start(args, self._CreateHost(cluster_name='acluster', lab_name='alab'))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker',
            'create',
            '--name',
            'mtt',
            '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname',
            'mock-host',
            '--network',
            'bridge',
            '-e',
            'OPERATION_MODE=unknown',
            '-e',
            'MTT_CLI_VERSION=dev_version',
            '-e',
            'MTT_CONTROL_SERVER_URL=url',
            '-e',
            'LAB_NAME=alab',
            '-e',
            'CLUSTER=acluster',
            '-e',
            'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e',
            'USER=user',
            '-e',
            'TZ=Etc/UTC',
            '-e',
            'MTT_SERVER_LOG_LEVEL=info',
            '-e',
            'IS_OMNILAB_BASED=true',
            '--mount',
            'type=volume,src=mtt-data,dst=/data',
            '--mount',
            'type=volume,src=mtt-temp,dst=/tmp',
            '--mount',
            'type=bind,src=/local/.android,dst=/root/.android',
            '--mount',
            'type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock',
            '--mount',
            'type=bind,src=/local/.ats_storage,dst=/tmp/.mnt/.ats_storage',
            '-p',
            '127.0.0.1:5037:5037',
            '--cap-add',
            'sys_admin',
            '--device',
            '/dev/fuse',
            '--security-opt',
            'apparmor:unconfined',
            '--security-opt',
            'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod',
        ]),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False,
        ),
    ])

    create_cmd = next(
        (
            cmd
            for cmd in self.unfiltered_runs
            if cmd[:2] == ['docker', 'create']
        ),
        None,
    )
    self.assertIsNotNone(create_cmd, 'docker create command not found')
    self.assertIn('MTT_ENABLE_LAB_CONSOLE_UI=false', create_cmd)

  def testStart_defaultLabConsoleUI(self):
    """Test start with default labconsole enablement."""
    args = self.arg_parser.parse_args(['start'])
    cli.Start(args, self._CreateHost())

    create_cmd = next(
        (
            cmd
            for cmd in self.unfiltered_runs
            if cmd[:2] == ['docker', 'create']
        ),
        None,
    )
    self.assertIsNotNone(create_cmd, 'docker create command not found')
    self.assertIn('MTT_ENABLE_LAB_CONSOLE_UI=true', create_cmd)
    self.assertIn('LABCONSOLE_SERVER_GRPC_PORT=9001', create_cmd)
    self.assertIn('LABCONSOLE_SERVER_REST_PORT=9000', create_cmd)
    self.assertIn('LAB_CONSOLE_PORT=4200', create_cmd)

  def testStart_connectLabconsoleToConfigServer(self):
    """Test start with connect_labconsole_to_config_server."""
    args = self.arg_parser.parse_args([
        'start',
        '--enable_lab_console_ui',
        '--connect_labconsole_to_config_server',
    ])
    cli.Start(args, self._CreateHost(cluster_name='acluster', lab_name='alab'))

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertIn(
        '-e',
        docker_create_args,
    )
    self.assertIn(
        'MTT_CONNECT_LABCONSOLE_TO_CONFIG_SERVER=true',
        docker_create_args,
    )

  def testStart_connectLabserverToConfigServer(self):
    """Test start with connect_labserver_to_config_server."""
    args = self.arg_parser.parse_args([
        'start',
        '--connect_labserver_to_config_server',
    ])
    cli.Start(args, self._CreateHost(cluster_name='acluster', lab_name='alab'))

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertIn(
        '-e',
        docker_create_args,
    )
    self.assertIn(
        'MTT_CONNECT_LABSERVER_TO_CONFIG_SERVER=true',
        docker_create_args,
    )

  def testStart_enableConfigService(self):
    """Test start with enable_config_service."""
    args = self.arg_parser.parse_args([
        'start',
        '--enable_config_service',
        '--config_service_grpc_port=8081',
    ])
    cli.Start(args, self._CreateHost(cluster_name='acluster', lab_name='alab'))

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertIn(
        '-e',
        docker_create_args,
    )
    self.assertIn(
        'MTT_ENABLE_CONFIG_SERVICE=true',
        docker_create_args,
    )
    self.assertIn(
        'MTT_CONFIG_SERVICE_GRPC_PORT=8081',
        docker_create_args,
    )
    self.assertIn(
        '-p',
        docker_create_args,
    )
    self.assertIn(
        '0.0.0.0:8081:8081',
        docker_create_args,
    )

  @mock.patch.dict(
      os.environ, {
          'http_proxy': 'http_proxy',
          'https_proxy': 'https_proxy',
          'ftp_proxy': 'ftp_proxy',
          'no_proxy': 'no_proxy'
      })
  def testStart_withProxySettings(self):
    """Test start with local proxy settings."""
    args = self.arg_parser.parse_args(['start'])
    cli.Start(
        args,
        self._CreateHost(hostname='ahost', cluster_name='acluster'))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'ahost',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'CLUSTER=acluster',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'HTTP_PROXY=http_proxy',
            '-e', 'HTTPS_PROXY=https_proxy',
            '-e', 'FTP_PROXY=ftp_proxy',
            '-e', 'NO_PROXY=127.0.0.1,::1,localhost,ahost,no_proxy',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  @mock.patch.object(cli.command_util.DockerHelper, 'IsContainerRunning')
  def testStart_alreadyRunning(self, mock_is_running):
    """Test start with MTT already running."""
    mock_is_running.return_value = True

    args = self.arg_parser.parse_args(['start'])
    cli.Start(args, self._CreateHost(cluster_name='acluster'))

    # exited early after checking docker and authentication
    self.mock_context.IsLocal.assert_not_called()
    self.mock_context.CopyFile.assert_not_called()
    self.assertEqual(2, self.mock_context.Run.call_count)

  def testStart_localNoAndroid(self):
    """Test start local but no ~/.android."""
    self.mock_exist_files = []
    args = self.arg_parser.parse_args(['start'])
    cli.Start(
        args,
        self._CreateHost(cluster_name='acluster'))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'CLUSTER=acluster',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  def testStart_mountHostAndroidDir(self):
    args = self.arg_parser.parse_args(['start', '--mount_host_android_dir'])
    cli.Start(args, self._CreateHost(cluster_name='acluster'))

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertIn(
        '--mount type=bind,src=/local/.android,dst=/root/.android',
        ' '.join(docker_create_args),
    )

  def testStart_mountHostAndroidDirInHostConfig(self):
    args = self.arg_parser.parse_args(['start'])
    cli.Start(args, self._CreateHost(skip_mount_host_android_dir=False))

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertIn(
        '--mount type=bind,src=/local/.android,dst=/root/.android',
        ' '.join(docker_create_args),
    )

  def testStart_doNotMountHostAndroidDir(self):
    args = self.arg_parser.parse_args(['start', '--no-mount_host_android_dir'])
    cli.Start(args, self._CreateHost(cluster_name='acluster'))

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertNotIn(
        '--mount type=bind,src=/local/.android,dst=/root/.android',
        ' '.join(docker_create_args),
    )

  def testStart_doNotMountHostAndroidDirInHostConfig(self):
    args = self.arg_parser.parse_args(['start'])
    cli.Start(args, self._CreateHost(skip_mount_host_android_dir=True))

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertNotIn(
        '--mount type=bind,src=/local/.android,dst=/root/.android',
        ' '.join(docker_create_args),
    )

  def testStart_omniModeUsageTesting(self):
    """Test start with omni mode usage set to internal_testing."""
    usage = 'internal_testing'
    args = self.arg_parser.parse_args(['start', '--omni_mode_usage', usage])
    cli.Start(args, self._CreateHost(cluster_name='acluster'))

    self.assertEqual(args.omni_mode_usage, usage)

  def testStart_omniModeUsageNone(self):
    """Test start without omni mode usage."""
    args = self.arg_parser.parse_args(['start'])
    cli.Start(args, self._CreateHost(cluster_name='acluster'))

    self.assertIsNone(args.omni_mode_usage)

  def testStart_omniModeUsageAsCommandArgs(self):
    args = self.arg_parser.parse_args(['start', '--omni_mode_usage', 'dda'])
    cli.Start(args, self._CreateHost())

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertIn(
        '-e OMNI_MODE_USAGE=dda',
        ' '.join(docker_create_args),
    )

  def testStart_omniModeUsageInHostConfig(self):
    args = self.arg_parser.parse_args(['start'])
    cli.Start(args, self._CreateHost(omni_mode_usage='public_testing'))

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertIn(
        '-e OMNI_MODE_USAGE=public_testing',
        ' '.join(docker_create_args),
    )

  def testStart_withServiceAccount(self):
    """Test Start function."""
    args = self.arg_parser.parse_args([
        'start', '--service_account_json_key_path', '/path/to/key.json'])
    cli.Start(
        args,
        self._CreateHost(
            cluster_name='acluster',
            service_account_json_key_path='/path/to/key.json'))

    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'inspect', 'gcr.io/android-mtt/mtt:prod',
                   '--format', '{{json .Config.Env}}'],
                  raise_on_failure=False),
        mock.call(
            ['docker', 'volume', 'rm', 'mtt-temp'], raise_on_failure=False),
        mock.call(['mkdir', '-p', '/local/.ats_storage']),
        mock.call(['docker', 'network', 'inspect', 'bridge',
                   '--format={{json .}}'],
                  raise_on_failure=False),

        mock.call(['docker', 'container', 'rm', 'mtt'],
                  raise_on_failure=False),
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'CLUSTER=acluster',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'JSON_KEY_PATH=/tmp/keyfile/key.json',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=volume,src=mtt-key,dst=/tmp/keyfile',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call([
            'docker', 'cp', '-L',
            '/path/to/key.json', 'mtt:/tmp/keyfile/key.json']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  def testStart_onPremise(self):
    args = self.arg_parser.parse_args([
        'start', '--port', '8100', '--adb_server_port', '5137',
        '--operation_mode', 'ON_PREMISE'
    ])
    cli.Start(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=on_premise',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'MTT_CONTROL_SERVER_PORT=8100',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '0.0.0.0:8100:8100',
            '-p', '0.0.0.0:8105:8105',
            '-p', '0.0.0.0:8106:8106',
            '-p', '127.0.0.1:5137:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  def testStart_withHostConfig_onPremise(self):
    args = self.arg_parser.parse_args([
        'start', '--port', '8100', '--adb_server_port', '5137'
    ])
    cli.Start(args, self._CreateHost(operation_mode='ON_PREMISE'))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=on_premise',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'MTT_CONTROL_SERVER_PORT=8100',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '0.0.0.0:8100:8100',
            '-p', '0.0.0.0:8105:8105',
            '-p', '0.0.0.0:8106:8106',
            '-p', '127.0.0.1:5137:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  @mock.patch.object(cli, '_WaitForServer')
  def testStart_standalone(self, wait_for_server):
    wait_for_server.return_value = True

    args = self.arg_parser.parse_args([
        'start', '--port', '8100', '--adb_server_port', '5137'])
    cli.Start(args, self._CreateHost(control_server_url=None))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_PORT=8100',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '0.0.0.0:8100:8100',
            '-p', '0.0.0.0:8105:8105',
            '-p', '0.0.0.0:8106:8106',
            '-p', '0.0.0.0:8108:8108',
            '-p', '127.0.0.1:5137:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch.object(cli, '_WaitForServer')
  def testStart_standaloneFailContainerRunning(
      self, wait_for_server, is_container_running):
    wait_for_server.return_value = False
    is_container_running.side_effect = [False, True]

    args = self.arg_parser.parse_args(['start'])
    with self.assertRaisesRegex(
        RuntimeError, r'.*ATS server failed to start.*'):
      cli.Start(args, self._CreateHost(control_server_url=None))

    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
        mock.call(
            ['docker', 'logs', 'mtt'], raise_on_failure=False),
        mock.call(
            ['docker', 'exec', 'mtt', 'cat', '/data/log/server/current'],
            raise_on_failure=False)
    ])

  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch.object(cli, '_WaitForServer')
  def testStart_standaloneFailContainerDead(
      self, wait_for_server, is_container_running):
    wait_for_server.return_value = False
    is_container_running.side_effect = [False, False]

    args = self.arg_parser.parse_args(['start'])
    with self.assertRaisesRegex(
        RuntimeError, r'.*ATS server failed to start.*'):
      cli.Start(args, self._CreateHost(control_server_url=None))

    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
        mock.call(
            ['docker', 'logs', 'mtt'], raise_on_failure=False),
        mock.call(
            ['docker', 'run', '--rm', '--entrypoint', 'cat',
             '--mount', 'type=volume,src=mtt-data,dst=/data',
             '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
             'gcr.io/android-mtt/mtt:prod', '/data/log/server/current'],
            raise_on_failure=False)
    ])

  def testStart_argsWithContainerNameAndImageName(self):
    """Test Start function."""
    args = self.arg_parser.parse_args(
        ['start', '--name', 'acontainer', '--image_name', 'animage',
         '--tag', 'atag'])
    cli.Start(
        args,
        self._CreateHost(cluster_name='acluster'))

    self.mock_context.Run.assert_has_calls([
        mock.call(
            [
                'docker',
                'inspect',
                'animage:atag',
                '--format',
                '{{json .Config.Env}}',
            ],
            raise_on_failure=False,
        ),
        mock.call(
            ['docker', 'volume', 'rm', 'mtt-temp'], raise_on_failure=False
        ),
        mock.call(['mkdir', '-p', '/local/.ats_storage']),
        mock.call(
            ['docker', 'network', 'inspect', 'bridge', '--format={{json .}}'],
            raise_on_failure=False,
        ),

        mock.call(
            ['docker', 'container', 'rm', 'acontainer'], raise_on_failure=False
        ),
        mock.call([
            'docker',
            'create',
            '--name',
            'acontainer',
            '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname',
            'mock-host',
            '--network',
            'bridge',
            '-e',
            'OPERATION_MODE=unknown',
            '-e',
            'MTT_CLI_VERSION=dev_version',
            '-e',
            'MTT_CONTROL_SERVER_URL=url',
            '-e',
            'CLUSTER=acluster',
            '-e',
            'IMAGE_NAME=animage:atag',
            '-e',
            'USER=user',
            '-e',
            'TZ=Etc/UTC',
            '-e',
            'MTT_SERVER_LOG_LEVEL=info',
            '-e',
            'IS_OMNILAB_BASED=true',
            '--mount',
            'type=volume,src=mtt-data,dst=/data',
            '--mount',
            'type=volume,src=mtt-temp,dst=/tmp',
            '--mount',
            'type=bind,src=/local/.android,dst=/root/.android',
            '--mount',
            'type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock',
            '--mount',
            'type=bind,src=/local/.ats_storage,dst=/tmp/.mnt/.ats_storage',
            '-p',
            '127.0.0.1:5037:5037',
            '--cap-add',
            'sys_admin',
            '--device',
            '/dev/fuse',
            '--security-opt',
            'apparmor:unconfined',
            '--security-opt',
            'seccomp=/tmp/mtt_seccomp.1000.json',
            'animage:atag',
        ]),
        mock.call(['docker', 'start', 'acontainer']),
        mock.call(
            ['docker', 'exec', 'acontainer', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False,
        ),
    ])

  @mock.patch.object(shutil, 'rmtree')
  @mock.patch.object(shutil, 'copy')
  @mock.patch.object(tempfile, 'mkdtemp')
  def testStart_adb(self, mock_temp_dir, mock_copy_file, mock_rm_dir):
    """Test starting with a custom ADB tool."""
    mock_temp_dir.return_value = '/tmp/dir'
    args = self.arg_parser.parse_args(
        ['start', '--custom_adb_path', '/local/adb'])
    cli.Start(
        args,
        self._CreateHost(cluster_name='acluster'))

    # file copied over to temp directory and ultimately cleaned up
    mock_copy_file.assert_called_with('/local/adb', '/tmp/dir/adb')
    mock_rm_dir.assert_called_with('/tmp/dir')

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'CLUSTER=acluster',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call([  # temp directory copied over to container
            'docker',
            'cp', '-L', '/tmp/dir', 'mtt:/tmp/custom_sdk_tools']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  def testStart_withStackdriver(self):
    """Test Start with stackdriver logging enabled."""
    args = self.arg_parser.parse_args([
        'start', '--service_account_json_key_path', '/path/to/key.json'])
    cli.Start(
        args,
        self._CreateHost(
            cluster_name='acluster',
            enable_stackdriver=True,
            service_account_json_key_path='/path/to/key.json'))

    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'inspect', 'gcr.io/android-mtt/mtt:prod',
                   '--format', '{{json .Config.Env}}'],
                  raise_on_failure=False),
        mock.call(
            ['docker', 'volume', 'rm', 'mtt-temp'], raise_on_failure=False),
        mock.call(['mkdir', '-p', '/local/.ats_storage']),
        mock.call(['docker', 'network', 'inspect', 'bridge',
                   '--format={{json .}}'],
                  raise_on_failure=False),

        mock.call(['docker', 'container', 'rm', 'mtt'],
                  raise_on_failure=False),
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'CLUSTER=acluster',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'JSON_KEY_PATH=/tmp/keyfile/key.json',
            '-e', 'ENABLE_STACKDRIVER_LOGGING=1',
            '-e', 'ENABLE_STACKDRIVER_MONITORING=1',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=volume,src=mtt-key,dst=/tmp/keyfile',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call([
            'docker', 'cp', '-L',
            '/path/to/key.json', 'mtt:/tmp/keyfile/key.json']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  def testStart_withTmpfs(self):
    """Test Start with tmpfs."""
    args = self.arg_parser.parse_args(['start'])
    cli.Start(
        args,
        self._CreateHost(
            cluster_name='acluster',
            tmpfs_configs=[
                lab_config.CreateTmpfsConfig('/atmpfs', 1000, '750')]))

    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'inspect', 'gcr.io/android-mtt/mtt:prod',
                   '--format', '{{json .Config.Env}}'],
                  raise_on_failure=False),
        mock.call(
            ['docker', 'volume', 'rm', 'mtt-temp'], raise_on_failure=False),
        mock.call(['mkdir', '-p', '/local/.ats_storage']),
        mock.call(['docker', 'network', 'inspect', 'bridge',
                   '--format={{json .}}'],
                  raise_on_failure=False),

        mock.call(['docker', 'container', 'rm', 'mtt'],
                  raise_on_failure=False),
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'CLUSTER=acluster',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '--mount', 'type=tmpfs,dst=/atmpfs,tmpfs-size=1000,tmpfs-mode=750',
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  def testStart_imageNameAndControlServerUrlInHost(self):
    """Test start with image name and primary url in host."""
    args = self.arg_parser.parse_args(['start'])
    cli.Start(
        args,
        self._CreateHost(
            cluster_name='acluster',
            control_server_url='tfc',
            docker_image='a_docker_image'))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker',
            'create',
            '--name',
            'mtt',
            '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname',
            'mock-host',
            '--network',
            'bridge',
            '-e',
            'OPERATION_MODE=unknown',
            '-e',
            'MTT_CLI_VERSION=dev_version',
            '-e',
            'MTT_CONTROL_SERVER_URL=tfc',
            '-e',
            'CLUSTER=acluster',
            '-e',
            'IMAGE_NAME=a_docker_image',
            '-e',
            'USER=user',
            '-e',
            'TZ=Etc/UTC',
            '-e',
            'MTT_SERVER_LOG_LEVEL=info',
            '-e',
            'IS_OMNILAB_BASED=true',
            '--mount',
            'type=volume,src=mtt-data,dst=/data',
            '--mount',
            'type=volume,src=mtt-temp,dst=/tmp',
            '--mount',
            'type=bind,src=/local/.android,dst=/root/.android',
            '--mount',
            'type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock',
            '--mount',
            'type=bind,src=/local/.ats_storage,dst=/tmp/.mnt/.ats_storage',
            '-p',
            '127.0.0.1:5037:5037',
            '--cap-add',
            'sys_admin',
            '--device',
            '/dev/fuse',
            '--security-opt',
            'apparmor:unconfined',
            '--security-opt',
            'seccomp=/tmp/mtt_seccomp.1000.json',
            'a_docker_image',
        ]),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False,
        ),
    ])

  @mock.patch.object(cli, '_StartMttNode')
  @mock.patch.object(cli, '_StartMttDaemon')
  def testStart_EnableAutoupdate_DaemonAlreadyActive(
      self, start_mttd, start_mtt):
    args = self.arg_parser.parse_args(['start'])
    host = self._CreateHost(
        cluster_name='acluster', hostname='ahost', enable_autoupdate=True)

    cli.Start(args, host)

    start_mtt.assert_not_called()
    start_mttd.assert_called_once_with(args, host)

  @mock.patch.object(cli, '_StartMttNode')
  @mock.patch.object(cli, '_StartMttDaemon')
  def testStart_EnableUiUpdate(
      self, start_mttd, start_mtt):
    args = self.arg_parser.parse_args(['start'])
    host = self._CreateHost(enable_ui_update=True)
    cli.Start(args, host)
    start_mttd.assert_called_once_with(args, host)
    start_mtt.assert_not_called()
    (self.mock_control_server_client.PatchTestHarnessImageToHostMetadata
     .assert_called_with(host.config.hostname, host.config.docker_image))

  def testStart_withLocalVirtualDevice(self):
    """Test start with virtual device enabled."""
    args = self.arg_parser.parse_args(
        ['start', '--max_local_virtual_devices', '1'])
    cli.Start(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'MAX_LOCAL_VIRTUAL_DEVICES=1',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--cap-add', 'net_admin',
            '--device', '/dev/fuse',
            '--device', '/dev/kvm',
            '--device', '/dev/vhost-vsock',
            '--device', '/dev/net/tun',
            '--device', '/dev/vhost-net',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  def testStart_withLocalVirtualDeviceInHostConfig(self):
    """Test start with virtual device configured in host config."""
    args = self.arg_parser.parse_args(['start'])
    cli.Start(args, self._CreateHost(max_local_virtual_devices=5))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'MAX_LOCAL_VIRTUAL_DEVICES=5',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--cap-add', 'net_admin',
            '--device', '/dev/fuse',
            '--device', '/dev/kvm',
            '--device', '/dev/vhost-vsock',
            '--device', '/dev/net/tun',
            '--device', '/dev/vhost-net',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  def testStart_withExtraDockerArgs(self):
    """Test start with extra docker args."""
    args = self.arg_parser.parse_args([
        'start',
        '--extra_docker_args', '"--arg1" value1',
        '--extra_docker_args', '"--arg2"',
        '--extra_docker_args', 'value2',
    ])
    cli.Start(
        args,
        self._CreateHost(
            hostname='ahost', cluster_name='acluster',
            extra_docker_args=['--arg3', 'value3']))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'ahost',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'CLUSTER=acluster',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            '--arg3', 'value3', '--arg1', 'value1', '--arg2', 'value2',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  def testStart_withUseHostNetwork(self):
    """Test start with --use_host_network command argument."""
    args = self.arg_parser.parse_args(['start', '--use_host_network'])
    cli.Start(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--network', 'host',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
    ])

  def testStart_withUseHostNetworkInHostConfig(self):
    """Test start with use_host_network set to true in host config."""
    args = self.arg_parser.parse_args(['start'])
    cli.Start(args, self._CreateHost(use_host_network=True))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--network', 'host',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
    ])

  def testStart_withLocalMounts(self):
    """Test start with additional paths mounted in local file store."""
    args = self.arg_parser.parse_args([
        'start',
        '--mount_local_path', '/path/to/dir',
        '--mount_local_path', '/path/to/dir:remote',
        '--mount_local_path', '/path/to/dir:/absolute',
    ])
    cli.Start(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '--mount', 'type=bind,src=/path/to/dir,dst=/tmp/.mnt/dir',
            '--mount', 'type=bind,src=/path/to/dir,dst=/tmp/.mnt/remote',
            '--mount', 'type=bind,src=/path/to/dir,dst=/tmp/.mnt/absolute',
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  def testStart_withLocalMountsInHostConfig(self):
    args = self.arg_parser.parse_args(['start'])
    cli.Start(args, self._CreateHost(mount_local_paths=['/path/to/mount']))

    docker_create_args = None
    for call in self.mock_context.Run.call_args_list:
      call_args, _ = call
      command_args = call_args[0]
      if command_args[:2] == ['docker', 'create']:
        docker_create_args = command_args
        break

    self.assertIsNotNone(docker_create_args, 'docker create call not found')
    self.assertIn(
        '--mount type=bind,src=/path/to/mount,dst=/tmp/.mnt/mount',
        ' '.join(docker_create_args),
    )

  def testStart_failAdbPortInUse(self):
    """Test start with the adb server port in use."""
    self.mock_socket.bind.side_effect = OSError('unit test')
    args = self.arg_parser.parse_args(['start'])
    with self.assertRaises(cli.ActionableError):
      cli.Start(args, self._CreateHost())

  def testStart_withVirtualDevicesArgs_failDeviceNodesNotExisting(self):
    """Test start without the device nodes required by local virtual devices."""
    self.mock_exist_files = []
    args = self.arg_parser.parse_args(
        ['start', '--max_local_virtual_devices', '1'])
    with self.assertRaises(cli.ActionableError):
      cli.Start(args, self._CreateHost())

  def testStart_withVirtualDevicesConfig_failDeviceNodesNotExisting(self):
    """Test start without the device nodes required by local virtual devices."""
    self.mock_exist_files = []
    args = self.arg_parser.parse_args(['start'])
    with self.assertRaises(cli.ActionableError):
      cli.Start(args, self._CreateHost(max_local_virtual_devices=1))

  @mock.patch.object(shutil, 'which')
  def testStart_withUseHostADB(self, mock_which):
    """Test start with additional paths mounted in local file store."""
    with tempfile.NamedTemporaryFile() as mock_adb:
      args = self.arg_parser.parse_args(['start', '--use_host_adb'])
      mock_which.return_value = mock_adb.name

      cli.Start(args, self._CreateHost())

      self.mock_context.Run.assert_has_calls([
          mock.call([
              'docker', 'create',
              '--name', 'mtt', '-it',
              *_DEFAULT_CREATE_ARGS,
              '--hostname', 'mock-host',
              '--network', 'bridge',
              '-e', 'OPERATION_MODE=unknown',
              '-e', 'MTT_CLI_VERSION=dev_version',
              '-e', 'MTT_CONTROL_SERVER_URL=url',
              '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
              '-e', 'USER=user',
              '-e', 'TZ=Etc/UTC',
              '-e', 'MTT_SERVER_LOG_LEVEL=info',
              '-e', 'MTT_USE_HOST_ADB=1',
              '-e', 'IS_OMNILAB_BASED=true',
              '--mount', 'type=volume,src=mtt-data,dst=/data',
              '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
              '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
              '--mount', ('type=bind,src=/var/run/docker.sock,'
                          'dst=/var/run/docker.sock'),
              '--mount', ('type=bind,src=/local/.ats_storage,'
                          'dst=/tmp/.mnt/.ats_storage'),
              '--cap-add', 'sys_admin',
              '--device', '/dev/fuse',
              '--security-opt', 'apparmor:unconfined',
              '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
              'gcr.io/android-mtt/mtt:prod']),
          mock.call(['docker', 'start', 'mtt']),
          mock.call(
              ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
              raise_on_failure=False),
      ])

  def testStart_WithLocalVirtualDeviceIPv6(self):
    """Test start with virtual device and IPv6 enabled."""
    self.enable_ipv6 = True
    args = self.arg_parser.parse_args(
        ['start', '--max_local_virtual_devices', '1'])
    cli.Start(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'network', 'inspect', 'bridge',
                   '--format={{json .}}'],
                  raise_on_failure=False),

        mock.call(['docker', 'container', 'rm', 'mtt'],
                  raise_on_failure=False),
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'IPV6_BRIDGE_NETWORK=2001:db8::/56',
            '-e', 'MAX_LOCAL_VIRTUAL_DEVICES=1',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--cap-add', 'net_admin',
            '--device', '/dev/fuse',
            '--device', '/dev/kvm',
            '--device', '/dev/vhost-vsock',
            '--device', '/dev/net/tun',
            '--device', '/dev/vhost-net',
            '--sysctl', 'net.ipv6.conf.all.disable_ipv6=0',
            '--sysctl', 'net.ipv6.conf.all.forwarding=1',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])

  def testStart_withControlServerUrl(self):
    """Test start with control_server_url."""
    args = self.arg_parser.parse_args(
        ['start', '--control_server_url', 'new_url'])
    cli.Start(args, self._CreateHost(cluster_name='acluster', lab_name='alab'))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create', '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host', '--network',
            'bridge', '-e', 'OPERATION_MODE=unknown', '-e',
            'MTT_CLI_VERSION=dev_version', '-e',
            'MTT_CONTROL_SERVER_URL=new_url', '-e', 'LAB_NAME=alab', '-e',
            'CLUSTER=acluster', '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user', '-e', 'TZ=Etc/UTC', '-e',
            'MTT_SERVER_LOG_LEVEL=info', '-e', 'IS_OMNILAB_BASED=true',
            '--mount',
            'type=volume,src=mtt-data,dst=/data', '--mount',
            'type=volume,src=mtt-temp,dst=/tmp', '--mount',
            'type=bind,src=/local/.android,dst=/root/.android', '--mount',
            ('type=bind,src=/var/run/docker.sock,'
             'dst=/var/run/docker.sock'), '--mount',
            ('type=bind,src=/local/.ats_storage,'
             'dst=/tmp/.mnt/.ats_storage'), '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod'
        ]),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
                  raise_on_failure=False),
    ])

  def testStart_withControlFileServerUrlUnset(self):
    """Test start with control_file_server_url unset."""
    args = self.arg_parser.parse_args(
        ['start', '--control_server_url', 'http://localhost:9000'])
    cli.Start(args, self._CreateHost(cluster_name='acluster', lab_name='alab'))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create', '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host', '--network',
            'bridge', '-e', 'OPERATION_MODE=unknown', '-e',
            'MTT_CLI_VERSION=dev_version', '-e',
            'MTT_CONTROL_SERVER_URL=http://localhost:9000', '-e',
            'MTT_CONTROL_FILE_SERVER_URL=http://localhost:9006', '-e',
            'LAB_NAME=alab', '-e',
            'CLUSTER=acluster', '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user', '-e', 'TZ=Etc/UTC', '-e',
            'MTT_SERVER_LOG_LEVEL=info', '-e', 'IS_OMNILAB_BASED=true',
            '--mount',
            'type=volume,src=mtt-data,dst=/data', '--mount',
            'type=volume,src=mtt-temp,dst=/tmp', '--mount',
            'type=bind,src=/local/.android,dst=/root/.android', '--mount',
            ('type=bind,src=/var/run/docker.sock,'
             'dst=/var/run/docker.sock'), '--mount',
            ('type=bind,src=/local/.ats_storage,'
             'dst=/tmp/.mnt/.ats_storage'), '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod'
        ]),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
                  raise_on_failure=False),
    ])

  def testStart_withSchemeLessControlServerUrl(self):
    args = self.arg_parser.parse_args(
        ['start', '--control_server_url', 'dialer:8000']
    )
    cli.Start(args, self._CreateHost(cluster_name='acluster', lab_name='alab'))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create', '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host', '--network',
            'bridge', '-e', 'OPERATION_MODE=unknown', '-e',
            'MTT_CLI_VERSION=dev_version', '-e',
            'MTT_CONTROL_SERVER_URL=dialer:8000', '-e',
            'MTT_CONTROL_FILE_SERVER_URL=http://dialer:8006', '-e',
            'LAB_NAME=alab', '-e',
            'CLUSTER=acluster', '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user', '-e', 'TZ=Etc/UTC', '-e',
            'MTT_SERVER_LOG_LEVEL=info', '-e', 'IS_OMNILAB_BASED=true',
            '--mount',
            'type=volume,src=mtt-data,dst=/data', '--mount',
            'type=volume,src=mtt-temp,dst=/tmp', '--mount',
            'type=bind,src=/local/.android,dst=/root/.android', '--mount',
            ('type=bind,src=/var/run/docker.sock,'
             'dst=/var/run/docker.sock'), '--mount',
            ('type=bind,src=/local/.ats_storage,'
             'dst=/tmp/.mnt/.ats_storage'), '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod'
        ]),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
                  raise_on_failure=False),
    ])

  def testStart_withControlFileServerUrl(self):
    """Test start with control_file_server_url."""
    args = self.arg_parser.parse_args(
        ['start', '--control_server_url', 'http://localhost:9000',
         '--control_file_server_url', 'http://localhost:9500'])
    cli.Start(args, self._CreateHost(cluster_name='acluster', lab_name='alab'))

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create', '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host', '--network',
            'bridge', '-e', 'OPERATION_MODE=unknown', '-e',
            'MTT_CLI_VERSION=dev_version', '-e',
            'MTT_CONTROL_SERVER_URL=http://localhost:9000', '-e',
            'MTT_CONTROL_FILE_SERVER_URL=http://localhost:9500', '-e',
            'LAB_NAME=alab', '-e',
            'CLUSTER=acluster', '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user', '-e', 'TZ=Etc/UTC', '-e',
            'MTT_SERVER_LOG_LEVEL=info', '-e', 'IS_OMNILAB_BASED=true',
            '--mount',
            'type=volume,src=mtt-data,dst=/data', '--mount',
            'type=volume,src=mtt-temp,dst=/tmp', '--mount',
            'type=bind,src=/local/.android,dst=/root/.android', '--mount',
            ('type=bind,src=/var/run/docker.sock,'
             'dst=/var/run/docker.sock'), '--mount',
            ('type=bind,src=/local/.ats_storage,'
             'dst=/tmp/.mnt/.ats_storage'), '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod'
        ]),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
                  raise_on_failure=False),
    ])

  @mock.patch('__main__.cli.ssh_util')
  def testStart_withRemoteVirtualDevices(self, mock_ssh_util):
    """Test start with remote_virtual_devices."""
    args = self.arg_parser.parse_args(
        ['start', '--remote_virtual_devices', 'user1@192.0.2.3/2',
         '--remote_ssh_key', '/mock/id_rsa'])
    mock_ssh_context = mock.Mock()
    mock_ssh_util.Context.return_value = mock_ssh_context
    cli.Start(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        mock.call([
            'docker', 'create',
            '--name', 'mtt', '-it',
            *_DEFAULT_CREATE_ARGS,
            '--hostname', 'mock-host',
            '--network', 'bridge',
            '-e', 'OPERATION_MODE=unknown',
            '-e', 'MTT_CLI_VERSION=dev_version',
            '-e', 'MTT_CONTROL_SERVER_URL=url',
            '-e', 'IMAGE_NAME=gcr.io/android-mtt/mtt:prod',
            '-e', 'USER=user',
            '-e', 'TZ=Etc/UTC',
            '-e', 'MTT_SERVER_LOG_LEVEL=info',
            '-e', 'REMOTE_VIRTUAL_DEVICES=user1@192.0.2.3/2',
            '-e', 'IS_OMNILAB_BASED=true',
            '--mount', 'type=volume,src=mtt-data,dst=/data',
            '--mount', 'type=volume,src=mtt-temp,dst=/tmp',
            '--mount', 'type=bind,src=/local/.android,dst=/root/.android',
            '--mount', ('type=bind,src=/var/run/docker.sock,'
                        'dst=/var/run/docker.sock'),
            '--mount', ('type=bind,src=/local/.ats_storage,'
                        'dst=/tmp/.mnt/.ats_storage'),
            '-p', '127.0.0.1:5037:5037',
            '--cap-add', 'sys_admin',
            '--device', '/dev/fuse',
            '--security-opt', 'apparmor:unconfined',
            '--security-opt', 'seccomp=/tmp/mtt_seccomp.1000.json',
            'gcr.io/android-mtt/mtt:prod']),
        mock.call(
            ['docker', 'cp', '-L', '/mock/id_rsa', 'mtt:/tmp/rvd_id_rsa']),
        mock.call(['docker', 'start', 'mtt']),
        mock.call(
            ['docker', 'exec', 'mtt', 'printenv', 'MTT_VERSION'],
            raise_on_failure=False),
    ])
    mock_ssh_util.SshConfig.assert_called_once_with(
        user='user1',
        hostname='192.0.2.3',
        ssh_args=(
            '-o PasswordAuthentication=no '
            '-o StrictHostKeyChecking=no '
            '-o UserKnownHostsFile=/dev/null'
        ),
        ssh_key='/mock/id_rsa',
        use_native_ssh=True,
    )
    mock_ssh_context.run.assert_called_once()

  @mock.patch.object(cli, '_IsDaemonActive')
  @mock.patch.object(cli, '_SetupSystemdScript')
  @mock.patch.object(cli, '_SetupMTTRuntimeIntoLibPath')
  def testStartMttDaemon_AlreadyActive(
      self, setup_permanent_bin, setup_mttd, is_active):
    args = mock.create_autospec(cli.argparse.Namespace)
    host = self._CreateHost(
        cluster_name='acluster', hostname='ahost', enable_autoupdate=True)
    is_active.return_value = True

    cli._StartMttDaemon(args, host)
    setup_mttd.assert_not_called()
    setup_permanent_bin.assert_not_called()

  @mock.patch.object(cli, '_HasSudoAccess')
  @mock.patch.object(cli, '_IsDaemonActive')
  @mock.patch.object(cli, '_SetupSystemdScript')
  @mock.patch.object(cli, '_SetupMTTRuntimeIntoLibPath')
  def testStartMttDaemon_NotYetActive(
      self, setup_permanent_bin, setup_mttd, is_active, has_sudo):
    args = mock.create_autospec(cli.argparse.Namespace)
    host = self._CreateHost(
        cluster_name='acluster', hostname='ahost', enable_autoupdate=True)
    is_active.return_value = False
    has_sudo.return_value = True

    cli._StartMttDaemon(args, host)
    setup_mttd.assert_called_with(args, host)
    setup_permanent_bin.assert_called_with(args, host)
    self.assertEqual(self.mock_context.Run.call_count, 2)
    self.mock_context.Run.assert_has_calls([
        mock.call(['systemctl', 'enable', 'mttd.service']),
        mock.call(['systemctl', 'start', 'mttd.service']),
    ])

  @mock.patch.object(cli, '_IsDaemonActive')
  @mock.patch.object(cli, '_SetupSystemdScript')
  @mock.patch.object(cli, '_SetupMTTRuntimeIntoLibPath')
  def testStartMttDaemonAsUserService_NotYetActive(
      self, setup_permanent_bin, setup_mttd, is_active
  ):
    args = mock.create_autospec(cli.argparse.Namespace)
    host = self._CreateHost(
        cluster_name='acluster',
        hostname='ahost',
        enable_autoupdate=True,
        run_mttd_as_user_service=True,
    )
    is_active.return_value = False

    cli._StartMttDaemon(args, host)
    setup_mttd.assert_called_with(args, host)
    setup_permanent_bin.assert_called_with(args, host)
    self.assertEqual(self.mock_context.Run.call_count, 3)
    self.mock_context.Run.assert_has_calls([
        mock.call(['systemctl', '--user', 'enable', 'mttd-user.service']),
        mock.call(['systemctl', '--user', 'start', 'mttd-user.service']),
        mock.call(['loginctl', 'enable-linger']),
    ])

  @mock.patch.object(cli, '_HasSudoAccess')
  @mock.patch.object(cli, '_IsDaemonActive')
  def testStartMttDaemon_NoSudo(self, is_active, has_sudo):
    args = mock.create_autospec(cli.argparse.Namespace)
    host = self._CreateHost(
        cluster_name='acluster', hostname='ahost', enable_autoupdate=True)
    is_active.return_value = False
    has_sudo.return_value = False

    with self.assertRaises(cli.ActionableError):
      cli._StartMttDaemon(args, host)

  @mock.patch.object(cli, '_IsDaemonActive')
  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch('__main__.cli.os.geteuid')
  def testStop(self, euid, is_running, daemon_active):
    euid.return_value = 123
    is_running.return_value = True
    daemon_active.return_value = False
    self.mock_context.host = 'ahost'
    args = self.arg_parser.parse_args(['stop', '--no-wait'])
    host = self._CreateHost()
    cli.Stop(args, host)

    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'kill', '-s', 'TERM', 'mtt'],
                  timeout=command_util._DOCKER_KILL_CMD_TIMEOUT_SEC),
        mock.call(['docker', 'container', 'wait', 'mtt'],
                  timeout=cli._SHORT_CONTAINER_SHUTDOWN_TIMEOUT_SEC),
        mock.call(['docker', 'inspect', 'mtt'], raise_on_failure=False),
        mock.call(['docker', 'container', 'rm', 'mtt'],
                  raise_on_failure=False),
    ])
    is_running.assert_called_once_with('mtt')
    self.mock_health_client.drain.assert_not_called()
    self.mock_health_client.check.assert_not_called()

  @mock.patch.object(cli, '_IsDaemonActive')
  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch('__main__.cli.os.geteuid')
  def testStop_WithDrain(self, euid, is_running, daemon_active):
    euid.return_value = 123
    is_running.return_value = True
    daemon_active.return_value = False
    self.mock_context.host = 'ahost'
    args = self.arg_parser.parse_args(['stop', '--drain', 'true', '--no-wait'])
    host = self._CreateHost()
    cli.Stop(args, host)

    self.mock_context.Run.assert_has_calls([
        mock.call(
            ['docker', 'kill', '-s', 'TERM', 'mtt'],
            timeout=command_util._DOCKER_KILL_CMD_TIMEOUT_SEC,
        ),
        mock.call(
            ['docker', 'container', 'wait', 'mtt'],
            timeout=cli._SHORT_CONTAINER_SHUTDOWN_TIMEOUT_SEC,
        ),
        mock.call(['docker', 'inspect', 'mtt'], raise_on_failure=False),
        mock.call(['docker', 'container', 'rm', 'mtt'], raise_on_failure=False),
    ])
    is_running.assert_called_once_with('mtt')
    self.mock_health_client.drain.assert_called_once()
    self.mock_health_client.check.assert_called_once()

  @mock.patch.object(cli, '_IsDaemonActive')
  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch('__main__.cli.os.geteuid')
  def testStop_WithDrainInHostConfig(self, euid, is_running, daemon_active):
    euid.return_value = 123
    is_running.return_value = True
    daemon_active.return_value = False
    self.mock_context.host = 'ahost'
    args = self.arg_parser.parse_args(['stop', '--no-wait'])
    host = self._CreateHost(drain=True)
    cli.Stop(args, host)

    self.mock_context.Run.assert_has_calls([
        mock.call(
            ['docker', 'kill', '-s', 'TERM', 'mtt'],
            timeout=command_util._DOCKER_KILL_CMD_TIMEOUT_SEC,
        ),
        mock.call(
            ['docker', 'container', 'wait', 'mtt'],
            timeout=cli._SHORT_CONTAINER_SHUTDOWN_TIMEOUT_SEC,
        ),
        mock.call(['docker', 'inspect', 'mtt'], raise_on_failure=False),
        mock.call(['docker', 'container', 'rm', 'mtt'], raise_on_failure=False),
    ])
    is_running.assert_called_once_with('mtt')
    self.mock_health_client.drain.assert_called_once()
    self.mock_health_client.check.assert_called_once()

  @mock.patch.object(cli, '_IsDaemonActive')
  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  def testStop_notRunning(self, is_running, daemon_active):
    is_running.return_value = False
    daemon_active.return_value = False
    self.mock_context.host = 'ahost'
    args = self.arg_parser.parse_args(['stop'])
    cli.Stop(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'inspect', 'mtt'], raise_on_failure=False),
        mock.call(['docker', 'container', 'rm', 'mtt'],
                  raise_on_failure=False),
    ])
    is_running.assert_called_once_with('mtt')

  @mock.patch.object(cli, '_IsDaemonActive')
  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch('__main__.cli.os.geteuid')
  def testStop_gracefulShutdownWithWaitFlag(
      self, euid, is_running, daemon_active):
    """Test Stop with wait flag set."""
    euid.return_value = 123
    is_running.return_value = True
    daemon_active.return_value = False
    self.mock_context.host = 'ahost'
    args = self.arg_parser.parse_args(['stop', '--wait'])
    cli.Stop(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        mock.call(
            ['docker', 'kill', '-s', 'TSTP', 'mtt'],
            timeout=command_util._DOCKER_KILL_CMD_TIMEOUT_SEC,
        ),
        mock.call(
            ['docker', 'exec', 'mtt', 'bash', '-c', 'mysqladmin shutdown'],
            raise_on_failure=False,
        ),
        mock.call(
            ['docker', 'container', 'wait', 'mtt'],
            timeout=cli._LONG_CONTAINER_SHUTDOWN_TIMEOUT_SEC,
        ),
        mock.call(['docker', 'inspect', 'mtt'], raise_on_failure=False),
        mock.call(['docker', 'container', 'rm', 'mtt'], raise_on_failure=False),
    ])
    is_running.assert_called_once_with('mtt')

  @mock.patch.object(cli, '_IsDaemonActive')
  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch('__main__.cli.os.geteuid')
  def testStop_gracefulShutdownWithConfig(
      self, euid, is_running, daemon_active):
    euid.return_value = 123
    is_running.return_value = True
    daemon_active.return_value = False
    daemon_active.return_value = False
    self.mock_context.host = 'ahost'
    args = self.arg_parser.parse_args(['stop'])
    cli.Stop(args, self._CreateHost(graceful_shutdown=True))

    self.mock_context.Run.assert_has_calls([
        mock.call(
            ['docker', 'kill', '-s', 'TSTP', 'mtt'],
            timeout=command_util._DOCKER_KILL_CMD_TIMEOUT_SEC,
        ),
        mock.call(
            ['docker', 'exec', 'mtt', 'bash', '-c', 'mysqladmin shutdown'],
            raise_on_failure=False,
        ),
        mock.call(
            ['docker', 'container', 'wait', 'mtt'],
            timeout=cli._LONG_CONTAINER_SHUTDOWN_TIMEOUT_SEC,
        ),
        mock.call(['docker', 'inspect', 'mtt'], raise_on_failure=False),
        mock.call(['docker', 'container', 'rm', 'mtt'], raise_on_failure=False),
    ])
    is_running.assert_called_once_with('mtt')

  @mock.patch.object(cli, '_IsDaemonActive', autospec=True, return_value=False)
  @mock.patch.object(
      command_util.DockerHelper, 'IsContainerRunning', autospec=True,
      return_value=True)
  def testStop_omnilabWait_shutsDatabaseDownThenSendsTerm(
      self, unused_is_running, unused_daemon_active):
    """An ATS 2.0 container gets TERM, after its database is shut down.

    Nothing in such a container handles TSTP, which suspends every process.
    The container was then killed at the timeout, so no process shut down: the
    lab server, for one, never tore down its DualConduit session.
    """
    self.mtt_container_env = _OMNILAB_CONTAINER_ENV
    args = self.arg_parser.parse_args(['stop', '--wait'])

    cli.Stop(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        *_OMNILAB_QUIT_CALLS,
        mock.call(['docker', 'container', 'wait', 'mtt'],
                  timeout=cli._LONG_CONTAINER_SHUTDOWN_TIMEOUT_SEC),
        mock.call(['docker', 'inspect', 'mtt'], raise_on_failure=False),
        mock.call(['docker', 'container', 'rm', 'mtt'], raise_on_failure=False),
    ])
    self.assertNotIn(_TSTP_CALL, self.mock_context.Run.mock_calls)

  @mock.patch.object(cli, '_IsDaemonActive', autospec=True, return_value=False)
  @mock.patch.object(
      command_util.DockerHelper, 'IsContainerRunning', autospec=True,
      return_value=True)
  def testStop_omnilabGracefulShutdownConfig_sendsTerm(
      self, unused_is_running, unused_daemon_active):
    """graceful_shutdown in the host config takes the same path as --wait."""
    self.mtt_container_env = _OMNILAB_CONTAINER_ENV
    args = self.arg_parser.parse_args(['stop', '--no-wait'])

    cli.Stop(args, self._CreateHost(graceful_shutdown=True))

    self.mock_context.Run.assert_has_calls(list(_OMNILAB_QUIT_CALLS))
    self.assertNotIn(_TSTP_CALL, self.mock_context.Run.mock_calls)

  @parameterized.named_parameters(
      ('_fails', 1),
      ('_runs_out_of_time', None),
  )
  @mock.patch.object(cli, '_IsDaemonActive', autospec=True, return_value=False)
  @mock.patch.object(
      command_util.DockerHelper, 'IsContainerRunning', autospec=True,
      return_value=True)
  def testStop_omnilabWait_databaseShutdown(
      self, return_code, unused_is_running, unused_daemon_active):
    """A database that does not shut down does not keep the stop from going on.

    The container still gets TERM and is removed, and the failure is logged as
    a warning.
    """
    self.mtt_container_env = _OMNILAB_CONTAINER_ENV
    self.mysql_shutdown_return_code = return_code
    args = self.arg_parser.parse_args(['stop', '--wait'])

    with self.assertLogs(cli.logger, level='WARNING') as logs:
      cli.Stop(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        *_OMNILAB_QUIT_CALLS,
        mock.call(['docker', 'container', 'wait', 'mtt'],
                  timeout=cli._LONG_CONTAINER_SHUTDOWN_TIMEOUT_SEC),
        mock.call(['docker', 'inspect', 'mtt'], raise_on_failure=False),
        mock.call(['docker', 'container', 'rm', 'mtt'], raise_on_failure=False),
    ])
    self.assertTrue(
        any('Failed to shut down the database' in line for line in logs.output),
        'no warning about the database in %s' % logs.output)

  @mock.patch.object(cli, '_IsDaemonActive', autospec=True, return_value=False)
  @mock.patch.object(
      command_util.DockerHelper, 'IsContainerRunning', autospec=True,
      return_value=True)
  @mock.patch.object(cli, '_DetectAndKillDeadContainer', autospec=True)
  def testStop_omnilabWait_inSudoMode(
      self, detect_and_kill, unused_is_running, unused_daemon_active):
    """As root the same commands run; only the wait for the exit differs."""
    self.mock_geteuid.return_value = 0
    self.mtt_container_env = _OMNILAB_CONTAINER_ENV
    args = self.arg_parser.parse_args(['stop', '--wait'])

    cli.Stop(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        *_OMNILAB_QUIT_CALLS,
        mock.call(['docker', 'inspect', 'mtt'], raise_on_failure=False),
        mock.call(['docker', 'container', 'rm', 'mtt'], raise_on_failure=False),
    ])
    self.assertNotIn(_TSTP_CALL, self.mock_context.Run.mock_calls)
    detect_and_kill.assert_called_once_with(
        mock.ANY, mock.ANY, 'mtt', cli._LONG_CONTAINER_SHUTDOWN_TIMEOUT_SEC)

  @mock.patch.object(cli, '_IsDaemonActive', autospec=True, return_value=False)
  @mock.patch.object(
      command_util.DockerHelper, 'IsContainerRunning', autospec=True,
      return_value=True)
  def testStop_omnilabNoWait_isUnchanged(
      self, unused_is_running, unused_daemon_active):
    """--no-wait sends TERM only, as before: no database step."""
    self.mtt_container_env = _OMNILAB_CONTAINER_ENV
    args = self.arg_parser.parse_args(['stop', '--no-wait'])

    cli.Stop(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'kill', '-s', 'TERM', 'mtt'],
                  timeout=command_util._DOCKER_KILL_CMD_TIMEOUT_SEC),
        mock.call(['docker', 'container', 'wait', 'mtt'],
                  timeout=cli._SHORT_CONTAINER_SHUTDOWN_TIMEOUT_SEC),
    ])
    self.assertNotIn(_OMNILAB_QUIT_CALLS[0], self.mock_context.Run.mock_calls)
    self.assertNotIn(_OMNILAB_QUIT_CALLS[1], self.mock_context.Run.mock_calls)

  @mock.patch.object(cli, '_IsDaemonActive', autospec=True, return_value=False)
  @mock.patch.object(
      command_util.DockerHelper, 'IsContainerRunning', autospec=True,
      return_value=True)
  def testStop_ats1Wait_isUnchanged(
      self, unused_is_running, unused_daemon_active):
    """A container that is not ATS 2.0 still gets TSTP: Tradefed handles it."""
    args = self.arg_parser.parse_args(['stop', '--wait'])

    cli.Stop(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        _OMNILAB_QUIT_CALLS[0],
        _TSTP_CALL,
        mock.call(
            ['docker', 'exec', 'mtt', 'bash', '-c', 'mysqladmin shutdown'],
            raise_on_failure=False,
        ),
        mock.call(['docker', 'container', 'wait', 'mtt'],
                  timeout=cli._LONG_CONTAINER_SHUTDOWN_TIMEOUT_SEC),
    ])
    self.assertNotIn(_OMNILAB_QUIT_CALLS[1], self.mock_context.Run.mock_calls)
    self.assertNotIn(_OMNILAB_QUIT_CALLS[2], self.mock_context.Run.mock_calls)

  @parameterized.named_parameters(
      ('_set', ['A=b', 'IS_OMNILAB_BASED=true'], True),
      ('_empty', ['IS_OMNILAB_BASED='], False),
      ('_blank', ['IS_OMNILAB_BASED=  '], False),
      ('_absent', ['A=b', 'NOT_IS_OMNILAB_BASED=true'], False),
      ('_no_environment', None, False),
  )
  def testIsOmnilabContainer(self, docker_env, expected):
    """A container is ATS 2.0 iff it has a value for IS_OMNILAB_BASED."""
    docker_helper = mock.create_autospec(
        command_util.DockerHelper, instance=True)
    docker_helper.GetEnv.return_value = docker_env

    self.assertEqual(expected, cli._IsOmnilabContainer(docker_helper, 'mtt'))

    docker_helper.GetEnv.assert_called_once_with('mtt')
    docker_helper.Exec.assert_not_called()

  @parameterized.named_parameters(
      ('_docker_error', command_util.DockerError('No such object: mtt')),
      ('_invalid_json', ValueError('Expecting value')),
  )
  def testIsOmnilabContainer_environmentNotRead(self, error):
    """A container whose environment cannot be read is stopped as ATS 1.0."""
    docker_helper = mock.create_autospec(
        command_util.DockerHelper, instance=True)
    docker_helper.GetEnv.side_effect = error

    with self.assertLogs(cli.logger, level='WARNING') as logs:
      self.assertFalse(cli._IsOmnilabContainer(docker_helper, 'mtt'))

    self.assertIn('Failed to read the environment', logs.output[0])

  @mock.patch.object(cli, '_IsDaemonActive')
  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch('__main__.cli.os.geteuid')
  def testStop_withShutdownTimeoutConfig(self, euid, is_running, daemon_active):
    """Test Stop with kill mtt with control_server_url in host config."""
    euid.return_value = 123
    is_running.return_value = True
    daemon_active.return_value = False
    self.mock_context.host = 'ahost'
    args = self.arg_parser.parse_args(['stop', '--no-wait'])
    host = self._CreateHost(shutdown_timeout_sec=60)
    cli.Stop(args, host)

    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'kill', '-s', 'TERM', 'mtt'],
                  timeout=command_util._DOCKER_KILL_CMD_TIMEOUT_SEC),
        mock.call(['docker', 'container', 'wait', 'mtt'],
                  timeout=60),
        mock.call(['docker', 'inspect', 'mtt'], raise_on_failure=False),
        mock.call(['docker', 'container', 'rm', 'mtt'],
                  raise_on_failure=False),
    ])
    is_running.assert_called_once_with('mtt')

  @mock.patch.object(cli, '_HasSudoAccess')
  @mock.patch.object(cli, '_StopMttNode')
  @mock.patch.object(cli, '_IsDaemonActive')
  def testStop_DaemonIsClosedIfActive(self, is_active, stop_mtt, has_sudo):
    is_active.return_value = True
    has_sudo.return_value = True
    args = self.arg_parser.parse_args(['stop'])
    host = self._CreateHost(hostname='ahost')

    cli.Stop(args, host)

    stop_mtt.assert_called_with(args, host)
    self.mock_context.Run.assert_has_calls([
        mock.call(['systemctl', 'stop', 'mttd.service']),
        mock.call(['systemctl', 'disable', 'mttd.service']),
    ])

  @mock.patch.object(cli, '_StopMttNode')
  @mock.patch.object(cli, '_IsDaemonActive')
  def testStop_DaemonUserServiceIsClosedIfActive(self, is_active, stop_mtt):
    is_active.return_value = True
    args = self.arg_parser.parse_args(['stop'])
    host = self._CreateHost(hostname='ahost', run_mttd_as_user_service=True)

    cli.Stop(args, host)

    stop_mtt.assert_called_with(args, host)
    self.mock_context.Run.assert_has_calls([
        mock.call(['systemctl', '--user', 'stop', 'mttd-user.service']),
        mock.call(['systemctl', '--user', 'disable', 'mttd-user.service']),
    ])

  @mock.patch.object(cli, '_HasSudoAccess')
  @mock.patch.object(cli, '_IsDaemonActive')
  def testStop_DaemonFailedIfActiveAndNoSudo(
      self, is_active, has_sudo):
    is_active.return_value = True
    has_sudo.return_value = False
    args = self.arg_parser.parse_args(['stop'])
    host = self._CreateHost(hostname='ahost')

    with self.assertRaises(cli.ActionableError):
      cli.Stop(args, host)

  @mock.patch('__main__.cli.os.geteuid')
  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch.object(cli, '_DetectAndKillDeadContainer')
  def testStop_ForceKillInSudoMode(self, detect_and_kill, is_running, euid):
    euid.return_value = 0
    is_running.return_value = True
    self.mock_context.host = 'ahost'
    args = self.arg_parser.parse_args(['stop', '--no-wait'])

    cli.Stop(args, self._CreateHost())

    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'kill', '-s', 'TERM', 'mtt'],
                  timeout=command_util._DOCKER_KILL_CMD_TIMEOUT_SEC),
        mock.call(['docker', 'inspect', 'mtt'], raise_on_failure=False),
        mock.call(['docker', 'container', 'rm', 'mtt'],
                  raise_on_failure=False),
    ])
    detect_and_kill.assert_called_once()

  @mock.patch.object(cli, '_StartMttNode')
  @mock.patch.object(cli, '_StopMttNode')
  @mock.patch.object(cli, '_StartMttDaemon')
  @mock.patch.object(cli, '_StopMttDaemon')
  def testRestart(self, stop_mttd, start_mttd, stop_mtt, start_mtt):
    """Test Restart."""
    args = self.arg_parser.parse_args(['restart'])
    host = self._CreateHost()
    cli.Restart(args, host)
    stop_mttd.assert_called_with(host)
    stop_mtt.assert_called_once_with(args, host)
    start_mttd.assert_not_called()
    start_mtt.assert_called_once_with(args, host)

  @mock.patch.object(cli, '_StartMttNode')
  @mock.patch.object(cli, '_StopMttNode')
  @mock.patch.object(cli, '_StartMttDaemon')
  @mock.patch.object(cli, '_StopMttDaemon')
  def testRestart_EnableAutoupdate(
      self, stop_mttd, start_mttd, stop_mtt, start_mtt):
    """Test Restart."""
    args = self.arg_parser.parse_args(['restart'])
    host = self._CreateHost(enable_autoupdate=True)
    cli.Restart(args, host)
    stop_mttd.assert_called_with(host)
    stop_mtt.assert_called_once_with(args, host)
    start_mtt.assert_not_called()
    start_mttd.assert_called_once_with(args, host)

  @mock.patch.object(cli, '_StartMttNode')
  @mock.patch.object(cli, '_StopMttNode')
  @mock.patch.object(cli, '_StartMttDaemon')
  @mock.patch.object(cli, '_StopMttDaemon')
  def testRestart_EnableAutoupdateInArgs(
      self, stop_mttd, start_mttd, stop_mtt, start_mtt
  ):
    """Test Restart."""
    args = self.arg_parser.parse_args(['restart', '--enable_auto_update'])
    host = self._CreateHost(enable_autoupdate=False)
    cli.Restart(args, host)
    stop_mttd.assert_called_with(host)
    stop_mtt.assert_called_once_with(args, host)
    start_mtt.assert_not_called()
    start_mttd.assert_called_once_with(args, host)

  @mock.patch.object(cli, '_StartMttNode')
  @mock.patch.object(cli, '_StopMttNode')
  @mock.patch.object(cli, '_StartMttDaemon')
  @mock.patch.object(cli, '_StopMttDaemon')
  def testRestart_EnableUiUpdate(
      self, stop_mttd, start_mttd, stop_mtt, start_mtt):
    args = self.arg_parser.parse_args(['restart'])
    host = self._CreateHost(enable_ui_update=True)
    cli.Restart(args, host)
    stop_mttd.assert_called_with(host)
    stop_mtt.assert_called_once_with(args, host)
    start_mtt.assert_not_called()
    start_mttd.assert_called_once_with(args, host)
    (self.mock_control_server_client.PatchTestHarnessImageToHostMetadata
     .assert_called_with(host.config.hostname, host.config.docker_image))

  @mock.patch.object(cli, '_StopMttDaemon')
  @mock.patch.object(cli, '_StartMttNode')
  @mock.patch.object(cli, '_StopMttNode')
  @mock.patch.object(cli, '_PullUpdate')
  def testUpdate(self, pull_update, stop_mtt, start_mtt, stop_mttd):
    """Test Update."""
    pull_update.return_value = True
    args = self.arg_parser.parse_args(['update'])
    host = self._CreateHost()

    cli.Update(args, host)

    stop_mttd.assert_called()
    stop_mtt.assert_called_once_with(args, host)
    start_mtt.assert_called_once_with(args, host)

  @mock.patch.object(cli, '_StopMttDaemon')
  @mock.patch.object(cli, '_StartMttNode')
  @mock.patch.object(cli, '_StopMttNode')
  @mock.patch.object(cli, '_PullUpdate')
  def testUpdate_notUpdate(self, pull_update, stop_mtt, start_mtt, stop_mttd):
    """Test Update but skip."""
    pull_update.return_value = False
    args = self.arg_parser.parse_args(['update'])
    host = self._CreateHost()

    cli.Update(args, host)

    stop_mttd.assert_called()
    self.assertFalse(stop_mtt.called)
    self.assertFalse(start_mtt.called)

  @mock.patch.object(cli, '_UpdateMttNode')
  @mock.patch.object(cli, '_StartMttDaemon')
  @mock.patch.object(cli, '_StopMttDaemon')
  def testUpdate_EnableAutoupdate(self, stop_mttd, start_mttd, update_mtt):
    args = self.arg_parser.parse_args(['update'])
    host = self._CreateHost(enable_autoupdate=True)
    cli.Update(args, host)
    stop_mttd.assert_called_once()
    start_mttd.assert_called_once()
    update_mtt.assert_not_called()

  @mock.patch.object(cli, '_UpdateMttNode')
  @mock.patch.object(cli, '_StartMttDaemon')
  @mock.patch.object(cli, '_StopMttDaemon')
  def testUpdate_EnableAutoupdateInArgs(
      self, stop_mttd, start_mttd, update_mtt
  ):
    args = self.arg_parser.parse_args(['update', '--enable_auto_update'])
    host = self._CreateHost(enable_autoupdate=False)
    cli.Update(args, host)
    stop_mttd.assert_called_once()
    start_mttd.assert_called_once()
    update_mtt.assert_not_called()

  @mock.patch.object(cli, '_UpdateMttNode')
  @mock.patch.object(cli, '_StopMttDaemon')
  def testUpdate_DisableAutoupdate(self, stop_mttd, update_mtt):
    args = self.arg_parser.parse_args(['update'])
    host = self._CreateHost(enable_autoupdate=False)
    cli.Update(args, host)
    stop_mttd.assert_called_once()
    update_mtt.assert_called_once()

  @mock.patch.object(cli, '_UpdateMttNode')
  @mock.patch.object(cli, '_StartMttDaemon')
  @mock.patch.object(cli, '_StopMttDaemon')
  def testUpdate_EnableUiUpdate(
      self, stop_mttd, start_mttd, update_mtt):
    args = self.arg_parser.parse_args(['update'])
    host = self._CreateHost(enable_ui_update=True)
    cli.Update(args, host)
    stop_mttd.assert_called_once()
    start_mttd.assert_called_once()
    update_mtt.assert_not_called()
    (self.mock_control_server_client.PatchTestHarnessImageToHostMetadata
     .assert_called_with(host.config.hostname, host.config.docker_image))

  def testPullUpdate_forceUpdate(self):
    """Test PullUpdate with force_update."""
    args = self.arg_parser.parse_args(['update', '--force_update'])
    host = self._CreateHost()
    self.assertTrue(cli._PullUpdate(args, host))

  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  def testPullUpdate_notRunning(self, is_running):
    """Test PullUpdate when container is not running."""
    is_running.return_value = False
    args = self.arg_parser.parse_args(['update'])
    host = self._CreateHost()
    self.assertTrue(cli._PullUpdate(args, host))
    is_running.assert_called_once_with('mtt')

  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch('__main__.cli.command_util.DockerHelper.GetImageIdForContainer')
  @mock.patch('__main__.cli.command_util.DockerHelper.GetRemoteImageDigest')
  def testPullUpdate_allowedByClusterConcurrencyLimit(
      self, get_remote_image_digest, get_image_id, is_running):
    """Test PullUpdate when container is running, and concurrency allows."""
    is_running.return_value = True
    get_image_id.return_value = 'image_id'
    get_remote_image_digest.side_effect = ['container_image', 'remote_image']
    args = self.arg_parser.parse_args(['update'])
    host = self._CreateHost(
        enable_autoupdate=True, max_concurrent_update_percentage=10)
    host.metadata = {
        cli._TEST_HARNESS_IMAGE_KEY: 'repo/image_1:tag_1',
        cli._ALLOW_TO_UPDATE_KEY: True,
    }
    self.assertTrue(cli._PullUpdate(args, host))
    is_running.assert_called_once_with('mtt')

  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch('__main__.cli.command_util.DockerHelper.GetImageIdForContainer')
  @mock.patch('__main__.cli.command_util.DockerHelper.GetRemoteImageDigest')
  def testPullUpdate_blockedByClusterConcurrencyLimitContainerRunning(
      self, get_remote_image_digest, get_image_id, is_running):
    """Test PullUpdate when container is running, but concurrency blocks."""
    is_running.return_value = True
    get_image_id.return_value = 'image_id'
    get_remote_image_digest.side_effect = ['container_image', 'remote_image']
    args = self.arg_parser.parse_args(['update'])
    host = self._CreateHost(
        enable_ui_update=True, max_concurrent_update_percentage=10)
    host.metadata = {
        cli._TEST_HARNESS_IMAGE_KEY: 'repo/image_1:tag_1',
        cli._ALLOW_TO_UPDATE_KEY: False,
    }
    self.assertFalse(cli._PullUpdate(args, host))
    is_running.assert_called_once_with('mtt')

  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch('__main__.cli.command_util.DockerHelper.GetImageIdForContainer')
  @mock.patch('__main__.cli.command_util.DockerHelper.GetRemoteImageDigest')
  def testPullUpdate_differentImage(
      self, get_remote_image_digest, get_image_id, is_running):
    """Test PullUpdate with different remote image."""
    is_running.return_value = True
    get_image_id.return_value = 'image_id'
    get_remote_image_digest.side_effect = ['container_image', 'remote_image']
    args = self.arg_parser.parse_args(['update'])
    host = self._CreateHost(docker_image='gcr.io/android-mtt/mtt:prod')
    self.assertTrue(cli._PullUpdate(args, host))

    is_running.assert_called_once_with('mtt')
    get_image_id.assert_called_once_with('mtt')
    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'pull', 'gcr.io/android-mtt/mtt:prod'])])
    get_remote_image_digest.assert_has_calls([
        mock.call('image_id'),
        mock.call('gcr.io/android-mtt/mtt:prod'),
    ])

  @mock.patch('__main__.cli.command_util.DockerHelper.IsContainerRunning')
  @mock.patch('__main__.cli.command_util.DockerHelper.GetImageIdForContainer')
  @mock.patch('__main__.cli.command_util.DockerHelper.GetRemoteImageDigest')
  def testPullUpdate_sameImage(
      self, get_remote_image_digest, get_image_id, is_running):
    """Test PullUpdate with the same remote image."""
    is_running.return_value = 'running'
    get_image_id.return_value = 'image_id'
    get_remote_image_digest.return_value = 'remote_image'
    args = self.arg_parser.parse_args(['update'])
    host = self._CreateHost(docker_image='gcr.io/android-mtt/mtt:prod')
    self.assertFalse(cli._PullUpdate(args, host))

    is_running.assert_called_once_with('mtt')
    get_image_id.assert_called_once_with('mtt')
    self.mock_context.Run.assert_has_calls([
        mock.call(['docker', 'pull', 'gcr.io/android-mtt/mtt:prod'])])
    get_remote_image_digest.assert_has_calls([
        mock.call('image_id'),
        mock.call('gcr.io/android-mtt/mtt:prod'),
    ])

  @mock.patch.object(tempfile, 'mkdtemp')
  def testSetupSystemdScript(self, mock_create_temp):
    tmp_folder = os.path.join(self.tmp_root, 'mtt_extracted')
    os.mkdir(tmp_folder)
    mock_create_temp.return_value = tmp_folder
    mtt_path = os.path.join(self.tmp_root, 'mtt')
    unittest_util.CreateZipFile(
        mtt_path,
        [unittest_util.File(
            filename='multitest_transport/mttd.service',
            content='this is a fake mttd systemd script')])

    args = mock.create_autospec(cli.argparse.Namespace)
    args.cli_path = mtt_path
    host = mock.create_autospec(cli.host_util.Host)
    host.name = 'host1'
    host.config.run_mttd_as_user_service = False
    cli._SetupSystemdScript(args, host)
    host.context.CopyFile.assert_called_once_with(
        os.path.join(tmp_folder, cli._ZIPPED_MTTD_FILE),
        cli._MTTD_FILE)
    host.context.Run.assert_has_calls([
        mock.call(['systemctl', 'daemon-reload'])])

  @mock.patch.object(tempfile, 'mkdtemp')
  def testSetupSystemdScriptForUserService(self, mock_create_temp):
    tmp_folder = os.path.join(self.tmp_root, 'mtt_extracted')
    os.mkdir(tmp_folder)
    mock_create_temp.return_value = tmp_folder
    mtt_path = os.path.join(self.tmp_root, 'mtt')
    unittest_util.CreateZipFile(
        mtt_path,
        [
            unittest_util.File(
                filename='multitest_transport/mttd-user.service',
                content='this is a fake mttd-user systemd script',
            )
        ],
    )

    args = mock.create_autospec(cli.argparse.Namespace)
    args.cli_path = mtt_path
    host = mock.create_autospec(cli.host_util.Host)
    host.name = 'host1'
    host.config.run_mttd_as_user_service = True
    cli._SetupSystemdScript(args, host)
    host.context.CopyFile.assert_called_once_with(
        os.path.join(tmp_folder, cli._ZIPPED_MTTD_FILE_USER),
        cli._MTTD_FILE_USER,
    )
    host.context.Run.assert_has_calls(
        [mock.call(['systemctl', '--user', 'daemon-reload'])]
    )

  @mock.patch.object(lab_config.HostConfig, 'Save')
  def testSetupMTTRuntimeIntoPermanentPath(self, mock_save):
    mtt_path = os.path.join(self.tmp_root, 'mtt')
    key_path = os.path.join(self.tmp_root, 'keyfile', 'key.json')
    args = mock.create_autospec(cli.argparse.Namespace)
    args.cli_path = mtt_path
    host = mock.create_autospec(cli.host_util.Host)
    host.config = lab_config.CreateHostConfig(
        service_account_json_key_path=key_path)
    cli._SetupMTTRuntimeIntoLibPath(args, host)
    host.context.assert_has_calls([
        mock.call.CopyFile(mtt_path, cli._MTT_BINARY),
        mock.call.CopyFile(key_path, cli._KEY_FILE),
    ])
    mock_save.assert_called_once_with(cli._HOST_CONFIG)

  @parameterized.named_parameters(
      ('Daemon is active', True, 0, '**/nActive: active (running)\n**', ''),
      ('Daemon is inactive', False, 3, '**/nActive: inactive (dead)\n**', ''),
      ('Daemon is not registered', False, 4, '', '**could not be found.\n'))
  def testIsDaemonActive(self, expect_active, return_code, stdout, stderr):
    host = self._CreateHost()
    host.context.Run.side_effect = [
        common.CommandResult(
            return_code=return_code, stdout=stdout, stderr=stderr)
    ]
    self.assertEqual(expect_active, cli._IsDaemonActive(host))

  def testForceKillMttNode_withoutContainerRunning(self):
    host = self._CreateHost()
    docker_helper = mock.create_autospec(cli.command_util.DockerHelper)
    docker_helper.IsContainerRunning.return_value = False
    cli._ForceKillMttNode(host, docker_helper, 'a_container_name')
    host.context.Run.assert_not_called()
    docker_helper.IsContainerRunning.assert_called_with('a_container_name')

  def testForceKillMttNode_withContainerRunning(self):
    host = self._CreateHost()
    docker_helper = mock.create_autospec(cli.command_util.DockerHelper)
    docker_helper.IsContainerRunning.side_effect = [
        True,
        True,
        False,
    ]
    docker_helper.GetProcessIdForContainer.return_value = 'acontainer_pid'
    host.context.Run.side_effect = [
        common.CommandResult(0, 'a_parent_pid\n', None),
        common.CommandResult(0, None, None),
    ]

    cli._ForceKillMttNode(host, docker_helper, 'a_container_name')

    docker_helper.GetProcessIdForContainer.assert_called_with(
        'a_container_name')
    docker_helper.IsContainerRunning.assert_called_with('a_container_name')
    docker_helper.Wait.assert_called_with(['a_container_name'])
    host.context.Run.assert_has_calls([
        mock.call(['ps', '-o', 'ppid=', '-p', 'acontainer_pid'],
                  raise_on_failure=False),
        mock.call(['kill', '-9', 'a_parent_pid'], raise_on_failure=True),
    ])

  @mock.patch.object(cli, '_ForceKillMttNode')
  @mock.patch('__main__.cli.time')
  def testDetectAndKillDeadContainer_detectedAndKilled(self, mock_time,
                                                       mock_kill):
    docker_helper = mock.create_autospec(cli.command_util.DockerHelper)
    docker_helper.IsContainerDead.side_effect = [False, False, True]
    docker_helper.IsContainerRunning.return_value = True
    mock_time.time.side_effect = [0, 0, 30, 60, 90]
    host = self._CreateHost()
    container_name = 'container_1'

    cli._DetectAndKillDeadContainer(host, docker_helper, container_name, 90)

    mock_kill.assert_called_with(host, docker_helper, container_name)
    self.assertLen(mock_time.sleep.call_args_list, 2)

  @mock.patch.object(cli, '_ForceKillMttNode')
  @mock.patch('__main__.cli.time')
  def testDetectAndKillDeadContainer_timedOut(self, mock_time, mock_kill):
    docker_helper = mock.create_autospec(cli.command_util.DockerHelper)
    docker_helper.IsContainerDead.return_value = False
    docker_helper.IsContainerRunning.return_value = True
    mock_time.time.side_effect = [0, 0, 30, 60, 90]
    host = self._CreateHost()
    container_name = 'container_1'

    cli._DetectAndKillDeadContainer(host, docker_helper, container_name, 90)

    mock_kill.assert_called_with(host, docker_helper, container_name)
    self.assertLen(mock_time.sleep.call_args_list, 3)

  @mock.patch.object(cli, '_ForceKillMttNode')
  @mock.patch('__main__.cli.time')
  def testDetectAndKillDeadContainer_NoLongerRunning(self, mock_time,
                                                     mock_kill):
    docker_helper = mock.create_autospec(cli.command_util.DockerHelper)
    docker_helper.IsContainerDead.side_effect = [False, False, True]
    docker_helper.IsContainerRunning.side_effect = [True, True, False]
    mock_time.time.side_effect = [0, 0, 30, 60, 90]
    host = self._CreateHost()
    container_name = 'container_1'

    cli._DetectAndKillDeadContainer(host, docker_helper, container_name, 90)

    mock_kill.assert_not_called()
    self.assertLen(mock_time.sleep.call_args_list, 2)

  @mock.patch.object(cli, '_UpdateMttNode')
  def testRunDaemonIteration_autoUpdate(self, mtt_update):
    args = self.arg_parser.parse_args(['daemon'])
    host = self._CreateHost(enable_autoupdate=True)
    cli._RunDaemonIteration(args, host)
    mtt_update.assert_called_with(args, host)

  @mock.patch.object(cli, '_UpdateMttNode')
  def testRunDaemonIteration_autoUpdateInCommandLineArg(self, mtt_update):
    args = self.arg_parser.parse_args(['daemon', '--enable_auto_update'])
    host = self._CreateHost(enable_autoupdate=False)
    cli._RunDaemonIteration(args, host)
    mtt_update.assert_called_with(args, host)

  @mock.patch.object(cli, '_UpdateMttNode')
  def testRunDaemonIteration_uiUpdate(self, mtt_update):
    args = self.arg_parser.parse_args(['daemon'])
    host = self._CreateHost(enable_ui_update=True)
    self.mock_control_server_client.GetHostMetadata.return_value = {
        'hostname': host.config.hostname,
        'testHarnessImage': 'gcr.io/android-mtt/mtt:123',
    }
    cli._RunDaemonIteration(args, host)
    mtt_update.assert_called_with(args, host)
    self.assertEqual('gcr.io/android-mtt/mtt:123', host.config.docker_image)

  @mock.patch.object(cli, '_UpdateMttNode')
  def testRunDaemonIteration_uiUpdateNoMetadata(self, mtt_update):
    args = self.arg_parser.parse_args(['daemon'])
    host = self._CreateHost(enable_ui_update=True)
    self.mock_control_server_client.GetHostMetadata.return_value = {
        'hostname': host.config.hostname,
    }
    cli._RunDaemonIteration(args, host)
    mtt_update.assert_called_with(args, host)
    self.assertEqual('gcr.io/android-mtt/mtt:prod', host.config.docker_image)

  @mock.patch.object(cli, '_UpdateMttNode')
  def testRunDaemonIteration_runNothing(self, mtt_update):
    args = self.arg_parser.parse_args(['daemon'])
    host = self._CreateHost()
    cli._RunDaemonIteration(args, host)
    mtt_update.assert_not_called()

  @mock.patch.object(cli, '_UpdateMttNode')
  @mock.patch.object(google_auth_util, 'CreateCredentialFromServiceAccount')
  @mock.patch.object(google_auth_util, 'GetSecret')
  def testRunDaemonIteration_withServiceAccountSecret(
      self, get_secret, create_credential, mtt_update):
    mock_cred = mock.MagicMock()
    create_credential.return_value = mock_cred
    get_secret.return_value = b'{"private_key_id": "id2"}'
    local_key_path = os.path.join(self.tmp_root, 'key.json')
    with open(local_key_path, 'w') as f:
      f.write('{"private_key_id": "id1"}')

    args = self.arg_parser.parse_args(['daemon'])
    host = self._CreateHost(
        secret_project_id='aproject',
        service_account_key_secret_id='asecret',
        service_account_json_key_path=local_key_path)
    cli._RunDaemonIteration(args, host)
    mtt_update.assert_not_called()
    create_credential.assert_called_once_with(
        local_key_path, [google_auth_util.AUTH_SCOPE])
    get_secret.assert_called_once_with(
        'aproject', 'asecret', credentials=mock_cred)
    with open(local_key_path) as f:
      new_key = f.read()
    self.assertEqual('{"private_key_id": "id2"}', new_key)

  @mock.patch.object(google_auth_util, 'CreateCredentialFromServiceAccount')
  @mock.patch.object(google_auth_util, 'GetSecret')
  def testUpdateServiceAccountKeyFile(self, get_secret, create_credential):
    mock_cred = mock.MagicMock()
    create_credential.return_value = mock_cred
    get_secret.return_value = b'{"private_key_id": "id2"}'
    local_key_path = os.path.join(self.tmp_root, 'key.json')
    with open(local_key_path, 'w') as f:
      f.write('{"private_key_id": "id1"}')

    cli._UpdateServiceAccountKeyFile('aproject', 'asecret', local_key_path)
    create_credential.assert_called_once_with(
        local_key_path, [google_auth_util.AUTH_SCOPE])
    get_secret.assert_called_once_with(
        'aproject', 'asecret', credentials=mock_cred)
    with open(local_key_path) as f:
      new_key = f.read()
    self.assertEqual('{"private_key_id": "id2"}', new_key)

  @mock.patch.object(google_auth_util, 'CreateCredentialFromServiceAccount')
  @mock.patch.object(google_auth_util, 'GetSecret')
  def testUpdateServiceAccountKeyFile_localSameAsRemote(
      self, get_secret, create_credential):
    mock_cred = mock.MagicMock()
    create_credential.return_value = mock_cred
    get_secret.return_value = b'{"private_key_id": "id1"}'
    local_key_path = os.path.join(self.tmp_root, 'key.json')
    with open(local_key_path, 'w') as f:
      f.write('{"private_key_id": "id1"}')

    cli._UpdateServiceAccountKeyFile('aproject', 'asecret', local_key_path)
    create_credential.assert_called_once_with(
        local_key_path, [google_auth_util.AUTH_SCOPE])
    get_secret.assert_called_once_with(
        'aproject', 'asecret', credentials=mock_cred)
    with open(local_key_path) as f:
      new_key = f.read()
    self.assertEqual('{"private_key_id": "id1"}', new_key)

  @mock.patch.object(google_auth_util, 'CreateCredentialFromServiceAccount')
  @mock.patch.object(google_auth_util, 'GetSecret')
  def testUpdateServiceAccountKeyFile_exception(
      self, get_secret, create_credential):
    mock_cred = mock.MagicMock()
    create_credential.return_value = mock_cred
    get_secret.side_effect = [Exception('fail to get secret')]
    local_key_path = os.path.join(self.tmp_root, 'key.json')
    with open(local_key_path, 'w') as f:
      f.write('{"private_key_id": "id1"}')

    cli._UpdateServiceAccountKeyFile('aproject', 'asecret', local_key_path)
    create_credential.assert_called_once_with(
        local_key_path, [google_auth_util.AUTH_SCOPE])
    get_secret.assert_called_once_with(
        'aproject', 'asecret', credentials=mock_cred)
    with open(local_key_path) as f:
      new_key = f.read()
    self.assertEqual('{"private_key_id": "id1"}', new_key)

  @mock.patch(
      'multitest_transport.cli.cli.open',
      new_callable=mock.mock_open,
      read_data='America/Los_Angeles',
  )
  def testGetHostTimezone_success(self, mock_open):
    self.assertEqual('America/Los_Angeles', cli._GetHostTimezone())
    mock_open.assert_called_once_with('/etc/timezone')

  @mock.patch('multitest_transport.cli.cli.open')
  def testGetHostTimezone_fileNotFound(self, mock_open):
    mock_open.side_effect = FileNotFoundError()
    self.assertEqual('Etc/UTC', cli._GetHostTimezone())
    mock_open.assert_called_once_with('/etc/timezone')

  @mock.patch('multitest_transport.cli.cli.open')
  def testGetHostTimezone_exception(self, mock_open):
    mock_open.side_effect = Exception('Failed to open file')
    self.assertEqual('Etc/UTC', cli._GetHostTimezone())
    mock_open.assert_called_once_with('/etc/timezone')

  def test_GetWorkerLabGprcServerAddress_withGrpcPort(self):
    docker_helper = mock.MagicMock()
    docker_helper.GetEnv.return_value = [
        'LAB_SERVER_OPTS=--no_op_device_num=5 --grpc_port=50001'
    ]

    self.assertEqual(
        'localhost:50001',
        cli._GetWorkerLabGprcServerAddress('mtt', docker_helper),
    )

  def test_GetWorkerLabGprcServerAddress_withoutGrpcPort(self):
    docker_helper = mock.MagicMock()
    docker_helper.GetEnv.return_value = ['LAB_SERVER_OPTS=--no_op_device_num=5']

    self.assertEqual(
        'localhost:9994',
        cli._GetWorkerLabGprcServerAddress('mtt', docker_helper),
    )

  def test_GetWorkerLabGprcServerAddress_withoutLabServerOpts(self):
    docker_helper = mock.MagicMock()
    docker_helper.GetEnv.return_value = []

    self.assertEqual(
        'localhost:9994',
        cli._GetWorkerLabGprcServerAddress('mtt', docker_helper),
    )

  @parameterized.named_parameters(
      (
          'force_ats_version_1',
          argparse.Namespace(
              force_ats_version=1,
              is_omnilab_based=False,
              operation_mode='UNKNOWN',
          ),
          lab_config.CreateHostConfig(),
          False,
      ),
      (
          'force_ats_version_in_host_config_1',
          argparse.Namespace(
              force_ats_version=None,
              is_omnilab_based=False,
              operation_mode='UNKNOWN',
          ),
          lab_config.CreateHostConfig(force_ats_version=1),
          False,
      ),
      (
          'force_ats_version_2',
          argparse.Namespace(
              force_ats_version=2,
              is_omnilab_based=False,
              operation_mode='UNKNOWN',
          ),
          lab_config.CreateHostConfig(),
          True,
      ),
      (
          'force_ats_version_in_host_config_2',
          argparse.Namespace(
              force_ats_version=None,
              is_omnilab_based=False,
              operation_mode='UNKNOWN',
          ),
          lab_config.CreateHostConfig(force_ats_version=2),
          True,
      ),
      (
          'is_omnilab_based_true',
          argparse.Namespace(
              force_ats_version=None,
              is_omnilab_based=True,
              operation_mode='UNKNOWN',
          ),
          lab_config.CreateHostConfig(),
          True,
      ),
      (
          'is_omnilab_based_false',
          argparse.Namespace(
              force_ats_version=None,
              is_omnilab_based=False,
              operation_mode='UNKNOWN',
          ),
          lab_config.CreateHostConfig(),
          True,
      ),
      (
          'on_premise_mode',
          argparse.Namespace(
              force_ats_version=None,
              is_omnilab_based=False,
              operation_mode='ON_PREMISE',
          ),
          lab_config.CreateHostConfig(),
          False,
      ),
  )
  def test_IsOmnilabBased(self, args, host, expected):
    self.assertEqual(
        expected,
        cli._IsOmnilabBased(args, host, image_build_env='prod', release=52),
    )

  def test_IsOmnilabBased_invalidForceAtsVersionInHostConfig(self):
    args = argparse.Namespace(
        force_ats_version=None,
        is_omnilab_based=False,
        operation_mode='UNKNOWN',
    )
    # Only 1 and 2 are valid values for force_ats_version.
    host_config = lab_config.CreateHostConfig(force_ats_version=3)
    with self.assertRaises(ValueError):
      cli._IsOmnilabBased(args, host_config)

  def test_IsOmnilabBased_devImageDefaultsToAts2(self):
    args = argparse.Namespace(
        force_ats_version=None,
        is_omnilab_based=False,
        operation_mode='UNKNOWN',
    )
    host_config = lab_config.CreateHostConfig()
    self.assertTrue(
        cli._IsOmnilabBased(args, host_config, image_build_env='dev')
    )

  @parameterized.named_parameters(
      ('force_1', 1, False),
      ('force_2', 2, True),
  )
  def test_IsOmnilabBased_devImageRespectsForceAtsVersion(
      self, force_version, expected
  ):
    """Dev images should still respect explicit version overrides."""
    args = argparse.Namespace(
        force_ats_version=force_version,
        is_omnilab_based=False,
        operation_mode='UNKNOWN',
    )
    host_config = lab_config.CreateHostConfig()
    self.assertEqual(
        expected, cli._IsOmnilabBased(args, host_config, image_build_env='dev')
    )

  def test_IsOmnilabBased_devImageRespectsHostConfigForceAtsVersion(self):
    """Dev images should still respect host config version overrides."""
    args = argparse.Namespace(
        force_ats_version=None,
        is_omnilab_based=False,
        operation_mode='UNKNOWN',
    )
    host_config = lab_config.CreateHostConfig(force_ats_version=1)
    self.assertFalse(
        cli._IsOmnilabBased(args, host_config, image_build_env='dev')
    )

  def test_IsOmnilabBased_devImageOnPremiseDefaultsToAts1(self):
    """Dev images in ON_PREMISE mode should still default to ATS 1.0."""
    args = argparse.Namespace(
        force_ats_version=None,
        is_omnilab_based=False,
        operation_mode='ON_PREMISE',
    )
    host_config = lab_config.CreateHostConfig()
    self.assertFalse(
        cli._IsOmnilabBased(args, host_config, image_build_env='dev')
    )

  def test_IsOmnilabBased_prodCompatibleReleaseVersion(self):
    """Prod image with release >= 52 is compatible with ATS 2.0."""
    args = argparse.Namespace(
        force_ats_version=None,
        is_omnilab_based=False,
        operation_mode='UNKNOWN',
    )
    host_config = lab_config.CreateHostConfig()
    self.assertTrue(
        cli._IsOmnilabBased(
            args, host_config, image_build_env='prod', release=52
        )
    )

  def test_IsOmnilabBased_prodIncompatibleReleaseVersionFallback(self):
    """Prod image with release < 52 falls back gracefully to ATS 1.0."""
    args = argparse.Namespace(
        force_ats_version=None,
        is_omnilab_based=False,
        operation_mode='UNKNOWN',
    )
    host_config = lab_config.CreateHostConfig()
    self.assertFalse(
        cli._IsOmnilabBased(
            args, host_config, image_build_env='prod', release=51
        )
    )

  def test_IsOmnilabBased_prodIncompatibleReleaseVersionForcedOverride(self):
    """Forcing ATS 2.0 on incompatible release < 52 bypasses safety checks."""
    args = argparse.Namespace(
        force_ats_version=2,
        is_omnilab_based=False,
        operation_mode='UNKNOWN',
    )
    host_config = lab_config.CreateHostConfig()
    self.assertTrue(
        cli._IsOmnilabBased(
            args, host_config, image_build_env='prod', release=51
        )
    )

  @parameterized.named_parameters(
      ('dev_env', ['MTT_VERSION=dev'], ('dev', None)),
      ('prod_old_format', ['MTT_VERSION=prod_R52.202601.001'], ('prod', 52)),
      ('prod_new_format', ['MTT_VERSION=prod_1.52.003'], ('prod', 52)),
      (
          'prod_old_format_incompatible',
          ['MTT_VERSION=prod_R51.202501.001'],
          ('prod', 51),
      ),
      (
          'prod_new_format_incompatible',
          ['MTT_VERSION=prod_1.51.001'],
          ('prod', 51),
      ),
      ('no_mtt_version', ['OTHER_VAR=value'], ('dev', None)),
      ('dev_no_underscore', ['MTT_VERSION=dev_version'], ('dev', None)),
      (
          'internal_latest_candidate',
          ['MTT_VERSION=internal_latest_20261118.000'],
          ('internal_latest', None),
      ),
      (
          'partner_latest_candidate',
          ['MTT_VERSION=partner_latest_20261118.000'],
          ('partner_latest', None),
      ),
      (
          'internal_candidate',
          ['MTT_VERSION=internal_20261110.000'],
          ('internal', None),
      ),
      (
          'underscore_env_modern_release',
          ['MTT_VERSION=partner_latest_1.52.003'],
          ('partner_latest', 52),
      ),
      (
          'underscore_env_legacy_release',
          ['MTT_VERSION=internal_latest_R52.202601.001'],
          ('internal_latest', 52),
      ),
      (
          'underscore_env_non_numeric_version',
          ['MTT_VERSION=internal_latest_227550af-6c61'],
          ('internal_latest', None),
      ),
      (
          'legacy_underscore_version',
          ['MTT_VERSION=prod_R52_202601_001'],
          ('prod', 52),
      ),
      ('trailing_underscore', ['MTT_VERSION=internal_latest_'], ('dev', None)),
      ('leading_underscore', ['MTT_VERSION=_1.52.003'], ('dev', None)),
      ('whitespace_only_mtt_version', ['MTT_VERSION=   '], ('dev', None)),
  )
  def test_GetImageVersionInfo(self, env_vars, expected):
    docker_helper = mock.MagicMock()
    docker_helper.GetEnv.return_value = env_vars
    self.assertEqual(
        expected, cli._GetImageVersionInfo(docker_helper, 'image_name')
    )

  def test_GetImageVersionInfo_exception(self):
    docker_helper = mock.MagicMock()
    docker_helper.GetEnv.side_effect = Exception('Failed to inspect')
    self.assertEqual(
        ('dev', None), cli._GetImageVersionInfo(docker_helper, 'image_name')
    )

  @mock.patch.object(cli, '_IsConsoleSuccessfullyStarted')
  @mock.patch.object(cli, '_WaitForServer')
  def testStart_ats2CompatibleProdImage(self, mock_wait, mock_started):
    """Verify prod image (>= 1.52) defaults to ATS 2.0."""
    mock_wait.return_value = True
    mock_started.return_value = True
    args = self.arg_parser.parse_args(['start'])

    # Mock GetEnv to return prod_1.52.003 (compatible)
    with mock.patch.object(
        cli.command_util.DockerHelper, 'GetEnv', autospec=True, spec_set=True
    ) as mock_getenv:
      mock_getenv.return_value = ['MTT_VERSION=prod_1.52.003']
      cli.Start(args, self._CreateHost())

      # Since ATS 2.0 is used, IS_OMNILAB_BASED=true env should be set
      docker_create_args = None
      for call in self.mock_context.Run.call_args_list:
        call_args, _ = call
        command_args = call_args[0]
        if command_args[:2] == ['docker', 'create']:
          docker_create_args = command_args
          break
      self.assertIsNotNone(docker_create_args)
      self.assertIn('-e', docker_create_args)
      # Find IS_OMNILAB_BASED=true
      is_omnilab_based_env = False
      for i, arg in enumerate(docker_create_args):
        if (
            arg == '-e'
            and docker_create_args[i + 1] == 'IS_OMNILAB_BASED=true'
        ):
          is_omnilab_based_env = True
          break
      self.assertTrue(
          is_omnilab_based_env,
          'Expected IS_OMNILAB_BASED=true in docker create',
      )

  @mock.patch.object(cli, '_IsConsoleSuccessfullyStarted')
  @mock.patch.object(cli, '_WaitForServer')
  def testStart_ats1ForcedOverrideOnProdImage(self, mock_wait, mock_started):
    """Verify --force_ats_version 1 uses ATS 1.0 on compatible prod image."""
    mock_wait.return_value = True
    mock_started.return_value = True
    args = self.arg_parser.parse_args(['start', '--force_ats_version', '1'])

    with mock.patch.object(
        cli.command_util.DockerHelper, 'GetEnv', autospec=True, spec_set=True
    ) as mock_getenv:
      mock_getenv.return_value = ['MTT_VERSION=prod_1.52.003']
      cli.Start(args, self._CreateHost())

      docker_create_args = None
      for call in self.mock_context.Run.call_args_list:
        call_args, _ = call
        command_args = call_args[0]
        if command_args[:2] == ['docker', 'create']:
          docker_create_args = command_args
          break
      self.assertIsNotNone(docker_create_args)
      for i, arg in enumerate(docker_create_args):
        if arg == '-e' and docker_create_args[i + 1] == 'IS_OMNILAB_BASED=true':
          self.fail(
              'Did not expect IS_OMNILAB_BASED=true when --force_ats_version 1'
              ' is passed'
          )

  @mock.patch.object(cli, '_IsConsoleSuccessfullyStarted')
  @mock.patch.object(cli, '_WaitForServer')
  def testStart_ats2IncompatibleProdImageFallback(
      self, mock_wait, mock_started
  ):
    """Verify incompatible prod image (< 1.52) falls back to ATS 1.0."""
    mock_wait.return_value = True
    mock_started.return_value = True
    args = self.arg_parser.parse_args(['start'])

    # Mock GetEnv to return prod_1.51.001 (incompatible)
    with mock.patch.object(
        cli.command_util.DockerHelper, 'GetEnv', autospec=True, spec_set=True
    ) as mock_getenv:
      mock_getenv.return_value = ['MTT_VERSION=prod_1.51.001']
      cli.Start(args, self._CreateHost())

      # Falls back to 1.0, IS_OMNILAB_BASED=true should NOT be set
      docker_create_args = None
      for call in self.mock_context.Run.call_args_list:
        call_args, _ = call
        command_args = call_args[0]
        if command_args[:2] == ['docker', 'create']:
          docker_create_args = command_args
          break
      self.assertIsNotNone(docker_create_args)
      # Ensure IS_OMNILAB_BASED=true is NOT in the args
      for i, arg in enumerate(docker_create_args):
        if (
            arg == '-e'
            and docker_create_args[i + 1] == 'IS_OMNILAB_BASED=true'
        ):
          self.fail(
              'Did not expect IS_OMNILAB_BASED=true in docker create '
              'for incompatible image'
          )

  @mock.patch.object(cli, '_IsConsoleSuccessfullyStarted')
  @mock.patch.object(cli, '_WaitForServer')
  def testStart_ats2IncompatibleProdImageForcedOverride(
      self, mock_wait, mock_started
  ):
    """Forcing ATS 2.0 on incompatible prod image successfully launches ATS 2.0."""
    mock_wait.return_value = True
    mock_started.return_value = True
    # Explicitly force ATS 2.0
    args = self.arg_parser.parse_args(['start', '--force_ats_version', '2'])

    # Mock GetEnv to return prod_1.51.001 (incompatible)
    with mock.patch.object(
        cli.command_util.DockerHelper, 'GetEnv'
    ) as mock_getenv:
      mock_getenv.return_value = ['MTT_VERSION=prod_1.51.001']
      cli.Start(args, self._CreateHost())

      # Since ATS 2.0 is forced, IS_OMNILAB_BASED=true env should be set
      docker_create_args = None
      for call in self.mock_context.Run.call_args_list:
        call_args, _ = call
        command_args = call_args[0]
        if command_args[:2] == ['docker', 'create']:
          docker_create_args = command_args
          break
      self.assertIsNotNone(docker_create_args)
      self.assertIn('-e', docker_create_args)
      is_omnilab_based_env = False
      for i, arg in enumerate(docker_create_args):
        if arg == '-e' and docker_create_args[i + 1] == 'IS_OMNILAB_BASED=true':
          is_omnilab_based_env = True
          break
      self.assertTrue(
          is_omnilab_based_env,
          'Expected IS_OMNILAB_BASED=true in docker create',
      )

  def testGetTargetNetwork_argsNetworkPriority(self):
    args = argparse.Namespace(network='my_net', use_host_network=False)
    config = mock.MagicMock(network='conf_net', use_host_network=False)
    self.assertEqual('my_net', cli._GetTargetNetwork(args, config, []))

  def testGetTargetNetwork_argsUseHostNetworkPriority(self):
    args = argparse.Namespace(network=None, use_host_network=True)
    config = mock.MagicMock(network='conf_net', use_host_network=False)
    self.assertEqual('host', cli._GetTargetNetwork(args, config, []))

  def testGetTargetNetwork_configNetworkFallback(self):
    args = argparse.Namespace(network=None, use_host_network=False)
    config = mock.MagicMock(network='conf_net', use_host_network=False)
    self.assertEqual('conf_net', cli._GetTargetNetwork(args, config, []))

  def testGetTargetNetwork_configConflictRaises(self):
    args = argparse.Namespace(network=None, use_host_network=False)
    config = mock.MagicMock(network='conf_net', use_host_network=True)
    with self.assertRaises(cli.ActionableError):
      cli._GetTargetNetwork(args, config, [])

  def testGetTargetNetwork_bridgeNetworkFallback(self):
    args = argparse.Namespace(network=None, use_host_network=False)
    config = mock.MagicMock(network=None, use_host_network=False)
    self.assertEqual(
        'bridge',
        cli._GetTargetNetwork(
            args, config, ['MTT_SUPPORT_BRIDGE_NETWORK=true']
        ),
    )

  def testGetTargetNetwork_hostNetworkFallback(self):
    args = argparse.Namespace(network=None, use_host_network=False)
    config = mock.MagicMock(network=None, use_host_network=False)
    self.assertEqual('host', cli._GetTargetNetwork(args, config, []))

  def testCreateSeccompProfile_localDifferentUids(self):
    host = self._CreateHost()
    self.mock_geteuid.return_value = 1001
    path_foo = cli._CreateSeccompProfile(host)
    self.mock_geteuid.return_value = 1002
    path_bar = cli._CreateSeccompProfile(host)
    self.mock_geteuid.return_value = 0
    path_root = cli._CreateSeccompProfile(host)

    self.assertEqual('/tmp/mtt_seccomp.1001.json', path_foo)
    self.assertEqual('/tmp/mtt_seccomp.1002.json', path_bar)
    self.assertEqual('/tmp/mtt_seccomp.0.json', path_root)
    self.assertEqual(
        [
            '/tmp/mtt_seccomp.1001.json',
            '/tmp/mtt_seccomp.1002.json',
            '/tmp/mtt_seccomp.0.json',
        ],
        [call.args[1] for call in self.mock_context.CopyFile.call_args_list],
    )

  def testCreateSeccompProfile_remoteHostUsesContextUser(self):
    host = self._CreateHost()
    self.mock_context.IsLocal.return_value = False
    self.mock_context.user = 'alice'

    path = cli._CreateSeccompProfile(host)

    self.assertEqual('/tmp/mtt_seccomp.alice.json', path)
    self.mock_context.CopyFile.assert_called_once()
    self.assertEqual(
        '/tmp/mtt_seccomp.alice.json',
        self.mock_context.CopyFile.call_args.args[1],
    )


_ALL_START_OPTIONS = (
    ('force_update', True),
    ('name', 'container'),
    ('image_name', 'image'),
    ('tag', 'tag'),
    ('service_account_json_key_path', 'key.json'),
    ('port', 8001),
    ('max_local_virtual_devices', 1),
    ('remote_virtual_devices', 'user1@192.0.2.3/2'),
    ('server_log_level', 'info'),
    ('operation_mode', 'UNKNOWN'),
)
_ALL_STOP_OPTIONS = (
    ('name', 'container'),
    ('wait', True),
)
_ALL_RESTART_OPTIONS = tuple(
    _ALL_START_OPTIONS + _ALL_STOP_OPTIONS)
_ALL_UPDATE_OPTIONS = tuple(
    _ALL_START_OPTIONS + _ALL_STOP_OPTIONS)


class CliParserTest(parameterized.TestCase):
  """Unit tests for cli."""

  def setUp(self):
    super().setUp()
    self.arg_parser = cli.CreateParser()

  def _CreateCommandLine(self, prefix_args, options, suffix_args):
    cmd = prefix_args[:]
    for key, value in options:
      cmd.append('--%s' % key)
      if not isinstance(value, bool):
        cmd.append(value.__str__())
    cmd.extend(suffix_args)
    return cmd

  @parameterized.named_parameters(
      ('start', 'start', cli.Start),
      ('stop', 'stop', cli.Stop),
      ('restart', 'restart', cli.Restart),
      ('update', 'update', cli.Update))
  def testParseArg_defaultOptions(self, cmd, f):
    """Test arg parsing for default options."""
    args = self.arg_parser.parse_args([cmd])
    self.assertEqual(f, args.func)

  @parameterized.named_parameters(
      ('start', 'start', cli.Start, _ALL_START_OPTIONS),
      ('stop', 'stop', cli.Stop, _ALL_STOP_OPTIONS),
      ('restart', 'restart', cli.Restart, _ALL_RESTART_OPTIONS),
      ('update', 'update', cli.Update, _ALL_UPDATE_OPTIONS))
  def testParseArg_AllOptions(self, cmd, f, options):
    """Test arg parsing for default options."""
    cmd = self._CreateCommandLine([cmd], options, ['lab_config.yaml'])
    args = self.arg_parser.parse_args(cmd)
    self.assertEqual(f, args.func)
    for key, value in options:
      self.assertEqual(value, getattr(args, key))
    self.assertEqual('lab_config.yaml', args.lab_config_path)
    self.assertEqual(f, args.func)


if __name__ == '__main__':
  absltest.main()
