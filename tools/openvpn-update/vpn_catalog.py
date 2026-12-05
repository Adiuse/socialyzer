#!/usr/bin/env python3
"""Reel Analyzer OpenVPN catalog and handshake checker; no traffic routing."""
import argparse, base64, binascii, csv, fcntl, hashlib, io, ipaddress, json, os, re, selectors, shlex, sqlite3, subprocess, tempfile, time, urllib.request
from collections import Counter
from datetime import datetime, timezone
from urllib.error import HTTPError
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

SOURCE = 'https://www.vpngate.net/api/iphone/'
MIRROR = 'https://raw.githubusercontent.com/GeorgeXie2333/vpngate-list-mirror/'
LIMIT = 16 * 1024 * 1024
REFRESH = 6 * 3600
MAX_PROBES = 2
BLOCKS = {'ca', 'cert', 'key', 'tls-auth', 'tls-crypt'}
CIPHERS = {'AES-128-CBC','AES-256-CBC','AES-128-GCM','AES-256-GCM','CHACHA20-POLY1305'}
class Rejected(ValueError): pass

def clean_profile(raw, expected_ip):
    if len(raw)>128*1024: raise Rejected('oversized profile')
    try: content=raw.decode('utf-8-sig')
    except UnicodeError: raise Rejected('invalid text')
    if any(ord(c)<32 and c not in '\n\r\t' for c in content): raise Rejected('control characters')
    opts={}; blocks={}; block=None; body=[]
    ignored={'client','tls-client','pull','nobind','persist-key','persist-tun','resolv-retry','verb','mute','connect-retry','connect-retry-max','connect-timeout','keepalive','ping','ping-restart','reneg-sec','sndbuf','rcvbuf','explicit-exit-notify','auth-nocache','fast-io','remote-random','auth-retry','redirect-gateway'}
    for line in content.splitlines():
        s=line.strip()
        if block:
            if s==f'</{block}>':
                if not body: raise Rejected('empty inline block')
                blocks[block]='\n'.join(body); block=None; body=[]; continue
            if '<' in s or '>' in s or not re.fullmatch(r'[A-Za-z0-9+/= :#_.-]*',s): raise Rejected('unsafe inline data')
            body.append(s); continue
        if not s or s.startswith(('#',';')): continue
        m=re.fullmatch(r'<([a-z-]+)>',s)
        if m:
            block=m.group(1)
            if block not in BLOCKS or block in blocks: raise Rejected('unsupported inline block')
            continue
        # Reject escape/continuation syntax rather than interpreting it.
        if '\\' in s or '\x00' in s: raise Rejected('escape syntax')
        try: t=shlex.split(s,comments=True)
        except ValueError: raise Rejected('invalid syntax')
        if not t: continue
        k,*a=t
        if k in ignored: continue
        if k in opts: raise Rejected('duplicate directive: '+k)
        if k not in {'dev','proto','remote','cipher','data-ciphers','auth','remote-cert-tls','tls-version-min','key-direction','auth-user-pass','comp-lzo','compress','allow-compression','verify-x509-name'}: raise Rejected('unsupported directive: '+k[:40])
        opts[k]=a
    if block or not blocks.get('ca'): raise Rejected('missing CA or unclosed block')
    if opts.get('dev',['tun'])!=['tun']: raise Rejected('only TUN profiles supported')
    remote=opts.get('remote',[])
    if len(remote) not in (2,3) or not remote[1].isdigit() or not 1<=int(remote[1])<=65535: raise Rejected('invalid remote')
    try: addr=ipaddress.IPv4Address(expected_ip)
    except ValueError: raise Rejected('invalid IP')
    if not addr.is_global or addr.is_multicast or addr.is_reserved: raise Rejected('non-public remote')
    if remote[0]!=str(addr) and not re.fullmatch(r'[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.opengw\.net',remote[0],re.I): raise Rejected('remote mismatch')
    proto=remote[2] if len(remote)==3 else (opts.get('proto') or ['udp'])[0]
    proto={'tcp':'tcp-client','tcp4':'tcp4-client','tcp-client':'tcp-client','tcp4-client':'tcp4-client','udp':'udp','udp4':'udp4'}.get(proto)
    if not proto: raise Rejected('unsupported protocol')
    if opts.get('remote-cert-tls',['server'])!=['server']: raise Rejected('invalid certificate role')
    if opts.get('auth-user-pass',[])!=[]: raise Rejected('external credentials unsupported')
    if opts.get('comp-lzo',['no'])!=['no'] or opts.get('compress',[]) not in ([],['stub-v2']) or opts.get('allow-compression',['no'])!=['no']: raise Rejected('compression not allowed')
    if opts.get('tls-version-min',['1.2']) not in (['1.2'],['1.3']): raise Rejected('weak/unsupported TLS minimum')
    cipher=opts.get('cipher',['AES-256-GCM'])
    if len(cipher)!=1 or cipher[0] not in CIPHERS: raise Rejected('unsupported cipher')
    dc=opts.get('data-ciphers',[])
    if dc and (len(dc)!=1 or not set(dc[0].split(':'))<=CIPHERS): raise Rejected('unsupported data ciphers')
    auth=opts.get('auth',['SHA256'])
    if auth not in (['SHA1'],['SHA256'],['SHA384'],['SHA512']): raise Rejected('unsupported HMAC')
    if ('cert' in blocks)!=('key' in blocks): raise Rejected('incomplete client keypair')
    out=['client','dev tun',f'proto {proto}',f'remote {addr} {int(remote[1])}','nobind','remote-cert-tls server','tls-version-min '+opts.get('tls-version-min',['1.2'])[0], 'allow-compression no', 'auth '+auth[0], 'cipher '+cipher[0], 'data-ciphers '+(dc[0] if dc else ':'.join(dict.fromkeys(['AES-256-GCM','AES-128-GCM',cipher[0]]))), 'data-ciphers-fallback '+cipher[0]]
    if 'key-direction' in opts:
        if opts['key-direction'] not in (['0'],['1']): raise Rejected('invalid key direction')
        out.append('key-direction '+opts['key-direction'][0])
    if 'verify-x509-name' in opts:
        x=opts['verify-x509-name']
        if len(x)!=2 or x[1] not in ('name','subject','name-prefix') or not re.fullmatch(r'[A-Za-z0-9_.@-]{1,253}',x[0]): raise Rejected('unsupported certificate name')
        out.append('verify-x509-name '+' '.join(x))
    if 'auth-user-pass' in opts: out.append('auth-user-pass')
    for k,v in blocks.items(): out.extend([f'<{k}>',v,f'</{k}>'])
    return '\n'.join(out)+'\n',str(addr),int(remote[1]),proto

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None

