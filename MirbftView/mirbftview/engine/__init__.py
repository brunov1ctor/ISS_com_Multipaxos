"""Engine — Classe Simulation que a UI consome.

Mantém a mesma API pública que o antigo qt/simulation.py para
compatibilidade com canvas, panels, app.
"""

from mirbftview.protocol.types import (
    Phase, MsgType, Node, Client, Group, Message, RequestInfo, EventLog,
)
from mirbftview.engine.state import SimState
from mirbftview.engine.tick import tick as _tick
from mirbftview.engine.phases import phase_client_send


class Simulation:
    """Fachada pública — mesma interface que o antigo qt/simulation.py."""

    def __init__(self):
        self._st = SimState()
        self._st.rebuild_managers()

    # ─── Propriedades delegadas (UI acessa diretamente) ───────────────────

    @property
    def nodes(self): return self._st.nodes
    @nodes.setter
    def nodes(self, v): self._st.nodes = v

    @property
    def clients(self): return self._st.clients
    @clients.setter
    def clients(self, v): self._st.clients = v

    @property
    def groups(self): return self._st.groups
    @groups.setter
    def groups(self, v): self._st.groups = v

    @property
    def messages(self): return self._st.messages
    @messages.setter
    def messages(self, v): self._st.messages = v

    @property
    def current_request(self): return self._st.current_request

    @property
    def phase(self): return self._st.phase

    @property
    def event_log(self): return self._st.event_log

    @property
    def info_text(self): return self._st.info_text
    @info_text.setter
    def info_text(self, v): self._st.info_text = v

    @property
    def num_buckets(self): return self._st.num_buckets
    @num_buckets.setter
    def num_buckets(self, v): self._st.num_buckets = v

    @property
    def paused(self): return self._st.paused

    @property
    def tick_count(self): return self._st.tick_count

    @property
    def bucket_meta(self): return self._st.bucket_meta
    @property
    def bucket_born(self): return self._st.bucket_born
    @property
    def instances(self): return self._st.instances
    @property
    def sn_history(self): return self._st.sn_history
    @property
    def pending_info(self): return self._st.pending_info
    @property
    def node_log(self): return self._st.node_log
    @property
    def node_held(self): return self._st.node_held

    def node_waiting(self, node_id: int) -> str:
        """O que o nó espera para aplicar o próximo item (ordem global)."""
        d = self._st.node_dec.get(node_id)
        return d["wait"] if d else ""

    def node_pending(self, node_id: int) -> list:
        """Itens decididos que o nó ainda não aplicou, em ordem de posição (ordem global)."""
        d = self._st.node_dec.get(node_id)
        return [e for _, e in sorted(d["ready"], key=lambda t: t[0])] if d else []

    def node_inversions(self, node_id: int):
        """Pares que este nó aplicou em ordem diferente de outro nó (ver engine/node_log.py)."""
        from mirbftview.engine.node_log import inversions
        return inversions(self._st, node_id)

    @property
    def round_count(self): return self._st.round_count

    def bucket_lists(self, node_id: int):
        """Buckets do nó (lista por bucket com os pedidos na ordem em que chegaram a ELE)."""
        from mirbftview.engine.phases import node_buckets
        return node_buckets(self._st, node_id)
    @property
    def bucket_leaving(self): return self._st.bucket_leaving

    # Counters expostos para painéis
    @property
    def _sn(self): return self._st.current_request.sn if self._st.current_request else 0
    @property
    def _committed(self): return self._st.committed
    @property
    def _checkpoints_done(self): return self._st.checkpoints_done
    @property
    def _last_checkpoint(self): return self._st.last_checkpoint_sn
    @property
    def _checkpoint_interval(self): return self._st.checkpoint_interval
    @_checkpoint_interval.setter
    def _checkpoint_interval(self, v): self._st.checkpoint_interval = v
    @property
    def group_commit_count(self): return self._st.group_commit_count

    # GroupState.data por grupo (API de cliente -- ver orderer/statemachine.go), exposto pro
    # GroupStatePanel
    @property
    def group_kv(self): return self._st.group_kv

    # Epoch manager exposto para painéis
    @property
    def epoch_mgr(self): return self._st.epoch_mgr

    # Commit history for visual chain
    @property
    def commit_history(self): return self._st.commit_history

    # Pipeline: requests ativas
    @property
    def active_requests(self): return self._st.active_requests

    # Steady-state flag
    @property
    def prepared(self): return self._st.prepared

    # Batch fill (visual)
    @property
    def batch_fill(self): return self._st.batch_fill
    @property
    def batch_visual_size(self): return self._st.batch_visual_size

    # Visual events (cross-panel flash effects)
    @property
    def visual_events(self): return self._st.visual_events

    # Bucket thought bubbles
    @property
    def bucket_bubbles(self): return self._st.bucket_bubbles

    # ─── Controles ────────────────────────────────────────────────────────

    def start(self):
        self._st.paused = False
        self._st.step_mode = False
        if self._st.phase in (Phase.IDLE, Phase.DONE):
            from mirbftview.engine.tick import _spawn_batch
            _spawn_batch(self._st)

    def pause(self):
        self._st.paused = True

    def resume(self):
        self._st.paused = False

    def toggle_pause(self):
        if self._st.paused:
            self.resume()
        else:
            self.pause()

    def set_step_mode(self, enabled: bool):
        self._st.step_mode = enabled
        self._st.paused = enabled

    def step_next(self):
        self._st.advance_flag = True

    def set_speed(self, speed: float):
        self._st.speed = max(0.05, min(2.0, speed))

    def reset(self):
        self._st.reset()

    @property
    def scenario_ended(self) -> bool:
        """Cenário didático que chegou ao fim (a simulação fica parada)."""
        from mirbftview.engine import node_log
        return node_log.encerrado(self._st)

    def tick(self):
        _tick(self._st)

    def inject_client_command(self, client_id: int, raw_text: str) -> str:
        """Comando manual digitado na bolinha de um cliente (ver NetworkCanvas, duplo-clique).
        Devolve "" em caso de sucesso, ou uma mensagem de erro pra mostrar na UI."""
        from mirbftview.engine.tick import inject_client_command as _inject
        return _inject(self._st, client_id, raw_text)

    def handle_overload_command(self, raw_text: str):
        """"overload <all|grupo> <duração>" -- liga a geração automática de GET por um
        tempo (ver tick.py:handle_overload_command). Devolve (linhas, erro); (None, None) se
        raw_text não é um comando overload."""
        from mirbftview.engine.tick import handle_overload_command as _overload
        return _overload(self._st, raw_text)

    @property
    def overload_active(self) -> bool:
        return self._st.overload_active

    def simulate_api_response(self, group_id: int, payload: str, result=None):
        """O que "orderingclient put/get/delete" realmente imprimiria pra essa
        resposta -- usado pro popup de inspeção da mensagem COMMIT_NOTIFY (ver NetworkCanvas).
        `result`: ver tick.py:simulate_api_response (só importa pro APIDELETE). None se o
        payload não é um comando da API (tráfego normal do benchmark)."""
        from mirbftview.engine.tick import simulate_api_response as _sim
        return _sim(self._st, group_id, payload, result)

    def local_command_output(self, raw_text: str):
        """"ls"/"help" digitados no campo de comando -- não entram no pipeline de protocolo
        (não existem na vida real como tal: "help" não conecta, "ls" não usa consenso). Devolve
        as linhas de saída (lista de str) se raw_text é um desses, ou None senão."""
        from mirbftview.engine.tick import local_command_output as _local
        return _local(self._st, raw_text)

    # ─── Ações especiais ──────────────────────────────────────────────────

    def kill_node(self, node_id: int):
        """Simula falha de um nó (para demonstrar view change)."""
        for n in self._st.nodes:
            if n.id == node_id:
                n.is_alive = False
        self._st.view_change_mgr.kill_node(node_id)

    def revive_node(self, node_id: int):
        for n in self._st.nodes:
            if n.id == node_id:
                n.is_alive = True

    # ─── Configuração (usado pelo config_panel) ──────────────────────────

    def apply_config(self, **kwargs):
        """Aplica configuração e reconstrói managers."""
        if 'num_buckets' in kwargs:
            self._st.num_buckets = kwargs['num_buckets']
        if 'segment_length' in kwargs:
            self._st.segment_length = kwargs['segment_length']
        if 'batch_size' in kwargs:
            self._st.batch_size = kwargs['batch_size']
        if 'batch_timeout_ticks' in kwargs:
            self._st.batch_timeout_ticks = kwargs['batch_timeout_ticks']
        if 'checkpoint_interval' in kwargs:
            self._st.checkpoint_interval = kwargs['checkpoint_interval']
        if 'leader_policy' in kwargs:
            self._st.leader_policy = kwargs['leader_policy']
        if 'view_change_timeout' in kwargs:
            self._st.view_change_timeout = kwargs['view_change_timeout']
        self._st.node_buckets = {}
        self._st.bucket_born.clear()
        self._st.rebuild_managers()

    # ── Cenários (toggles) ─────────────────────────────────────────
    def get_scenario(self, key: str) -> bool:
        return self._st.scenarios.get(key, False)

    def set_scenario(self, key: str, enabled: bool, label: str = ""):
        if enabled:  # um cenário por vez: desliga os outros
            for k, on in list(self._st.scenarios.items()):
                if on and k != key:
                    self._st.scenarios[k] = False
                    self._st.log_event(Phase.SCENARIO, "Cenario", f"[DESLIGADO] {k}", "accent")
        self._st.scenarios[key] = enabled
        if enabled:  # (re)arma: dispara de novo no 2º lote a partir de agora
            self._st.scen_done.discard(key)
            self._st.scen_seen.pop(key, None)
            if key == "commit_atrasado":
                self._st.order_demo = 0
            if key == "single_request":
                self._st.single_demo = 0
                self._st.single_iso = None
        status = "LIGADO" if enabled else "DESLIGADO"
        name = label or key
        self._st.log_event(Phase.SCENARIO, "Cenario", f"[{status}] {name}", "accent")

    # step_mode e paused expostos para ControlBar
    @property
    def _paused(self): return self._st.paused
    @_paused.setter
    def _paused(self, v): self._st.paused = v

    @property
    def _step_mode(self): return self._st.step_mode
    @_step_mode.setter
    def _step_mode(self, v): self._st.step_mode = v
