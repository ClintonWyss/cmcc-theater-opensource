"""Durable notification outbox queue. No network, credentials or external agent imports.
True means durably queued (or already queued), NEVER delivered.
Explicit keys have permanent tombstones. Legacy callers get pending/content
coalescing plus 300s post-acceptance dedupe; distinct occurrences need keys.
"""
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import tempfile
import time
import uuid

LOG=logging.getLogger('personal_nas_outbox')
class CommitError(OSError):
    def __init__(self, committed, cause):
        super().__init__('durable_write_' + type(cause).__name__)
        self.committed=committed

def _sync_dir(path):
    fd=os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try: os.fsync(fd)
    finally: os.close(fd)

def _mkdir(path):
    if not os.path.isdir(path):
        parent=os.path.dirname(path)
        if parent and not os.path.isdir(parent): _mkdir(parent)
        try: os.mkdir(path, 0o700)
        except FileExistsError:
            if not os.path.isdir(path): raise NotADirectoryError(path)
        _sync_dir(parent or '.')

def durable_json(path, obj, mode=0o600, *, expected_queue=None):
    path=os.path.abspath(os.fspath(path)); parent=os.path.dirname(path)
    _mkdir(parent)
    fd,tmp=tempfile.mkstemp(prefix='.'+os.path.basename(path)+'.tmp.', dir=parent)
    committed=False
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            os.fchmod(f.fileno(), mode)
            json.dump(obj, f, ensure_ascii=False, sort_keys=True)
            f.flush(); os.fsync(f.fileno())
        if expected_queue is not None:
            now=os.lstat(path)
            if _generation(now) != expected_queue:
                raise OSError('queue_changed_before_commit')
        os.replace(tmp,path); committed=True
        _sync_dir(parent)
    except Exception as exc:
        raise CommitError(committed, exc) from exc
    finally:
        try: os.unlink(tmp)
        except FileNotFoundError: pass

@contextlib.contextmanager
def _lock(path, timeout):
    _mkdir(os.path.dirname(os.path.abspath(path)))
    fd=os.open(path, os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0), 0o600)
    deadline=time.monotonic()+max(0,float(timeout))
    try:
        while True:
            try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB); break
            except BlockingIOError:
                if time.monotonic()>=deadline: raise TimeoutError('outbox_lock_timeout')
                time.sleep(min(.025,max(0,deadline-time.monotonic())))
        yield
    finally:
        fcntl.flock(fd,fcntl.LOCK_UN); os.close(fd)

def _paths(root,lock_path):
    fill=os.path.join(os.path.realpath(root),'_fill')
    spool=os.path.join(fill,'personal_feishu_pending')
    return (os.path.join(fill,'personal_feishu_outbox.json'),spool,
            lock_path or os.path.join(fill,'locks','ft_outbox.lock'))

def initialize_queue(root, *, confirm_new=False, lock_path=None, timeout=2):
    """Operator-only provisioning of a NEW instance. Never called by enqueue/retry.

    Require a freshly allocated _fill namespace; neither absent data in an
    existing directory nor recovered visibility is a bootstrap signal.
    Exclusive creation, never replace. On interrupted setup reconcile manually.
    """
    if confirm_new is not True:
        raise PermissionError('explicit_new_instance_required')
    queue, _, lock = _paths(root,lock_path)
    parent = os.path.dirname(queue)
    with _lock(lock, timeout):
        os.mkdir(parent, 0o700)
        _sync_dir(os.path.dirname(parent))
        fd = os.open(queue, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'wb') as out:
            out.write(b'[]')
            out.flush()
            os.fsync(out.fileno())
        _sync_dir(parent)


class _QueueItems(list):
    pass


def _read_queue(path):
    try:
        with open(path,encoding='utf-8') as f:
            items=json.load(f)
            opened=os.fstat(f.fileno())
    except FileNotFoundError:
        # Diagnostic probes only. Even if the parent reappears, propagate
        # the failed open; _publish must NOT advance prepared to publishing.
        try:
            os.lstat(path)
        except FileNotFoundError:
            os.stat(os.path.dirname(os.path.abspath(path)))
        raise
    current=os.lstat(path)
    if not os.path.samestat(opened,current) or opened.st_nlink != 1:
        raise OSError('queue_identity_changed')
    if not isinstance(items,list): raise ValueError('queue_not_list')
    seen={}
    for item in items:
        if (not isinstance(item,dict) or not isinstance(item.get('id'),str)
            or not item['id'] or not isinstance(item.get('text'),str)
            or not item['text'].strip()): raise ValueError('queue_invalid_item')
        if item['id'] in seen: raise ValueError('queue_duplicate_id')
        seen[item['id']]=item
    result=_QueueItems(items)
    result.generation=_generation(opened)
    return result

def _read_record(path):
    with open(path,encoding='utf-8') as f: rec=json.load(f)
    if (not isinstance(rec,dict) or rec.get('schema')!='personal-nas-outbox.v1'
        or rec.get('state') not in ('prepared','publishing','queued')
        or not isinstance(rec.get('item'),dict)
        or not isinstance(rec['item'].get('id'),str)
        or not isinstance(rec['item'].get('text'),str)):
        raise ValueError('journal_invalid')
    return rec

