#!/usr/bin/env python3
"""Isolated cold-start rehearsal from an already decrypted bundle, never production.

Every writable mount is a newly created copy under --workdir. Containers use
network none, publish no ports, disable restored tasks/workflows, and are removed
in finally. No scheduler, cloud transfer/deletion or live volume is invoked.
The retained workdir contains plaintext recovery data and must stay mode 0700.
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


def command(args, *, source=None, timeout=180):
    p = subprocess.run(args, input=source, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        # Docker stderr and application bodies can contain configuration; expose
        # only structural failure, retaining no secret-bearing process output.
        raise RuntimeError('command failed: %s rc=%s' % (args[0], p.returncode))
    return p.stdout


def disable_automation(db):
    con = sqlite3.connect(db)
    disabled = {}
    try:
        for table in ('tasks', 'workflows', 'sync_tasks', 'plugin_configs', 'sync_plugin_configs', 'workflow_plugin_configs'):
            cols = {r[1] for r in con.execute('PRAGMA table_info(%s)' % table)}
            if 'enabled' in cols:
                disabled[table] = con.execute('UPDATE %s SET enabled=0' % table).rowcount
            if 'notify_enabled' in cols:
                con.execute('UPDATE %s SET notify_enabled=0' % table)
        con.commit()
    finally:
        con.close()
    return disabled


CASX_PROBE = r'''
import datetime,json,time,urllib.request,urllib.parse
from pathlib import Path
base='http://127.0.0.1:5115/api'
for attempt in range(90):
 try:
  with urllib.request.urlopen(base+'/health',timeout=2) as r:
   if r.status==200:break
 except Exception:pass
 time.sleep(1)
else:raise RuntimeError('isolated CASX health timeout')
pw=Path('/drill/auth').read_text().strip()
req=urllib.request.Request(base+'/auth/login',data=urllib.parse.urlencode({'username':'admin','password':pw}).encode(),headers={'Content-Type':'application/x-www-form-urlencoded'})
with urllib.request.urlopen(req,timeout=8) as r:login=json.load(r)
token=login.get('access_token') or (login.get('data') or {}).get('access_token')
if not token:raise RuntimeError('isolated CASX login failed')
def request(path,data=None):
 req=urllib.request.Request(base+path,data=None if data is None else json.dumps(data).encode(),headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
 with urllib.request.urlopen(req,timeout=15) as r:return json.load(r)
submitted=(datetime.datetime.now()-datetime.timedelta(seconds=5)).isoformat()
request('/dl302/strm/generate',{})
for attempt in range(90):
 result=request('/dl302/strm/generate/status')
 state=result.get('data') or result
 # Explicit, fresh completion is required; never infer from HTTP 200.
 status=str(state.get('status') or '').lower()
 queued=str(state.get('queued_at') or state.get('started_at') or state.get('updated_at') or '')
 if queued>=submitted and status in ('completed','success'):break
 if queued>=submitted and status in ('failed','error'):raise RuntimeError('isolated STRM generation failed')
 time.sleep(1)
else:raise RuntimeError('isolated STRM generation timeout')
count=sum(1 for _ in Path('/strm').rglob('*.strm'))
if count<1:raise RuntimeError('isolated CASX generated no STRM')
print(json.dumps({'health_http':200,'admin_login':True,'generated_strm':count}))
'''

PUBLISH_PROBE = r'''
import importlib.util,json,os,sys
from pathlib import Path
sys.path.insert(0,'/drill/scripts')
def load(name):
 spec=importlib.util.spec_from_file_location(name,'/drill/scripts/'+name+'.py')
 m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m
pub=load('ft_strm_publish')
root=Path('/drill/work')
for key in ('STATE_FILE','META_CACHE_FILE','FAST_STATE_FILE','LOG_FILE','PAUSE_PUBLISH_FILE','GATE_ALERT_FILE','LOCK_FILE','REPLAY_TS_FILE'):
 setattr(pub,key,str(root/'_fill'/Path(getattr(pub,key)).name))
pub.PROJ=str(root);pub.RAW_ROOT=str(root/'strm_raw');pub.PUB_ROOT=str(root/'strm');pub.PLIST_FILE=str(root/'placeholder_list.json')
pub.load_strm_allow_prefixes=lambda:[]
pub.send_feishu_notify=lambda *a,**kw:(_ for _ in ()).throw(RuntimeError('notification forbidden in drill'))
(root/'_fill').mkdir(exist_ok=True)
# Remap declarations only in the disposable copy. Preserve every eps/template.
data=json.loads((root/'placeholder_list.json').read_text())
for item in data.get('items',[]):
 d=str(item.get('dir') or '')
 for prefix in (os.path.join(os.environ.get('FT_BASE_DIR', '/opt/cmcc-theater'), 'strm') + '/', '/家庭影院/'):
  if d.startswith(prefix):d=d[len(prefix):];break
 if d.startswith('/') or '..' in Path(d).parts:raise RuntimeError('unexpected declaration path')
 item['dir']=str(root/'strm'/d)
(root/'placeholder_list.json').write_text(json.dumps(data,ensure_ascii=False))
rc=pub.publish(force=True,no_hooks=True,full=True)
if rc:raise RuntimeError('isolated publication failed')
rp=load('ft_placeholder_replay');rp.LOG=str(root/'placeholder.log')
if rp.replay(data.get('items',[])):raise RuntimeError('isolated placeholder replay failed')
# Run publisher again to prove declared future entries survive a second publish.
count_before=sum(1 for _ in (root/'strm').rglob('*.strm'))
if pub.publish(force=True,no_hooks=True,full=True):raise RuntimeError('second publication failed')
count_after=sum(1 for _ in (root/'strm').rglob('*.strm'))
if count_after<count_before:raise RuntimeError('declared placeholders lost')
print(json.dumps({'published_strm':count_after,'placeholder_declarations':len(data.get('items',[])),'placeholders_preserved':True}))
'''

DAV_PROBE = r'''
import base64,json,time,urllib.request,urllib.error,urllib.parse,xml.etree.ElementTree as ET
from pathlib import Path
base='http://127.0.0.1:5244'
for attempt in range(75):
 try:
  with urllib.request.urlopen(base+'/ping',timeout=2) as r:
   if r.status==200:break
 except Exception:pass
 time.sleep(1)
else:raise RuntimeError('isolated WebDAV startup timeout')
try:
 urllib.request.urlopen(urllib.request.Request(base+'/dav/',method='PROPFIND',headers={'Depth':'0'}),timeout=5)
 raise RuntimeError('unauthenticated WebDAV was allowed')
except urllib.error.HTTPError as e:
 if e.code not in (401,403):raise
 anonymous=e.code
credential=Path('/drill/auth').read_text().strip()
headers={'Authorization':'Basic '+base64.b64encode(credential.encode()).decode(),'Depth':'1'}
queue=['/dav/'];seen=set();entries=0;found=None
while queue and len(seen)<100:
 path=queue.pop(0)
 if path in seen:continue
 seen.add(path)
 req=urllib.request.Request(base+path,method='PROPFIND',headers=headers)
 with urllib.request.urlopen(req,timeout=10) as r:
  if r.status!=207:raise RuntimeError('authenticated PROPFIND failed')
  xml=r.read(8*1024*1024)
 tree=ET.fromstring(xml)
 for response in tree.findall('{DAV:}response'):
  href=response.findtext('{DAV:}href') or ''
  href=urllib.parse.urlsplit(href).path
  if href==path:continue
  entries+=1
  if urllib.parse.unquote(href).endswith('.strm'):found=href;break
  if href.endswith('/') and href not in seen:queue.append(href)
 if found:break
if not found:raise RuntimeError('no STRM visible through authenticated WebDAV')
with urllib.request.urlopen(urllib.request.Request(base+found,headers=headers),timeout=8) as r:
 data=r.read(8192)
 if r.status!=200 or not data.strip().startswith(b'https://'):raise RuntimeError('STRM GET content invalid')
print(json.dumps({'anonymous_denied_http':anonymous,'authenticated_propfind_http':207,'strm_get_http':200,'listed_entries':entries}))
'''

STUB_PROBE = r'''
import http.server,json,threading,urllib.request
class Stub(http.server.BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def do_GET(self):
  if self.path=='/dl/fixture.mkv':
   self.send_response(302);self.send_header('Location','/cdn/fixture.mkv');self.end_headers();return
  if self.path!='/cdn/fixture.mkv':self.send_error(404);return
  data=b'\x1a\x45\xdf\xa3'+b'fixture'*9362
  data=data[:65536].ljust(65536,b'\0')
  self.send_response(206);self.send_header('Content-Range','bytes 0-65535/1048576');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
server=http.server.HTTPServer(('127.0.0.1',0),Stub)
threading.Thread(target=server.serve_forever,daemon=True).start()
with urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:%s/dl/fixture.mkv'%server.server_port,headers={'Range':'bytes=0-65535'}),timeout=5) as r:
 data=r.read(65537)
 assert r.status==206 and len(data)==65536 and '/cdn/' in r.url
print(json.dumps({'isolated_stub_redirect_range':True,'bytes':len(data),'real_cloud_playback_verified':False}))
server.shutdown()
'''


def last_json(output):
    for line in reversed(output.splitlines()):
        try:
            value = json.loads(line)
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
    raise RuntimeError('isolated probe returned no structured evidence')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--assets', type=Path, required=True)
    ap.add_argument('--workdir', type=Path, required=True)
    ap.add_argument('--casx-image', required=True)
    ap.add_argument('--webdav-image', required=True)
    ap.add_argument('--allow-legacy-assets', action='store_true')
    args = ap.parse_args()
    for image in (args.casx_image, args.webdav_image):
        if not re.fullmatch(r'[^\s]+@sha256:[0-9a-f]{64}', image):
            ap.error('images must use explicit sha256 digests')
    assets = args.assets.resolve(strict=True)
    work = args.workdir.absolute()
    if work.exists():
        ap.error('workdir must not already exist')
    if work == assets or assets in work.parents:
        ap.error('workdir must be separate from restored assets')
    work.mkdir(parents=True, mode=0o700)
    os.chmod(work, 0o700)
    started, names = time.monotonic(), []
    report = {'started_at': time.time(), 'network': 'none', 'published_ports': [],
              'production_volumes_mounted': False, 'cloud_writes_enabled': False,
              'service_start_verified': False, 'asset_contract_passed': False,
              'real_cloud_playback_verified': False}
    try:
        try:
            checked = ft_restore.validate_tree(assets)
            report.update(asset_contract_passed=True, validator_version=checked['validator_version'])
        except Exception as exc:
            if not args.allow_legacy_assets:
                raise
            report['legacy_limitations'] = {'current_contract_error': str(exc)[:200],
                'missing_required_assets': [p for p in ft_restore.REQUIRED_FILES if not (assets/p).is_file()]}
            for rel, table in ft_restore.DB_CHECKS:
                con = sqlite3.connect('file:%s?mode=ro&immutable=1' % (assets/rel),uri=True)
                try:
                    if con.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                        raise RuntimeError('legacy SQLite integrity failed')
                finally:
                    con.close()
        report['phase'] = 'prepare_copies'
        clone = work/'copy'
        clone.mkdir(mode=0o700)
        shutil.copytree(assets/'casx/data', clone/'data')
        shutil.copytree(assets/'ft-webdav/data', clone/'dav-data')
        shutil.copy2(assets/'casx/placeholder_list.json', clone/'placeholder_list.json')
        for name in ('strm_raw','strm','_fill','nasfile'):
            (clone/name).mkdir()
        shutil.copy2(assets/'casx/strm/.unaired_notice_4k.mp4', clone/'strm/.unaired_notice_4k.mp4')
        report['automation_disabled'] = disable_automation(clone/'data/app.db')
        for image in (args.casx_image,args.webdav_image):
            command(['docker','image','inspect',image],timeout=20)
        stamp = '%s-%s' % (os.getpid(),int(time.time()))
        casx, dav = 'ft-drill-casx-'+stamp,'ft-drill-dav-'+stamp
        common=['--pull','never','--network','none','--restart','no','--cpus','1','--pids-limit','256','-e','TZ=Asia/Shanghai',
                '--security-opt','no-new-privileges:true']
        names.append(casx)
        command(['docker','run','-d','--name',casx,*common,'--memory','768m',
                 '--mount',f'type=bind,source={clone}/data,target=/app/backend/data',
                 '--mount',f'type=bind,source={clone}/strm_raw,target=/strm',
                 '--mount',f'type=bind,source={clone}/strm,target=/strm_pub,readonly',
                 '--mount',f'type=bind,source={assets}/casx/.admin_pw,target=/drill/auth,readonly',args.casx_image])
        report['phase'] = 'casx_start_and_generate'
        report['casx'] = last_json(command(['docker','exec','-i',casx,'python3','-'],source=CASX_PROBE,timeout=210))
        report['phase'] = 'publish_and_preserve_placeholders'
        publisher = 'ft-drill-publish-' + stamp
        names.append(publisher)
        report['publication'] = last_json(command(['docker','run','--rm','--name',publisher,'-i',*common,'--memory','384m',
                 '--entrypoint','python3','--mount',f'type=bind,source={assets}/casx/scripts,target=/drill/scripts,readonly',
                 '--mount',f'type=bind,source={clone},target=/drill/work',args.casx_image,'-'],source=PUBLISH_PROBE,timeout=210))
        report['phase'] = 'webdav_start_authentication_and_read'
        names.append(dav)
        command(['docker','run','-d','--name',dav,*common,'--memory','256m','--user','1000:1001','--cap-drop','ALL',
                 '--mount',f'type=bind,source={clone}/dav-data,target=/opt/openlist/data',
                 '--mount',f'type=bind,source={clone}/strm,target=/data,readonly',args.webdav_image])
        probe = 'ft-drill-davprobe-' + stamp
        names.append(probe)
        report['webdav'] = last_json(command(['docker','run','--rm','--name',probe,'-i','--pull','never','--network','container:'+dav,
                 '--memory','256m','--pids-limit','64','--entrypoint','python3',
                 '--mount',f'type=bind,source={assets}/casx/.webdav_probe_auth,target=/drill/auth,readonly',args.casx_image,'-'],source=DAV_PROBE,timeout=140))
        report['phase'] = 'isolated_302_range_stub'
        report['redirect_stub'] = last_json(command(['docker','exec','-i',casx,'python3','-'],source=STUB_PROBE,timeout=20))
        report['service_start_verified'] = True
        report['phase'] = 'complete'
        return 0
    except Exception as exc:
        report['error'] = '%s: %s' % (type(exc).__name__,str(exc)[:200])
        return 1
    finally:
        cleanup = True
        for name in reversed(names):
            try:
                result = subprocess.run(['docker','rm','-f',name],capture_output=True,text=True,timeout=30)
                if result.returncode and 'No such container' not in result.stderr:
                    cleanup = False
            except Exception:
                cleanup = False
        report.update(containers_removed=cleanup, seconds=round(time.monotonic()-started,1),
                      completed_at=time.time(), restored_plaintext_retained=True)
        path=work/'restore-drill-report.json'
        path.write_text(json.dumps(report,ensure_ascii=False,indent=2))
        path.chmod(0o600)
        print(json.dumps(report,ensure_ascii=False))


if __name__ == '__main__':
    raise SystemExit(main())
