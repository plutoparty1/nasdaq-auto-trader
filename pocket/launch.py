"""One production entry point. Verify release bytes before importing trading code."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys


def verify(home):
    config=json.loads((home/'server-settings.json').read_text(encoding='utf-8'))
    release=(home/config['release_dir']).resolve()
    if not release.is_relative_to((home/'releases').resolve()):
        raise RuntimeError('release_outside_release_directory')
    manifest=json.loads((release/'release-manifest.json').read_text(encoding='utf-8'))
    if manifest.get('build_id') != config.get('build_id'):
        raise RuntimeError('configured_build_manifest_mismatch')
    state=(home/'.pocket-state').resolve()
    if not all((home/config[key]).resolve().is_relative_to(state) for key in ('production_dir','original_data')):
        raise RuntimeError('configured_profile_outside_state_directory')
    if type(config.get('port')) is not int or not 1024<=config['port']<=65535:
        raise RuntimeError('configured_port_invalid')
    controls=manifest.get('control_files')
    if not isinstance(controls,dict) or set(controls)!={'launch.py','migrate_state.py','run_production.ps1','watchdog-bootstrap.py'}:
        raise RuntimeError('release_control_inventory_invalid')
    for name,digest in controls.items():
        if hashlib.sha256((home/name).read_bytes()).hexdigest()!=digest:
            raise RuntimeError('release_control_hash_changed:'+name)
    assets=manifest.get('asset_files',{})
    actual_assets={p.relative_to(release).as_posix():p for folder in ('scripts','experiments')
        for p in (release/folder).rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc'}
    if set(actual_assets)!=set(assets):raise RuntimeError('release_asset_inventory_changed')
    for name,digest in assets.items():
        if hashlib.sha256(actual_assets[name].read_bytes()).hexdigest()!=digest:
            raise RuntimeError('release_asset_hash_changed:'+name)
    for name,digest in manifest.get('runtime_files',{}).items():
        target=(home/name).resolve()
        allowed=any(target.is_relative_to((home/folder).resolve()) for folder in ('.runtime-python','.production-venv'))
        if not allowed:raise RuntimeError('runtime_path_outside_reviewed_directory')
        if hashlib.sha256(target.read_bytes()).hexdigest()!=digest:raise RuntimeError('runtime_file_hash_changed:'+name)
    expected=manifest['files']
    actual={p.relative_to(release).as_posix():p for p in (release/'nasdaq_auto_trader').rglob('*')
        if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc'}
    if set(actual)!=set(expected):
        raise RuntimeError('release_file_inventory_changed')
    for name,path in actual.items():
        if hashlib.sha256(path.read_bytes()).hexdigest()!=expected[name]:
            raise RuntimeError('release_file_hash_changed:'+name)
    return config,release,manifest


def main(argv=None):
    parser=argparse.ArgumentParser()
    parser.add_argument('--watch',action='store_true')
    parser.add_argument('--verify',action='store_true')
    args=parser.parse_args(argv)
    home=Path(__file__).resolve().parent
    config,release,manifest=verify(home)
    if args.verify:
        print(json.dumps({'build_id':manifest['build_id'],'verified_files':len(manifest['files']),
                          'release_dir':str(release),'orders_submitted':False},ensure_ascii=False))
        return
    if not ((home/config['production_dir'])/'migration-activated.json').is_file():
        raise RuntimeError('activation_migration_required;run_run_production_ps1')
    os.environ['NASDAQ_APP_HOME']=str(home)
    sys.path.insert(0,str(release));os.chdir(release)
    module='nasdaq_auto_trader.pocket_watchdog' if args.watch else 'nasdaq_auto_trader.web'
    sys.argv=[module] if args.watch else [module,'--production-dir',str((home/config['production_dir']).resolve()),
        '--original-data',str((home/config['original_data']).resolve()),'--port',str(config.get('port',8765))]
    runpy.run_module(module,run_name='__main__')


if __name__=='__main__':main()
