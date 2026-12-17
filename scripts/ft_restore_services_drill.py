#!/usr/bin/env python3
"""Start auxiliary services from disposable, offline recovery copies.

This supplements ft_restore_drill.py. Every service uses network none, no host
ports, immutable local images and only copies under a new mode-0700 workdir.
No production compose, scheduler, cloud account action or notification is run.
Lucky's opaque executable module configurations are withheld from this drill;
their archival validation is separate from the core configuration startup test.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import ft_restore

LUCKY_CORE = frozenset('lucky_' + name + '.lkcf' for name in
                       ('base', 'reverseproxy', 'ipfilter', 'securitygroups'))


def command(args, *, source=None, timeout=120):
    p = subprocess.run(args, input=source, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        # Never persist raw application output or Docker errors containing config.
        raise RuntimeError('%s failed rc=%s' % (args[0], p.returncode))
    return p.stdout


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def immutable_image(value):
    return bool(re.fullmatch(r'(?:[^\s]+@)?sha256:[0-9a-f]{64}', value))


def prepare_lucky(source, destination):
    """Extract a validated inner archive, retaining core LKCF bytes unchanged."""
    ft_restore._validate_lucky(Path(source).read_bytes())
    ft_restore.extract_archive(source, destination)
    conf = destination/'app-conf'
    retained, withheld = {}, []
    for path in list(conf.iterdir()):
        if path.is_file() and path.name in LUCKY_CORE:
            retained[path.name] = digest(path)
        else:
            withheld.append(path.name)
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
    if set(retained) != LUCKY_CORE:
        raise RuntimeError('Lucky core configuration incomplete')
    (destination/'auto-backups').mkdir()
    return {'retained_config_sha256': retained, 'withheld_modules': sorted(withheld),
            'ddns_acme_cron_activated': False, 'full_module_recovery_verified': False}


def prepare_openlist(source, destination):
    shutil.copytree(source, destination)
    con = sqlite3.connect(destination/'data.db')
    try:
        count = con.execute('SELECT COUNT(*) FROM x_storages').fetchone()[0]
        con.execute('UPDATE x_storages SET disabled=1')
        con.execute('INSERT INTO x_storages(mount_path, driver, addition, disabled, status) '
                    'VALUES(?,?,?,?,?)', ('/recovery-fixture', 'Local',
                    json.dumps({'root_folder_path':'/recovery-fixture','show_hidden':True}), 0, ''))
        con.commit()
    finally:
        con.close()
    return {'restored_storages_disabled': count, 'fixture_storage_added': True}


def sqlite_probe_snapshot(source, destination):
    """Include committed WAL pages in a standalone, read-only probe database."""
    source_db = sqlite3.connect('file:'+str(source)+'?mode=ro', uri=True)
    target_db = sqlite3.connect(destination)
    try:
        source_db.backup(target_db)
        target_db.execute('PRAGMA journal_mode=DELETE')
    finally:
        target_db.close()
        source_db.close()
    Path(destination).chmod(0o600)


def run_probe(name, probe_name, probe_image, code, mounts=()):
    # Copies belong to the invoking NAS user. Root with all capabilities dropped
    # cannot read that user's mode-0600 authentication file or database snapshot.
    return last_json(command(['docker','run','--rm','--name',probe_name,'-i','--pull','never',
        '--network','container:'+name,'--user',str(os.getuid())+':'+str(os.getgid()),
        '--memory','192m','--pids-limit','64','--cap-drop','ALL',
        '--security-opt','no-new-privileges:true',
        '--entrypoint','python3',*mounts,probe_image,'-'],source=code,timeout=100))


def pansou_environment(compose):
    """Read only known, nonsecret literal environment values; never expand shell."""
    allowed = {'MAX_CONCURRENCY', 'CACHE_TTL', 'GOMEMLIMIT', 'CHANNELS',
               'ENABLED_PLUGINS', 'MAX_PAGES'}
    result = {}
    for line in Path(compose).read_text().splitlines():
        match = re.fullmatch(r'\s*-\s*([A-Z][A-Z0-9_]*)=(.*?)\s*', line)
        if match and match[1] in allowed:
            value = match[2].strip('"\'')
            if '$' in value or '\x00' in value:
                raise RuntimeError('PanSou drill requires literal environment configuration')
            result[match[1]] = value
    result.update(PANSOU_HOST='127.0.0.1', PANSOU_PORT='8888', DOMAIN='localhost',
                  CACHE_ENABLED='false', CACHE_PATH='/app/data/cache',
                  LOG_PATH='/app/data/logs', HEALTH_CHECK_INTERVAL='3600')
    return result


HTTP_PROBE = r'''
import json,time,urllib.request,urllib.error
base=BASE
for attempt in range(60):
 try:
  with urllib.request.urlopen(base+HEALTH,timeout=2) as r:
   if r.status==200:
    raw=r.read(2097152);break
 except Exception:pass
 time.sleep(1)
else:raise RuntimeError('isolated HTTP health timeout')
print(json.dumps({'health_http':200,'response_nonempty':bool(raw)}))
'''

PANSOU_PROBE = r'''
import json,time,urllib.request
base='http://127.0.0.1'
for attempt in range(60):
 try:
  with urllib.request.urlopen(base+'/api/health',timeout=2) as r:
   if r.status==200:break
 except Exception:pass
 time.sleep(1)
else:raise RuntimeError('PanSou startup timeout')
with urllib.request.urlopen(base+'/',timeout=5) as r:
 page=r.read(1048576)
 if r.status!=200 or b'<html' not in page.lower():raise RuntimeError('PanSou frontend missing')
print(json.dumps({'health_http':200,'frontend_http':200,'frontend_html':True}))
'''

OPENLIST_PROBE = r'''
import json,time,urllib.request,urllib.error
from pathlib import Path
base='http://127.0.0.1:5244'
def request(path,data=None,token=None):
 headers={'Content-Type':'application/json'}
 if token:headers['Authorization']=token
 with urllib.request.urlopen(urllib.request.Request(base+path,data=None if data is None else json.dumps(data).encode(),headers=headers),timeout=10) as r:
  return r.status,json.load(r)
for attempt in range(60):
 try:
  with urllib.request.urlopen(base+'/ping',timeout=2) as r:
   if r.status==200:break
 except Exception:pass
 time.sleep(1)
else:raise RuntimeError('OpenList startup timeout')
_,login=request('/api/auth/login',{'username':'admin','password':Path('/drill/auth').read_text().strip()})
token=(login.get('data') or {}).get('token')
if login.get('code')!=200 or not token:raise RuntimeError('restored OpenList administrator login failed')
_,listed=request('/api/fs/list',{'path':'/recovery-fixture','password':''},token)
if listed.get('code')!=200:raise RuntimeError('restored OpenList local storage failed')
names=[v.get('name') for v in (listed.get('data') or {}).get('content',[])]
if 'recovery-marker.txt' not in names:raise RuntimeError('OpenList fixture not listed')
_,stores=request('/api/admin/storage/list?page=1&per_page=0',token=token)
rows=(stores.get('data') or {}).get('content') or []
if not rows or any(not x.get('disabled') for x in rows if x.get('mount_path')!='/recovery-fixture'):
 raise RuntimeError('restored OpenList cloud storage was enabled')
print(json.dumps({'health_http':200,'restored_admin_login':True,'fixture_listed':True,'cloud_storages_disabled':True,'storage_count':len(rows)}))
'''

def last_json(output):
    for line in reversed(output.splitlines()):
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    raise RuntimeError('probe returned no structured evidence')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--assets', type=Path, required=True)
    ap.add_argument('--workdir', type=Path, required=True)
    for name in ('lucky', 'openlist', 'pansou', 'probe'):
        ap.add_argument('--'+name+'-image', required=True)
    args = ap.parse_args()
    for name in ('lucky', 'openlist', 'pansou', 'probe'):
        if not immutable_image(getattr(args, name+'_image')):
            ap.error('each image requires an explicit immutable sha256 digest or image ID')
    assets, work = args.assets.resolve(strict=True), args.workdir.absolute()
    if work.exists() or work == assets or assets in work.parents:
        ap.error('workdir must be new and separate from assets')
    checked = ft_restore.validate_tree(assets)
    work.mkdir(parents=True, mode=0o700)
    work.chmod(0o700)
    started, names = time.monotonic(), []
    report = {'started_at':time.time(), 'asset_contract_passed':True,
              'validator_version':checked['validator_version'], 'network':'none',
              'asset_manifest_sha256':digest(assets/ft_restore.ASSET_MANIFEST),
              'published_ports':[], 'production_volumes_mounted':False,
              'external_cloud_writes_possible':False, 'notifications_enabled':False,
              'dns_public_ingress_certificate_renewal_verified':False,
              'external_account_reauthorization_verified':False, 'services':{}}
    common = ['--pull','never','--network','none','--restart','no','--cpus','1',
              '--memory','384m','--pids-limit','256','--cap-drop','ALL',
              '--security-opt','no-new-privileges:true','-e','TZ=Asia/Shanghai']
    stamp = '%s-%s' % (os.getpid(), int(time.time()))
    def bind(source, target, readonly=False):
        source = source.resolve()
        if work not in source.parents:
            raise RuntimeError('only isolated workdir copies may be mounted')
        return ['--mount', 'type=bind,source=%s,target=%s%s' %
                (source,target,',readonly' if readonly else '')]
    def start(service, extra):
        name = 'ft-drill-services-'+service+'-'+stamp
        names.append(name)
        image = getattr(args, service+'_image')
        # Match the images' normal unprivileged startup needs. These capabilities
        # apply only inside this container; no host filesystem/socket is mounted.
        capabilities=['--cap-add','CHOWN','--cap-add','DAC_OVERRIDE',
                      '--cap-add','SETGID','--cap-add','SETUID','--cap-add','NET_BIND_SERVICE']
        command(['docker','run','-d','--name',name,*common,*capabilities,*extra,image])
        state = json.loads(command(['docker','inspect',name]))[0]
        if state['HostConfig']['NetworkMode'] != 'none' or state['HostConfig'].get('PortBindings'):
            raise RuntimeError('isolation invariant failed')
        if state['HostConfig']['Privileged'] or any(
                work not in Path(m['Source']).resolve().parents for m in state['Mounts']):
            raise RuntimeError('isolated mounts invariant failed')
        report['services'][service]['image_id'] = state['Image']
        report['services'][service]['image_requested'] = image
        report['services'][service]['isolated_mounts_verified'] = True
        return name
    def probe(name, code, mounts=()):
        probe_name='ft-drill-services-probe-'+stamp+'-'+str(len(names))
        names.append(probe_name)
        return run_probe(name,probe_name,args.probe_image,code,mounts)
    try:
        for key in ('lucky','openlist','pansou','probe'):
            command(['docker','image','inspect',getattr(args,key+'_image')],timeout=20)
        lucky = work/'lucky'
        report['services']['lucky'] = prepare_lucky(assets/'lucky/lucky-conf.tar', lucky)
        report['phase']='lucky_core_start'
        name=start('lucky',bind(lucky/'app-conf','/app/conf')+bind(lucky/'auto-backups','/lucky/auto-backups'))
        # Change only the disposable copy's panel entry; never expose restored safe URL.
        time.sleep(2)
        command(['docker','exec',name,'/app/lucky','-rCancelSafeURL'],timeout=20)
        proxy_port = os.environ.get('FT_PROXY_ADMIN_PORT', '16601')
        code=HTTP_PROBE.replace('BASE',repr(f'http://127.0.0.1:{proxy_port}')).replace('HEALTH',repr('/'))
        report['services']['lucky'].update(probe(name,code),core_configuration_started=True)

        ol=work/'openlist'
        report['services']['openlist']=prepare_openlist(assets/'openlist/data',ol)
        fixture=work/'fixture';fixture.mkdir();(fixture/'recovery-marker.txt').write_text('offline restore fixture\n')
        auth=work/'openlist-auth';shutil.copy2(assets/'openlist/.admin-password',auth)
        report['phase']='openlist_restore_and_authentication'
        name=start('openlist',['--user','0:0',*bind(ol,'/opt/openlist/data'),*bind(fixture,'/recovery-fixture',True)])
        report['services']['openlist'].update(probe(name,OPENLIST_PROBE,bind(auth,'/drill/auth',True)))

        pan=work/'pansou';pan.mkdir();(pan/'data').mkdir()
        binary=pan/'pansou';shutil.copy2(assets/'pansou/.maintenance/panicfix-20261120/pansou',binary);binary.chmod(0o755)
        launcher=pan/'start.sh';shutil.copy2(assets/'pansou/start.sh',launcher);launcher.chmod(0o755)
        env=pansou_environment(assets/'pansou/docker-compose.yml')
        report['services']['pansou']={'restored_binary_sha256':digest(binary),
            'restored_launcher_sha256':digest(launcher),'restored_environment_keys':sorted(env),
            'search_invoked':False,'external_plugin_behavior_verified':False}
        report['phase']='pansou_restored_binary_and_frontend'
        flags=[]
        for key,value in env.items():flags+=['-e',key+'='+value]
        name=start('pansou',[*flags,*bind(pan/'data','/app/data'),*bind(binary,'/app/pansou',True),*bind(launcher,'/app/start.sh',True)])
        report['services']['pansou'].update(probe(name,PANSOU_PROBE))
        command(['docker','exec',name,'/app/healthcheck.sh'],timeout=20)
        report['services']['pansou']['image_healthcheck_passed']=True
        report.update(phase='complete',all_auxiliary_services_started=True)
        return 0
    except Exception as exc:
        report['error']='%s: %s' % (type(exc).__name__,str(exc)[:160])
        return 1
    finally:
        removed=True
        for name in reversed(names):
            p=subprocess.run(['docker','rm','-f',name],capture_output=True,text=True,timeout=30)
            if p.returncode and 'No such container' not in p.stderr:removed=False
        report.update(containers_removed=removed,seconds=round(time.monotonic()-started,1),
                      completed_at=time.time(),restored_plaintext_retained=True)
        path=work/'restore-services-report.json'
        path.write_text(json.dumps(report,ensure_ascii=False,indent=2));path.chmod(0o600)
        print(json.dumps(report,ensure_ascii=False))


if __name__=='__main__':
    raise SystemExit(main())
