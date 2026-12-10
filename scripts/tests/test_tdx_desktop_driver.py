"""Download UI errors must not be promoted to successful unattended runs."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock,patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools/tdx_desktop'))
from run_interactive import ensure_tdx_running
from run_once import Rehearsal,daily_download_script


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.job=Rehearsal(self.root,'20261026');self.job.event=Mock();self.job.action=Mock()

    def tearDown(self):self.tmp.cleanup()

    def packages(self,updates):
        path=self.root/'packages.json';path.write_text(json.dumps({'Count':148,'NeedsUpdate':updates}))
        self.job.fetch=Mock(return_value=path)

    def test_idle_daily_without_completion_is_failure(self):
        self.job.read_status=Mock(return_value={'Button':'开始下载','Status':'连接失败'})
        with self.assertRaises(RuntimeError):self.job.wait_daily()

    def test_quote_session_requires_recognized_preflight_and_confirmation(self):
        path=self.root/'session.json';path.write_text(json.dumps(dict(Mode='guest_requested')))
        self.job.fetch=Mock(return_value=path)
        with patch('run_once.ensure_tdx_running',return_value={'launched':False,'pid':1234}):
            self.job.ensure_quote_session()
            self.assertEqual(self.job.state['quote_session'],'guest_requested')
            self.assertFalse(self.job.state['client_launched'])
            self.assertEqual(self.job.action.call_count,2)
            path.write_text(json.dumps(dict(Mode='account_login')))
            with self.assertRaises(RuntimeError):self.job.ensure_quote_session()

    def test_quote_session_records_auto_launched_client(self):
        path=self.root/'session.json';path.write_text(json.dumps(dict(Mode='guest_requested')))
        self.job.fetch=Mock(return_value=path)
        with patch('run_once.ensure_tdx_running',return_value={'launched':True,'pid':5678}):
            self.job.ensure_quote_session()
        self.assertTrue(self.job.state['client_launched'])
        self.job.event.assert_any_call('client_launched',pid=5678)

    def test_ensure_tdx_running_skips_launch_when_already_running(self):
        with patch('run_interactive.remote',return_value=json.dumps({'Running':True,'Pid':4321})) as remote:
            status=ensure_tdx_running()
        self.assertEqual(status,{'launched':False,'pid':4321})
        remote.assert_called_once()

    def test_ensure_tdx_running_launches_and_unregisters_without_stopping_client(self):
        calls=[]
        responses=[
            json.dumps({'Running':False,'Exists':True}),
            '',
            json.dumps({'Running':False}),
            json.dumps({'Running':True,'Pid':9876}),
            '',
        ]
        def fake_remote(script,timeout=25):
            calls.append(script)
            return responses.pop(0)
        with patch('run_interactive.remote',side_effect=fake_remote), patch('run_interactive.time.sleep'):
            status=ensure_tdx_running(timeout=5)
        self.assertEqual(status,{'launched':True,'pid':9876})
        self.assertIn('Start-ScheduledTask',calls[1])
        self.assertIn('ExecutionTimeLimit ([TimeSpan]::Zero)',calls[1])
        self.assertIn('Unregister-ScheduledTask',calls[-1])
        self.assertNotIn('Stop-ScheduledTask',calls[-1])

    def test_ensure_tdx_running_rejects_missing_executable(self):
        with patch('run_interactive.remote',return_value=json.dumps({'Running':False,'Exists':False})):
            with self.assertRaisesRegex(RuntimeError,'executable missing'):
                ensure_tdx_running()

    def test_ensure_tdx_running_timeout_still_unregisters_without_stopping(self):
        calls=[]
        def fake_remote(script,timeout=25):
            calls.append(script)
            if len(calls)==1:return json.dumps({'Running':False,'Exists':True})
            if len(calls)==2:return ''
            if 'Unregister-ScheduledTask' in script:return ''
            return json.dumps({'Running':False})
        clock=iter([0.0,0.0,1.0,6.0])
        with patch('run_interactive.remote',side_effect=fake_remote), patch('run_interactive.time.sleep'), patch('run_interactive.time.monotonic',side_effect=clock):
            with self.assertRaises(TimeoutError):
                ensure_tdx_running(timeout=5)
        self.assertIn('Unregister-ScheduledTask',calls[-1])
        self.assertNotIn('Stop-ScheduledTask',calls[-1])

    def test_financial_close_guard_only_exempts_button_3_when_up_to_date(self):
        source=(Path(__file__).resolve().parents[1]/'tools/tdx_desktop/run_once.py').read_text(encoding='utf-8')
        self.assertIn('if($id -eq 3 -and $finUpToDate){continue}',source)
        restore=(Path(__file__).resolve().parents[1]/'tools/tdx_desktop/restore.ps1').read_text(encoding='utf-8')
        self.assertIn('AllChecked',restore)
        daily=(Path(__file__).resolve().parents[1]/'tools/tdx_desktop/download_daily.ps1').read_text(encoding='utf-8')
        self.assertIn('AllChecked',daily)

    def test_quote_session_accepts_reconnected_modes_and_preflight_uses_verified_reconnect(self):
        for mode in ('reconnected', 'reconnected_guest'):
            path=self.root/(mode+'.json');path.write_text(json.dumps(dict(Mode=mode)))
            self.job.fetch=Mock(return_value=path)
            with patch('run_once.ensure_tdx_running',return_value={'launched':False,'pid':1234}):
                self.job.ensure_quote_session()
            self.assertEqual(self.job.state['quote_session'],mode)
        preflight=(Path(__file__).resolve().parents[1]/'tools/tdx_desktop/session_preflight.ps1').read_text(encoding='utf-8')
        self.assertIn('[IntPtr]33143',preflight)
        self.assertIn('Control($confirm,7)',preflight)
        self.assertIn('客户端状态需要重置',preflight)
        self.assertNotIn('Control($confirm,6)',preflight)
        self.assertIn('[HQHOST]',preflight)

    def test_preflight_failure_does_not_touch_download_preferences(self):
        self.job.ensure_quote_session=Mock(side_effect=RuntimeError('No verified guest entry'))
        with self.assertRaises(RuntimeError):self.job.execute(self.root/'reference.sqlite',False)
        self.job.action.assert_not_called()
        self.assertTrue(self.job.state['settings_restore_not_needed'])
        self.assertFalse(self.job.state['passed'])

    def test_active_download_waits_for_real_completion(self):
        self.job.read_status=Mock(side_effect=[{'Button':'取消下载','Status':'100/9639'},
                                              {'Button':'开始下载','Status':'下载完毕.'}])
        with patch('run_once.time.sleep') as sleep:
            self.job.wait_daily();sleep.assert_called_once_with(20)
        self.assertEqual(self.job.read_status.call_count,2)

    def test_target_date_is_explicit_and_not_the_template_rehearsal_date(self):
        code=daily_download_script('20261027')
        self.assertIn("$targetDate='2026-10-27'",code)
        self.assertNotIn('2026-10-26',code)
        self.assertIn('CommitDateControl',code)

    def test_wrong_date_stops_only_a_download_started_by_this_job(self):
        self.job.date='20261027';self.job.state['daily_started_by_job']=True
        self.job.read_status=Mock(return_value={'Button':'取消下载','Status':'正在下载..[20261026-20261026] 16/9639'})
        with patch('run_once.time.sleep') as sleep:
            with self.assertRaisesRegex(RuntimeError,'date mismatch'):self.job.wait_daily()
        self.job.action.assert_called_once();sleep.assert_not_called()

    def test_resumed_foreign_download_is_not_cancelled_on_wrong_date(self):
        self.job.date='20261027'
        self.job.read_status=Mock(return_value={'Button':'取消下载','Status':'[20261026-20261026] 1/10'})
        with self.assertRaisesRegex(RuntimeError,'date mismatch'):self.job.wait_daily()
        self.job.action.assert_not_called()

    def test_matching_range_is_recorded(self):
        self.job.read_status=Mock(side_effect=[{'Button':'取消下载','Status':'[20261026-20261026] 1/10'}, {'Button':'开始下载','Status':'下载完毕.'}])
        with patch('run_once.time.sleep'):self.job.wait_daily()
        self.assertTrue(self.job.state['daily_range_verified'])

    def test_unchanged_financial_packages_do_not_wait_for_download(self):
        self.packages(0);self.job.read_status=Mock(side_effect=AssertionError('Should not poll a skipped transfer'))
        self.job.financial();self.job.read_status.assert_not_called()
        self.assertEqual(self.job.state['financial_packages']['needs_update'],0)

    def test_reenabled_financial_button_with_error_is_failure(self):
        self.packages(1);self.job.read_status=Mock(return_value={'Enabled':True,'Status':'下载失败'})
        with self.assertRaises(RuntimeError):self.job.financial()

    def test_capital_failure_is_recorded_without_changing_daily_acceptance(self):
        self.job.state['passed']=True
        with patch('run_once.collect',side_effect=RuntimeError('Cache is locked')):
            self.job.capture_capital()
        self.assertTrue(self.job.state['passed'])
        self.assertEqual(self.job.state['capital']['status'],'failed')

    def test_capital_capture_keeps_observation_unverified(self):
        result=dict(rows=100,issues=[],effective_date_verified=False)
        with patch('run_once.collect',return_value={'LocalPath':'snapshot.zip'}), patch('tdx_sync.shares.ingest_bundle',return_value=result) as ingest:
            self.job.capture_capital()
        self.assertEqual(self.job.state['capital']['status'],'observed')
        self.assertFalse(self.job.state['capital']['effective_date_verified'])
        ingest.assert_called_once_with('snapshot.zip',self.root/'validation/capital.sqlite')

if __name__=='__main__':unittest.main()
