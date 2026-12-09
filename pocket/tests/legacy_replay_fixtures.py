"""Portable, credential-free fixtures for historical release replay tests."""
from dataclasses import asdict
import json
from pathlib import Path
from nasdaq_auto_trader.ai_quant_lab.artifact_paths import StrategyArtifactPaths
from nasdaq_auto_trader.ai_quant_lab.config import AIQuantConfig
from nasdaq_auto_trader.config import AppConfig
from nasdaq_auto_trader.config_settings import TradingSettings

FIXTURES=Path(__file__).parent/'fixtures/legacy-release'

def safe_app(path):
    path.mkdir(parents=True,exist_ok=True)
    for name in ('config.safe.json','trading_config.json'):
        (path/name).write_bytes((FIXTURES/name).read_bytes())
    return path

def strategy_paths(path):
    paths=StrategyArtifactPaths.from_root(path)
    paths.spec_dir.mkdir(parents=True,exist_ok=True)
    spec=json.loads((FIXTURES/'strategy-spec.json').read_text(encoding='utf-8'))
    name=spec['strategy_id']+'-'+spec['version']+'.json'
    (paths.spec_dir/name).write_bytes((FIXTURES/'strategy-spec.json').read_bytes())
    return paths

def draft_app(path):
    path.mkdir(parents=True,exist_ok=True)
    config=AppConfig();settings=TradingSettings(integer_quantity_enabled=True)
    for name,value in [('config.operating.json',asdict(config)),('trading_config.json',asdict(settings)),
                       ('fee-review.json',{'confirmed':False})]:
        (path/name).write_text(json.dumps(value),encoding='utf-8')
    root=path/'operating_state/NasdaqAutoTrader/ai_quant_lab';root.mkdir(parents=True)
    (root/'ai_quant_config.json').write_text(json.dumps(AIQuantConfig().to_json_object()),encoding='utf-8')
    return path