def read_source(url, limit):
    op=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    req=urllib.request.Request(url,headers={'User-Agent':'ReelAnalyzer-VPN-Catalog/1.1','Accept':'*/*'})
    with op.open(req,timeout=25) as r:
        if r.status!=200: raise RuntimeError(f'source HTTP {r.status}')
        data=r.read(limit+1)
    if len(data)>limit: raise RuntimeError('source too large')
    return data

def mirror_fetch():
    index=json.loads(read_source(MIRROR+'main/latest.json',65536))
    if index.get('schema_version')!=1 or index.get('source_url')!=SOURCE:
        raise ValueError('unsupported mirror index')
    commit=index.get('data_commit','')
    if not isinstance(commit,str) or not re.fullmatch(r'[a-f0-9]{40}',commit):
        raise ValueError('invalid data commit')
    stamp=datetime.fromisoformat(index['fetched_at'].replace('Z','+00:00'))
    age=(datetime.now(timezone.utc)-stamp).total_seconds()
    if not -300<=age<=24*3600: raise ValueError('mirror snapshot stale or future-dated')
    info=index['files']['data/vpngate.csv']
    size=info['bytes']; digest=info['sha256']
    if type(size) is not int or not 1<=size<=LIMIT or not isinstance(digest,str) or not re.fullmatch(r'[a-f0-9]{64}',digest):
        raise ValueError('invalid CSV metadata')
    raw=read_source(MIRROR+commit+'/data/vpngate.csv',size)
    if len(raw)!=size or hashlib.sha256(raw).hexdigest()!=digest:
        raise ValueError('mirror CSV integrity check failed')
    rows=list(parse_csv(raw))
    if not rows: raise ValueError('empty CSV')
    return raw,{'name':'github_raw_mirror','commit':commit,'fetched_at':index['fetched_at'],'integrity_checked':True}

def fetch():
    # Catalog retrieval only. This never changes the Instagram connection.
    errors=[]
    for name in ('github_raw_mirror','official_vpngate'):
        try:
            if name=='github_raw_mirror':
                raw,meta=mirror_fetch()
            else:
                raw=read_source(SOURCE,LIMIT)
                if not list(parse_csv(raw)): raise ValueError('empty CSV')
                meta={'name':name,'integrity_checked':False}
            meta['previous_errors']=errors
            print('Source selected:',name,flush=True)
            return raw,meta
        except (OSError,ValueError,RuntimeError,KeyError,TypeError,AttributeError) as e:
            errors.append({'source':name,'error':str(e)[:250]})
            print('Source failed:',name,str(e)[:250],flush=True)
            if isinstance(e,HTTPError) and e.code==429: raise RuntimeError('catalog source rate-limited; stop until next allowed refresh') from e
    raise RuntimeError('All catalog sources failed: '+json.dumps(errors))

