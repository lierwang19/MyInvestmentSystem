"""Start, verify and remove only a newly created isolated preview stack."""
import argparse
import json
from pathlib import Path
import subprocess

ROOT=Path(__file__).resolve().parents[1]
COMPOSE=['docker','compose','-f',str(ROOT/'compose.tdx-preview.yml')]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date',required=True)
    parser.add_argument('--require-ui',action='store_true')
    parser.add_argument('--require-current-pe',action='store_true')
    parser.add_argument('--require-capital-exceptions',action='store_true')
    parser.add_argument('--output',type=Path,default=ROOT/'output/tdx-preview-http-review/report.json')
    args=parser.parse_args()
    if args.require_ui and not (ROOT/'web/frontend/dist-tdx-preview/tdx-preview.html').is_file():
        raise RuntimeError('Build the standalone preview UI before requesting UI verification')
    existing=subprocess.run([*COMPOSE,'ps','--all','-q'],cwd=ROOT,check=True,capture_output=True,text=True)
    if existing.stdout.strip():raise RuntimeError('Preview containers already exist; refusing to replace or stop them')
    try:
        subprocess.run([*COMPOSE,'up','-d','--wait','--wait-timeout','45'],cwd=ROOT,check=True,timeout=70)
        inspected=subprocess.run([*COMPOSE,'ps','-q'],cwd=ROOT,check=True,capture_output=True,text=True)
        identity=inspected.stdout.strip()
        info=json.loads(subprocess.run(['docker','inspect',identity],check=True,capture_output=True,text=True).stdout)[0]
        if not info['HostConfig']['ReadonlyRootfs'] or info['HostConfig']['NetworkMode']!='none' or any(m['RW'] for m in info['Mounts'] if m['Type']=='bind'):
            raise RuntimeError('Preview isolation settings differ from reviewed configuration')
        checked=subprocess.run([*COMPOSE,'exec','-T','local-data-preview','python','scripts/tools/verify_tdx_preview_http.py','--date',args.date,*(['--require-ui'] if args.require_ui else []),*(['--require-current-pe'] if args.require_current_pe else []),*(['--require-capital-exceptions'] if args.require_capital_exceptions else [])],cwd=ROOT,capture_output=True,text=True,timeout=100)
        report=json.loads(checked.stdout)
        report['container_isolation']=dict(root_read_only=True,bind_mounts_read_only=True,network='none',published_ports=info['HostConfig']['PortBindings'])
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2))
        if checked.returncode:raise RuntimeError('HTTP rehearsal failed; inspect saved report')
        print(json.dumps(dict(passed=report['passed'],stocks=len(report['stocks']),output=str(args.output))))
    finally:
        subprocess.run([*COMPOSE,'down'],cwd=ROOT,check=True,timeout=45)


if __name__=='__main__':main()
