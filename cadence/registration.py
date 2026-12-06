"""Import-light registration; profile-bound work starts only in the bootstrap.

One daemon per immutable manager scope, plus a cross-process flock. Hooks in
non-gateway processes may still write inbox events; they never run the poller.
A gateway that does not serve the profile (Hermes loads every profile's plugins
at boot) opens nothing, holds no lock and delivers nothing for it.
"""
from contextlib import contextmanager
from pathlib import Path
import logging
import json
import threading
from .clock import format_timestamp
from . import serving

LOG=logging.getLogger('cadence')
_RUNTIMES={}
_GUARD=threading.RLock()
HOOKS=('pre_tool_call','pre_gateway_dispatch','gateway_platform_event','pre_llm_call',
       'pre_api_request','post_api_request','accept_empty_reply','transform_llm_output','on_session_end','agent_loop_stopped',
       'on_session_reset','kanban_task_completed','kanban_task_blocked',
       'on_kanban_worker_exited','subagent_stop','api_request_error')
EVENTS={'kanban_task_completed':'kanban_completed','kanban_task_blocked':'kanban_blocked',
        'on_kanban_worker_exited':'kanban_worker_exited','subagent_stop':'subagent_done',
        'api_request_error':'api_error'}


@contextmanager
def home_scope(home):
    reset=token=None
    try:
        from hermes_constants import set_hermes_home_override,reset_hermes_home_override
        token=set_hermes_home_override(home)
        reset=reset_hermes_home_override
    except Exception:
        pass
    try: yield
    finally:
        if reset is not None: reset(token)


