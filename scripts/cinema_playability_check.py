#!/usr/bin/env python3
"""只读《映证》可播性探针；默认不写媒体，仅写显式指定的 JSON 报告。"""
from __future__ import annotations
import hashlib
import argparse, json, os, re, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.parse import urlsplit, unquote
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler
from urllib.error import HTTPError, URLError

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl): return None

def safe_ref(value):
    # Never persist URL paths, queries, credentials, or user-controlled error text.
    import hashlib
    return 'sha256:' + hashlib.sha256(str(value).encode()).hexdigest()

PCT = re.compile(r'%(?![0-9A-Fa-f]{2})')
MEDIA = {'video/mp4','video/x-matroska','video/webm','audio/mpeg','application/octet-stream'}

def atomic_json(path, value):
    p=Path(path)
    if p.suffix.lower()!='.json' or p.is_symlink(): raise ValueError('report must be a non-symlink JSON file')
    p.parent.mkdir(parents=True, exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix=p.name+'.', suffix='.tmp', dir=str(p.parent))
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f: json.dump(value,f,ensure_ascii=False,indent=2); f.write('\n')
        os.replace(tmp,p)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def parse_target(value, allow_encoded_whitespace=False):
    s=value.strip()
    issues=[]
    if not s: return None,['empty_strm']
    if any(ord(c)<32 for c in s) or '\n' in s or '\r' in s: issues.append('control_character')
    if PCT.search(s): issues.append('invalid_percent_encoding')
    try: u=urlsplit(s)
    except ValueError: return None, issues+['invalid_url']
    if u.scheme not in ('http','https') or not u.netloc: issues.append('unsupported_url')
    try: decoded=unquote(s,errors='strict')
    except UnicodeDecodeError: decoded=''; issues.append('invalid_encoded_utf8')
    if not allow_encoded_whitespace and re.search(r'%[0-9A-Fa-f]{2}', unquote(u.path, errors='ignore')): issues.append('double_encoded_url')
    if u.username is not None or u.password is not None: issues.append('url_credentials_forbidden')
    try: u.port
    except ValueError: issues.append('invalid_port')
    if any(c.isspace() for c in s): issues.append('raw_whitespace')
    if any(ord(c)<32 or ord(c)==127 for c in decoded): issues.append('encoded_control_character')
    if not allow_encoded_whitespace and any(c.isspace() for c in decoded): issues.append('encoded_whitespace')
    return (s if not issues else None), issues

def inspect_strm(path):
    p=Path(path); result={'path_ref':safe_ref(p),'kind':'strm','status':'fail','issues':[]}
    try: raw=p.read_bytes()
    except OSError as e: result['issues']=['read_error']; return result
    if not raw: result['issues']=['empty_strm']; return result
    try: text=raw.decode('utf-8')
    except UnicodeDecodeError: result['issues']=['invalid_utf8']; return result
    lines=text.splitlines()
    if len(lines)!=1 or text.endswith(('\n','\r')): result['issues'].append('strm_must_be_single_line')
    target, issues=parse_target(lines[0] if lines else '', allow_encoded_whitespace=True)
    result['issues']+=issues
    if target and warning_match(target): result['issues'].append('hw_warning_restricted')
    if target: result.update({'target_ref':safe_ref(target),'status':'fail' if result['issues'] else 'pass'})
    return result

RESTRICTED_266983_BYTES = 266983
RESTRICTED_266983_FULL_SHA256 = "b4c0a485aad6e158370dcab7e0bfb1bda35499b92f290da65bdf626dc26587e1"
RESTRICTED_266983_FIRST64K_SHA256 = "86bbecde796fad314553ec189cfee6191102688a48a0c02be83a65511bd5a3d4"


def warning_match(url='', size=None, duration=None, warning_names=None, warning_sizes=None, warning_durations=None, first64k_sha256=None):
    names={x.lower() for x in (warning_names or ['hw-warning.mp4','hw_warning.mp4'])}
    base=Path(unquote(urlsplit(url).path)).name.lower()
    if base in names: return True
    if size == RESTRICTED_266983_BYTES and first64k_sha256 in (RESTRICTED_266983_FIRST64K_SHA256, RESTRICTED_266983_FULL_SHA256):
        return True
    if warning_sizes and size in warning_sizes: return True
    if warning_durations and duration is not None and any(abs(duration-x)<0.25 for x in warning_durations): return True
    return False

