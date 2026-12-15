"""Real client -> FastAPI -> real manager/in-memory repository; never broker orders.
These tests do not establish live VPS/PostgreSQL/Telegram connectivity.
"""
import asyncio
import io
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import urllib.error
import jwt
import psycopg
import pytest
from fastapi.testclient import TestClient
from autotrade.api.app import create_app
from autotrade.tests.fakes import Env
from autotrade.trading.experiment import ExperimentConfig, ExperimentState
from autotrade.trading.models import TradingSettings, TradeRecord
from autotrade.trading.shadow import create_shadow_record
from autotrade.trading.worker import WorkerStatus
from autotrade_client import AutotradeClient, AutotradeError, AutotradeRoster
from autotrade_commands import AutotradeCommands
from lab_diagnostics import scope, event
from subscriber_store import SubscriberStore
from telegram_bot import TelegramCommandHandler
from tests.test_strategy_lab_telegram import FakeTelegramClient

SECRET = 'x' * 40  # test-only signing secret
UID = 9999

def setup():
    env = Env()
    http = TestClient(create_app(env.rt, background=False), raise_server_exceptions=False)
    requests = []
    def opener(req, timeout):
        requests.append(req)
        response = http.request(req.method, req.full_url, headers=dict(req.header_items()), content=req.data)
        if response.status_code >= 400:
            raise urllib.error.HTTPError(req.full_url, response.status_code, 'test failure', {}, io.BytesIO(response.content))
        raw = io.BytesIO(response.content)
        raw.status = response.status_code
        return raw
    client = AutotradeClient('http://testserver', SECRET, opener=opener)
    return env, client, requests, http

def worker():
    w = SimpleNamespace(settings=TradingSettings(mode='demo'), _client_is_demo=True, _broker=object(), status=WorkerStatus.RUNNING, experiment=None, experiment_state=None)
    def set_exp(exp):
        w.experiment = exp
        w.experiment_state = ExperimentState(exp) if exp else None
    w.set_experiment = set_exp
    w.get_experiment = lambda: w.experiment
    return w

@pytest.mark.asyncio
async def test_real_client_methods_and_authenticated_contract():
    env, c, reqs, _ = setup()
    assert hasattr(c, 'get_lab_stats') and not hasattr(AutotradeRoster(c), 'get_lab_stats')
    await c.save_lab_experiment({'id': 'alpha', 'name': 'Alpha'}, admin_uid=UID)
    assert (await c.list_lab_experiments(admin_uid=UID))[0]['id'] == 'alpha'
    data = await c.get_lab_stats('a&b', admin_uid=UID)
    assert data['actual']['total_trades'] == 0
    req = reqs[-1]
    assert req.method == 'GET' and req.full_url.endswith('experiment_id=a%26b')
    claims = jwt.decode(req.get_header('Authorization').split()[1], SECRET, algorithms=['HS256'])
    assert claims['sub'] == 'tg:9999' and claims['role'] == 'admin'

@pytest.mark.asyncio
@pytest.mark.parametrize('kind,status', [('invalid',401), ('user',403), ('login',403)])
async def test_backend_authentication_rejected(kind,status):
    _, c, _, http = setup()
    token = 'invalid' if kind == 'invalid' else c.token(UID, scope='login' if kind == 'login' else 'full')
    for path in ('stats', 'stats/reset', 'experiment/alpha/start', 'experiment/alpha/pause', 'experiment/alpha/stop'):
        method = 'GET' if path == 'stats' else 'POST'
        assert http.request(method, '/admin/lab/' + path, headers={'Authorization': 'Bearer ' + token}).status_code == status

@pytest.mark.asyncio
async def test_missing_admin_identity_rejected_without_request():
    _, c, reqs, _ = setup()
    with pytest.raises(AutotradeError) as error: await c.list_lab_experiments()
    assert error.value.status == 403 and not reqs

@pytest.mark.asyncio
async def test_endpoint_and_method_errors():
    _, c, _, _ = setup()
    for method, path, status in [('GET','/admin/lab/not-present',404), ('POST','/admin/lab/stats',405)]:
        with pytest.raises(AutotradeError) as error:
            await c._call(method, path, UID, admin=True)
        assert error.value.status == status

@pytest.mark.asyncio
@pytest.mark.parametrize('exc', [TimeoutError(), urllib.error.URLError('test unavailable')])
async def test_network_failures(exc):
    def failed(*a, **k): raise exc
    c = AutotradeClient('http://testserver', SECRET, opener=failed)
    with pytest.raises(AutotradeError) as error: await c.get_lab_stats(admin_uid=UID)
    assert error.value.status == 0 and error.value.code == 'unreachable'