def parse_csv(raw):
    text=raw.decode('utf-8-sig'); lines=text.splitlines()
    start=next((i for i,l in enumerate(lines) if l.startswith('#HostName,')),None)
    if start is None: raise ValueError('VPN Gate CSV header missing')
    lines=lines[start:]; lines[0]=lines[0][1:]
    csv.field_size_limit(256*1024)
    for row in csv.DictReader(l for l in lines if not l.startswith('*')):
        if row.get('OpenVPN_ConfigData_Base64'): yield row

def root_path():
    root=Path(os.environ['MCP_ROOT']).resolve()/'data'/'openvpn'; root.mkdir(mode=0o700,parents=True,exist_ok=True)
    for d in ('profiles','state','logs'): (root/d).mkdir(mode=0o700,exist_ok=True)
    return root

def db_open(root):
    d=sqlite3.connect(root/'state'/'catalog.sqlite3'); d.row_factory=sqlite3.Row
    d.executescript('''CREATE TABLE IF NOT EXISTS profiles(id TEXT PRIMARY KEY, ip TEXT, port INTEGER, proto TEXT, country TEXT, seen REAL, status TEXT DEFAULT 'untested', checked REAL, handshake_ms INTEGER, error TEXT); CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);'''); return d

def state(d,key,default=''):
    r=d.execute('SELECT value FROM state WHERE key=?',(key,)).fetchone(); return r[0] if r else default

def setstate(d,key,value): d.execute('INSERT OR REPLACE INTO state VALUES(?,?)',(key,str(value)))

def refresh(root,d):
    now=time.time()
    if now-float(state(d,'last_attempt_v11','0'))<REFRESH:
        print('Source refresh skipped: six-hour interval.'); return False
    setstate(d,'last_attempt_v11',now); d.commit()
    raw,source=fetch(); stats=Counter(); rejects=Counter(); seen=set()
    for row in parse_csv(raw):
        stats['received']+=1
        try:
            b=base64.b64decode(row['OpenVPN_ConfigData_Base64'],validate=True)
            conf,ip,port,proto=clean_profile(b,row.get('IP',''))
        except (ValueError,binascii.Error) as e: rejects[str(e)[:80]]+=1; continue
        ident=hashlib.sha256(conf.encode()).hexdigest()
        if ident in seen: stats['duplicates']+=1; continue
        seen.add(ident); stats['accepted']+=1
        p=root/'profiles'/f'{ident}.ovpn'
        tmp=p.with_suffix('.tmp'); tmp.write_text(conf); tmp.chmod(0o600); tmp.replace(p)
        country=re.sub(r'[^A-Z]','',row.get('CountryShort','')[:8])[:3]
        d.execute('INSERT INTO profiles(id,ip,port,proto,country,seen) VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET seen=excluded.seen',(ident,ip,port,proto,country,now))
    setstate(d,'last_success',now); setstate(d,'summary',json.dumps({'source':source,'counts':dict(stats),'rejections':dict(rejects)})); d.commit()
    print(json.dumps({'source':source,'counts':dict(stats),'rejections':dict(rejects)},indent=2)); return True

