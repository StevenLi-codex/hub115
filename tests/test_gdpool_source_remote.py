import json
from pathlib import Path

from tools.gd_pool_agent import WorkerAgent, load_config


import os
import tempfile
import unittest
from unittest.mock import patch


class AgentSourceTest(unittest.TestCase):
    @patch.dict(os.environ, HUB115_GD_AGENT_TOKEN='test')
    def test_separate_source_preserves_its_drive_and_streams(self):
        with tempfile.TemporaryDirectory() as tmp:
            check_config(Path(tmp))


def check_config(tmp_path):
    rc = tmp_path / 'rc.conf'
    rc.write_text('[pool]\ntype = drive\n[friend]\ntype = drive\nteam_drive = original\n')
    cfg = tmp_path / 'agent.json'
    account = dict(drive_id=1, remote='pool', team_drive='dest', rclone_config=str(rc))
    item = dict(target_drive_id=1, rel_path='a.mp4', source=dict(kind='gd', drive_id=1, folder_path='src'), target=dict(folder_path='dst'))
    for remote in ('friend', ''):
        cfg.write_text(json.dumps(dict(hub115_url='http://localhost', accounts=[dict(account, source_remote=remote)])))
        worker = WorkerAgent(load_config(cfg))
        args = worker._materialize_rclone_config(item, str(tmp_path))
        src, dst = Path(args[0]).read_text().split('[hub115_dst]')
        assert args[1:] == ('hub115_src:src/a.mp4', 'hub115_dst:dst/a.mp4')
        assert 'team_drive = dest' in dst
        assert ('team_drive = original' if remote else 'team_drive = dest') in src
        assert ('--drive-server-side-across-configs' in worker._build_command(item, *args)) == (not remote)
