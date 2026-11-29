"""Estilos compartidos de la interfaz."""

# Selección de fila claramente visible también sin foco, respetando el tema
# (palette(highlight)/palette(highlighted-text) siguen el color del sistema).
TABLE_SELECTION_QSS = (
    "QTableView::item:selected {"
    " background-color: palette(highlight);"
    " color: palette(highlighted-text);"
    "}"
)

# Botón de acción principal: fondo de acento, texto en negrita y más cuerpo
# para distinguirlo del resto de botones de la misma fila.
SEND_BUTTON_QSS = (
    "QPushButton {"
    " background-color: palette(highlight);"
    " color: palette(highlighted-text);"
    " font-weight: bold;"
    " padding: 8px 20px;"
    " border: none;"
    " border-radius: 4px;"
    "}"
    "QPushButton:disabled {"
    " background-color: palette(mid);"
    " color: palette(dark);"
    "}"
)
