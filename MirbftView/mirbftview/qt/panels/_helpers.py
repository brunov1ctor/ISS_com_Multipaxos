"""Helpers compartilhados entre os painéis."""

from PySide6.QtWidgets import QLabel
from PySide6.QtCore import Qt

from mirbftview.qt.theme import C


def _title(text, color=None):
    lbl = QLabel(text)
    c = color or C["primary"]
    lbl.setStyleSheet(f"color: {c}; font-size: 11pt; font-weight: bold; border: none; background: transparent;")
    return lbl


def _body(text=""):
    lbl = QLabel(text)
    lbl.setStyleSheet(f"color: {C['text']}; font-size: 9pt; border: none; background: transparent;")
    lbl.setWordWrap(True)
    lbl.setTextFormat(Qt.PlainText)
    lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return lbl


def command_summary(payload: str) -> str:
    """Comando do pedido como o usuário digitaria (put k1 v1, get k1, ...)."""
    f = payload.split()
    if not f:
        return ""
    if f[0] == "APITRANSFER" and len(f) == 6:
        return f"transfer {f[2]}→{f[4]} {f[5]}"
    if f[0] in ("APIPUT", "APIGET", "APIDELETE"):
        return " ".join([f[0][3:].lower()] + f[1:])
    if f[0] in ("GET", "PUT", "DELETE", "TX"):
        return " ".join([f[0].lower()] + f[1:])
    return " ".join(f)