class Runtime:
    def __init__(self,ctx,*,clock=None,bootstrap_interval=2,tick_interval=5):
        from .clock import SystemClock
        self.ctx=ctx
        self.home=Path(ctx._manager.home_path)
        self.scope=ctx._manager.scope_key
        self.clock=clock or SystemClock()
        self.boot_at=self.clock.now()
        self.settings_error=''
        self._last_good=None
        self._policy_lock=threading.Lock()
        self.bootstrap_interval,self.tick_interval=bootstrap_interval,tick_interval
        self._engine=None
        self._engine_lock=threading.RLock()
        self._wake=threading.Event()
        self._stop=threading.Event()
        self._thread=None
        self._threads=[]
        self._reconciled=False
        self._served_once=False
        self._runner=None
        self._last_tick_monotonic=None
        self._last_bootstrap_error=''
        self._started_monotonic=self.clock.monotonic()
        self.closed=False
        self._requests=None

    def get_requests(self):
        with self._engine_lock:
            if self._requests is None:
                from .requests import Requests
                self._requests=Requests(self.get_engine())
                self._engine.requests=self._requests
            return self._requests

    def request(self,args,**kwargs):
        if self.inactive(): return json.dumps({'error':'not_allowed'})
        try:
            with home_scope(self.home):
                return json.dumps(self.get_requests().handle(args,**kwargs),ensure_ascii=False)
        except Exception:
            LOG.warning('cadence request adapter failed',exc_info=True)
            return json.dumps({'error':'engine_unavailable'})

    def policy(self):
        from dataclasses import fields
        from .policy import Policy
        with self._policy_lock,home_scope(self.home):
            settings={f.name:self.ctx.get_config(f.name,getattr(Policy(),f.name))
                      for f in fields(Policy) if f.name not in {'clock','profile_timezone','interruption_capacity','interruption_initial','interruption_refill_seconds'}}
            interruptions = self.ctx.get_config('interruptions', {})
            if not isinstance(interruptions, dict):
                interruptions = {'capacity': 'invalid interruptions mapping'}
            settings['interruption_capacity'] = interruptions.get('capacity', 15)
            settings['interruption_initial'] = interruptions.get('initial', 15)
            rate = interruptions.get('refill_per_hour', 12)
            try:
                rate = float(rate) if not isinstance(rate, bool) else 0
                interval = 3600 / rate if rate > 0 else 0
            except (ValueError, TypeError, OverflowError):
                interval = 0
            settings['interruption_refill_seconds'] = interval
            profile=''
            try:
                from hermes_time import get_timezone_name
                profile=get_timezone_name()
            except Exception: pass
            errors={}
            try:
                policy=Policy.from_settings(settings,clock=self.clock,profile_timezone=profile)
            except (ValueError,TypeError,OverflowError):
                for key,value in list(settings.items()):
                    try: Policy.from_settings({key:value},clock=self.clock,profile_timezone=profile)
                    except (ValueError,TypeError,OverflowError) as exc:
                        errors[key]=str(exc)
                        if self._last_good is not None: settings[key]=getattr(self._last_good,key)
                        else: settings.pop(key)
                try: policy=Policy.from_settings(settings,clock=self.clock,profile_timezone=profile)
                except (ValueError,TypeError,OverflowError):
                    policy=self._last_good or Policy.from_settings({},clock=self.clock,profile_timezone=profile)
            self._last_good=policy
            self.settings_error=json.dumps([{'key':key,'reason':reason,'effective':getattr(policy,key)}
                                            for key,reason in errors.items()]) if errors else ''
            if self._engine is not None and self._engine.store.get_meta('settings_error')!=self.settings_error:
                self._engine.store.set_meta('settings_error',self.settings_error)
            return policy

    def get_engine(self):
        with self._engine_lock:
            if self.closed: raise RuntimeError('cadence runtime unloaded')
            if self._engine is None:
                from .store import Store
                from .poller import Poller
                with home_scope(self.home):
                    store=Store(self.home/'plugin-data/cadence/cadence.db',self.clock)
                    try:
                        self._engine=Poller(self.ctx,store,self.policy(),self.clock,boot_at=self.boot_at)
                        from .responsibilities import Responsibilities
                        self._engine.responsibilities=Responsibilities(self._engine)
                        if store.get_meta('settings_error')!=self.settings_error:
                            store.set_meta('settings_error',self.settings_error)
                    except BaseException:
                        store.close()
                        raise
                self._engine.refresh_policy=self.policy
                self._engine.restart=self.restart
                self._engine.signal=self._wake.set
                self._engine.needs_restart=self.needs_restart
                self._engine.runtime_status=self.status
            return self._engine

    def inactive(self):
        """Why this runtime must not act here, or ''. A gateway that never served this home touches
        nothing for it; one that served it earlier still settles that profile's own turns. Its
        poller stays off either way."""
        if self._served_once: return ''
        here=serving.state(self.ctx._manager)
        if here==serving.SERVED: self._served_once=True
        return serving.REASONS[here] if here in (serving.FOREIGN,serving.UNKNOWN) else ''

    def hook(self,name,**kwargs):
        try:
            if self.inactive(): return None
            with home_scope(self.home):
                if name=='pre_llm_call':
                    from .intake import delegated_child
                    if not delegated_child(kwargs.get('platform','')) and (self._thread is None or not self._thread.is_alive()):
                        self.restart()
                requests=self.get_requests()
                result=requests.hook(name,**kwargs)
                if result is not None: return result
                if name=='pre_tool_call': return None
                intake=self.get_engine().intake
                if name=='api_request_error': return intake.api_request_error(**kwargs)
                if name in EVENTS: return intake.event(EVENTS[name],**kwargs)
                return getattr(intake,name)(**kwargs)
        except Exception:
            LOG.warning('cadence hook adapter %s failed',name,exc_info=True)
            return None

    def tool(self,args,*,continuation=False,surface=None,**kwargs):
        try:
            reason=self.inactive()
            if reason: return json.dumps({'error':'engine_unavailable','reason':reason})
            with home_scope(self.home):
                tool = self.get_engine().tool
                if continuation:
                    from .follow_up import handle
                    self.get_engine().refresh()
                    return json.dumps(handle(tool,args,**kwargs),ensure_ascii=False)
                if surface:
                    result = self.get_engine().responsibilities.handle(surface,args,**kwargs)
                else:
                    result = tool.handle(args, **kwargs)
                # Convert stored wake records only at the model-facing JSON boundary.
                records = list(result.get('wakes', ()))
                records.extend(item['wake'] for item in result.get('results', [result]) if 'wake' in item)
                if records:
                    for record in records:
                        for name, value in record.items():
                            if name.endswith('_at') and isinstance(value, (float, int)):
                                record[name] = format_timestamp(value)
                return json.dumps(result, ensure_ascii=False)
        except Exception:
            LOG.warning('cadence tool adapter failed',exc_info=True)
            return json.dumps({'error':'engine_unavailable'})

    def command(self,raw_args):
        reason=self.inactive()
        if reason: return f'Cadence is inactive here: {reason}.'
        with home_scope(self.home):
            from .control import handle
            return handle(raw_args,self)

    def start(self):
        with self._engine_lock:
            if self.closed or self._thread and self._thread.is_alive(): return
            stop=threading.Event()
            self._stop=stop
            self._thread=threading.Thread(target=self._bootstrap,args=(stop,),name='cadence-bootstrap',daemon=True)
            self._threads.append(self._thread)
            self._started_monotonic=self.clock.monotonic()
            self._thread.start()

    def needs_restart(self):
        if self.closed: return False
        if self._thread is None or not self._thread.is_alive(): return True
        last=self._last_tick_monotonic if self._last_tick_monotonic is not None else self._started_monotonic
        return self.clock.monotonic()-last>180

    def status(self):
        if self._last_bootstrap_error: return {'state':'not running','reason':self._last_bootstrap_error}
        if self._thread is None or not self._thread.is_alive(): return {'state':'not running','reason':'bootstrap thread stopped'}
        here=serving.state(self.ctx._manager)
        if here in (serving.FOREIGN,serving.UNKNOWN): return {'state':'not running','reason':serving.REASONS[here]}
        if self._runner is None or self._runner._lock_file is None:
            return {'state':'not running','reason':'lock held elsewhere' if self._runner else 'bootstrap starting'}
        return None

    def restart(self):
        # Cooperative replacement: old thread retains its own lock until it
        # exits; the successor cannot claim while that lock is held.
        with self._engine_lock:
            if self.closed: return
            self._stop.set()
            self._wake.set()
            self._thread=None
            self.start()

    def _bootstrap(self,stop):
        runner=None
        next_tick=self.clock.monotonic()
        try:
            with home_scope(self.home):
                while not stop.is_set():
                    # Hermes stamps its injector on managers it does not serve; ask every step.
                    if serving.state(self.ctx._manager)!=serving.SERVED:
                        if runner: runner.release()
                        stop.wait(self.bootstrap_interval)
                        continue
                    self._served_once=True
                    if runner is None:
                        from .poller import Poller
                        e=self.get_engine()
                        runner=Poller(self.ctx,e.store,e.policy,self.clock,boot_at=self.boot_at)
                        from .responsibilities import Responsibilities
                        runner.responsibilities=Responsibilities(runner)
                        runner.interruption_buckets=e.interruption_buckets
                        runner.refresh_policy=self.policy
                        runner.process_start=not self._reconciled
                        self._runner=runner
                    if not runner.acquire():
                        stop.wait(30)
                        continue
                    self._reconciled=True
                    remaining=next_tick-self.clock.monotonic()
                    if remaining>0:
                        self._wake.wait(min(remaining,self.bootstrap_interval))
                        self._wake.clear()
                        continue
                    runner.tick()
                    self.get_requests().expire()
                    self._last_tick_monotonic=self.clock.monotonic()
                    self._last_bootstrap_error=''
                    next_tick=self.clock.monotonic()+self.tick_interval
        except Exception as exc:
            self._last_bootstrap_error=type(exc).__name__
            if self._engine:
                self._engine.store.set_meta('last_error',self._last_bootstrap_error)
            LOG.warning('cadence bootstrap stopped',exc_info=True)
        finally:
            if runner: runner.close()

    def close(self):
        with self._engine_lock:
            if self.closed: return
            self.closed=True
            self._stop.set()
            self._wake.set()
        for thread in self._threads:
            if thread is not threading.current_thread(): thread.join(timeout=.5)
        if self._engine:
            # This runtime's turns are abandoned even when a tick outlives the join below.
            from .poller import LOCAL_EPOCHS
            LOCAL_EPOCHS.discard(self._engine.epoch)
        # Do not close a connection under a still-running old tick.
        if self._engine and all(not t.is_alive() for t in self._threads):
            self._engine.close()
            self._engine.store.close()
        with _GUARD:
            if _RUNTIMES.get(self.scope) is self: _RUNTIMES.pop(self.scope,None)