@pytest.mark.asyncio
@pytest.mark.parametrize('body', [b'not json', b'[]', b'null', b'{"actual":[],"shadow":{}}'])
async def test_invalid_json_and_structure(body):
    c = AutotradeClient('http://testserver', SECRET, opener=lambda *a,**k:io.BytesIO(body))
    with pytest.raises(AutotradeError) as error: await c.get_lab_stats(admin_uid=UID)
    assert error.value.code == 'invalid_response'

@pytest.mark.asyncio
async def test_start_pause_resume_stop_preserve_limits_no_orders():
    env,c,_,_ = setup()
    w = worker(); env.rt.manager._workers['tg:9999'] = w
    await env.repo.save_experiment(ExperimentConfig(id='alpha',name='Alpha',max_trades=5))
    started = await c.start_lab_experiment('alpha',admin_uid=UID)
    w.experiment_state.trades_count = 3
    w.experiment_state.cumulative_loss = 2
    await c.pause_lab_experiment('alpha',admin_uid=UID)
    assert w.experiment is None and (await env.repo.get_experiment('alpha')).status == 'paused'
    resumed = await c.start_lab_experiment('alpha',admin_uid=UID)
    assert resumed['started_at'] == started['started_at']
    assert w.experiment_state.trades_count == 3 and w.experiment_state.cumulative_loss == 2
    await c.stop_lab_experiment('alpha',admin_uid=UID)
    assert w.experiment is None and (await env.repo.get_experiment('alpha')).status == 'stopped'

@pytest.mark.asyncio
@pytest.mark.parametrize('bad', ['absent','live','unverified','disconnected'])
async def test_start_requires_genuine_demo(bad):
    env,c,_,_ = setup(); w=worker()
    if bad != 'absent': env.rt.manager._workers['tg:9999'] = w
    if bad == 'live': w.settings=TradingSettings(mode='live')
    if bad == 'unverified': w._client_is_demo=False
    if bad == 'disconnected': w._broker=None
    await env.repo.save_experiment(ExperimentConfig(id='alpha',name='Alpha'))
    with pytest.raises(AutotradeError) as error: await c.start_lab_experiment('alpha',admin_uid=UID)
    assert error.value.status == 400
    assert (await env.repo.get_experiment('alpha')).status == 'draft'

@pytest.mark.asyncio
@pytest.mark.parametrize('exp_id', [None, ''])
async def test_missing_experiment_id(exp_id):
    _,c,reqs,_=setup()
    with pytest.raises(AutotradeError): await c.start_lab_experiment(exp_id,admin_uid=UID)
    assert not reqs

@pytest.mark.asyncio
async def test_actual_shadow_reset_and_user_isolation():
    env,c,_,_=setup(); user='tg:9999'; now=env.clock.utcnow()
    env.repo.trades.append(TradeRecord(user_id=user,client_ref='one',mode='demo',asset='EURUSD_otc',direction='CALL',stake=1,expiry_seconds=60,status='settled',outcome='win',profit=.85,opened_at=now-timedelta(seconds=10)))
    env.repo.shadow_records.append(create_shadow_record('alpha',user,'EURUSD_otc','CALL','PUT',now-timedelta(seconds=10),60))
    before=await c.get_lab_stats(admin_uid=UID)
    assert before['actual']['total_trades']==1 and before['actual']['net_pnl']==.85
    assert before['shadow']['total_records']==1
    assert (await c.get_lab_stats(admin_uid=1111))['actual']['total_trades']==0
    reset=await c.reset_lab_stats(admin_uid=UID)
    assert reset['stats_baseline_at']==now.timestamp()
    after=await c.get_lab_stats(admin_uid=UID)
    assert after['actual']['total_trades']==0 and after['shadow']['total_records']==0
    assert len(env.repo.trades)==1 and len(env.repo.shadow_records)==1
    assert await env.repo.get_lab_baseline(user)==now.timestamp()

@pytest.mark.asyncio
@pytest.mark.parametrize('exc,code', [(psycopg.errors.UndefinedTable('SECRET'),'database_missing_table'), (psycopg.errors.InsufficientPrivilege('SECRET'),'database_permission'),(psycopg.OperationalError('SECRET'),'database_failure'),(RuntimeError('SECRET'),'operation_failure')])
async def test_database_and_manager_failures_sanitized(exc,code,caplog):
    env,c,_,_=setup()
    env.repo.get_all_trades_for_stats=AsyncMock(side_effect=exc)
    with caplog.at_level('INFO'), pytest.raises(AutotradeError) as error:
        await c.get_lab_stats(admin_uid=UID)
    assert error.value.code==code
    assert 'SECRET' not in caplog.text and 'SECRET' not in error.value.message
    assert 'LAB_OPERATION_FAILED' in caplog.text