def fetch_url(url, timeout=8, max_redirects=5):
    """Explicit streaming GET; redirects read no body; final response <=64 KiB.

    This bounds application reads, not TCP/TLS prefetch, and does not decode video.
    """
    import requests
    from urllib.parse import urljoin
    chain=[]; current=url; deadline=time.monotonic()+timeout
    target, errors=parse_target(url, allow_encoded_whitespace=True)
    if errors: return {'url_ref':safe_ref(url),'status':'fail','issues':errors}
    with requests.Session() as session:
        session.trust_env=False
        for _ in range(max_redirects+1):
            remaining=deadline-time.monotonic()
            if remaining<=0:
                return {'url_ref':safe_ref(url),'status':'fail','issues':['total_timeout'],'redirect_chain':chain}
            try:
                # No caller credentials, cookies, auth, or redirect response bodies.
                session.cookies.clear()
                with session.get(current, headers={'Range':'bytes=0-65535','Accept':'*/*',
                        'Accept-Encoding':'identity','User-Agent':'VLC/3.0.21 LibVLC/3.0.21'},
                        stream=True, allow_redirects=False, timeout=(min(5,remaining),remaining)) as resp:
                    status=resp.status_code; headers=resp.headers; loc=headers.get('Location')
                    chain.append({'url_ref':safe_ref(current),'status':status,'location_ref':safe_ref(loc) if loc else None})
                    if status in (301,302,303,307,308) and loc:
                        current=urljoin(current,loc)
                        _, errors=parse_target(current, allow_encoded_whitespace=True)
                        if errors: return {'url_ref':safe_ref(url),'status':'fail','issues':['invalid_redirect_target'],'redirect_chain':chain}
                        continue
                    body=resp.raw.read(65536,decode_content=False)
            except Exception as e:
                # Never include exception text: libraries may embed signed URLs.
                return {'url_ref':safe_ref(url),'status':'fail','issues':['network_error'],
                        'error_type':type(e).__name__,'redirect_chain':chain}
            raw_type=headers.get('Content-Type','').split(';')[0].strip().lower()
            ctype=raw_type if re.fullmatch(r'[a-z0-9.+-]{1,64}/[a-z0-9.+-]{1,64}',raw_type) else 'unknown'
            size=headers.get('Content-Length'); match=None
            if status==206:
                match=re.fullmatch(r'bytes (\d+)-(\d+)/(\d+|\*)',headers.get('Content-Range',''))
                if match and match[3]!='*': size=match[3]
            size=int(size) if size and size.isdigit() else None
            issues=[]
            first64k_sha = hashlib.sha256(body).hexdigest() if body else ''
            range_ready = False
            content_status = 'unverified'
            replacement_event = None
            if status == 200:
                issues.append('range_unsupported_http_200')
            elif status != 206:
                issues.append(f'http_status_{status}')
            if body.lstrip().lower().startswith((b'<html',b'<!doctype',b'<?xml',b'<error',b'{',b'[')): issues.append('document_body')
            if ctype not in MEDIA: issues.append('mime_not_media')
            if size==0 or not body: issues.append('empty_body')
            if headers.get('Content-Encoding','identity').lower() not in ('','identity'): issues.append('unexpected_content_encoding')
            if status==206:
                if not match or match[3]=='*' or int(match[1])!=0 or int(match[2])>=65536 or int(match[2])-int(match[1])+1!=len(body) or int(match[3])<=int(match[2]):
                    issues.append('invalid_content_range')
                else:
                    range_ready = True
            if time.monotonic()>deadline: issues.append('total_timeout')
            if size == RESTRICTED_266983_BYTES:
                if first64k_sha in (RESTRICTED_266983_FIRST64K_SHA256, RESTRICTED_266983_FULL_SHA256):
                    issues.append('cloud_restricted_266983b')
                    content_status = 'cloud_restricted'
                    replacement_event = {
                        'schema': 'ft.replacement.v1',
                        'idempotency_key': hashlib.sha256(f'{safe_ref(url)}|{first64k_sha}'.encode()).hexdigest()[:24],
                        'source_ref': safe_ref(url),
                        'failure': {'class': 'cloud_restricted', 'http_status': status, 'actual_size': size, 'sha256': first64k_sha},
                        'policy': {'route_order': ['L2', 'L3'], 'preserve_existing': True, 'allow_write': False},
                    }
                else:
                    issues.append('suspected_restricted_size_266983b')
                    content_status = 'suspected_restricted'
            elif warning_match(current, size=size, first64k_sha256=first64k_sha) or warning_match(url):
                issues.append('hw_warning_restricted')
                content_status = 'cloud_restricted'
            elif range_ready and not issues:
                content_status = 'transport_ok_unverified_decode'
            result={'url_ref':safe_ref(url),'final_url_ref':safe_ref(current),'status':'pass' if not issues else 'fail',
                    'transport_status':'pass' if range_ready else 'fail','range_ready':range_ready,
                    'content_status':content_status,'decoded_ready':False,
                    'method':'GET','http_status':status,'mime':ctype,'content_type':ctype,'size':size,
                    'bytes_sampled':len(body),'first64k_sha256':first64k_sha,'replacement_event':replacement_event,
                    'redirect_chain':chain,'issues':issues,'warning_match':content_status in ('cloud_restricted','suspected_restricted')}
            return result
    return {'url_ref':safe_ref(url),'status':'fail','issues':['redirect_limit'],'redirect_chain':chain}

