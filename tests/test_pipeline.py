from pathlib import Path
import tempfile
import json
import subprocess
import unittest
from unittest.mock import patch, Mock
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/p) for p in ('report','collector/archive','collector/notify')]
import investigate as report
import restore
import ledger
import quality
import monitor
import render


class Pipeline(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.line='2026/01/02 12:00:00.123456 from tcp:192.0.2.1:99 accepted udp:example.org:53 [in -> out] email: 42'

    def test_parser(self):
        for addr in ('192.0.2.1','[2001:db8::1]'):
            for transport in ('tcp:','udp:',''):
                row,kind=report.parse(self.line.replace('tcp:192.0.2.1',transport+addr))
                self.assertEqual((row['proto'],row['source_ip'],row['tid'],kind),('udp',addr.strip('[]'),'42','identified'))
        self.assertEqual(report.parse(self.line.partition(' email')[0])[1],'no_id')
        self.assertEqual(report.parse('request rejected xxx')[1],'rejected')
        self.assertEqual(report.parse('not an event')[1],'unparsed')
        self.assertIn('00.123456000Z',report.iso(report.event_time(self.line)))
        self.assertEqual(report.bridge_for('192.0.2.1',400*10**9,[dict(ip='192.0.2.1',until=350,name='test')]),'')
        doc=json.loads((ROOT/'collector/grafana/provisioning/dashboards/log-search.json').read_text(encoding='utf8'))
        self.assertIn(json.dumps(report.PAT),doc['panels'][1]['targets'][0]['expr'])
        self.assertNotIn('regexp',doc['panels'][2]['targets'][0]['expr'])

    def test_plan_and_missing_segments(self):
        stamp=report.when('2026-01-02T12:00:00Z',0)
        prefix='raw/demo/2026/01/02/12.segment.'
        for letter in 'ab':
            key=prefix+letter*8+'.'+'1'*64+'.log.age'
            receipt=self.root/(key+'.json')
            receipt.parent.mkdir(parents=True,exist_ok=True)
            receipt.write_text(json.dumps(dict(key=key,verified_at=1)))
        rows=list(report.archive_index(self.root,stamp,stamp+7200*report.NS,'.+','demo',True))
        self.assertEqual([len(x[1]) for x in rows],[2,0])
        self.assertEqual(rows[1][0],'demo/2026/01/02/13')
        cmd=[sys.executable,str(ROOT/'report/investigate.py'),'--from','2026-01-02T12:00:00Z',
             '--to','2026-01-02T14:00:00Z','--offline','--expect','demo']
        result=subprocess.run(cmd+['--plan','--receipts',str(self.root)],capture_output=True,check=True)
        self.assertIn(b'missing',result.stdout)
        self.assertIn(b'raw/demo/',result.stdout)
        result=subprocess.run(cmd+['--archive',str(self.root)],capture_output=True)
        self.assertNotEqual(result.returncode,0)
        self.assertIn(b'Missing hour',result.stderr)
        self.assertFalse(result.stdout)

    def test_legacy_receipt_and_output(self):
        key='raw/demo/2026/01/02/12.log'
        f=self.root/key
        f.parent.mkdir(parents=True)
        f.write_bytes(b'original\n')
        digest,_,lines,size=ledger.hashes(f)
        rec=dict(key=key,lines=lines,stored_bytes=size,stored_sha256=digest,bytes=size,sha256=digest,verified_at=1)
        receipt=self.root/'receipts'/(key+'.json')
        receipt.parent.mkdir(parents=True)
        receipt.write_text(json.dumps(rec))
        restore.restore(rec,self.root,self.root/'restored')
        self.assertEqual((self.root/'restored'/key).read_bytes(),f.read_bytes())
        stamp=report.when('2026-01-02T12:00:00Z',0)
        rows=list(report.archive_index(self.root/'receipts',stamp,stamp+3600*report.NS,'.+','demo',True))
        self.assertEqual(rows[0][1],[key])

    def test_metrics_and_levels(self):
        raw=('loki_request_duration_seconds_count{route="ready",status_code="503"} 12\n'
             'loki_request_duration_seconds_count{route="loki_api_v1_push",status_code="500"} 3\n'
             'loki_ingester_wal_disk_full_failures_total 0\n'
             'loki_discarded_samples_total{reason="rate_limited"} 2\n')
        self.assertEqual(quality.parse_metrics(raw),dict(wal=0,http5xx=3,discarded=2))
        self.assertGreater(quality.level('buffer-loki',95),quality.level('buffer-loki',80))

    def test_exact_pagination(self):
        with patch.object(report,'LIMIT',3):
            def fetch(lo,hi):
                return [x for x in (1,1,2,2,3,4) if lo<=x<hi][:3]
            self.assertEqual(list(report.pages(0,5,fetch)),[1,1,2,2,3,4])
            with self.assertRaises(ValueError):
                list(report.pages(0,2,lambda *a: [1,1,1]))

    def test_legacy_offline_and_grouped(self):
        f=self.root/'raw/demo/2026/01/02/12.log'
        f.parent.mkdir(parents=True)
        f.write_text((self.line+'\n')*2)
        out=self.root/'result.tsv'
        cmd=[sys.executable,str(ROOT/'report/investigate.py'),'--from','2026-01-02T12:00:00Z',
             '--to','2026-01-02T13:00:00Z','--offline','--archive',str(self.root),
             '--out',str(out),'--group','--protocol','udp']
        subprocess.run(cmd,check=True)
        self.assertTrue(out.read_text().strip().endswith('archive\t2'))
        self.assertNotEqual(subprocess.run(cmd,capture_output=True).returncode,0)

    def test_ambiguous_put_and_mismatch(self):
        s3=object.__new__(ledger.S3)
        f=self.root/'test'
        f.write_bytes(b'abc')
        ok={'etag':'"'+ledger.hashes(f)[1].hex()+'"','content-length':'3'}
        s3.request=Mock(side_effect=[(0,{}),(200,ok)])
        self.assertIn('etag',s3.put('key',f,False))
        s3.request=Mock(side_effect=[(412,{}),(200,dict(ok,etag='bad'))])
        with self.assertRaises(ValueError):
            s3.put('key',f,False)
        s3.request=Mock(side_effect=[(403,{}),(403,{})])
        with self.assertRaises(PermissionError):
            s3.put('key',f,False)
        self.assertTrue(f.exists())

    def test_manifest_retry_does_not_replace_payload(self):
        f=self.root/'input.log'
        f.write_bytes(b'one\none\n')
        digest=ledger.hashes(f)[0]
        key='raw/demo/2026/01/02/12.segment.abcdefgh.'+digest+'.log'
        with patch.object(ledger,'S3') as client:
            client.return_value.put.side_effect=[{},TimeoutError(),{}]
            with self.assertRaises(TimeoutError):
                ledger.record('s3',self.root,f,f,key,digest)
            ledger.record('s3',self.root,f,f,key,digest)
            self.assertEqual(client.return_value.put.call_count,3)
        rec=json.loads((self.root/'receipts'/(key+'.json')).read_bytes())
        self.assertEqual(rec['duplicates'],1)
        file=self.root/key
        file.parent.mkdir(parents=True)
        file.write_bytes(f.read_bytes())
        restore.restore(rec,self.root,self.root/'dest')
        self.assertEqual((self.root/'dest'/key).read_bytes(),f.read_bytes())
        file.write_bytes(b'bad')
        with self.assertRaises(ValueError):
            restore.restore(rec,self.root,self.root/'dest2')

    @patch.object(quality,'loki_metrics',return_value={'wal':0})
    @patch.object(quality,'last_timestamp',return_value={'demo':1780000000})
    @patch.object(quality,'telemetry',return_value={})
    @patch.object(quality,'counts',return_value={'demo':1})
    def test_gap_survives_empty_batch(self,*mocks):
        (self.root/'spool').mkdir()
        now=1780000000
        state=quality.snapshot(['demo'],now,{},self.root)
        self.assertEqual(state['issues']['gaps'],1)
        self.assertIn('spool-demo',state['issues'])
        state=quality.snapshot(['demo'],now+60,state,self.root)
        self.assertTrue(state['gaps'])
        path=self.root/'archive-state/receipts/raw/demo'/(quality.hour_path(state['target'])+'.segment.abc.json')
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(lines=1,key=path.relative_to(self.root/'archive-state/receipts').as_posix()[:-5],verified_at=now)))
        self.assertFalse(quality.snapshot(['demo'],now+120,state,self.root)['gaps'])

    def test_reminder_and_ack(self):
        tg=Mock()
        tg.send.return_value=17
        config=dict(token='1:test',chat=1,language='en')
        inc=monitor.Incidents(self.root/'state',config,tg)
        for t in (0,60,120,14399,14520,14600,57721):
            inc.check('a',True,'test',t)
        self.assertEqual(tg.send.call_count,3)
        inc.state['incidents']['a']['ack']=True
        inc.check('a',True,'test',200000)
        self.assertEqual(tg.send.call_count,3)
        inc.check('a',True,'test',200030,severity=2)
        self.assertEqual(tg.send.call_count,4)
        inc.check('a',False,'test',200060)
        tg.recover.assert_called_once()
