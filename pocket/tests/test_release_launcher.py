from __future__ import annotations
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from launch import verify


class ReleaseLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name);self.release=self.home/'releases/test'
        package=self.release/'nasdaq_auto_trader';package.mkdir(parents=True)
        self.file=package/'__init__.py';self.file.write_text('# reviewed\n')
        self.config={'build_id':'test','release_dir':'releases/test',
            'production_dir':'.pocket-state/test','original_data':'.pocket-state/broker','port':8765}
        manifest={'build_id':'test','files':{'nasdaq_auto_trader/__init__.py':hashlib.sha256(self.file.read_bytes()).hexdigest()}}
        manifest['control_files']={}
        for name in ('launch.py','migrate_state.py','run_production.ps1','watchdog-bootstrap.py'):
            path=self.home/name;path.write_text('# reviewed helper\n')
            manifest['control_files'][name]=hashlib.sha256(path.read_bytes()).hexdigest()
        (self.release/'release-manifest.json').write_text(json.dumps(manifest))
        self.save()
    def save(self):(self.home/'server-settings.json').write_text(json.dumps(self.config))
    def test_exact_reviewed_release_passes_without_starting_any_server(self):
        self.assertEqual(verify(self.home)[1],self.release)
    def test_modified_source_refused(self):
        self.file.write_text('# changed\n')
        with self.assertRaisesRegex(RuntimeError,'hash_changed'):verify(self.home)
    def test_injected_file_refused(self):
        self.file.with_name('new.py').write_text('# injected\n')
        with self.assertRaisesRegex(RuntimeError,'inventory_changed'):verify(self.home)
    def test_config_cannot_mislabel_release(self):
        self.config['build_id']='other';self.save()
        with self.assertRaisesRegex(RuntimeError,'manifest_mismatch'):verify(self.home)
    def test_profiles_must_remain_in_state_directory(self):
        self.config['production_dir']='../outside';self.save()
        with self.assertRaisesRegex(RuntimeError,'outside_state'):verify(self.home)
    def test_release_directory_cannot_escape(self):
        self.config['release_dir']='../outside';self.save()
        with self.assertRaisesRegex(RuntimeError,'outside_release'):verify(self.home)
    def test_port_must_be_valid_integer(self):
        for port in (True,'8765',80,65536):
            self.config['port']=port;self.save()
            with self.assertRaisesRegex(RuntimeError,'port_invalid'):verify(self.home)
    def test_modified_migration_or_launch_helper_is_refused(self):
        (self.home/'migrate_state.py').write_text('# changed helper\n')
        with self.assertRaisesRegex(RuntimeError,'control_hash_changed'):verify(self.home)
    def test_missing_control_inventory_is_refused(self):
        path=self.release/'release-manifest.json'
        manifest=json.loads(path.read_text());manifest.pop('control_files')
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(RuntimeError,'control_inventory_invalid'):verify(self.home)

    def test_research_assets_are_verified_and_missing_inventory_rejected(self):
        folder=self.release/'experiments';folder.mkdir()
        asset=folder/'settings.json';asset.write_text('{}')
        with self.assertRaisesRegex(RuntimeError,'asset_inventory_changed'):verify(self.home)
        manifest=self.release/'release-manifest.json';value=json.loads(manifest.read_text())
        value['asset_files']={'experiments/settings.json':hashlib.sha256(asset.read_bytes()).hexdigest()}
        manifest.write_text(json.dumps(value));verify(self.home)
        asset.write_text('{"changed":true}')
        with self.assertRaisesRegex(RuntimeError,'asset_hash_changed'):verify(self.home)

    def test_runtime_binary_change_and_external_path_rejected(self):
        folder=self.home/'.runtime-python';folder.mkdir();binary=folder/'python.exe';binary.write_bytes(b'test-runtime')
        manifest=self.release/'release-manifest.json';value=json.loads(manifest.read_text())
        value['runtime_files']={'.runtime-python/python.exe':hashlib.sha256(binary.read_bytes()).hexdigest()}
        manifest.write_text(json.dumps(value));verify(self.home)
        binary.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError,'runtime_file_hash_changed'):verify(self.home)
        value['runtime_files']={'../outside':'digest'};manifest.write_text(json.dumps(value))
        with self.assertRaisesRegex(RuntimeError,'runtime_path_outside'):verify(self.home)


if __name__=='__main__':unittest.main()
