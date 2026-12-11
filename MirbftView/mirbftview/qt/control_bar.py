"""ControlBar — controles de simulação."""

from PySide6.QtWidgets import (
    QWidget, QHBoxLayout, QPushButton, QLabel, QSlider, QSizePolicy,
    QMenu, QWidgetAction, QCheckBox
)
from PySide6.QtCore import Qt, Signal, QTimer

from mirbftview.qt.theme import C
from mirbftview.qt.simulation import Simulation, Phase


class ControlBar(QWidget):
    """Controles: Iniciar, Pausar, Próximo, Reset, Config + velocidade."""

    config_toggled = Signal()
    reset_requested = Signal()
    log_toggled = Signal()

    def __init__(self, sim: Simulation, parent=None):
        super().__init__(parent)
        self.sim = sim
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setMinimumHeight(40)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(6)

        title = QLabel("MirBFT View")
        title.setStyleSheet(f"color: {C['primary']}; font-size: 12pt; font-weight: bold;")
        layout.addWidget(title)
        layout.addSpacing(8)

        self._btn_play = self._make_btn("\u25b6 Iniciar", "primary", self._toggle_play)
        layout.addWidget(self._btn_play)
        # O engine também pausa sozinho (fim de cenário): o botão acompanha.
        self._sync = QTimer(self)
        self._sync.timeout.connect(self._sync_play)
        self._sync.start(250)
        self._btn_next = self._make_btn("\u23ed Pr\u00f3ximo", None, self._next)
        layout.addWidget(self._btn_next)
        self._btn_reset = self._make_btn("\u21ba Reset", None, self._reset)
        layout.addWidget(self._btn_reset)
        layout.addSpacing(8)

        lbl = QLabel("Velocidade:")
        lbl.setStyleSheet(f"color: {C['text3']}; font-size: 8pt;")
        layout.addWidget(lbl)

        self._slider = QSlider(Qt.Horizontal)
        self._slider.setRange(5, 150)
        self._slider.setValue(30)
        self._slider.setMinimumWidth(60)
        self._slider.setMaximumWidth(150)
        self._slider.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._slider.valueChanged.connect(self._on_speed)
        layout.addWidget(self._slider)

        self._speed_lbl = QLabel("0.3x")
        self._speed_lbl.setStyleSheet(f"color: {C['accent']}; font-size: 9pt; font-weight: bold;")
        self._speed_lbl.setMinimumWidth(30)
        layout.addWidget(self._speed_lbl)
        layout.addStretch()

        self._btn_scenarios = QPushButton("Cen\u00e1rios")
        self._btn_scenarios.clicked.connect(self._show_scenarios_menu)
        layout.addWidget(self._btn_scenarios)

        self._btn_log = QPushButton("Log")
        self._btn_log.clicked.connect(lambda: self.log_toggled.emit())
        layout.addWidget(self._btn_log)

        self._btn_config = self._make_btn("\u2699 Config", None, lambda: self.config_toggled.emit())
        layout.addWidget(self._btn_config)

        self._mode_lbl = QLabel("Modo: Passo a passo")
        self._mode_lbl.setStyleSheet(f"color: {C['text3']}; font-size: 8pt;")
        layout.addWidget(self._mode_lbl)

    def _make_btn(self, text, obj_name, callback):
        b = QPushButton(text)
        if obj_name:
            b.setObjectName(obj_name)
        b.clicked.connect(callback)
        return b

    def _toggle_play(self):
        if self.sim.phase in (Phase.IDLE, Phase.DONE):
            self.sim.start()
            self._btn_play.setText("\u23f8 Pausar")
            self._mode_lbl.setText("Modo: Cont\u00ednuo")
        elif self.sim.paused:
            self.sim.toggle_pause()
            self._btn_play.setText("\u23f8 Pausar")
            self._mode_lbl.setText("Modo: Cont\u00ednuo")
        else:
            self.sim.toggle_pause()
            self._btn_play.setText("\u25b6 Retomar")
            self._mode_lbl.setText("PAUSADO")

    FIM_MS = 4000   # tempo para ver o estado final antes do Reset automático

    def _sync_play(self):
        if self.sim.paused and self._btn_play.text() == "⏸ Pausar":
            self._btn_play.setText("▶ Retomar")
            self._mode_lbl.setText("PAUSADO")
        if self.sim.scenario_ended and not getattr(self, "_fim_agendado", False):
            # Fim do cenário: mostra o estado final e depois faz o mesmo que o botão Reset.
            self._fim_agendado = True
            self._mode_lbl.setText("Fim do cenário: Reset em 4 s")
            QTimer.singleShot(self.FIM_MS, self._reset_fim)

    def _reset_fim(self):
        self._fim_agendado = False
        if self.sim.scenario_ended:
            self._reset()
            self._mode_lbl.setText("Cenário concluído")

    def _next(self):
        if self.sim.phase in (Phase.IDLE, Phase.DONE):
            self.sim.start()
        self.sim._paused = True
        self.sim._step_mode = True
        self.sim.step_next()
        self._btn_play.setText("\u25b6 Retomar")
        self._mode_lbl.setText("Modo: Passo a passo")

    def _reset(self):
        self.sim.reset()
        self._btn_play.setText("\u25b6 Iniciar")
        self._mode_lbl.setText("Resetado")
        self.reset_requested.emit()

    def _on_speed(self, val):
        speed = val / 100.0
        self.sim.set_speed(speed)
        self._speed_lbl.setText(f"{speed:.1f}x")

    def _show_scenarios_menu(self):
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background: rgba(10,18,36,0.95); border: 1px solid rgba(255,255,255,0.15); "
            f"border-radius: 8px; padding: 6px; }}"
            f"QMenu::item {{ color: {C['text']}; padding: 4px 12px; }}"
            f"QCheckBox {{ color: {C['text']}; font-size: 9pt; spacing: 6px; padding: 4px 8px; }}"
            f"QToolTip {{ background: rgba(10,18,36,0.98); color: {C['text']}; "
            f"border: 1px solid rgba(255,255,255,0.2); padding: 6px; font-size: 8pt; }}"
        )
        scenarios = [
            ("single_request", "Uma mensagem por vez (didatico)",
             "Duas rodadas em G0, uma mensagem por vez:\n"
             "1) um cliente manda put; so o SN 0 de G0 anda ate a resposta;\n"
             "2) G0 para e os outros grupos decidem os seus SNs (vazios);\n"
             "3) o cliente manda get da mesma chave; so o SN 4 anda. O SN 4\n"
             "so e entregue porque os SNs menores dos outros grupos ja foram.\n"
             "Na resposta do get a simulacao pausa. Nao precisa de overload."),
            ("timeout", "Timeout / Retransmissao",
             "No 2o lote proposto, simula o lider nao recebendo quorum\n"
             "de ACCEPTED a tempo e retransmitindo o ACCEPT (acceptRtxEvery\n"
             "no codigo real). Mecanismo real de tolerancia a mensagens\n"
             "perdidas ou atrasadas — reenviar e seguro, duplicatas sao\n"
             "ignoradas pelo protocolo."),
            ("node_failure", "Falha de no",
             "No 2o lote proposto, o lider da instancia cai DE VEZ antes do\n"
             "ACCEPT (some da tela). Como no codigo Go, os grupos de dados\n"
             "nao trocam de lider e ninguem preenche o SN dele: o grupo\n"
             "para de ordenar. Como cada no entrega os SNs dos seus grupos\n"
             "em ordem, todo no desse grupo para de entregar (e de responder)\n"
             "TODOS os seus grupos. Os outros grupos seguem decidindo, mas\n"
             "so os nos fora do grupo parado seguem entregando.\n"
             "Queda de seguidor nao para o grupo."),
            ("checkpoint_force", "Checkpoint a cada commit",
             "Forca um CHECKPOINT depois de toda unica decisao, em vez de\n"
             "esperar o intervalo normal (checkpoint_interval dividido\n"
             "pelo numero de grupos, por padrao 80 commits no total). O\n"
             "checkpoint e POR GRUPO e sem mensagem nova (o proprio COMMIT\n"
             "ja prova durabilidade) -- isso so exagera a frequencia para\n"
             "voce ver o evento sem esperar. No MultiPaxosMulticastOrderer,\n"
             "um checkpoint so permite truncar o log do grupo -- nao troca\n"
             "lider nem redistribui buckets (grupos sao estaticos)."),
            ("commit_atrasado", "Ordem global: COMMIT atrasado",
             "Envia sozinho put x / put y / get x / get y em dois grupos (G0 e G2)\n"
             "e atrasa o 1o COMMIT de G2 para um no que esta nos dois (Node 1).\n"
             "O Node 1 espera o SN de G2 antes de aplicar get x, e os nos 0 e 1\n"
             "aplicam na mesma ordem (ordem global).\n"
             "Clique nos nos para comparar. De Reset para ver desde o inicio."),
            ("batch_resurrect", "Batch Resurrect",
             "No 2o lote proposto, simula uma instancia desistindo de\n"
             "esperar quorum para uma posicao do log (mecanismo real de\n"
             "Eventual Progress): ela commita um valor nulo e devolve a\n"
             "fila do bucket as requisicoes ja cortadas em lote mas ainda\n"
             "nao decididas, para serem re-propostas depois."),
        ]
        boxes = {}

        def toggle(checked, k, lbl):
            self.sim.set_scenario(k, checked, lbl)
            if checked:  # só um cenário marcado por vez
                for other, b in boxes.items():
                    if other != k and b.isChecked():
                        b.blockSignals(True)
                        b.setChecked(False)
                        b.blockSignals(False)

        for key, label, tooltip in scenarios:
            cb = QCheckBox(label)
            cb.setChecked(self.sim.get_scenario(key))
            cb.setToolTip(tooltip)
            cb.toggled.connect(lambda checked, k=key, lbl=label: toggle(checked, k, lbl))
            boxes[key] = cb
            action = QWidgetAction(menu)
            action.setDefaultWidget(cb)
            menu.addAction(action)
        menu.exec(self._btn_scenarios.mapToGlobal(self._btn_scenarios.rect().bottomLeft()))