def _register_surfaces(ctx,runtime):
    from .responsibilities import RESPONSIBILITY_SCHEMA, TRIGGER_SCHEMA, RESPOND_SCHEMA
    for schema in (RESPONSIBILITY_SCHEMA, TRIGGER_SCHEMA, RESPOND_SCHEMA):
        name=schema['name']
        ctx.register_tool(name=name,toolset='cadence',schema=schema,description=schema['description'],
            handler=lambda args,_name=name,**kw: runtime.tool(args,surface=_name,**kw) if runtime else json.dumps({'error':'engine_unavailable'}))
    from . import get_time, follow_up
    def read_clock(args, **kwargs):
        if runtime is None:
            return json.dumps({'error': 'engine_unavailable'})
        with home_scope(runtime.home):
            return json.dumps(get_time.handle(args, runtime.clock))
    ctx.register_tool(name='get_time',toolset='cadence',schema=get_time.SCHEMA,handler=read_clock,
                      description=get_time.SCHEMA['description'])
    ctx.register_tool(name='follow_up',toolset='cadence',schema=follow_up.SCHEMA,description=follow_up.DESCRIPTION,
                      handler=lambda args,**kw:runtime.tool(args,continuation=True,**kw) if runtime else json.dumps({'error':'engine_unavailable'}))
    from .requests import SCHEMA as REQUEST_SCHEMA,DESCRIPTION as REQUEST_DESCRIPTION
    ctx.register_tool(name='request',toolset='cadence',schema=REQUEST_SCHEMA,
                      handler=lambda args,**kw:runtime.request(args,**kw) if runtime else json.dumps({'error':'engine_unavailable'}),
                      description=REQUEST_DESCRIPTION)
    for name in HOOKS:
        def callback(_name=name,**kwargs):
            return runtime.hook(_name,**kwargs) if runtime else None
        # The available hold_stream registration buffers the entire profile.
        # Do not buffer ordinary replies; request setup speech is allowed.
        ctx.register_hook(name,callback)
    ctx.register_command(name='cadence',handler=lambda args:runtime.command(args) if runtime else 'Error: no profile runtime.',
                         description='Cadence wakes and watchers',args_hint='<action>')
    skill=getattr(ctx,'register_skill',None)
    if skill:
        skill('cadence-usage',Path(__file__).resolve().parents[1]/'skills/cadence-usage/SKILL.md',
              'Own responsibilities and explicit triggers in this chat, within owner budgets.')
        skill('cadence-report-problem',Path(__file__).resolve().parents[1]/'skills/cadence-report-problem/SKILL.md',
              'Cadence: report a bug or problem')


def register(ctx,**options):
    # Capability recording is import-light and does not create a runtime/thread.
    if not callable(getattr(ctx,'register_tool',None)): return None
    manager=getattr(ctx,'_manager',None)
    if manager is None or not getattr(manager,'home_path',None) or not getattr(manager,'scope_key',None):
        _register_surfaces(ctx,None)
        return None
    scope=manager.scope_key
    with _GUARD:
        runtime=_RUNTIMES.get(scope)
        if runtime is not None and not runtime.closed: return runtime
        runtime=Runtime(ctx,**options)
        _RUNTIMES[scope]=runtime
        try:
            _register_surfaces(ctx,runtime)
            cleanup=getattr(ctx,'on_unload',None)
            if cleanup: cleanup(runtime.close)
            runtime.start()
            return runtime
        except BaseException:
            runtime.close()
            raise