@pytest.mark.asyncio
@pytest.mark.parametrize('action,expected', [('stats','Statistics'),('shadow','Shadow Tracking'),('experiments','Experiments'),('reset','Reset Statistics Reporting Baseline?'),('reset:confirm','Statistics Baseline Reset'),('start:alpha','Experiment Started'),('pause:alpha','Experiment Paused'),('stop:alpha','Stop Experiment'),('stop:confirm:alpha','Experiment Stopped'),('menu','Strategy Laboratory'),('refresh','Strategy Laboratory')])
async def test_real_telegram_callback_pipeline(action,expected,caplog):
    env,c,reqs,_=setup(); env.rt.manager._workers['tg:9999']=worker()
    await env.repo.save_experiment(ExperimentConfig(id='alpha',name='Alpha'))
    tg=FakeTelegramClient(); h=TelegramCommandHandler(tg,SubscriberStore(':memory:'),admin_id=UID,admin_chat_id=UID)
    h.autotrade=AutotradeCommands(client=c,send=h._autotrade_send)
    update={'callback_query':{'id':'test','from':{'id':UID},'message':{'message_id':100,'chat':{'id':UID}},'data':'lab:'+action}}
    with caplog.at_level('INFO'):
        await h._handle_update(update)
        tasks=list(getattr(h,'_nav_tasks',set()))
        if tasks: await asyncio.gather(*tasks)
    assert 'test' in tg.answered_callbacks
    text=tg.last_message()['text']
    assert expected in text and "Sorry, that didn't work" not in text
    events=[json.loads(record.message) for record in caplog.records if record.name=='gbot.lab']
    assert len({e['correlation_id'] for e in events})==1
    assert any(e['event']=='LAB_OPERATION_COMPLETED' for e in events)
    if reqs: assert reqs[-1].get_header('X-lab-correlation-id')==events[0]['correlation_id']

@pytest.mark.asyncio
async def test_unexpected_callback_failure_has_reference_not_generic(caplog):
    _,c,_,_=setup(); c.get_lab_stats=AsyncMock(side_effect=AttributeError('SECRET'))
    tg=FakeTelegramClient(); commands=AutotradeCommands(client=c,send=tg.send_message)
    with caplog.at_level('INFO'): await commands.handle('at_lab',UID,UID,'stats',is_admin=True)
    assert 'Reference:' in tg.last_message()['text']
    assert "Sorry, that didn't work" not in tg.last_message()['text']
    assert 'AttributeError' in caplog.text and 'SECRET' not in caplog.text

@pytest.mark.asyncio
async def test_unauthorized_constructed_callback_and_reset():
    _,c,reqs,_=setup();tg=FakeTelegramClient();h=TelegramCommandHandler(tg,SubscriberStore(':memory:'),admin_id=UID,admin_chat_id=UID)
    h.autotrade=AutotradeCommands(client=c,send=h._autotrade_send)
    await h._handle_update({'callback_query':{'id':'bad','from':{'id':1111},'message':{'message_id':100,'chat':{'id':1111}},'data':'lab:reset:confirm'}})
    await h.autotrade.handle('at_lab',1111,1111,'start:alpha',is_admin=False)
    assert not reqs and tg.last_message() is None

@pytest.mark.asyncio
async def test_telegram_response_failure_logged(caplog):
    _,c,_,_=setup()
    commands=AutotradeCommands(client=c,send=AsyncMock(side_effect=RuntimeError('SECRET')))
    with caplog.at_level('INFO'): await commands.handle('at_lab',UID,UID,'stats',is_admin=True)
    assert 'telegram_response' in caplog.text and 'telegram_delivery' in caplog.text
    assert 'SECRET' not in caplog.text

@pytest.mark.asyncio
async def test_back_navigation_and_command_menu():
    _,c,_,_=setup(); tg=FakeTelegramClient();h=TelegramCommandHandler(tg,SubscriberStore(':memory:'),admin_id=UID,admin_chat_id=UID)
    h.autotrade=AutotradeCommands(client=c,send=h._autotrade_send)
    await h._dispatch('at_lab',UID,sender_id=UID)
    assert 'Strategy Laboratory' in tg.last_message()['text']
    await h._navigate(UID,'main',UID)
    assert 'G-Bot' in tg.last_message()['text']

def test_diagnostics_allowlist_and_bad_correlation(caplog):
    with caplog.at_level('INFO'),scope('stats','SECRET') as cid:
        event('LAB_CALLBACK_RECEIVED',password='SECRET',token='SECRET',experiment_id='SECRET/+')
    assert len(cid)==32 and 'SECRET' not in caplog.text
