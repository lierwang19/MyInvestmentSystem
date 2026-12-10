#!/usr/bin/env python3
"""Atomically enable/disable accepted local price reads; never restore user data."""
import argparse
import json
import os
from pathlib import Path
import tempfile

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--enabled',choices=('true','false'),required=True)
    parser.add_argument('--current-pb',action='store_true',help='Toggle current PB independently of local daily prices')
    args=parser.parse_args()
    path=ROOT/('config/current_pb.json' if args.current_pb else 'config/tdx_production.json');value=json.loads(path.read_text())
    if value.get('schema_version')!=1:raise ValueError('Unsupported policy schema')
    value['enabled']=args.enabled=='true'
    descriptor,name=tempfile.mkstemp(prefix='.tdx-production-',dir=path.parent)
    try:
        with os.fdopen(descriptor,'w') as stream:
            json.dump(value,stream,ensure_ascii=False,indent=2);stream.write('\n');stream.flush();os.fsync(stream.fileno())
        os.chmod(name,path.stat().st_mode&0o777);os.replace(name,path)
    finally:
        if Path(name).exists():Path(name).unlink()
    print(json.dumps(dict(enabled=value['enabled'],restart_required=False,user_database_restored=False)))


if __name__=='__main__':main()