def probe(root,row,timeout=30):
    # Revalidate stored profile before execution; never run as root.
    if os.geteuid()==0: raise RuntimeError('do not run as root')
    p=root/'profiles'/f'{row["id"]}.ovpn'; conf=p.read_text()
    if hashlib.sha256(conf.encode()).hexdigest()!=row['id']: return 'invalid',None,'profile hash mismatch'
    # Generated profile is read-only input; override dev and disable routing/exec.
    # Explicit public VPN Gate credentials only for profiles requiring them.
    with tempfile.TemporaryDirectory(dir=root/'state') as td:
        c=Path(td)/'probe.ovpn'; requires_auth='auth-user-pass' in conf.splitlines(); lines=[l for l in conf.splitlines() if l not in ('dev tun','auth-user-pass')]; c.write_text('\n'.join(lines)+'\n'); c.chmod(0o600)
        auth=Path(td)/'auth'; auth.write_text('vpn\nvpn\n'); auth.chmod(0o600)
        args=['/usr/sbin/openvpn','--config',str(c),'--dev','null','--route-nopull','--route-noexec','--ifconfig-noexec','--script-security','0','--disable-dco','--auth-nocache','--connect-retry-max','1','--connect-timeout','10','--tls-exit','--verb','3']
        if requires_auth: args+=['--auth-user-pass',str(auth)]
        start=time.monotonic(); result='failed'; error='initialization not confirmed'; log=[]
        proc=subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LANG':'C','HOME':td},cwd=td,start_new_session=True)
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(proc.stdout,selectors.EVENT_READ); pending=b''
                while time.monotonic()-start<timeout:
                    ev=sel.select(max(0,min(.5,timeout-(time.monotonic()-start))))
                    if not ev:
                        if proc.poll() is not None: break
                        continue
                    chunk=os.read(proc.stdout.fileno(),8192)
                    if not chunk: break
                    pending+=chunk
                    *complete,pending=pending.split(b'\n')
                    for raw in complete:
                        line=raw.decode('utf-8','replace')[:1000]; log.append(line)
                        if 'Initialization Sequence Completed' in line and 'errors' not in line.lower(): result='handshake_ok'; error=''; break
                        if any(x in line for x in ('VERIFY ERROR','AUTH_FAILED','Options error','TLS Error','Fatal error','Cannot load')): error=line[:250]
                    if result=='handshake_ok': break
                    if len(pending)>65536: pending=b''
                    log=log[-100:]
                else: error='handshake timeout'
        finally:
            if proc.poll() is None:
                proc.terminate()
                try: proc.wait(timeout=3)
                except subprocess.TimeoutExpired: proc.kill(); proc.wait()
            proc.stdout.close()
        elapsed=round((time.monotonic()-start)*1000)
        logpath=root/'logs'/f'{row["id"]}.log'; logpath.write_text('\n'.join(log[-100:])+'\n'); logpath.chmod(0o600)
        return result,elapsed if result=='handshake_ok' else None,error

def test_due(root,d):
    now=time.time(); last=float(state(d,'last_test_batch','0'))
    if now-last<REFRESH: print('Handshake tests skipped: six-hour interval.'); return
    rows=d.execute('SELECT * FROM profiles WHERE seen>=? AND (checked IS NULL OR checked<=?) ORDER BY checked IS NOT NULL, checked, id LIMIT ?', (now-2*REFRESH,now-REFRESH,MAX_PROBES)).fetchall()
    if not rows: print('No recent, due profiles.'); return
    setstate(d,'last_test_batch',now); d.commit()
    for row in rows:
        print(f'Testing {row["id"][:12]} ({row["country"]}, {row["proto"]})',flush=True)
        try: result,ms,err=probe(root,row)
        except (OSError,ValueError,RuntimeError) as e: result,ms,err='failed',None,str(e)[:250]
        d.execute('UPDATE profiles SET status=?,checked=?,handshake_ms=?,error=? WHERE id=?',(result,time.time(),ms,err,row['id'])); d.commit(); print(result,ms,err,flush=True)

def report(d):
    current=time.time()-2*REFRESH
    print(json.dumps({'last_source_summary':json.loads(state(d,'summary','{}')), 'last_refresh_epoch':float(state(d,'last_success','0')), 'recent_profiles':dict(d.execute('SELECT status,COUNT(*) FROM profiles WHERE seen>=? GROUP BY status',(current,)).fetchall()), 'recent_tests':[dict(r) for r in d.execute('SELECT substr(id,1,12) AS id,country,proto,status,checked,handshake_ms,error FROM profiles WHERE checked IS NOT NULL ORDER BY checked DESC LIMIT 10')]},indent=2))

def main():
    ap=argparse.ArgumentParser(); ap.add_argument('command',choices=['sync','status','watch']); a=ap.parse_args()
    if os.geteuid()==0: ap.error('run as normal user, not sudo')
    os.umask(0o077); root=root_path()
    if a.command=='status':
        with closing(db_open(root)) as d: report(d)
        return
    with (root/'state'/'manager.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: ap.error('another catalog manager is running')
        while True:
            with closing(db_open(root)) as d:
                try: refresh(root,d)
                except (OSError,ValueError,RuntimeError) as e: print('Source refresh failed:',e,flush=True)
                test_due(root,d); report(d)
            if a.command!='watch': break
            print('Next cycle in six hours; Ctrl+C stops the manager.',flush=True); time.sleep(REFRESH)
if __name__=='__main__':
    try: main()
    except KeyboardInterrupt: print('\nStopped.')
