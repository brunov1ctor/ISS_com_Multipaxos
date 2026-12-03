"""MirBFT View — Visualização educacional do protocolo."""

import sys
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QSplitter, QSizePolicy, QScrollArea, QFrame,
)
from PySide6.QtCore import Qt, QTimer, QPointF
from PySide6.QtGui import QResizeEvent

from mirbftview.qt.theme import STYLESHEET, C
from mirbftview.qt.widgets import GlassPanel, AmbientBackground
from mirbftview.qt.canvas import NetworkCanvas
from mirbftview.qt.panels import BucketsPanel, ExecutionPanel, CommitChainPanel, EventLogPanel, GroupStatePanel
from mirbftview.qt.config_panel import ConfigPanel
from mirbftview.qt.control_bar import ControlBar
from mirbftview.qt.simulation import Simulation

# Todo divisor de splitter (vertical ou horizontal) usa o MESMO estilo invisível em toda a
# janela -- antes alguns usavam uma barra branca semi-opaca (rgba(255,255,255,20)) e outros
# já eram transparentes, inconsistente e visualmente ruidoso. Arraste continua funcionando
# igual (o handle existe, só não é pintado).
_TRANSPARENT_SPLITTER_QSS = "QSplitter{background:transparent;} QSplitter::handle{background:transparent;}"


class MirBFTViewWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("MirBFT View — Visualização Educacional do Protocolo MultiPaxos/ISS")
        self.setMinimumSize(1100, 650)
        self.resize(1400, 820)

        self.sim = Simulation()
        self._build_ui()

    def _build_ui(self):
        central = AmbientBackground()
        self.setCentralWidget(central)
        self.setStyleSheet("QMainWindow, QMainWindow > QWidget { background: transparent; }")

        root = QVBoxLayout(central)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # ── Top: Controls ─────────────────────────────────────────────────────
        ctrl_shell = GlassPanel(radius=12, border_opacity=40)
        ctrl_layout = QVBoxLayout(ctrl_shell)
        ctrl_layout.setContentsMargins(0, 0, 0, 0)
        self._control_bar = ControlBar(self.sim)
        self._control_bar.config_toggled.connect(self._toggle_config)
        self._control_bar.reset_requested.connect(self._on_reset)
        self._control_bar.log_toggled.connect(self._toggle_log)
        ctrl_layout.addWidget(self._control_bar)
        root.addWidget(ctrl_shell)

        # ── Middle: Graph + Info panels ───────────────────────────────────────
        h_splitter = QSplitter(Qt.Horizontal)
        h_splitter.setHandleWidth(6)
        h_splitter.setStyleSheet(_TRANSPARENT_SPLITTER_QSS)

        # Left: Network graph with config overlay
        graph_shell = GlassPanel(radius=16, border_opacity=40)
        graph_shell.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        graph_layout = QVBoxLayout(graph_shell)
        graph_layout.setContentsMargins(0, 0, 0, 0)
        self._canvas = NetworkCanvas(self.sim)
        self._canvas.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        graph_layout.addWidget(self._canvas)

        # Config panel overlay (child of canvas so it stays on top)
        self._config_panel = ConfigPanel(self.sim)
        self._config_panel.config_applied.connect(self._on_config_applied)
        self._config_shell = GlassPanel(radius=12, border_opacity=50, parent=self._canvas)
        self._config_shell.setStyleSheet("background: rgba(4,8,20,0.92); border-radius: 12px;")
        cfg_inner = QVBoxLayout(self._config_shell)
        cfg_inner.setContentsMargins(0, 0, 0, 0)
        cfg_scroll = QScrollArea()
        cfg_scroll.setWidgetResizable(True)
        cfg_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        cfg_scroll.setStyleSheet("background: transparent; border: none;")
        cfg_scroll.setWidget(self._config_panel)
        cfg_inner.addWidget(cfg_scroll)
        self._config_shell.setVisible(False)

        # Log panel overlay (right side of canvas)
        self._log_panel = EventLogPanel(self.sim)
        self._log_shell = GlassPanel(radius=12, border_opacity=50, parent=self._canvas)
        self._log_shell.setStyleSheet("background: rgba(4,8,20,0.92); border-radius: 12px;")
        log_inner = QVBoxLayout(self._log_shell)
        log_inner.setContentsMargins(0, 0, 0, 0)
        log_scroll = QScrollArea()
        log_scroll.setWidgetResizable(True)
        log_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        log_scroll.setStyleSheet("background: transparent; border: none;")
        log_scroll.setWidget(self._log_panel)
        log_inner.addWidget(log_scroll)
        self._log_shell.setVisible(False)

        # Esquerda = UM splitter vertical só: canvas em cima, Cadeia de Commits embaixo --
        # assim a borda esquerda/direita da Cadeia de Commits segue a MESMA largura do canvas
        # por construção (é o mesmo widget), não duas larguras calculadas separadamente que
        # podiam (e ficavam) desalinhadas.
        left_v_splitter = QSplitter(Qt.Vertical)
        left_v_splitter.setHandleWidth(5)
        left_v_splitter.setStyleSheet(_TRANSPARENT_SPLITTER_QSS)
        left_v_splitter.addWidget(graph_shell)

        self._commit_chain = CommitChainPanel(self.sim)
        self._commit_chain.setMinimumHeight(60)
        self._commit_chain.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        left_v_splitter.addWidget(self._commit_chain)
        left_v_splitter.setSizes([600, 120])
        left_v_splitter.setStretchFactor(0, 5)
        left_v_splitter.setStretchFactor(1, 1)

        h_splitter.addWidget(left_v_splitter)
        self._graph_shell = graph_shell

        # Direita = UM splitter vertical só: os painéis de sempre em cima, GroupState.data
        # embaixo -- mesma ideia, a borda segue a largura da coluna direita por construção.
        right_splitter = QSplitter(Qt.Vertical)
        right_splitter.setHandleWidth(5)
        right_splitter.setStyleSheet(_TRANSPARENT_SPLITTER_QSS)
        right_splitter.setMinimumWidth(240)

        right_top = QSplitter(Qt.Vertical)
        right_top.setHandleWidth(5)
        right_top.setStyleSheet(_TRANSPARENT_SPLITTER_QSS)
        right_top.addWidget(self._wrap(ExecutionPanel(self.sim), scrollable=True))
        right_top.addWidget(self._wrap(BucketsPanel(self.sim), scrollable=True))
        right_top.setSizes([340, 260])
        right_splitter.addWidget(right_top)

        # GroupStatePanel: o dado que put/get/transfer grava (GroupState.data) em cada grupo.
        self._group_state = GroupStatePanel(self.sim)
        self._group_state.setMinimumHeight(60)
        right_splitter.addWidget(self._group_state)

        # Mesmos dois painéis e divisor da esquerda: GroupState alinhado à Cadeia de Commits,
        # inclusive ao arrastar qualquer um dos dois divisores.
        self._commit_chain.setMinimumHeight(110)
        self._group_state.setMinimumHeight(110)
        right_splitter.setSizes([600, 120])
        right_splitter.setStretchFactor(0, 5)
        right_splitter.setStretchFactor(1, 1)
        self._left_v, self._right_v = left_v_splitter, right_splitter
        left_v_splitter.splitterMoved.connect(lambda *_: self._align(self._left_v, self._right_v))
        right_splitter.splitterMoved.connect(lambda *_: self._align(self._right_v, self._left_v))
        QTimer.singleShot(0, lambda: self._align(self._left_v, self._right_v))

        h_splitter.addWidget(right_splitter)

        h_splitter.setSizes([700, 350])
        h_splitter.setStretchFactor(0, 3)
        h_splitter.setStretchFactor(1, 1)

        root.addWidget(h_splitter, 1)

        # Refresh timer
        self._tl_timer = QTimer(self)
        self._tl_timer.setInterval(80)
        self._tl_timer.timeout.connect(self._commit_chain.update)
        self._tl_timer.start()

    def _align(self, src: QSplitter, dst: QSplitter):
        """Iguala a altura do painel de baixo; se dst não comporta, src acompanha."""
        dst.setSizes(src.sizes())
        if dst.sizes() != src.sizes():
            src.setSizes(dst.sizes())

    def _wrap(self, panel: QWidget, scrollable: bool = False) -> GlassPanel:
        shell = GlassPanel(radius=12, border_opacity=30)
        layout = QVBoxLayout(shell)
        layout.setContentsMargins(0, 0, 0, 0)
        if scrollable:
            # Painéis desenhados à mão (Execução, Buckets) informam seu tamanho
            # mínimo via minimumSizeHint; em janelas menores aparece a rolagem.
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
            scroll.viewport().setAutoFillBackground(False)
            scroll.setWidget(panel)
            layout.addWidget(scroll)
        else:
            layout.addWidget(panel)
        return shell

    def _toggle_config(self):
        visible = self._config_shell.isVisible()
        self._config_shell.setVisible(not visible)
        if not visible:
            self._position_config()

    def _toggle_log(self):
        visible = self._log_shell.isVisible()
        self._log_shell.setVisible(not visible)
        if not visible:
            self._position_log()

    def _position_config(self):
        h = self._canvas.height() - 20
        w = min(340, int(self._canvas.width() * 0.4))
        self._config_shell.setFixedSize(w, h)
        self._config_shell.move(10, 10)
        self._config_shell.raise_()

    def _position_log(self):
        h = self._canvas.height() - 20
        w = min(380, int(self._canvas.width() * 0.4))
        x = self._canvas.width() - w - 10
        self._log_shell.setFixedSize(w, h)
        self._log_shell.move(x, 10)
        self._log_shell.raise_()

    def resizeEvent(self, event: QResizeEvent):
        super().resizeEvent(event)
        QTimer.singleShot(0, lambda: self._align(self._left_v, self._right_v))
        if self._config_shell.isVisible():
            self._position_config()
        if self._log_shell.isVisible():
            self._position_log()

    def _on_config_applied(self):
        # Aplicar reinicia a simulação: sem isso sobram requisições em voo da
        # configuração anterior.
        info = self.sim.info_text
        self._control_bar._reset()
        self.sim.info_text = info
        # Force canvas to recompute positions for new topology
        self._canvas._node_pos.clear()
        self._canvas._client_pos.clear()
        self._canvas._zoom = 1.0
        self._canvas._pan_offset = QPointF(0, 0)
        self._canvas._inspect_popup = None
        self._canvas._hidden_groups.clear()   # os grupos mudaram: nenhum herda o "escondido" do antigo
        self._canvas._compute_positions()
        self._canvas.update()
        # Config aplicada com sucesso: fecha o painel para liberar o canvas. Em caso de
        # erro de validação o sinal não é emitido, então o painel fica aberto com a mensagem.
        self._config_shell.setVisible(False)

    def _on_reset(self):
        # Reset canvas zoom/pan/positions
        self._canvas._node_pos.clear()
        self._canvas._client_pos.clear()
        self._canvas._zoom = 1.0
        self._canvas._pan_offset = QPointF(0, 0)
        self._canvas._inspect_popup = None
        self._canvas._compute_positions()
        self._canvas.update()


def run():
    app = QApplication(sys.argv)
    app.setStyleSheet(STYLESHEET)
    app.setEffectEnabled(Qt.UI_AnimateTooltip, False)
    window = MirBFTViewWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    run()