def _retention_state(path, expected=None):
    """Read/sync only; no queue writes, no payload or raw exception logging.

    false = record absent; unknown = unreadable/invalid or durability uncertain;
    true = complete matching retry record and file+parent fsync confirmed.
    """
    if path is None: return 'unknown'
    try:
        with open(path, encoding='utf-8') as f:
            rec = _read_record(path)
            if expected is not None and (rec['item'] != expected['item'] or rec.get('payload_sha256') != expected.get('payload_sha256')):
                return 'unknown'
            os.fsync(f.fileno())
        _sync_dir(os.path.dirname(os.path.abspath(path)))
        return 'true'
    except FileNotFoundError:
        return 'false'
    except Exception:
        return 'unknown'


def _log(reason, rec=None, exc=None, path=None, retained=None):
    # Never log text, event key, category or raw credential-bearing exceptions.
    retained = retained or _retention_state(path, rec)
    if isinstance(exc, CommitError) and exc.committed and retained != 'false':
        retained = 'unknown'  # replace happened, but directory durability was not confirmed
    exists = 'unknown'
    if path is not None:
        try: os.stat(path); exists = 'true'
        except FileNotFoundError: exists = 'false'
        except OSError: pass
    LOG.warning('personal_outbox reason=%s id=%s error_type=%s retry_record_exists=%s retry_record_retained=%s',
                reason, (rec or {}).get('item',{}).get('id','none'),
                type(exc).__name__ if exc else 'none', exists, retained)


def _generation(st):
    return st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size


def _publish(queue, path, rec, timeout, lock):
    if rec['state']=='queued': return True
    try:
        with _lock(lock,timeout):
            items=_read_queue(queue)
            generation=items.generation
            old=next((x for x in items if x['id']==rec['item']['id']),None)
            if old is not None:
                if old != rec['item']: raise ValueError('queue_id_collision')
                # Also heal a prior replace-success / directory-fsync failure.
                durable_json(queue,items,expected_queue=generation)
                rec['state']='queued'; durable_json(path,rec); return True
            if rec['state']=='publishing':
                # Could have been consumed and ACKed after publish. NEVER replay POST.
                _log('outcome_unknown_manual_reconcile',rec,path=path); return False
            if len(items)>=1000 and rec['item']['tier']!='P0':
                _log('backpressure',rec,path=path); return False
            rec['state']='publishing'; durable_json(path,rec)
            try: durable_json(queue,items+[rec['item']],expected_queue=generation)
            except CommitError as exc:
                if not exc.committed:
                    rec['state']='prepared'; durable_json(path,rec)
                _log('queue_commit_deferred',rec,exc,path=path); return False
            rec['state']='queued'; durable_json(path,rec)
            return True
    except Exception as exc:
        _log('publish_deferred',rec,exc,path=path); return False

def enqueue(root,text,category='manual',timeout=90,event_key=None,lock_path=None):
    if text is None or not str(text).strip():
        _log('empty_input',retained='false'); return False
    text=str(text).strip(); category=str(category)
    if event_key is not None and (not isinstance(event_key,str) or not event_key.strip()):
        _log('invalid_event_key',retained='false'); return False
    queue,spool,lock=_paths(root,lock_path)
    digest=hashlib.sha256(json.dumps([category,text],ensure_ascii=False).encode()).hexdigest()
    keyed=event_key is not None
    keyhash=hashlib.sha256((category+'\0'+event_key).encode()).hexdigest() if keyed else digest
    path=os.path.join(spool,('key-' if keyed else 'legacy-')+keyhash+'.json')
    rec=None
    try:
        _mkdir(spool)
        with _lock(os.path.join(spool,'.journal.lock'),timeout):
            if os.path.exists(path):
                rec=_read_record(path)
                if rec.get('payload_sha256')!=digest:
                    _log('event_payload_conflict',rec,path=path); return False
                if not keyed and rec['state']=='queued':
                    # Queue presence protects long-lived pending alerts; absence
                    # plus elapsed cooldown denotes a NEW legacy occurrence.
                    with _lock(lock,timeout): items=_read_queue(queue)
                    present=any(x['id']==rec['item']['id'] for x in items)
                    if not present and time.time()-rec['item']['ts']>=300: rec=None
            if rec is None:
                now=time.time()
                item={'id':('n-'+keyhash if keyed else 'n-'+uuid.uuid4().hex),
                      'ts':now,'category':category,'tier':('P0' if '[P0]' in text else 'P1' if '[P1]' in text else 'P2'),
                      'text':text}
                rec={'schema':'personal-nas-outbox.v1','state':'prepared',
                     'payload_sha256':digest,'explicit_key':keyed,'item':item}
                # WAL: persist full retry payload BEFORE touching main queue.
                durable_json(path,rec)
            else:
                # Complete uncertain fsync of the journal before trusting it.
                durable_json(path,rec)
            return _publish(queue,path,rec,timeout,lock)
    except Exception as exc:
        _log('enqueue_failed',rec,exc,path=path); return False

def retry(root,timeout=2,lock_path=None):
    queue,spool,lock=_paths(root,lock_path)
    result={'queued':0,'deferred':0,'unknown':0,'invalid':0}
    if not os.path.isdir(spool): return result
    try:
        with _lock(os.path.join(spool,'.journal.lock'),timeout):
            for name in sorted(os.listdir(spool)):
                if not name.endswith('.json'): continue
                path=os.path.join(spool,name)
                try:
                    rec=_read_record(path)
                    if rec['state']=='queued': continue
                    if _publish(queue,path,rec,timeout,lock): result['queued']+=1
                    else:
                        result['deferred']+=1
                        if rec['state']=='publishing': result['unknown']+=1
                except Exception as exc:
                    result['invalid']+=1; _log('retry_invalid_record',exc=exc,path=path)
    except Exception as exc:
        result['deferred']+=1; _log('retry_lock_failed',exc=exc)
    return result
