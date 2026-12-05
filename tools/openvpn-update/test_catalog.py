import base64,csv,io,os,tempfile,unittest,sys,subprocess
from pathlib import Path
from unittest.mock import patch
import vpn_catalog as m
PROFILE=b'''client\ndev tun\nproto tcp\nremote 8.8.8.8 443\ncipher AES-128-CBC\nauth SHA1\ncomp-lzo no\nredirect-gateway def1\n<ca>\n-----BEGIN CERTIFICATE-----\nYWJj\n-----END CERTIFICATE-----\n</ca>\n'''
def csvdata():
    s=io.StringIO();s.write('*vpn_servers\n'); w=csv.writer(s);w.writerow(['#HostName','IP','CountryShort','OpenVPN_ConfigData_Base64']); w.writerow(['test','8.8.8.8','JP',base64.b64encode(PROFILE).decode()]);w.writerow(['test','8.8.8.8','JP',base64.b64encode(PROFILE).decode()]);w.writerow(['bad','8.8.8.8','JP',base64.b64encode(PROFILE+b'up /bin/sh\n').decode()]);s.write('*\n');return s.getvalue().encode()
class Tests(unittest.TestCase):
    def test_normal(self):
        c,ip,port,proto=m.clean_profile(PROFILE,'8.8.8.8');self.assertEqual((ip,port,proto),('8.8.8.8',443,'tcp-client'));self.assertNotIn('redirect-gateway',c);self.assertIn('remote-cert-tls server',c)
    def test_reject(self):
        for extra in (b'up /bin/sh\n',b'plugin /tmp/x\n',b'config /tmp/x\n',b'auth-user-pass /etc/passwd\n',b'script-security 2\n',b'<connection>\n</connection>\n'):
            with self.subTest(extra=extra),self.assertRaises(m.Rejected):m.clean_profile(PROFILE+extra,'8.8.8.8')
        with self.assertRaises(m.Rejected):m.clean_profile(PROFILE.replace(b'8.8.8.8',b'127.0.0.1'),'127.0.0.1')
    def test_sync_and_throttle(self):
        with tempfile.TemporaryDirectory() as td,patch.dict(os.environ,{'MCP_ROOT':td}):
            root=m.root_path(); d=m.db_open(root)
            with patch.object(m,'fetch',return_value=(csvdata(),{'name':'test'})) as f:
                self.assertTrue(m.refresh(root,d));self.assertFalse(m.refresh(root,d));self.assertEqual(f.call_count,1)
            self.assertEqual(d.execute('SELECT COUNT(*) FROM profiles').fetchone()[0],1)
            with patch.object(m,'probe',return_value=('handshake_ok',123,'')) as p:
                m.test_due(root,d);m.test_due(root,d);self.assertEqual(p.call_count,1)
            self.assertEqual(d.execute('SELECT status FROM profiles').fetchone()[0],'handshake_ok');m.report(d);d.close()
    def test_probe_runner_mock(self):
        with tempfile.TemporaryDirectory() as td,patch.dict(os.environ,{'MCP_ROOT':td}):
            root=m.root_path();d=m.db_open(root)
            with patch.object(m,'fetch',return_value=(csvdata(),{'name':'test'})):m.refresh(root,d)
            row=d.execute('SELECT * FROM profiles').fetchone(); real=subprocess.Popen
            def fake(args,**kw):
                self.assertIn('--route-noexec',args);self.assertIn('--ifconfig-noexec',args);self.assertIn('--script-security',args);self.assertEqual(args[args.index('--dev')+1],'null')
                return real([sys.executable,'-c','print("Initialization Sequence Completed",flush=True)'],**kw)
            with patch.object(m.os,'geteuid',return_value=1000),patch.object(m.subprocess,'Popen',side_effect=fake):self.assertEqual(m.probe(root,row)[0],'handshake_ok')
            d.close()
    def test_mirror_integrity(self):
        import hashlib,json
        from datetime import datetime,timezone
        raw=csvdata()
        index={'schema_version':1,'source_url':m.SOURCE,'data_commit':'a'*40,'fetched_at':datetime.now(timezone.utc).isoformat(),'files':{'data/vpngate.csv':{'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}}}
        with patch.object(m,'read_source',side_effect=[json.dumps(index).encode(),raw]) as f:
            data,meta=m.mirror_fetch(); self.assertEqual(data,raw);self.assertTrue(meta['integrity_checked']);self.assertIn('a'*40,f.call_args.args[0])
        with patch.object(m,'read_source',side_effect=[json.dumps(index).encode(),raw+b'x']):
            with self.assertRaises(ValueError): m.mirror_fetch()
    def test_source_fallback(self):
        with patch.object(m,'mirror_fetch',side_effect=OSError('unreachable')),patch.object(m,'read_source',return_value=csvdata()):
            raw,meta=m.fetch();self.assertEqual(meta['name'],'official_vpngate');self.assertEqual(len(meta['previous_errors']),1)
    def test_source_rate_limit_stops(self):
        from urllib.error import HTTPError
        with patch.object(m,'mirror_fetch',side_effect=HTTPError('https://example.com',429,'rate limited',{},None)),patch.object(m,'read_source') as f:
            with self.assertRaises(RuntimeError):m.fetch()
            f.assert_not_called()
if __name__=='__main__':unittest.main()