def ffprobe(path, timeout=10):
    try:
        if not Path(path).is_file(): return {'status':'fail','issues':['local_media_required']}
        cp=subprocess.run(['ffprobe','-protocol_whitelist','file,pipe','-v','error','-show_entries','format=duration:stream=codec_type','-of','json',str(path)],capture_output=True,text=True,timeout=timeout)
        if cp.returncode: return {'status':'fail','issues':['ffprobe_error']}
        data=json.loads(cp.stdout); streams=data.get('streams',[]); duration=float(data.get('format',{}).get('duration',0) or 0)
        kinds={s.get('codec_type') for s in streams}; issues=[]
        if not __import__('math').isfinite(duration) or duration<=0:
            issues.append('nonpositive_duration'); duration=None
        if not ({'video','audio'} & kinds): issues.append('no_media_track')
        return {'status':'pass' if not issues else 'fail','duration':duration,'tracks':sorted(x for x in kinds if isinstance(x,str)),'issues':issues}
    except FileNotFoundError: return {'status':'skipped','issues':['ffprobe_unavailable']}
    except subprocess.TimeoutExpired: return {'status':'fail','issues':['ffprobe_timeout']}
    except (ValueError,TypeError,AttributeError,OSError): return {'status':'fail','issues':['ffprobe_invalid_json']}

def run(args):
    items=[]
    strm_inputs=list(args.strm)
    sample=getattr(args,'sample',0)
    if sample:
        candidates=[]
        for value in strm_inputs or [str(Path(__file__).resolve().parents[1]/'strm')]:
            p=Path(value)
            if p.is_dir(): candidates.extend(sorted(p.rglob('*.strm')))
            else: candidates.append(p)
        candidates=list(dict.fromkeys(candidates))
        selected=[]
        for p in candidates:
            if p.is_file() and p.stat().st_size>0:
                selected.append(p)
                if len(selected)>=sample: break
        for p in selected:
            item=inspect_strm(p)
            item['provider_label']=getattr(args,'provider','unknown')
            item['provider_attribution']='caller_supplied_not_inferred'
            if item['status']=='pass':
                item['probe']=fetch_url(p.read_text(encoding='utf-8').strip(),args.timeout)
            items.append(item)
        if len(selected)<sample: items.append({'status':'fail','issues':['insufficient_nonempty_samples']})
    else:
        for p in strm_inputs: items.append(inspect_strm(p))
    for u in args.url:
        target,issues=parse_target(u)
        items.append({'url_ref':safe_ref(u),'status':'fail','issues':issues} if issues else fetch_url(target,args.timeout))
    for p in args.ffprobe: items.append({'path_ref':safe_ref(p),'kind':'ffprobe','probe':ffprobe(p,args.ffprobe_timeout)})
    for item in items:
        probe=item.get('probe',{})
        eff_size = probe.get('size') if probe.get('size') is not None else item.get('size')
        eff_sha = probe.get('first64k_sha256') or item.get('first64k_sha256')
        if warning_match(size=eff_size, duration=probe.get('duration'), warning_sizes=getattr(args,'warning_size',[]), warning_durations=getattr(args,'warning_duration',[]), first64k_sha256=eff_sha):
            item['status']='fail'; item.setdefault('issues',[]).append('suspected_warning_fingerprint')
    failed=[x for x in items if x.get('status')=='fail' or x.get('probe',{}).get('status')=='fail']
    incomplete=not items or any(x.get('probe',{}).get('status')=='skipped' for x in items)
    report={'task_id':'BF_02_cinema_playability_prototype','status':'FAIL' if failed else ('UNKNOWN' if incomplete else 'PASS'),'summary':f'{len(items)} checks; {len(failed)} failed','checked_at':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),'items':items,'highlights':['只读探针：不修改媒体、STRM、配置或服务','首块网络成功不等于 decoded_ready；warning 片与 HTML 伪装按失败处理']}
    if args.output:
        if Path(args.output).resolve() in {Path(x).resolve() for x in args.strm+args.ffprobe}: raise ValueError('report cannot overwrite input')
        atomic_json(args.output,report)
    return report, (1 if failed else (2 if incomplete else 0))

def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__); ap.add_argument('--strm',action='append',default=[]); ap.add_argument('--url',action='append',default=[]); ap.add_argument('--ffprobe',action='append',default=[]); ap.add_argument('--output'); ap.add_argument('--timeout',type=float,default=8); ap.add_argument('--ffprobe-timeout',type=float,default=10); ap.add_argument('--warning-size',type=int,action='append',default=[]); ap.add_argument('--warning-duration',type=float,action='append',default=[]); ap.add_argument('--pretty',action='store_true'); ap.add_argument('--sample',type=int,default=0,help='Network-probe up to N nonempty STRM files (1..10); directories supported'); ap.add_argument('--provider',choices=['unknown','139','115','guangya'],default='unknown',help='Caller-verified provider label; never inferred from episode numbers'); a=ap.parse_args(argv); 
    if not 0<=a.sample<=10: ap.error('sample must be 0..10')
    if not (0<a.timeout<=60 and 0<a.ffprobe_timeout<=120): ap.error('timeouts out of bounds')
    report,code=run(a); print(json.dumps(report,ensure_ascii=False,indent=2 if a.pretty else None)); return code
if __name__=='__main__': sys.exit(main())
